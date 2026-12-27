"""Demand-driven native window capture. Only the opted-in HWND is sent to WGC."""
import hashlib
import os
from pathlib import Path
import struct
import subprocess
import threading
import time

MAX_PACKET = 16 * 1024 * 1024
NATIVE_PRESETS = ((1280, 1.0), (1920, .75), (2560, .5))


def helper_path():
    path = Path(__file__).with_name('KBWindowCapture.exe')
    return path if os.name == 'nt' and path.is_file() else None


def read_exact(stream, length):
    data = bytearray()
    while len(data) < length:
        chunk = stream.read(length - len(data))
        if not chunk:
            raise EOFError('Capture helper closed its pipe.')
        data.extend(chunk)
    return bytes(data)


def read_packet(stream):
    size, = struct.unpack('<I', read_exact(stream, 4))
    if size > MAX_PACKET:
        raise ValueError('Capture helper: invalid packet size.')
    return read_exact(stream, size) if size else b''


class NativeCapture:
    def __init__(self, path, hwnd, session):
        self.path = Path(path)
        self.hwnd = int(hwnd)
        self.session = session
        self.proc = None
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.started = None
        self.log = session.path / 'native-capture.log'

    def close(self):
        # Called by the GUI only to signal the separate worker; never wait here.
        self.stopped.set()
        with self.lock:
            proc = self.proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _open(self):
        with self.lock:
            if self.stopped.is_set():
                return None
            if self.proc is not None:
                return self.proc
            cmd = [str(self.path), str(self.hwnd), str(os.getpid()),
                   str(self.session.size[0]), str(self.session.size[1])]
            flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
            with self.log.open('ab') as log:
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=log, creationflags=flags, bufsize=0)
            self.proc = proc
        if read_packet(proc.stdout) != b'KBC1':
            raise ValueError('Capture helper did not initialize.')
        return proc

    def capture(self, timestamp):
        begin = time.monotonic()
        self.started = begin
        try:
            proc = self._open()
            if proc is None or self.stopped.is_set():
                return False, 0
            proc.stdin.write(b'C')
            proc.stdin.flush()
            jpg = read_packet(proc.stdout)
            if self.stopped.is_set() or not jpg:
                return False, time.monotonic() - begin
            if not jpg.startswith(b'\xff\xd8') or not jpg.endswith(b'\xff\xd9'):
                raise ValueError('Capture helper returned non-JPEG data.')
            digest = hashlib.blake2b(jpg, digest_size=16).digest()
            if self.session.last_digest == digest:
                return False, time.monotonic() - begin
            stored = self.session.store(jpg, digest, timestamp)
            return stored, time.monotonic() - begin
        except (OSError, EOFError, ValueError) as exc:
            if self.stopped.is_set():
                return False, time.monotonic() - begin
            self.close()
            raise RuntimeError('GPU-захват недоступен. Кадры сохранены. Журнал: ' + str(self.log)) from exc
        finally:
            self.started = None
            if self.stopped.is_set():
                with self.lock:
                    proc = self.proc
                    self.proc = None
                if proc:
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    for pipe in (proc.stdin, proc.stdout):
                        if pipe:
                            pipe.close()
