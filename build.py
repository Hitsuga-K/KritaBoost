"""Build the native Krita ZIP, optional Windows bundle, and clean source archive."""
import hashlib
import json
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parent
VERSION = "1.1.0-beta.4"
DIST = ROOT / "dist"
DIST.mkdir(exist_ok=True)
SRC = ROOT / "src"
FILES = ["kritaboost/__init__.py", "kritaboost/core.py", "kritaboost/metrics.py",
         "kritaboost/panel.py", "kritaboost/recording.py", "kritaboost/recorder_ui.py", "kritaboost/native_capture.py", "kritaboost/realtime.py", "kritaboost.desktop"]
for native_name in ("KBWindowCapture.exe","KBVideoCapture.exe"):
    if (SRC / "kritaboost" / native_name).is_file():
        FILES.append("kritaboost/" + native_name)
payload = {name: (SRC / name).read_bytes() for name in FILES}
for name, data in payload.items():
    if name.endswith(".py"):
        compile(data, name, "exec")


def record(archive, name, data):
    info = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
    info.external_attr = (0o40755 << 16 | 0x10) if name.endswith("/") else (0o100644 << 16)
    archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)


plugin = DIST / f"KritaBoost-{VERSION}.zip"
with zipfile.ZipFile(plugin, "w") as archive:
    # Krita's plugin importer requires an explicit module directory.
    directory = zipfile.ZipInfo("kritaboost/", (2026, 1, 1, 0, 0, 0))
    directory.external_attr = (0o40755 << 16) | 0x10
    archive.writestr(directory, b"")
    for name in ["kritaboost.desktop", *sorted(n for n in FILES if n != "kritaboost.desktop")]:
        record(archive, name, payload[name])
with zipfile.ZipFile(plugin) as archive:
    assert archive.testzip() is None
    assert archive.getinfo("kritaboost/").is_dir()
    assert b"X-KDE-Library=kritaboost" in archive.read("kritaboost.desktop")
    assert all(archive.read(k) == v for k, v in payload.items())

windows = DIST / f"KritaBoost-{VERSION}-Windows.zip"
with zipfile.ZipFile(windows, "w") as archive:
    record(archive, "Install-KritaBoost.cmd", (ROOT / "installer/Install-KritaBoost.cmd").read_bytes())
    record(archive, "README.txt", (
        "Krita Boost 1.1.0-beta.4 - Windows installer\r\n\r\n"
        "Save your documents and fully close Krita. Then double-click Install-KritaBoost.cmd.\r\n"
        "Open Krita > Settings > Configure Krita > Python Plugin Manager. Enable Krita Boost, restart.\r\n"
        "Create or open a canvas, then Settings > Dockers > Krita Boost.\r\n"
        "No administrator rights, separate Python installation or settings changes are required.\r\n"
        "If installation is blocked, use Krita's built-in Import Python Plugin from File with the standard ZIP.\r\n"
        "Full guide: https://github.com/Hitsuga-K/KritaBoost\r\n"
    ).encode("ascii"))
    for name, data in payload.items():
        record(archive, "payload/" + name, data)
    record(archive, "payload/files.sha256", json.dumps(
        {name: hashlib.sha256(data).hexdigest() for name, data in payload.items()}, indent=2
    ).encode("utf-8"))
with zipfile.ZipFile(windows) as archive:
    assert archive.testzip() is None
    assert all(archive.read("payload/" + k) == v for k, v in payload.items())

source = DIST / f"KritaBoost-{VERSION}-source.zip"
names = ["README.md", "ARCHITECTURE.md", "build.py", ".gitignore",
         "installer/Install-KritaBoost.cmd", "docs/KritaBoost-Panel.png", "docs/KritaBoost-Recorder-preview.png",
         'docs/guide/01-download.png', 'docs/guide/02-download-complete.png', 'docs/guide/03-extract.png', 'docs/guide/04-install-result.png', 'docs/guide/05-activate-menu.png', 'docs/guide/06-profile.png',
         *("src/" + n for n in FILES if not n.endswith(".exe")),
         "native/window_capture.cpp", "native/build-capture.cmd", "native/video_capture.cpp", "native/build-video.cmd",
         *("tests/" + n for n in ("test_boost.py", "check_import.py", "smoke.py", "test_installer.py", "test_recording.py", "test_recorder_ui.py", "test_native_capture.py", "test_realtime.py"))]
with zipfile.ZipFile(source, "w") as archive:
    for name in sorted(names):
        record(archive, name, (ROOT / name).read_bytes())
with zipfile.ZipFile(source) as archive:
    assert archive.testzip() is None
    assert set(archive.namelist()) == set(names)

for path in (plugin, windows, source):
    print(path.name, path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())
