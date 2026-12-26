"""Krita 5.3.5. Independent of Qt so the same policy can be tested offline."""
import json
import math
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

RAM = 'memoryHardLimitPercent'
CPU = 'maxNumberOfThreads'
CLONES = 'frameRenderingClones'
BG = 'calculateAnimationCacheInBackground'
LIMIT = 'useAnimationCacheFrameSizeLimit'
SIZE = 'animationCacheFrameSizeLimit'
SWAP = 'maxSwapSize'
DISK = 'useOnDiskAnimationCacheSwapping'
LABELS = {RAM: 'Лимит памяти, %', CPU: 'Потоки', CLONES: 'Кадры параллельно',
          BG: 'Фоновый кэш', LIMIT: 'Ограничивать кадр', SIZE: 'Сторона кэша, px'}
PROFILES = ('Слабый ПК', 'Баланс', 'Максимум качества')
MISSING = '__KB_8F3770_MISSING__'


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def save(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                     delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(data, out, ensure_ascii=False, indent=2, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        except Exception:
            out.close()
            tmp.unlink()
            raise
    try:
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def load(path, default):
    try:
        with Path(path).open(encoding='utf-8') as stream:
            return json.load(stream)
    except FileNotFoundError:
        return default


def raw(api, key):
    value = api.readSetting('', key, MISSING)
    return None if value == MISSING else value


def validate(key, value, n):
    if key not in LABELS or not isinstance(value, str):
        raise ValueError('Неизвестный параметр в журнале')
    if key in (BG, LIMIT):
        ok = value in ('true', 'false')
    elif key == RAM:
        ok = 1 <= float(value) <= 100 and math.isfinite(float(value))
    else:
        lo, hi = (256, 10000) if key == SIZE else (1, n)
        ok = value.isascii() and value.isdigit() and lo <= int(value) <= hi
    if not ok:
        raise ValueError('Проверьте значение в настройках Krita • ' + LABELS[key])
    return value


def defaults(n, threads):
    return {RAM: '50', CPU: str(n), CLONES: str(max(1, threads // 2)),
            BG: 'true', LIMIT: 'true', SIZE: '2500'}


def resources(i, n, total):
    threads = (max(1, n // 2), n if n <= 2 else n - 1, n)[i]
    # Keep at least 1.5 GiB outside the tile budget on low-memory hosts.
    percent = min((40, 50, 65)[i], int(100 * (total - 1536) / total))
    return percent, threads


def plan(api, profile, n, total):
    """total is physical MiB. Never infer CPU count from a guessed model."""
    if n < 1 or total < 2048:
        raise ValueError('Недостаточно данных или менее 2 ГиБ ОЗУ. Доступны советы.')
    i = PROFILES.index(profile)
    before = {key: raw(api, key) for key in LABELS}
    for key, value in before.items():
        if value is not None:
            validate(key, value, n)
    base = defaults(n, int(before[CPU] or n))
    percent, threads = resources(i, n, total)
    target = {RAM: str(percent), CPU: str(threads),
              BG: 'false' if i == 0 else 'true', LIMIT: 'true',
              SIZE: str((1280, 1920, 4096)[i])}
    if before[CLONES] is not None and int(before[CLONES]) > threads:
        target[CLONES] = str(threads)
    rows = []
    for key, value in target.items():
        old = before[key] if before[key] is not None else base[key]
        if old != value and not (key == RAM and float(old) == float(value)):
            rows.append(dict(key=key, old=before[key], fallback=base[key],
                             new=validate(key, value, n)))
    return rows


class History:
    """Single writer under the caller's lock. Durable intent before API calls."""
    def __init__(self, path, api, n):
        self.path, self.api, self.n = Path(path), api, n

    def read(self):
        data = load(self.path, {'schema': 1, 'items': []})
        if data.get('schema') != 1 or not isinstance(data['items'], list):
            raise ValueError('Неподдерживаемый журнал. Файл сохранён без изменений.')
        for item in data['items']:
            if item['status'] not in ('pending', 'active', 'restoring', 'closed'):
                raise ValueError('Повреждён статус в журнале')
            if item['status'] == 'closed':
                continue
            keys = set()
            for row in item['rows']:
                k = row['key']
                if k in keys:
                    raise ValueError('Повтор ключа в журнале')
                keys.add(k)
                validate(k, row['new'], self.n)
                validate(k, original(row), self.n)
        return data

    def write(self, key, value):
        self.api.writeSetting('', key, value)
        if raw(self.api, key) != value:
            raise OSError('Krita не подтвердила запись • ' + LABELS[key])

    def apply(self, profile, rows):
        data = self.read()
        if not rows or any(i['status'] in ('pending', 'restoring') for i in data['items']):
            raise ValueError('Сначала завершите восстановление')
        item = dict(profile=profile, date=now(), rows=rows, status='pending')
        for r in rows:
            validate(r['key'], r['new'], self.n)
            validate(r['key'], original(r), self.n)
            if raw(self.api, r['key']) != r['old']:
                raise ValueError('Настройки изменились. Обновите просмотр.')
        data['items'].append(item)
        save(self.path, data)
        for r in rows:
            if raw(self.api, r['key']) != r['old']:
                raise ValueError('Конфликт. Проверьте восстановление.')
            self.write(r['key'], r['new'])
        item['status'] = 'active'
        save(self.path, data)

    def preview_restore(self):
        data = self.read()
        item = next((i for i in reversed(data['items']) if i['status'] != 'closed'), None)
        if item is None:
            return None
        changes, skipped = [], []
        for r in reversed(item['rows']):
            k = r['key']
            current = raw(self.api, k)
            if current == r['new']:
                changes.append(dict(key=k, old=current, new=original(r), fallback=r['fallback']))
            else:
                skipped.append(k)
        # A manual edit to one of these interdependent values takes priority.
        proposed = {r['key']: int(r['new']) for r in changes if r['key'] in (CPU, CLONES)}
        cpu = proposed.get(CPU, int(raw(self.api, CPU) or self.n))
        clones = proposed.get(CLONES, int(raw(self.api, CLONES) or 1))
        if clones > cpu:
            skipped.extend(proposed)
            changes = [r for r in changes if r['key'] not in proposed]
        return item, changes, skipped

    def restore(self, preview):
        if preview is None or self.preview_restore() != preview:
            raise ValueError('Журнал или настройки изменились. Повторите просмотр.')
        data = self.read()
        item = next(i for i in reversed(data['items']) if i['status'] != 'closed')
        item.update(status='restoring')
        save(self.path, data)
        for r in preview[1]:
            if raw(self.api, r['key']) != r['old']:
                raise ValueError('Конфликт. Повторите восстановление.')
            self.write(r['key'], r['new'])
        item.update(status='closed', restored=now(), skipped=preview[2])
        save(self.path, data)


def original(row):
    return row['old'] if row['old'] is not None else row['fallback']
