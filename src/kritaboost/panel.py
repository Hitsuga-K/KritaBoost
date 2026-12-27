from pathlib import Path
from PyQt5.QtCore import (QDir, QLockFile, QSettings, QStandardPaths, QThread,
                          QTimer, Qt)
from PyQt5.QtWidgets import (QComboBox, QFrame, QHBoxLayout, QLabel, QMessageBox,
                             QProgressBar, QPushButton, QScrollArea, QTabWidget,
                             QVBoxLayout, QWidget)
from krita import DockWidget, Krita
from .recorder_ui import Recorder
from .core import LABELS, PROFILES, History, load, plan, save
from .metrics import (FIXTURE, Sampler, benchmark, disk_notes, hardware,
                      inspect_document, memory)


def label(layout, text='', heading=False):
    obj = QLabel(text)
    obj.setTextFormat(Qt.PlainText)
    obj.setWordWrap(True)
    if heading:
        f = obj.font()
        f.setBold(True)
        obj.setFont(f)
    layout.addWidget(obj)
    return obj


def button(layout, text, callback, primary=False):
    b = QPushButton(text)
    b.setMinimumHeight(30)
    if primary:
        b.setStyleSheet('QPushButton {background:#146458;color:white;'
                        'border-radius:5px;font-weight:bold;padding:5px;}'
                        'QPushButton:hover {background:#197566;}'
                        'QPushButton:pressed {background:#114b43;}')
    b.clicked.connect(callback)
    layout.addWidget(b)
    return b


def meter(layout):
    bar = QProgressBar()
    bar.setTextVisible(False)
    bar.setFixedHeight(6)
    bar.setStyleSheet('QProgressBar {background:palette(mid);border:0;border-radius:3px;}'
                      'QProgressBar::chunk {background:#42bda6;border-radius:3px;}')
    layout.addWidget(bar)
    return bar


def pretty(text):
    return {'false': 'выкл.', 'true': 'вкл.'}.get(text, text)


def diff(rows):
    lines = []
    for row in rows:
        old = row['old']
        value = pretty(old) if old is not None else pretty(row['fallback']) + '*'
        lines.append(f"{LABELS[row['key']]}    {value} → {pretty(row['new'])}")
    if any(row['old'] is None for row in rows):
        lines.append('\n* По умолчанию. Откат запишет это значение явно.')
    return '\n'.join(lines)


