import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from tempfile import TemporaryDirectory

pkg = types.ModuleType('kritaboost')
pkg.__path__ = [str(Path(__file__).resolve().parents[1] / 'src' / 'kritaboost')]
sys.modules['kritaboost'] = pkg
from kritaboost import core as c, metrics as m


class Settings:
    def __init__(self):
        self.data = {}
        self.fail = None

    def readSetting(self, group, k, default):
        assert group == ''
        return self.data.get(k, default)

    def writeSetting(self, group, k, v):
        assert group == '' and k in c.LABELS
        if k != self.fail:
            self.data[k] = v


class Policy(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.api = Settings()
        self.hist = c.History(Path(self.tmp.name) / 'journal.json', self.api, 8)
        self.profile = c.PROFILES[0]

    def rows(self):
        return c.plan(self.api, self.profile, 8, 8192)

    def test_ranges(self):
        for count in (1, 2, 3, 8, 32):
            for ram in (2048, 4096, 8192, 65536):
                for profile in c.PROFILES:
                    for row in c.plan(self.api, profile, count, ram):
                        self.assertIn(row['key'], c.LABELS)
                        c.validate(row['key'], row['new'], count)
                        if row['key'] == c.RAM:
                            self.assertLessEqual(int(row['new']) * ram / 100, ram - 1536)
        self.assertEqual(self.api.data, {})

    def test_no_unsafe_guess(self):
        for n, mb in ((-1, 4096), (0, 0), (1, 1024)):
            with self.assertRaises(ValueError):
                c.plan(self.api, self.profile, n, mb)
        self.api.data[c.RAM] = 'nan'
        with self.assertRaises(ValueError):
            self.rows()

    def test_outdated_preview(self):
        rows = self.rows()
        self.api.data[c.CPU] = '3'
        with self.assertRaises(ValueError):
            self.hist.apply(self.profile, rows)
        self.assertFalse(self.hist.path.exists())

    def test_restore_manual_edits(self):
        self.api.data.update({c.CLONES: '6', c.RAM: '46.5', 'autosave': '123'})
        self.hist.apply(self.profile, self.rows())
        self.assertEqual(self.api.data[c.CLONES], '4')
        self.api.data[c.BG] = 'true'
        self.api.data[c.SIZE] = '3072'
        p = self.hist.preview_restore()
        self.assertIn(c.SIZE, p[2])
        self.hist.restore(p)
        self.assertEqual(self.api.data[c.SIZE], '3072')
        self.assertEqual(self.api.data[c.RAM], '46.5')
        self.assertEqual(self.api.data[c.CLONES], '6')
        self.assertEqual(self.api.data['autosave'], '123')
        self.assertIsNone(self.hist.preview_restore())

    def test_restore_stale(self):
        self.hist.apply(self.profile, self.rows())
        p = self.hist.preview_restore()
        self.api.data[c.CPU] = '1'
        with self.assertRaises(ValueError):
            self.hist.restore(p)
        self.assertEqual(self.api.data[c.CPU], '1')

    def test_fault_in_middle(self):
        self.api.fail = c.CPU
        with self.assertRaises(OSError):
            self.hist.apply(self.profile, self.rows())
        self.assertEqual(self.hist.read()['items'][0]['status'], 'pending')
        with self.assertRaises(ValueError):
            self.hist.apply(self.profile, self.rows())
        self.hist.restore(self.hist.preview_restore())
        self.assertEqual(self.api.data, {c.RAM: '50'})

    def test_restore_interrupted(self):
        self.hist.apply(self.profile, self.rows())
        self.api.fail = c.RAM
        with self.assertRaises(OSError):
            self.hist.restore(self.hist.preview_restore())
        self.api.fail = None
        self.hist.restore(self.hist.preview_restore())
        self.assertEqual(self.api.data[c.RAM], '50')

    def test_no_journal_no_write(self):
        with patch.object(c.os, 'replace', side_effect=OSError):
            with self.assertRaises(OSError):
                self.hist.apply(self.profile, self.rows())
        self.assertEqual(self.api.data, {})
        self.assertFalse(self.hist.path.exists())

    def test_corruption(self):
        self.hist.apply(self.profile, self.rows())
        data = self.hist.read()
        data['items'][0]['rows'][0]['key'] = 'autosave'
        c.save(self.hist.path, data)
        with self.assertRaises(ValueError):
            self.hist.preview_restore()

    def test_no_document_content(self):
        doc, group, leaf = Mock(), Mock(), Mock()
        doc.width.return_value = doc.height.return_value = 2048
        doc.colorModel.return_value = 'RGBA'
        doc.colorDepth.return_value = 'U16'
        doc.rootNode().childNodes.return_value = [group]
        group.childNodes.return_value = [leaf]
        leaf.childNodes.return_value = []
        leaf.type.return_value = 'paintlayer'
        self.assertIn('32.0', m.inspect_document(doc))
        for obj in [doc, leaf, group]:
            obj.pixelData.assert_not_called()
            obj.name.assert_not_called()
            obj.setPixelData.assert_not_called()

    def test_benchmark(self):
        api, doc, layer = Mock(), Mock(), Mock()
        api.createDocument.return_value = doc
        doc.rootNode().childNodes.return_value = [layer]
        layer.type.return_value = 'paintlayer'
        probe = lambda: (4096, 900)
        result = m.benchmark(api, probe)
        self.assertEqual(len(result['samples']), 5)
        self.assertEqual(layer.setPixelData.call_count, 24)
        doc.close.assert_called_once()
        api.activeDocument.assert_not_called()
        layer.setPixelData.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            m.benchmark(api, probe)
        self.assertEqual(doc.close.call_count, 2)

    def test_benchmark_low_memory(self):
        api = Mock()
        with self.assertRaises(RuntimeError):
            m.benchmark(api, lambda: (2048, 300))
        api.createDocument.assert_not_called()


if __name__ == '__main__':
    unittest.main()
