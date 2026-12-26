import builtins,runpy,sys
from pathlib import Path
src=Path('src')
Path('checks').mkdir(exist_ok=True)
from tempfile import TemporaryDirectory
temp = TemporaryDirectory(dir='checks')
out = Path(temp.name)
(out/'pykrita').mkdir()
assert not list((out/'pykrita').iterdir())
builtins.i18n=lambda s:s
sys.argv=['plugin_importer.py','dist/KritaBoost-1.0.0.zip',str(out.resolve())]
runpy.run_path('tools/krita-x64-5.3.5/share/krita/pykrita/plugin_importer/plugin_importer.py',run_name='__main__')
for p in [src/'kritaboost.desktop',*(src/'kritaboost').glob('*.py')]:
 assert p.read_bytes()==(out/'pykrita'/p.relative_to(src)).read_bytes()
 print('OK',p)
temp.cleanup()
