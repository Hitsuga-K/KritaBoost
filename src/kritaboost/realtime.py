"""Continuous video backend; WGC and hardware H.264 in a separate process."""
import json, os, shutil, subprocess, threading, time, uuid
from pathlib import Path
from .recording import MIB, RESERVE, _exclusive_json, publish_new

LIVE_PRESETS=((1280,8_000_000),(1920,15_000_000),(2560,22_000_000))

def live_helper_path():
    path=Path(__file__).with_name('KBVideoCapture.exe')
    return path if os.name=='nt' and path.is_file() else None

class LiveSession:
    def __init__(self,path,size,budget):
        self.path=Path(path);self.size=tuple(size);self.budget=budget
        self.mode='video';self.count=self.bytes=self.fresh=self.missed=self.elapsed_ms=0
        self.closed=False;self.video=self.path/'recording.mp4'
    @classmethod
    def create(cls,root,size,budget):
        if len(size)!=2 or any(type(v) is not int or v<2 or v>2560 or v%2 for v in size):
            raise ValueError('Некорректный размер видео.')
        root=Path(root);root.mkdir(parents=True,exist_ok=True)
        if shutil.disk_usage(root).free<RESERVE+MIB:
            raise OSError('Для записи нужно оставить 2 ГиБ свободного места.')
        path=root/('KritaBoost-Video-'+time.strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:8])
        path.mkdir()
        _exclusive_json(path/'session.json',dict(schema=2,mode='video',size=list(size),fps=30))
        return cls(path,size,budget)
    def complete(self):
        if not self.video.is_file() or self.video.stat().st_size<128 or self.count<1:
            raise RuntimeError('Запись не содержит кадров.')
        self.bytes=self.video.stat().st_size
        _exclusive_json(self.path/'finished.json',dict(frames=self.count,bytes=self.bytes,
                        fresh=self.fresh,missed=self.missed,elapsed_ms=self.elapsed_ms))
        self.closed=True
    def close(self):
        # Only the native worker may mark a correctly finalized MP4.
        pass

def is_live_session(path):
    try:
        meta=json.loads((Path(path)/'session.json').read_text(encoding='utf8'))
        return meta.get('schema')==2 and meta.get('mode')=='video'
    except (OSError,ValueError,TypeError,AttributeError):
        return False

def load_live_session(path):
    path=Path(path)
    if not is_live_session(path):raise ValueError('Неизвестный формат записи.')
    meta=json.loads((path/'finished.json').read_text(encoding='utf8'))
    video=path/'recording.mp4'
    if video.is_symlink() or not video.is_file() or video.stat().st_size!=meta.get('bytes') or meta.get('frames',0)<1:
        raise ValueError('MP4 не завершён или повреждён.')
    return video,meta

