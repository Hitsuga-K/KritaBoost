"""Native transport contract tests; no actual windows are recorded here."""
import io
import struct
import sys
import types
from pathlib import Path
import unittest

pkg=types.ModuleType('kritaboost')
pkg.__path__=[str(Path(__file__).resolve().parents[1]/'src'/'kritaboost')]
sys.modules.setdefault('kritaboost',pkg)
from kritaboost import native_capture as n
from kritaboost.recording import dimensions

class Transport(unittest.TestCase):
    def test_packets(self):
        for data in (b'',b'KBC1',b'JPEG payload'):
            self.assertEqual(n.read_packet(io.BytesIO(struct.pack('<I',len(data))+data)),data)
    def test_bad_length(self):
        with self.assertRaises(ValueError):
            n.read_packet(io.BytesIO(struct.pack('<I',n.MAX_PACKET+1)))
    def test_truncated(self):
        with self.assertRaises(EOFError):
            n.read_packet(io.BytesIO(struct.pack('<I',10)+b'x'))
    def test_no_upscale_hd(self):
        self.assertEqual(dimensions(1920,1046,2560),(1920,1046))
        self.assertEqual(dimensions(3840,2160,2560),(2560,1440))
    def test_stopped_before_spawn(self):
        from unittest.mock import Mock,patch
        session=Mock()
        session.path=Path('unused')
        capture=n.NativeCapture(Path('not-executed.exe'),1,session)
        capture.close()
        with patch.object(n.subprocess,'Popen') as spawn:
            self.assertEqual(capture.capture(0),(False,0))
            spawn.assert_not_called()
if __name__=='__main__': unittest.main()
