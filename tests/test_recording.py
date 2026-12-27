import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

pkg = types.ModuleType('kritaboost')
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / 'src' / 'kritaboost')]
sys.modules.setdefault('kritaboost', pkg)
from kritaboost import recording as r


def jpeg(color):
    from PIL import Image
    out = io.BytesIO()
    Image.new('RGB', (160, 96), color).save(out, format='JPEG')
    return out.getvalue()


class RecorderJournal(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.session = r.Session.create(self.root, 'canvas', (160, 96), 3*r.MIB)

    def test_scaling_and_adaptation(self):
        self.assertEqual(r.dimensions(4000, 3000, 960), (960, 720))
        self.assertEqual(r.dimensions(45, 99, 640), (44, 98))
        self.assertGreater(r.adapt_interval(.5,.5,.3), .5)
        self.assertGreater(r.adapt_interval(.5,.5,.01,90), .5)
        self.assertLess(r.adapt_interval(.5,2,.01,30), 2)
        self.assertEqual(r.adapt_interval(.5,6,9,100),6)
        self.assertAlmostEqual(r.adapt_interval(1.5,1.5,.14),.14/.03)
        self.assertAlmostEqual(r.adapt_interval(1.5,1.5,.059),.059/.03)

    def test_deduplicate_and_restart_recovery(self):
        s = self.session
        self.assertTrue(s.store(b'fake1', b'a', 0))
        self.assertFalse(s.store(b'fake1', b'a', 1))
        self.assertTrue(s.store(b'fake2', b'b', 2))
        with (s.path/'frames.jsonl').open('a') as fp:
            fp.write('{"incomplete"')
        (s.path/'frame-000003.jpg').write_bytes(b'uncommitted')
        meta, rows = r.load_session(s.path)
        self.assertEqual(meta['mode'], 'canvas')
        self.assertEqual(len(rows),2)
        self.assertEqual(s.count,2)
        self.assertEqual(s.bytes,10)

    def test_studio_keeps_duplicate(self):
        s = r.Session.create(self.root,'studio',(160,96),r.MIB)
        self.assertTrue(s.store(b'x',b'x',0))
        self.assertTrue(s.store(b'x',b'x',1))
        s.close()
        self.assertEqual(len(r.load_session(s.path)[1]),2)
        with self.assertRaises(RuntimeError):
            s.store(b'x',b'x',2)

    def test_storage_limits_keep_existing_frames(self):
        s = self.session
        s.store(b'x',b'x',0)
        s.budget = 1
        with self.assertRaises(OSError):
            s.store(b'y',b'y',1)
        s.budget = r.MIB
        with patch.object(r.shutil,'disk_usage',return_value=shutil._ntuple_diskusage(0,0,r.RESERVE-1)):
            with self.assertRaises(OSError):
                s.store(b'y',b'y',1)
        self.assertEqual(len(r.load_session(s.path)[1]),1)

    def test_wrong_path_rejected(self):
        s = self.session
        s.store(b'a',b'a',0)
        (s.path/'frames.jsonl').write_text(json.dumps({'file':'../private.jpg','t':0,'bytes':1})+'\n')
        with self.assertRaises(ValueError):
            r.load_session(s.path)

    def test_timestamp_and_missing_frame(self):
        s = self.session
        s.store(b'a',b'a',1)
        for t in (0,float('nan'),float('inf')):
            with self.assertRaises(ValueError):
                s.store(b'b',b'b',t)
        (s.path/'frame-000001.jpg').unlink()
        with self.assertRaises(ValueError):
            r.load_session(s.path)

    def test_speed_and_idle_trim(self):
        rows = [{'file':'frame-000001.jpg','t':0},{'file':'frame-000002.jpg','t':60}]
        self.assertIn('duration 0.150000',r.concat_text({'mode':'canvas'},rows,20))
        self.assertIn('duration 0.750000',r.concat_text({'mode':'studio'},rows,20))
        self.assertEqual(r.concat_text({'mode':'studio'},rows,20).count("file 'frame-000002.jpg'"),2)
        with self.assertRaises(ValueError):
            r.concat_text({'mode':'canvas'},rows,0)

    def test_no_overwrite(self):
        source,target = self.root/'temp.mp4',self.root/'existing.mp4'
        source.write_bytes(b'new')
        target.write_bytes(b'old')
        with self.assertRaises(OSError):
            r.publish_new(source,target)
        self.assertEqual(target.read_bytes(),b'old')
        self.assertEqual(source.read_bytes(),b'new')

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg required')
    def test_actual_mp4_export_and_cancel(self):
        try:
            s = self.session
            for i, color in enumerate(('red','green','blue')):
                s.store(jpeg(color),str(i).encode(),i*2)
        except ImportError:
            self.skipTest('Pillow required for fixture')
        s.close()
        out = self.root/'speed paint ü.mp4'
        encoder = shutil.which('ffmpeg')
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(InterruptedError):
            r.export_video(s.path,out,encoder,5,cancel)
        self.assertFalse(out.exists())
        self.assertEqual(r.export_video(s.path,out,encoder,5),out)
        probe = subprocess.check_output(['ffprobe','-v','error','-select_streams','v:0',
                   '-show_entries','stream=codec_name,width,height,r_frame_rate,nb_frames','-of','json',str(out)])
        info = json.loads(probe)['streams'][0]
        self.assertEqual((info['codec_name'],info['width'],info['height'],info['r_frame_rate']),
                         ('h264',160,96,'30/1'))
        self.assertGreater(int(info['nb_frames']),30)
        with self.assertRaises(ValueError):
            r.export_video(s.path,out,encoder,5)
        self.assertTrue((s.path/'frame-000001.jpg').exists())


if __name__ == '__main__':
    unittest.main()
