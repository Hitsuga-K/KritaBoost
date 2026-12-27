"""Local, bounded frame journal and deferred FFmpeg export; no Krita/Qt dependency."""
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

MIB = 1024 ** 2
RESERVE = 2048 * MIB
MAX_FRAMES = 50000
PRESETS = ((640, 1.5), (960, 1.0), (1280, 0.5))
MODES = ('canvas', 'studio')
FRAME_RE = re.compile(r'^frame-[0-9]{6}\.jpg$')


def adapt_interval(base, current, cost, cpu=None, free_mb=None):
    """Slow down on observed capture/encode delay or system resource pressure."""
    # Aim for at most about 3% of elapsed time spent in synchronous capture.
    # This is a scheduling target, not a guarantee of CPU usage or brush latency.
    required = cost / .03
    if (cpu is not None and cpu >= 80) or (free_mb and free_mb < 1024):
        return min(6.0, max(base, current * 1.5, required))
    if required > current:
        return min(6.0, max(base, required))
    if cpu is None or cpu < 65:
        return min(6.0, max(base, required, current * .9))
    return current


def dimensions(width, height, limit):
    if min(width, height, limit) < 2:
        raise ValueError('Размер кадра слишком мал.')
    scale = min(1.0, limit / max(width, height))
    return tuple(max(2, int(v * scale) // 2 * 2) for v in (width, height))


def _exclusive_json(path, data):
    with path.open('x', encoding='utf8') as fp:
        json.dump(data, fp, ensure_ascii=False)
        fp.flush()
        os.fsync(fp.fileno())


class Session:
    def __init__(self, path, mode, size, budget):
        self.path, self.mode, self.size, self.budget = Path(path), mode, tuple(size), budget
        self.count = self.bytes = 0
        self.last_digest = None
        self.last_time = -1.0
        self.closed = False

    @classmethod
    def create(cls, root, mode, size, budget):
        if mode not in MODES or len(size) != 2 or any(
                type(x) is not int or x < 2 or x > 1280 or x % 2 for x in size):
            raise ValueError('Некорректный режим/размер.')
        if not isinstance(budget, int) or budget < MIB:
            raise ValueError('Некорректный лимит записи.')
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(root).free < RESERVE + MIB:
            raise OSError('Для записи нужно оставить 2 ГиБ свободного места.')
        path = root / ('KritaBoost-' + time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8])
        path.mkdir()
        _exclusive_json(path / 'session.json', dict(schema=1, mode=mode,
                        size=list(size), created=time.strftime('%Y-%m-%dT%H:%M:%S%z')))
        return cls(path, mode, size, budget)

    def store(self, jpeg, digest, timestamp):
        if self.closed:
            raise RuntimeError('Запись завершена.')
        if not math.isfinite(timestamp) or timestamp < max(self.last_time, 0):
            raise ValueError('Некорректная метка времени.')
        if self.mode == 'canvas' and self.last_digest == digest:
            return False
        if not jpeg or len(jpeg) > 8 * MIB:
            raise ValueError('Недопустимый размер кадра.')
        if self.count >= MAX_FRAMES or self.bytes + len(jpeg) > self.budget:
            raise OSError('Достигнут лимит записи. Кадры сохранены.')
        if shutil.disk_usage(self.path).free < RESERVE + len(jpeg):
            raise OSError('Мало свободного места. Кадры сохранены.')
        name = f'frame-{self.count + 1:06}.jpg'
        target = self.path / name
        tmp = self.path / (name + '.partial')
        with tmp.open('xb') as fp:
            fp.write(jpeg)
            fp.flush()
        os.replace(tmp, target)
        # Journal is the commit marker. A crash may lose only the current frame;
        # recovery ignores incomplete lines and unreferenced files.
        with (self.path / 'frames.jsonl').open('a', encoding='utf8') as fp:
            fp.write(json.dumps(dict(file=name, t=round(timestamp, 4), bytes=len(jpeg))) + '\n')
            fp.flush()
        self.count += 1
        self.bytes += len(jpeg)
        self.last_digest, self.last_time = digest, timestamp
        return True

    def close(self):
        if not self.closed:
            _exclusive_json(self.path / 'finished.json', dict(frames=self.count, bytes=self.bytes))
            self.closed = True


def load_session(path):
    path = Path(path).resolve()
    with (path / 'session.json').open(encoding='utf8') as fp:
        meta = json.load(fp)
    if meta.get('schema') != 1 or meta.get('mode') not in MODES:
        raise ValueError('Неизвестный формат записи.')
    rows = []
    with (path / 'frames.jsonl').open(encoding='utf8') as fp:
        for i, line in enumerate(fp, 1):
            if i > MAX_FRAMES:
                raise ValueError('Слишком много кадров.')
            try:
                row = json.loads(line)
            except ValueError:
                if not line.endswith('\n'):
                    break
                raise ValueError('Повреждён журнал записи.')
            name, t = row.get('file'), row.get('t')
            if not isinstance(name, str) or not FRAME_RE.fullmatch(name) or name != f'frame-{i:06}.jpg':
                raise ValueError('Некорректное имя кадра.')
            if not isinstance(t, (float, int)) or not math.isfinite(t) or t < (rows[-1]['t'] if rows else 0):
                raise ValueError('Некорректная метка времени.')
            frame = path / name
            if frame.is_symlink() or not frame.is_file() or frame.stat().st_size != row.get('bytes'):
                raise ValueError(f'Отсутствует или повреждён кадр {i}.')
            rows.append(row)
    if not rows:
        raise ValueError('В записи пока нет кадров.')
    return meta, rows


def concat_text(meta, rows, speed, fps=30):
    if not 5 <= speed <= 60:
        raise ValueError('Скорость должна быть от 5 до 60.')
    lines = ['ffconcat version 1.0']
    for i, row in enumerate(rows):
        if not FRAME_RE.fullmatch(row['file']):
            raise ValueError('Некорректное имя кадра.')
        if i + 1 < len(rows):
            gap = rows[i + 1]['t'] - row['t']
            # Canvas mode removes long pauses; studio preserves sampled timing.
            if meta['mode'] == 'canvas':
                gap = min(gap, 3.0)
            else:
                gap = min(gap, 15.0)
            duration = max(1 / fps, gap / speed)
        else:
            duration = 1.0
        lines += [f"file '{row['file']}'", f'duration {duration:.6f}']
    lines += [f"file '{rows[-1]['file']}'"]
    return '\n'.join(lines) + '\n'


def find_encoder():
    import sys
    exe = 'ffmpeg.exe' if os.name == 'nt' else 'ffmpeg'
    for folder in (Path(sys.executable).parent, Path(sys.executable).parent / 'bin'):
        candidate = folder / exe
        if candidate.is_file():
            return str(candidate)
    return shutil.which(exe) or ''


def publish_new(source, target):
    """Never overwrite the user's existing video."""
    if os.name == 'nt':
        os.rename(source, target)
    else:
        os.link(source, target)
        source.unlink()


def export_video(session, output, encoder, speed, cancel=None):
    """Run only after capture stopped, single encoder thread, no shell/network."""
    cancel = cancel or threading.Event()
    path = Path(session).resolve()
    output = Path(output).resolve()
    if output.suffix.lower() != '.mp4' or output.exists():
        raise ValueError('Выберите новый файл MP4; существующий файл не заменяется.')
    if not Path(encoder).is_file():
        raise ValueError('Укажите путь к FFmpeg.')
    if cancel.is_set():
        raise InterruptedError('Экспорт отменён.')
    meta, rows = load_session(path)
    draft = path / ('export-' + uuid.uuid4().hex + '.ffconcat')
    tmp = output.parent / ('.kritaboost-' + uuid.uuid4().hex + '.mp4')
    log = path / ('export-' + uuid.uuid4().hex + '.log')
    try:
        draft.write_text(concat_text(meta, rows, speed), encoding='ascii')
        cmd = [str(Path(encoder).resolve()), '-nostdin', '-hide_banner', '-loglevel', 'error',
               '-n', '-protocol_whitelist', 'file,pipe', '-f', 'concat', '-safe', '1',
               '-threads', '1', '-i', draft.name, '-an', '-filter_threads', '1',
               '-vf', 'fps=30,format=yuv420p', '-c:v', 'libx264', '-threads', '1',
               '-preset', 'ultrafast', '-crf', '23', '-movflags', '+faststart', str(tmp)]
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
                 if os.name == 'nt' else 0)
        with log.open('wb') as err:
            proc = subprocess.Popen(cmd, cwd=path, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=err, creationflags=flags)
            try:
                while proc.poll() is None:
                    if cancel.wait(.15):
                        proc.terminate()
                        try:
                            proc.wait(3)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                        raise InterruptedError('Экспорт отменён. Исходные кадры сохранены.')
                if cancel.is_set():
                    raise InterruptedError('Экспорт отменён.')
                if proc.returncode:
                    raise RuntimeError('FFmpeg завершился с ошибкой. Журнал: ' + str(log))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        if not tmp.is_file() or tmp.stat().st_size < 128:
            raise RuntimeError('FFmpeg не создал видео.')
        publish_new(tmp, output)
        return output
    finally:
        draft.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