class LiveCapture:
    def __init__(self,helper,hwnd,session,bitrate):
        self.helper=Path(helper);self.hwnd=int(hwnd);self.session=session;self.bitrate=bitrate
        self.active=threading.Event();self.active.set()
        self.stop_event=threading.Event()
        self.ready=self.done=self.limit=False
        self.log=session.path/'video-progress.log'
        self.error_log=session.path/'video-error.log'
    def request_active(self,enabled):
        if enabled:self.active.set()
        else:self.active.clear()
    def request_stop(self):self.stop_event.set()
    def _line(self,line):
        parts=line.strip().split()
        if not parts:return
        if parts[0]=='READY' and len(parts)==5:self.ready=True
        elif parts[0] in ('PROGRESS','DONE') and len(parts)==5:
            a,b,c,d=map(int,parts[1:])
            if min(a,b,c,d)<0:raise ValueError('Invalid native video status.')
            self.session.count,self.session.fresh,self.session.missed,self.session.elapsed_ms=a,b,c,d
            if self.session.video.is_file():self.session.bytes=self.session.video.stat().st_size
            if parts[0]=='DONE':self.done=True
        elif parts[0]=='LIMIT':self.limit=True
    def run(self):
        args=[str(self.helper),str(self.hwnd),str(os.getpid()),str(self.session.size[0]),str(self.session.size[1]),
              '30',str(self.bitrate),str(self.session.budget),str(self.session.video)]
        flags=subprocess.CREATE_NO_WINDOW|subprocess.BELOW_NORMAL_PRIORITY_CLASS
        proc=None;buffer=b'';started=time.monotonic();stop_sent=None;last_active=True
        def read_status(stream):
            nonlocal buffer
            buffer+=stream.read()
            if len(buffer)>65536:raise RuntimeError('Native status exceeded limit.')
            lines=buffer.split(b'\n');buffer=lines.pop()
            for line in lines:self._line(line.decode('ascii','replace'))
        try:
            with self.log.open('wb') as stdout,self.error_log.open('wb') as stderr:
                proc=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=stdout,stderr=stderr,
                                      creationflags=flags,bufsize=0)
            with self.log.open('rb') as status:
                while proc.poll() is None:
                    read_status(status);now=time.monotonic()
                    if not self.ready and now-started>20:raise TimeoutError('Аппаратная запись не запустилась.')
                    if self.stop_event.is_set():
                        if stop_sent is None:
                            proc.stdin.write(b'Q');proc.stdin.flush();stop_sent=now
                        elif now-stop_sent>15:raise TimeoutError('Кодировщик не завершил MP4.')
                    elif self.active.is_set()!=last_active:
                        last_active=self.active.is_set()
                        proc.stdin.write(b'R' if last_active else b'P');proc.stdin.flush()
                    time.sleep(.05)
                read_status(status)
                if buffer:self._line(buffer.decode('ascii','replace'))
            if proc.returncode or not self.done:
                raise RuntimeError('Аппаратное видео недоступно. Журнал: '+str(self.error_log))
            self.session.complete()
            return self.session.video
        finally:
            if proc is not None:
                if proc.poll() is None:
                    proc.terminate()
                    try:proc.wait(3)
                    except subprocess.TimeoutExpired:proc.kill();proc.wait()
                if proc.stdin:proc.stdin.close()

def export_live(path,output,encoder,speed,cancel=None):
    cancel=cancel or threading.Event()
    src,_=load_live_session(path);output=Path(output).resolve()
    if output.suffix.lower()!='.mp4' or output.exists():raise ValueError('Выберите новый файл MP4.')
    if not 1<=speed<=60:raise ValueError('Некорректное ускорение.')
    tmp=output.parent/('.kritaboost-'+uuid.uuid4().hex+'.mp4')
    try:
        if speed==1:
            with src.open('rb') as f,tmp.open('xb') as g:
                while True:
                    if cancel.is_set():raise InterruptedError('Экспорт отменён.')
                    block=f.read(MIB)
                    if not block:break
                    g.write(block)
        else:
            if not Path(encoder).is_file():raise ValueError('Укажите FFmpeg для ускорения записанного видео.')
            flags=subprocess.CREATE_NO_WINDOW|subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name=='nt' else 0
            log=Path(path)/'video-export.log'
            with log.open('wb') as err:
                proc=subprocess.Popen([str(Path(encoder).resolve()),'-nostdin','-hide_banner','-loglevel','error','-n',
                    '-i',str(src),'-an','-filter_threads','1','-vf',f'setpts=PTS/{speed},fps=30,format=yuv420p',
                    '-c:v','libx264','-threads','1','-preset','veryfast','-crf','18','-movflags','+faststart',str(tmp)],
                    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=err,creationflags=flags)
                try:
                    while proc.poll() is None:
                        if cancel.wait(.15):raise InterruptedError('Экспорт отменён.')
                    if proc.returncode:raise RuntimeError('Ошибка FFmpeg. Журнал: '+str(log))
                finally:
                    if proc.poll() is None:proc.kill();proc.wait()
        if cancel.is_set():raise InterruptedError('Экспорт отменён.')
        if not tmp.is_file() or tmp.stat().st_size<128:raise RuntimeError('Видео не сохранено.')
        publish_new(tmp,output);return output
    finally:
        tmp.unlink(missing_ok=True)
