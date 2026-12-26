"""Lightweight Windows probes. No subprocess, network query or third-party dependency."""
import ctypes as c
import os
import time
import statistics
from .core import raw, SWAP, DISK, now

MIB = 1024 ** 2


class Memory(c.Structure):
    _fields_ = [('size', c.c_uint32), ('load', c.c_uint32)] + [
        (field, c.c_uint64) for field in ('total', 'free', 'page', 'availPage',
                                         'virtual', 'availVirtual', 'extended')]


def memory():
    info = Memory()
    info.size = c.sizeof(info)
    if os.name == 'nt' and c.windll.kernel32.GlobalMemoryStatusEx(c.byref(info)):
        return info.total // MIB, info.free // MIB
    return 0, 0


class Sampler:
    previous = None

    def usage(self):
        if os.name != 'nt':
            return None
        idle, kernel, user = (c.c_uint64() for _ in range(3))
        if not c.windll.kernel32.GetSystemTimes(c.byref(idle), c.byref(kernel), c.byref(user)):
            return None
        prev = self.previous
        total = kernel.value + user.value
        self.previous = (total, idle.value)
        if prev and total > prev[0]:
            return min(100, max(0, round(100 * (1 - (idle.value - prev[1]) / (total - prev[0])))))
        return None


def hardware():
    cpu, gpus = 'Нет данных', []
    if os.name == 'nt':
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r'HARDWARE\DESCRIPTION\System\CentralProcessor\0') as key:
                cpu = winreg.QueryValueEx(key, 'ProcessorNameString')[0].strip()
        except OSError:
            pass

        class Display(c.Structure):
            _fields_ = [('size', c.c_uint32), ('name', c.c_wchar * 32),
                        ('label', c.c_wchar * 128), ('flags', c.c_uint32),
                        ('id', c.c_wchar * 128), ('key', c.c_wchar * 128)]

        d = Display()
        d.size = c.sizeof(d)
        for i in range(32):
            if not c.windll.user32.EnumDisplayDevicesW(None, i, c.byref(d), 0):
                break
            if d.flags & 1 and d.label and d.label not in gpus:
                gpus.append(d.label)
    return cpu, ', '.join(gpus) or 'Нет данных'


def disk(api, key, temp):
    path = raw(api, key) or temp
    drive = os.path.splitdrive(path)[0]
    if os.name != 'nt' or len(drive) != 2 or not drive[0].isalpha():
        return '—', None
    if c.windll.kernel32.GetDriveTypeW(drive + os.sep) != 3:
        return '—', None
    free = c.c_ulonglong()
    if not c.windll.kernel32.GetDiskFreeSpaceExW(os.path.normpath(path), c.byref(free), None, None):
        return drive, None
    return drive, free.value // MIB


def disk_notes(api, temp):
    drive, free = disk(api, 'swaplocation', temp)
    cache_drive, cache_free = disk(api, 'animationCacheDir', temp)
    size = raw(api, SWAP) or '4096'
    cache = 'диск' if raw(api, DISK) in (None, 'true') else 'проверьте режим'
    def space(d, f):
        return f'{d} свободно {f / 1024:.1f} ГиБ' if f is not None else 'нет данных'
    lines = [f'Swap до {size} МиБ · {space(drive, free)}',
             f'Кэш анимации ({cache}) · {space(cache_drive, cache_free)}']
    if free is None or not size.isdigit() or free < int(size) + 2048:
        lines.append('Проверьте swap в настройках производительности. Оставьте хотя бы 2 ГиБ сверх лимита на локальном диске. После смены пути перезапустите Krita.')
    if cache_free is not None and cache_free < 6144:
        lines.append('Мало места для кэша. Сократите диапазон просмотра или выберите другой диск.')
    return '\n'.join(lines)


def inspect_document(doc):
    if doc is None:
        return 'Откройте рисунок и нажмите «Анализ».'
    width, height = doc.width(), doc.height()
    todo = list(doc.rootNode().childNodes())
    count = paints = filters = 0
    while todo and count < 1500:
        node = todo.pop()
        count += 1
        kind = node.type()
        paints += kind == 'paintlayer'
        filters += kind in ('filtermask', 'filterlayer', 'adjustmentlayer')
        todo.extend(node.childNodes())
    suffix = '+' if todo else ''
    model, depth = doc.colorModel(), doc.colorDepth()
    lines = [f'{width} × {height} px  ·  {model} {depth}',
             f'Слоёв и масок {count}{suffix}  ·  рисования {paints}  ·  фильтров {filters}']
    bpc = {'U8': 1, 'U16': 2, 'F16': 2, 'F32': 4}.get(depth)
    if bpc and model == 'RGBA':
        byte_count = width * height * 4 * bpc
        amount = (f'{byte_count / MIB:.1f} МиБ' if byte_count >= MIB
                  else f'{byte_count / 1024:.1f} КиБ')
        lines.append(f'Полный слой без сжатия ≈ {amount}. Расход ОЗУ зависит от заполнения и истории.')
    if width * height > 12000000 or paints >= 20 or filters:
        lines.append('Для проверки фильтра выделите фрагмент на копии. Для эскиза попробуйте уменьшенную копию.')
    return '\n'.join(lines)


FIXTURE = 'rgba-u8-384x384-v1'


def benchmark(api, probe=memory, clock=time.perf_counter):
    def guard():
        if probe()[1] < 768:
            raise RuntimeError('Для теста нужно не менее 768 МиБ свободной памяти.')
    guard()
    size = 384
    frames = [bytes((b, 96, 172, 255)) * size ** 2 for b in (32, 224)]
    doc = api.createDocument(size, size, 'Krita Boost • test', 'RGBA', 'U8', '', 72.0)
    if doc is None:
        raise RuntimeError('Не удалось создать тестовый холст.')
    try:
        doc.setBatchmode(True)
        doc.waitForDone()
        layer = doc.rootNode().childNodes()[-1]
        if layer.type() != 'paintlayer':
            raise RuntimeError('Не найден тестовый слой.')
        samples = []
        start = clock()
        for series in range(6):
            guard()
            t = clock()
            for pixels in frames * 2:
                if not layer.setPixelData(pixels, 0, 0, size, size):
                    raise RuntimeError('Ошибка записи на тестовый слой.')
                doc.refreshProjection()
                doc.waitForDone()
                if clock() - start > 4:
                    raise RuntimeError('Тест прерван между операциями по лимиту времени.')
            elapsed = (clock() - t) * 1000
            if series:
                samples.append(round(elapsed, 4))
        return dict(fixture=FIXTURE, version=api.version(), date=now(),
                    samples=samples, ms=statistics.median(samples))
    finally:
        try:
            doc.setModified(False)
        finally:
            if not doc.close():
                raise RuntimeError('Не удалось подтвердить закрытие тестового документа.')