class Boost(DockWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('Krita Boost')
        self.api = Krita.instance()
        self.n = QThread.idealThreadCount()
        self.sampler = Sampler()
        self.base = Path(QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation)) / 'kritaboost'
        self.busy = False
        self.timer = QTimer(self)
        self.timer.setInterval(3000)
        self.timer.timeout.connect(self.tick)
        self.visibilityChanged.connect(self.visible)
        shell = QWidget()
        outer = QVBoxLayout(shell)
        outer.setContentsMargins(6, 8, 6, 6)
        top = QHBoxLayout()
        label(top, 'СИСТЕМА', True)
        top.addStretch()
        label(top, 'каждые 3 с')
        outer.addLayout(top)
        self.cpu_text = label(outer, 'CPU  ·  замер…')
        self.cpu_bar = meter(outer)
        self.mem_text = label(outer, 'ОЗУ')
        self.mem_bar = meter(outer)
        self.tabs = QTabWidget()
        self.tabs.setStyleSheet('QTabBar::tab {padding:6px 5px;}'
                                'QTabBar::tab:selected {border-bottom:2px solid #42bda6;}')
        outer.addWidget(self.tabs)
        review = self.tab('Обзор')
        label(review, 'Текущий документ', True)
        self.doc_text = label(review, 'Проверьте размеры и структуру текущего холста.')
        label(review, 'Обновляйте анализ после изменения слоёв.')
        self.analyze_btn = button(review, 'Анализ документа', self.analyze, True)
        label(review, 'Оборудование', True)
        cpu, gpu = hardware()
        label(review, f'{cpu}  ·  потоков {self.n}\nАдаптер дисплея • {gpu}')
        label(review, 'Диск и подкачка', True)
        self.disks = label(review)
        label(review, 'Холст и кисти', True)
        path = QStandardPaths.writableLocation(QStandardPaths.GenericConfigLocation)
        settings = QSettings(path + '/kritadisplayrc', QSettings.IniFormat)
        renderer = str(settings.value('OpenGLRenderer', 'auto'))
        label(review, f'Выбор рендера • {renderer}. Активный backend и загрузка GPU неизвестны. '
                      'Если холст работает стабильно, оставьте ускорение как есть. '
                      'При артефактах проверьте доступные режимы в разделе «Дисплей».')
        label(review, 'При задержках уменьшите диаметр кисти или увеличьте интервал отпечатков на копии пресета. '
                      'Размытие и смешивание цветов проверяйте на небольшом участке.')
        review.addStretch()
        tune = self.tab('Профиль')
        label(tune, 'Ресурсы Krita', True)
        self.combo = QComboBox()
        self.combo.addItems(PROFILES)
        self.combo.setCurrentIndex(1)
        tune.addWidget(self.combo)
        self.explain = label(tune)
        self.budget = label(tune, '', True)
        self.combo.currentIndexChanged.connect(self.explanation)
        self.explanation()
        self.apply_btn = button(tune, 'Просмотреть изменения…', lambda: self.change(False), True)
        self.undo_btn = button(tune, 'Восстановить предыдущие…', lambda: self.change(True))
        self.state = label(tune)
        label(tune, 'Что учесть', True)
        label(tune, 'После записи или отката сохраните работу и полностью перезапустите Krita. '
                    'Ограничение памяти относится к тайлам, а не ко всему процессу. '
                    'Слишком низкий лимит увеличивает обращения к диску.')
        label(tune, 'Больше потоков может снизить отзывчивость. Качество исходника и экспорта остаётся прежним.')
        tune.addStretch()
        test = self.tab('Тест')
        label(test, 'Тест проекции  •  384 × 384', True)
        label(test, 'Медиана пяти серий по четыре записи и обновления холста. Меньше миллисекунд — быстрее. '
                    'Это синтетический тест, не FPS и не скорость кисти.')
        self.result = label(test)
        self.first_btn = button(test, 'Измерить «до»', lambda: self.measure(True), True)
        self.second_btn = button(test, 'Измерить «после»', lambda: self.measure(False))
        label(test, 'Сначала измерьте «до». Примените профиль, перезапустите Krita и измерьте «после» при той же нагрузке. '
                    'Остановите воспроизведение. На время теста интерфейс может ненадолго замереть.')
        test.addStretch()
        self.recorder = Recorder(self, self.tab('Запись'), label, button)
        self.setWidget(shell)
        self.refresh()

    def tab(self, title):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        wrap = QWidget()
        layout = QVBoxLayout(wrap)
        layout.setContentsMargins(7, 10, 7, 8)
        layout.setSpacing(9)
        scroll.setWidget(wrap)
        self.tabs.addTab(scroll, title)
        return layout

    def canvasChanged(self, canvas):
        if hasattr(self, 'doc_text'):
            self.doc_text.setText('Проверьте размеры и структуру текущего холста.')

    def visible(self, on):
        self.timer.stop()
        self.sampler.previous = None
        if on:
            self.tick()
            self.refresh()
            self.timer.start()

    def tick(self):
        usage = self.sampler.usage()
        self.cpu_text.setText('CPU  ·  система  ' + ('—' if usage is None else f'{usage}%'))
        self.cpu_bar.setValue(usage or 0)
        total, free = memory()
        self.mem_text.setText(f'ОЗУ  ·  свободно {free/1024:.1f} из {total/1024:.1f} ГиБ'
                              if total else 'ОЗУ  ·  нет данных')
        self.mem_bar.setValue(round(100 * (total - free) / total) if total else 0)

    def analyze(self):
        try:
            self.doc_text.setText(inspect_document(self.api.activeDocument()))
            self.disks.setText(disk_notes(self.api, QDir.tempPath()))
        except Exception as exc:
            self.doc_text.setText('Анализ недоступен • ' + str(exc))

    def explanation(self):
        total = memory()[0]
        if total >= 2048 and self.n > 0:
            from .core import resources
            percent, threads = resources(self.combo.currentIndex(), self.n, total)
            self.budget.setText(f'Бюджет тайлов ≈ {percent * total / 102400:.1f} ГиБ  ·  потоки {threads}/{self.n}')
        self.explain.setText((
            'До 40% ОЗУ, около половины потоков, без фонового кэша. Кадры предпросмотра до 1280 px.',
            'До 50% ОЗУ. При трёх и более потоках оставляем один свободным. Фоновый кэш до 1920 px.',
            'До 65% ОЗУ, все потоки. Фоновый кэш до 4096 px. Высокое потребление памяти.'
        )[self.combo.currentIndex()])

    def history(self):
        return History(self.base / 'history-v1.json', self.api, self.n)

    def refresh(self):
        try:
            self.disks.setText(disk_notes(self.api, QDir.tempPath()))
            latest = self.history().preview_restore()
            if latest:
                i = latest[0]
                msg = 'Последняя копия • ' + i['profile'] + '\n' + i['date'][:16].replace('T', ' ') + ' UTC'
                if i['status'] != 'active':
                    msg += '\nЗапись прервана. Нажмите «Восстановить».'
            else:
                msg = 'Нет активных копий.'
            self.state.setText(msg)
        except Exception as e:
            self.state.setText('Ошибка журнала или диагностики • ' + str(e))
        try:
            data = load(self.base / 'test-v1.json', {})
            self.result.setText('\n'.join(
                f"{title}     {data[k]['ms']:.2f} мс  ·  {data[k]['date'][:10]}"
                for k, title in [('before', 'До'), ('after', 'После')] if k in data)
                or 'Замеров пока нет.')
        except Exception as e:
            self.result.setText('Ошибка данных • ' + str(e))

    def confirm(self, title, text):
        box = QMessageBox(QMessageBox.Question, title, '', QMessageBox.Yes | QMessageBox.Cancel, self)
        box.setTextFormat(Qt.PlainText)
        box.setText(text)
        box.setDefaultButton(QMessageBox.Cancel)
        box.button(QMessageBox.Yes).setText('Подтвердить')
        box.button(QMessageBox.Cancel).setText('Отмена')
        return box.exec_() == QMessageBox.Yes

    def perform(self, action):
        if self.busy:
            return
        self.busy = True
        try:
            self.base.mkdir(parents=True, exist_ok=True)
            lock = QLockFile(str(self.base / 'write.lock'))
            if not lock.tryLock(0):
                raise OSError('Журнал занят или каталог недоступен.')
            try:
                action()
            finally:
                lock.unlock()
        except Exception as e:
            QMessageBox.warning(self, 'Krita Boost', str(e) + '\nПроверьте состояние на вкладке «Профиль».')
        finally:
            self.busy = False
            self.refresh()

    def change(self, restore):
        def work():
            if self.api.version().split(' ', 1)[0] != '5.3.5' or self.n < 1:
                raise ValueError('Запись проверена только для Krita 5.3.5 с известным числом потоков.')
            hist = self.history()
            if restore:
                preview = hist.preview_restore()
                if not preview:
                    QMessageBox.information(self, 'Откат', 'Нет активных копий.')
                    return
                item, rows, skipped = preview
                title = 'Откат • ' + item['profile']
                body = diff(rows) or 'Изменений нет. Закрыть эту копию в журнале?'
                if skipped:
                    body += '\nСохраняем текущие значения • ' + ', '.join(LABELS[k] for k in skipped)
            else:
                profile = self.combo.currentText()
                rows = plan(self.api, profile, self.n, memory()[0])
                if not rows:
                    QMessageBox.information(self, profile, 'Параметры уже совпадают.')
                    return
                title, body = profile, diff(rows)
            if not self.confirm(title, body + '\n\nЗаписать в настройки Krita? Затем нужен полный перезапуск.'):
                return
            if restore:
                hist.restore(preview)
            else:
                if rows != plan(self.api, profile, self.n, memory()[0]):
                    raise ValueError('Параметры изменились. Обновите просмотр.')
                hist.apply(profile, rows)
            QMessageBox.information(self, title, 'Готово. Сохраните работу и перезапустите Krita.')
        self.perform(work)

    def measure(self, first):
        if Recorder.owner is not None:
            QMessageBox.information(self, 'Krita Boost', 'Сначала остановите запись или экспорт.')
            return
        def work():
            path = self.base / 'test-v1.json'
            data = load(path, {})
            if data and data.get('schema') != 1:
                raise ValueError('Неизвестный формат результатов')
            if first:
                if data and not self.confirm('Новый тест', 'Заменить прошлую пару измерений?'):
                    return
                data = {'schema': 1}
            else:
                before = data.get('before', {})
                if (before.get('fixture'), before.get('version')) != (FIXTURE, self.api.version()):
                    raise ValueError('Сначала измерьте «до» в этой версии Krita.')
            data['before' if first else 'after'] = benchmark(self.api)
            save(path, data)
        self.perform(work)
