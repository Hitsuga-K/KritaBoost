"""Run in the disposable first-run Krita instance only. Never packaged."""
from pathlib import Path
import traceback
import os
import json
from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication, QMessageBox
from krita import Krita
from kritaboost import core

base = Path(os.environ["KRITA_BOOST_TEST"])
api = Krita.instance()
log = {}
sentinel = None


def checkpoint(stage):
    log['stage'] = stage
    (base / 'smoke.json').write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding='utf8')


class Sandbox:
    def version(self):
        return api.version()

    def readSetting(self, group, key, default):
        assert group == ''
        return api.readSetting('KritaBoostSmoke', key, default)

    def writeSetting(self, group, key, value):
        assert group == '' and key in core.LABELS
        api.writeSetting('KritaBoostSmoke', key, value)


def start():
    global sentinel, dock
    try:
        log['version'] = api.version()
        checkpoint('dock')
        assert not api.documents()
        window = api.activeWindow()
        log['dock_available'] = any(x.objectName() == 'KritaBoost' for x in window.dockers())
        dock = next(x for x in window.dockers() if x.objectName() == 'KritaBoost')
        sentinel = api.createDocument(128, 96, 'KB-empty', 'RGBA', 'U8', '', 72.0)
        window.addView(sentinel)
        dock.base = base
        dock.setFloating(True)
        dock.resize(356, 695)
        dock.show()
        dock.raise_()
        dock.analyze_btn.click()
        checkpoint('view')
        QTimer.singleShot(3600, exercise)
    except Exception:
        log['error'] = traceback.format_exc()
        finish()


def exercise():
    try:
        log['visible'] = dock.timer.isActive()
        log['hardware'] = [dock.mem_text.text(), dock.cpu_text.text(), dock.disks.text()]
        dock.analyze_btn.click()
        log['analysis'] = dock.doc_text.text()
        assert '128 × 96' in log['analysis']
        dock.tabs.setCurrentIndex(0)
        QApplication.processEvents()
        assert dock.grab().save(str(base/'overview.png'))
        dock.hide()
        log['hidden'] = dock.timer.isActive()
        dock.show()
        dock.tabs.setCurrentIndex(1)
        dock.combo.setCurrentIndex(0)
        QApplication.processEvents()
        assert dock.grab().save(str(base/'profile.png'))
        dock.api = Sandbox()
        before = {k:core.raw(api,k) for k in core.LABELS}
        log['messages'] = []
        checkpoint('preview')
        def answer():
            for widget in QApplication.topLevelWidgets():
                if isinstance(widget, QMessageBox) and widget.isVisible() and widget.parent() is dock:
                    log['messages'].append(widget.text())
                    if widget.standardButtons() & QMessageBox.Yes:
                        widget.button(QMessageBox.Yes if log['approved'] else QMessageBox.Cancel).click()
                    else:
                        widget.accept()
        timer = QTimer(dock)
        timer.timeout.connect(answer)
        timer.start(120)
        try:
            log['approved'] = False
            dock.apply_btn.click()
            assert not dock.history().read()['items']
            log['approved'] = True
            dock.apply_btn.click()
            assert dock.history().read()['items'][-1]['status'] == 'active'
            assert core.raw(dock.api, core.RAM) == '40'
            dock.api.writeSetting('', core.SIZE, '1536')
            dock.undo_btn.click()
            assert dock.history().read()['items'][-1]['status'] == 'closed'
            assert core.raw(dock.api, core.RAM) == '50' and core.raw(dock.api, core.SIZE) == '1536'
            assert before == {k:core.raw(api,k) for k in core.LABELS}
            log['settings_preserved'] = True
            checkpoint('benchmark')
            dock.api = api
            dock.tabs.setCurrentIndex(2)
            modified = sentinel.modified()
            dock.first_btn.click()
            dock.second_btn.click()
            log['results'] = core.load(base/'test-v1.json', {})
            assert 'after' in log['results']
            assert len(api.documents()) == 1 and api.activeDocument() == sentinel
            assert sentinel.modified() == modified
            log['document_preserved'] = True
            assert log['visible'] and not log['hidden']
            log['ok'] = True
        finally:
            timer.stop()
    except Exception:
        log['error'] = traceback.format_exc()
    finish()


def finish():
    checkpoint('finished')
    if sentinel is not None:
        sentinel.setModified(False)
        sentinel.close()
    if not api.documents():
        QTimer.singleShot(750, QApplication.quit)


checkpoint('loaded')
QTimer.singleShot(5000, start)
