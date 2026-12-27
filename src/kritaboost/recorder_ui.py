"""Opt-in speedpaint tab. Krita/Qt capture on GUI thread, JPEG/FFmpeg off it."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib
import threading
import time

from PyQt5.QtCore import (QBuffer, QIODevice, QPoint, QRect, QStandardPaths, QTimer, Qt)
from PyQt5.QtGui import QColor, QCursor, QImage, QPainter, QPen
from PyQt5.QtWidgets import (QApplication, QComboBox, QFileDialog, QHBoxLayout, QLabel,
                             QOpenGLWidget, QPushButton, QSpinBox)
from .metrics import Sampler, memory
from .native_capture import NativeCapture, NATIVE_PRESETS, helper_path
from .realtime import LiveSession, LiveCapture, LIVE_PRESETS, live_helper_path, is_live_session, load_live_session, export_live
from .recording import (MIB, PRESETS, Session, adapt_interval, dimensions,
                        export_video, find_encoder)


def normalize(image, size):
    if image.isNull():
        raise RuntimeError('Не удалось получить кадр.')
    w, h = size
    scaled = image.scaled(w, h, Qt.KeepAspectRatio, Qt.FastTransformation)
    scaled.setDevicePixelRatio(1)
    frame = QImage(w, h, QImage.Format_RGB32)
    frame.fill(QColor('#ffffff'))
    painter = QPainter(frame)
    painter.drawImage((w - scaled.width()) // 2, (h - scaled.height()) // 2, scaled)
    painter.end()
    return frame


def grab_studio(widget, size):
    """Render only the specified Krita widget; never grab the desktop."""
    original = widget.grab().toImage()
    if original.isNull():
        raise RuntimeError('Не удалось получить окно.')
    image = original.convertToFormat(QImage.Format_RGB32)
    # QWidget.grab does not reliably include OpenGL widgets. Composite their
    # actual framebuffers into the captured window, only if visible.
    painter = QPainter(image)
    try:
        for gl in widget.findChildren(QOpenGLWidget):
            if not gl.isVisible() or not gl.isValid():
                continue
            content = gl.grabFramebuffer()
            if content.isNull():
                continue
            top = gl.mapTo(widget, QPoint(0, 0))
            target = QRect(top, gl.size())
            painter.drawImage(target, content)
        cursor = widget.mapFromGlobal(QCursor.pos())
        if widget.rect().contains(cursor):
            painter.setPen(QPen(QColor('#101010'), 3))
            painter.drawLine(cursor, cursor + QPoint(0, 13))
            painter.drawLine(cursor, cursor + QPoint(9, 9))
            painter.setPen(QPen(QColor('#ffffff'), 1))
            painter.drawLine(cursor, cursor + QPoint(0, 12))
            painter.drawLine(cursor, cursor + QPoint(8, 8))
    finally:
        painter.end()
    return normalize(image, size)


def write_frame(session, image, timestamp):
    start = time.monotonic()
    ptr = image.constBits()
    digest = hashlib.blake2b(ptr.asstring(image.sizeInBytes()), digest_size=16).digest()
    if session.mode == 'canvas' and session.last_digest == digest:
        return False, time.monotonic() - start
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    if not image.save(buf, 'JPEG', 82):
        raise RuntimeError('Не удалось сжать кадр.')
    data = bytes(buf.data())
    buf.close()
    stored = session.store(data, digest, timestamp)
    return stored, time.monotonic() - start


class Recorder:
    """One bounded job at a time; no capture before explicit start."""
    owner = None
    def __init__(self, dock, layout, label, button):
        self.dock = dock
        self.api = dock.api
        self.session = self.future = self.executor = self.window = self.document = None
        self.state = 'idle'
        self.live = None
        self.live_mode = False
        self.live_helper = live_helper_path()
        self.native = None
        self.native_mode = False
        self.helper = helper_path()
        self.interval = 1.5
        self.elapsed = 0.0
        self.skipped = 0
        self.started = self.next_frame = 0.0
        self.last_session = None
        self.cancel = None
        self.last_count = self.last_bytes = 0
        self.sampler = Sampler()
        self.timer = QTimer(dock)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self.tick)
        label(layout, 'SPEEDPAINT  •  Запись', True)
        self.mode = QComboBox()
        self.mode.addItems(['Smart • весь холст', 'Studio • обычный захват'])
        if self.helper:
            self.mode.addItem('GPU • главное окно (рекоменд.)')
            self.mode.setCurrentIndex(2)
        if self.live_helper:
            self.mode.addItem('Видео • 30 FPS (плавно)')
            self.mode.setCurrentIndex(self.mode.count()-1)
        self.mode.setToolTip('Режим записи. Другие приложения не захватываются.')
        layout.addWidget(self.mode)
        self.quality = QComboBox()
        self.configure_quality()
        self.quality.setToolTip('Максимальный размер кадра и начальный интервал.')
        layout.addWidget(self.quality)
        self.start_btn = button(layout, 'Начать запись…', self.start, True)
        row = QHBoxLayout()
        self.pause_btn = QPushButton('Пауза')
        self.pause_btn.clicked.connect(self.pause)
        row.addWidget(self.pause_btn)
        self.stop_btn = QPushButton('Стоп')
        self.stop_btn.clicked.connect(lambda: self.stop())
        row.addWidget(self.stop_btn)
        layout.addLayout(row)
        self.status = label(layout, '●  Готово к записи', True)
        self.stats = label(layout, 'Кадры: 0  ·  0 МиБ')
        self.limit = QComboBox()
        self.limit.addItems(['Лимит: 1 ГиБ', 'Лимит: 2 ГиБ', 'Лимит: 5 ГиБ'])
        self.limit.setCurrentIndex(1)
        layout.addWidget(self.limit)
        self.hint = label(layout)
        self.mode.currentIndexChanged.connect(self.mode_changed)
        label(layout, 'Таймлапс: один кадр в обработке. Видео 30 FPS: аппаратное кодирование сразу, без JPEG.')
        label(layout, 'Экспорт MP4', True)
        speed_row = QHBoxLayout()
        label(speed_row, 'Ускорение')
        self.speed = QSpinBox()
        self.speed.setRange(1 if self.is_video_mode() else 5,60)
        self.speed.setValue(1 if self.is_video_mode() else 20)
        self.speed.setSuffix('×')
        speed_row.addWidget(self.speed)
        layout.addLayout(speed_row)
        self.recover_btn = button(layout, 'Открыть сохранённую запись…', self.recover)
        self.source = label(layout, 'Запись не выбрана.')
        self.export_btn = button(layout, 'Экспортировать MP4…', self.export, True)
        self.cancel_btn = button(layout, 'Отменить экспорт', self.cancel_export)
        label(layout, 'Папка с кадрами остаётся после экспорта и сбоя. '
                      'FFmpeg нужен только для сборки MP4. Звук не записывается.')
        layout.addStretch()
        self.describe()
        self.controls()
        QApplication.instance().aboutToQuit.connect(self.shutdown)
        dock.destroyed.connect(self.shutdown)

    def is_video_mode(self):
        return self.mode.currentText().startswith('Видео')

    def configure_quality(self):
        self.quality.clear()
        if self.is_video_mode():
            self.quality.addItems(['Видео HD • до 1280 px / 30 FPS', 'Видео Full HD • до 1920 px / 30 FPS', 'Видео Max • до 2560 px / 30 FPS'])
            self.quality.setCurrentIndex(1)
        elif self.mode.currentIndex() == 2:
            self.quality.addItems(['GPU • 1280 px / 1 с', 'GPU HD • 1920 px / 0,75 с',
                                   'GPU Max • 2560 px / 0,5 с'])
            self.quality.setCurrentIndex(1)
        else:
            self.quality.addItems(['Эконом • 640 px / 1,5 с', 'Баланс • 960 px / 1 с',
                                   'Детали • 1280 px / 0,5 с'])

    def mode_changed(self):
        self.configure_quality()
        if hasattr(self,'speed'):
            video=is_live_session(self.last_session) if self.last_session else self.is_video_mode()
            self.speed.setRange(1 if video else 5,60)
            self.speed.setValue(1 if video else 20)
        self.describe()

    def describe(self):
        if self.is_video_mode():
            self.hint.setText('Настоящее непрерывное 30 FPS видео, аппаратный H.264 в отдельном процессе. '
                              'MP4 сохраняется при остановке. Для обычной скорости выберите ×1. '
                              'При сбое незавершённый MP4 может не открыться.')
            return
        self.hint.setText((
            'Весь рисунок, даже за пределами видимой области. Возможны задержки при миниатюре.',
            'Главное окно Krita. Захват через Qt может ненадолго задерживать интерфейс.',
            'Windows Graphics Capture: только главное окно Krita, JPEG высокого качества. '
            'Кадры захватываются в отдельном процессе, без чтения холста в GUI. '
            'До 2560 px без увеличения исходного окна. При смене рисунка запись остановится.'
        )[self.mode.currentIndex()])

    def controls(self):
        idle = self.state == 'idle'
        title = {'recording': '● Запись', 'paused': 'Ⅱ Запись',
                 'stopping': 'Запись…', 'exporting': 'MP4…'}.get(self.state, 'Запись')
        if hasattr(self.dock, 'tabs'):
            self.dock.tabs.setTabText(self.dock.tabs.count()-1, title)
        self.dock.setWindowTitle('Krita Boost' if idle else 'Krita Boost • ' + title)
        for control in (self.mode, self.quality, self.limit, self.speed, self.start_btn,
                        self.recover_btn):
            control.setEnabled(idle)
        self.pause_btn.setEnabled(self.state in ('recording', 'paused'))
        self.pause_btn.setText('Продолжить' if self.state == 'paused' else 'Пауза')
        self.stop_btn.setEnabled(self.state in ('recording', 'paused'))
        self.export_btn.setEnabled(idle and self.last_session is not None)
        self.cancel_btn.setEnabled(self.state == 'exporting')

    def default_root(self):
        return QStandardPaths.writableLocation(QStandardPaths.MoviesLocation) or str(Path.home())

    def start(self):
        if self.state != 'idle':
            return
        if Recorder.owner is not None:
            self.status.setText('Запись или экспорт уже идут в другом окне.')
            return
        try:
            window = self.api.activeWindow()
            view = window.activeView() if window else None
            doc = view.document() if view else None
            if doc is None:
                raise ValueError('Сначала откройте рисунок.')
            widget = window.qwindow()
            if widget is None:
                raise ValueError('Окно Krita недоступно.')
            mode = 'canvas' if self.mode.currentIndex() == 0 else 'studio'
            self.live_mode = self.is_video_mode()
            self.native_mode = self.mode.currentIndex() == 2 and not self.live_mode
            if self.live_mode:
                limit, bitrate = LIVE_PRESETS[self.quality.currentIndex()]
                self.base_interval = .25
            else:
                limit, self.base_interval = (NATIVE_PRESETS if self.native_mode else PRESETS)[self.quality.currentIndex()]
            # Studio captures the original widget image: reject giant windows
            # to avoid allocating oversized framebuffers on weak machines.
            native_pixels = widget.width() * widget.height() * widget.devicePixelRatioF() ** 2
            if mode == 'studio' and native_pixels > 8_500_000:
                raise ValueError('Уменьшите окно Krita (до 8,5 Мп) для режима Studio.')
            if self.native_mode or self.live_mode:
                ratio = widget.devicePixelRatioF()
                source_size = (round(widget.frameGeometry().width()*ratio), round(widget.frameGeometry().height()*ratio))
            else:
                source_size = (doc.width(), doc.height()) if mode == 'canvas' else (widget.width(), widget.height())
            size = dimensions(*source_size, limit)
            root = QFileDialog.getExistingDirectory(self.dock, 'Папка для кадров записи', self.default_root())
            if not root:
                return
            budget=(1,2,5)[self.limit.currentIndex()]*1024*MIB
            self.session = LiveSession.create(root,size,budget) if self.live_mode else Session.create(root,mode,size,budget)
            self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='KritaBoostCapture')
            self.window, self.document = window, doc
            self.hwnd = int(widget.winId()) if self.native_mode or self.live_mode else None
            self.native = None
            self.live = None
            if self.live_mode:
                self.live = LiveCapture(self.live_helper,self.hwnd,self.session,bitrate)
            self.last_session = self.session.path
            self.source.setText(str(self.session.path))
            self.elapsed = 0
            self.started = self.next_frame = time.monotonic()
            self.last_count = self.last_bytes = self.skipped = 0
            self.interval = self.base_interval
            self.sampler.previous = None
            self.state = 'recording'
            Recorder.owner = self
            self.status.setText('●  Запись идёт')
            if self.live_mode:
                self.speed.setRange(1,60)
                self.speed.setValue(1)
                self.future=self.executor.submit(self.live.run)
            else:
                self.speed.setRange(5,60)
                self.speed.setValue(20)
            self.controls()
            self.timer.start()
        except Exception as exc:
            if self.live:
                self.live.request_stop()
            if self.executor:
                self.executor.shutdown(wait=False)
            if self.session:
                try:
                    self.session.close()
                except OSError:
                    pass
            self.session = self.executor = self.window = self.document = None
            self.state = 'idle'
            if Recorder.owner is self:
                Recorder.owner = None
            self.controls()
            self.status.setText('Запись не начата: ' + str(exc))

    def pause(self):
        now = time.monotonic()
        if self.state == 'recording':
            self.elapsed += now - self.started
            self.state = 'paused'
            if self.live:
                self.live.request_active(False)
            if self.native:
                self.native.close()
                self.native = None
            self.status.setText('Ⅱ  Пауза')
        elif self.state == 'paused':
            self.started = self.next_frame = now
            self.state = 'recording'
            self.status.setText('●  Запись идёт')
        self.controls()

    def stop(self, reason='Запись завершена.'):
        if self.state not in ('recording', 'paused'):
            return
        self.state = 'stopping'
        if self.live:
            self.live.request_stop()
        if self.native:
            self.native.close()
            self.native = None
        self.stop_reason = reason
        self.status.setText('Сохранение последнего кадра…')
        self.controls()
        if self.future is None:
            self.finish()

    def finish(self):
        self.timer.stop()
        try:
            self.session.close()
            self.last_count, self.last_bytes = self.session.count, self.session.bytes
            if self.live_mode:
                self.stats.setText(f'Видео: {self.session.elapsed_ms/1000:.1f} с · {self.last_count} кадров'
                                   f' · пропусков {self.session.missed} · {self.last_bytes/MIB:.1f} МиБ')
            self.status.setText(self.stop_reason)
        except Exception as exc:
            self.status.setText('Кадры сохранены, журнал: ' + str(exc))
        finally:
            if self.native:
                self.native.close()
                self.native = None
            self.executor.shutdown(wait=False)
            self.session = self.executor = self.future = self.window = self.document = None
            self.live=None
            self.state = 'idle'
            if Recorder.owner is self:
                Recorder.owner = None
            self.controls()

    def tick(self):
        try:
            if self.state == 'exporting':
                if self.future.done():
                    try:
                        result = self.future.result()
                        self.status.setText('MP4 сохранён: ' + str(result))
                    except Exception as exc:
                        self.status.setText(str(exc))
                    finally:
                        self.executor.shutdown(wait=False)
                        self.future = self.executor = None
                        self.state = 'idle'
                        if Recorder.owner is self:
                            Recorder.owner = None
                        self.timer.stop()
                        self.controls()
                return
            if self.live_mode and self.live is not None:
                self.tick_live()
                return
            if self.future is not None and self.future.done():
                stored, encode_time = self.future.result()
                self.future = None
                if self.native_mode:
                    if stored and encode_time > self.interval * .6:
                        self.interval = min(6.0,max(self.interval,encode_time*2))
                elif encode_time > .12:
                    self.interval = max(self.interval, adapt_interval(
                        self.base_interval, self.interval, encode_time))
                    self.next_frame = max(self.next_frame, time.monotonic() + self.interval)
                self.last_count, self.last_bytes = self.session.count, self.session.bytes
                self.stats.setText(f'Кадры: {self.last_count}  ·  {self.last_bytes / MIB:.1f} МиБ'
                                   f'  ·  интервал {self.interval:.1f} с')
            if self.state == 'stopping':
                if self.future is None:
                    self.finish()
                return
            if self.state != 'recording':
                return
            now = time.monotonic()
            if now < self.next_frame:
                return
            self.next_frame = now + self.interval
            if self.future is not None:
                self.skipped += 1
                if self.native_mode:
                    if self.native and self.native.started and now-self.native.started>8:
                        self.native.close()
                        self.stop('GPU-захват не отвечает. Кадры сохранены.')
                    else:
                        self.interval = min(6.0,max(self.base_interval,self.interval*1.25))
                else:
                    self.interval = adapt_interval(self.base_interval, self.interval, self.interval)
                return
            active = self.window.activeView()
            if active is None or active.document() != self.document:
                self.stop('Рисунок сменился или закрыт. Кадры сохранены.')
                return
            widget = self.window.qwindow()
            if widget is None or not widget.isVisible() or widget.isMinimized():
                if self.native:
                    self.native.close()
                    self.native = None
                return
            # Never sample another application or a modal dialog; pause capture
            # on loss of focus while retaining the existing recorded frames.
            foreground = QApplication.activeWindow()
            if foreground is None or foreground != widget:
                if self.native:
                    self.native.close()
                    self.native = None
                return
            total, free = memory()
            if total and free < 512:
                self.stop('Мало свободной ОЗУ. Кадры сохранены.')
                return
            cpu = self.sampler.usage()
            if cpu is not None and cpu >= 95:
                self.interval = adapt_interval(self.base_interval, self.interval, 0, cpu, free)
                self.next_frame = now + self.interval
                return
            if self.native_mode:
                if self.native is None:
                    self.native = NativeCapture(self.helper,self.hwnd,self.session)
                self.interval = adapt_interval(self.base_interval,self.interval,0,cpu,free)
                self.future = self.executor.submit(self.native.capture,self.elapsed+now-self.started)
                self.next_frame = now+self.interval
                return
            start = time.monotonic()
            if self.session.mode == 'canvas':
                image = normalize(self.document.thumbnail(*self.session.size), self.session.size)
            else:
                if widget.width() * widget.height() * widget.devicePixelRatioF() ** 2 > 8_500_000:
                    self.stop('Окно слишком большое. Кадры сохранены.')
                    return
                image = grab_studio(widget, self.session.size)
            cost = time.monotonic() - start
            self.interval = adapt_interval(self.base_interval, self.interval, cost, cpu, free)
            self.future = self.executor.submit(write_frame, self.session, image,
                                               self.elapsed + now - self.started)
            self.next_frame = max(self.next_frame, time.monotonic() + self.interval)
        except Exception as exc:
            if self.live is not None:
                self.stop_reason='Видео остановлено: '+str(exc)
                self.live.request_stop()
                self.state='stopping'
                self.controls()
                return
            self.future = None
            if self.state == 'stopping':
                self.stop_reason = str(exc)
                self.finish()
            else:
                self.stop('Запись остановлена: ' + str(exc))

    def tick_live(self):
        if self.future.done():
            try:
                result=self.future.result()
                self.stop_reason='MP4 сохранён. Можно экспортировать или открыть папку.'
                if self.live.limit:
                    self.stop_reason='Лимит записи достигнут. MP4 сохранён.'
            except Exception as exc:
                self.stop_reason=str(exc)
            self.future=None
            self.state='stopping'
            self.finish()
            return
        if self.state=='stopping':
            self.live.request_stop()
            return
        active=self.window.activeView()
        if active is None or active.document()!=self.document:
            self.stop('Рисунок сменился.')
            return
        widget=self.window.qwindow()
        total,free=memory()
        if total and free<512:
            self.stop('Мало свободной ОЗУ.')
            return
        allowed=(self.state=='recording' and widget is not None and widget.isVisible()
                 and not widget.isMinimized() and QApplication.activeWindow()==widget)
        self.live.request_active(allowed)
        self.last_count,self.last_bytes=self.session.count,self.session.bytes
        self.stats.setText(f'Видео: {self.session.elapsed_ms/1000:.1f} с · {self.last_count} кадров'
                           f' · пропусков {self.session.missed} · {self.last_bytes/MIB:.1f} МиБ')
        if self.state=='recording':
            self.status.setText('●  Аппаратная запись' if self.live.ready and allowed else
                                ('Пауза: окно неактивно' if self.live.ready else 'Инициализация H.264…'))

    def recover(self):
        if self.state != 'idle':
            return
        root = QFileDialog.getExistingDirectory(self.dock, 'Папка записи Krita Boost',
                                                str(self.last_session or self.default_root()))
        if root:
            from .recording import load_session
            try:
                if is_live_session(root):
                    _,meta=load_live_session(root)
                    count=meta['frames']
                    self.speed.setRange(1,60)
                    self.speed.setValue(1)
                else:
                    _,rows=load_session(root)
                    count=len(rows)
                    self.speed.setRange(5,60)
                    self.speed.setValue(20)
                self.last_session = Path(root)
                self.source.setText(str(root))
                self.status.setText(f'Открыто кадров: {count}')
                self.controls()
            except Exception as exc:
                self.status.setText('Запись не открыта: ' + str(exc))

    def export(self):
        if self.state != 'idle' or self.last_session is None:
            return
        if Recorder.owner is not None:
            self.status.setText('Запись или экспорт уже идут в другом окне.')
            return
        video=is_live_session(self.last_session)
        encoder = find_encoder()
        if not encoder and not (video and self.speed.value()==1):
            encoder, _ = QFileDialog.getOpenFileName(self.dock, 'Выберите FFmpeg',
                                                      '', 'FFmpeg (ffmpeg.exe ffmpeg);;Все файлы (*)')
        if not encoder and not (video and self.speed.value()==1):
            return
        path, _ = QFileDialog.getSaveFileName(self.dock, 'Сохранить новый MP4',
                                                 str(self.last_session.with_suffix('.mp4')), 'MP4 (*.mp4)')
        if not path:
            return
        self.cancel = threading.Event()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='KritaBoostExport')
        self.future = self.executor.submit(export_live if video else export_video, self.last_session, path, encoder,
                                           self.speed.value(), self.cancel)
        self.state = 'exporting'
        Recorder.owner = self
        self.status.setText('Сборка MP4 • 1 поток кодирования')
        self.controls()
        self.timer.start()

    def cancel_export(self):
        if self.cancel:
            self.cancel.set()

    def shutdown(self):
        try:
            self.timer.stop()
        except RuntimeError:
            pass
        if self.cancel:
            self.cancel.set()
        if self.live:
            self.live.request_stop()
        if self.native:
            self.native.close()
            self.native = None
        if self.executor:
            # At exit there is at most one bounded frame job. No new work.
            self.executor.shutdown(wait=True)
            self.executor = None
        if Recorder.owner is self:
            Recorder.owner = None
        if self.session and not self.session.closed:
            try:
                self.session.close()
            except OSError:
                pass
