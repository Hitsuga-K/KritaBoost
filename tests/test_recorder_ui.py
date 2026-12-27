"""Offscreen Qt interaction tests with a synthetic Krita document/window."""
import os
import shutil
from concurrent.futures import Future
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

try:
    from PyQt5.QtCore import Qt
    from PyQt5.QtGui import QImage, QColor
    from PyQt5.QtWidgets import QApplication, QMainWindow, QDockWidget, QLabel, QPushButton, QVBoxLayout, QWidget
except ImportError:
    raise unittest.SkipTest('PyQt5 required for UI tests')

pkg = types.ModuleType('kritaboost')
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / 'src' / 'kritaboost')]
sys.modules.setdefault('kritaboost', pkg)
from kritaboost import recorder_ui as ui
from kritaboost import recording as r


class Doc:
    def __init__(self):
        self.color = 'red'
    def width(self): return 320
    def height(self): return 240
    def thumbnail(self,w,h):
        image = QImage(w,h,QImage.Format_ARGB32)
        image.fill(QColor(self.color))
        return image


class View:
    def __init__(self, doc): self.doc=doc
    def document(self): return self.doc


class Window:
    def __init__(self, widget,doc): self.root=widget; self.view=View(doc)
    def activeView(self): return self.view
    def qwindow(self): return self.root


class Api:
    def __init__(self,win): self.win=win
    def activeWindow(self): return self.win


def label(layout,text='',heading=False):
    widget = QLabel(text)
    layout.addWidget(widget)
    return widget


def button(layout,text,callback,primary=False):
    widget = QPushButton(text)
    widget.clicked.connect(callback)
    layout.addWidget(widget)
    return widget


class RecorderUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=QMainWindow()
        self.root.resize(640,480)
        self.root.setCentralWidget(QLabel('Krita synthetic window'))
        self.dock=QDockWidget()
        self.root.addDockWidget(Qt.RightDockWidgetArea,self.dock)
        child=QWidget()
        self.dock.setWidget(child)
        self.doc=Doc()
        self.win=Window(self.root,self.doc)
        self.dock.api=Api(self.win)
        self.rec=ui.Recorder(self.dock,QVBoxLayout(child),label,button)
        self.rec.mode.setCurrentIndex(0)
        self.root.show()
        self.root.activateWindow()
        self.app.processEvents()
        self.addCleanup(self.close)

    def close(self):
        self.rec.shutdown()
        self.root.close()
        self.app.processEvents()

    def start(self):
        with patch.object(ui.QFileDialog,'getExistingDirectory',return_value=self.temp.name):
            self.rec.start_btn.click()
        self.assertEqual(self.rec.state,'recording')
        self.rec.timer.stop()  # deterministic manual ticks below

    def capture(self):
        self.rec.next_frame=0
        with patch.object(ui.QApplication,'activeWindow',return_value=self.root):
            self.rec.tick()
        self.assertIsNotNone(self.rec.future)
        self.rec.future.result(timeout=5)
        self.rec.next_frame=time.monotonic()+999
        self.rec.tick()

    def test_record_pause_stop_recover(self):
        self.assertFalse(self.rec.timer.isActive())
        self.assertFalse(self.rec.export_btn.isEnabled())
        self.start()
        self.capture()
        self.assertEqual(self.rec.last_count,1)
        self.capture()
        self.assertEqual(self.rec.last_count,1)
        self.rec.pause_btn.click()
        self.assertEqual(self.rec.state,'paused')
        self.assertIsNone(self.rec.future)
        self.doc.color='blue'
        self.rec.pause_btn.click()
        self.capture()
        self.assertEqual(self.rec.last_count,2)
        self.rec.stop_btn.click()
        self.assertEqual(self.rec.state,'idle')
        self.assertFalse(self.rec.timer.isActive())
        self.assertTrue(self.rec.export_btn.isEnabled())
        path=self.rec.last_session
        self.assertEqual(len(r.load_session(path)[1]),2)
        with patch.object(ui.QFileDialog,'getExistingDirectory',return_value=str(path)):
            self.rec.recover_btn.click()
        self.assertIn('2',self.rec.status.text())

    def test_change_document_stops_and_inactive_window_skips(self):
        self.start()
        with patch.object(ui.QApplication,'activeWindow',return_value=None):
            self.rec.tick()
        self.assertIsNone(self.rec.future)
        self.capture()
        self.win.view.doc=Doc()
        self.rec.next_frame=0
        self.rec.tick()
        self.assertEqual(self.rec.state,'idle')
        self.assertIn('сменился',self.rec.status.text())

    def test_studio_only_widget_and_png_frame(self):
        self.rec.mode.setCurrentIndex(1)
        self.start()
        self.capture()
        self.assertEqual(self.rec.last_count,1)
        self.rec.stop_btn.click()
        self.assertEqual(r.load_session(self.rec.last_session)[0]['mode'],'studio')
        self.assertFalse(QImage(str(self.rec.last_session/'frame-000001.jpg')).isNull())

    def test_busy_worker_bounds_capture_queue(self):
        self.start()
        self.rec.future = Future()
        self.rec.next_frame=0
        self.rec.tick()
        self.assertEqual(self.rec.skipped,1)
        self.assertFalse(self.rec.future.done())
        self.rec.future.set_result((False,0))
        self.rec.next_frame=time.monotonic()+999
        self.rec.tick()
        self.assertIsNone(self.rec.future)
        self.rec.stop_btn.click()

    @unittest.skipUnless(shutil.which('ffmpeg'),'FFmpeg required')
    def test_export_from_ui(self):
        self.start()
        self.capture()
        self.rec.stop_btn.click()
        target=str(Path(self.temp.name)/'test.mp4')
        with patch.object(ui.QFileDialog,'getSaveFileName',return_value=(target,'MP4')):
            self.rec.export_btn.click()
        self.assertEqual(self.rec.state,'exporting')
        self.rec.timer.stop()
        self.rec.future.result(timeout=15)
        self.rec.tick()
        self.assertEqual(self.rec.state,'idle')
        self.assertTrue(Path(target).is_file())

    def test_cancel_folder_no_capture(self):
        with patch.object(ui.QFileDialog,'getExistingDirectory',return_value=''):
            self.rec.start()
        self.assertEqual(self.rec.state,'idle')
        self.assertFalse(self.rec.timer.isActive())


if __name__ == '__main__':
    unittest.main()
