"""Continuous-video journal and export tests, no screen capture."""
import tempfile, types, sys, threading
from pathlib import Path
import unittest
pkg=types.ModuleType('kritaboost')
pkg.__path__=[str(Path(__file__).resolve().parents[1]/'src'/'kritaboost')]
sys.modules.setdefault('kritaboost',pkg)
from kritaboost.realtime import LiveSession,LiveCapture,is_live_session,load_live_session,export_live
from kritaboost.recording import MIB

class LiveTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.session=LiveSession.create(self.root,(1280,720),2*MIB)
    def test_session_unfinished(self):
        self.assertTrue(is_live_session(self.session.path))
        with self.assertRaises((ValueError,OSError)):load_live_session(self.session.path)
    def test_finalize_and_copy(self):
        self.session.video.write_bytes(b'mp4'+b'x'*256)
        self.session.count=30
        self.session.complete()
        src,meta=load_live_session(self.session.path)
        self.assertEqual(meta['frames'],30)
        target=self.root/'copy.mp4'
        self.assertEqual(export_live(self.session.path,target,'',1),target.resolve())
        self.assertEqual(target.read_bytes(),src.read_bytes())
        with self.assertRaises(ValueError):export_live(self.session.path,target,'',1)
    def test_status(self):
        live=LiveCapture('not-executed.exe',1,self.session,8000000)
        live._line('READY 1280 720 30 2');self.assertTrue(live.ready)
        live._line('PROGRESS 60 41 2 2066')
        self.assertEqual((self.session.count,self.session.fresh,self.session.missed),(60,41,2))
        live._line('DONE 90 60 2 3066');self.assertTrue(live.done)
        live.request_active(False);self.assertFalse(live.active.is_set())
        live.request_stop();self.assertTrue(live.stop_event.is_set())
    def test_cancel_copy(self):
        self.session.video.write_bytes(b'mp4'+b'x'*256);self.session.count=1;self.session.complete()
        cancel=threading.Event();cancel.set()
        with self.assertRaises(InterruptedError):export_live(self.session.path,self.root/'cancel.mp4','',1,cancel)
        self.assertFalse((self.root/'cancel.mp4').exists())
if __name__=='__main__':unittest.main()
