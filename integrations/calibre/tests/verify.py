"""Verify the shipped ZIP and exercise an isolated installation without live services."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile


root = Path(__file__).resolve().parents[1]
plugin = root / 'Send to Voicebox.zip'
with TemporaryDirectory() as tmp:
    build = Path(tmp) / 'build'
    shutil.copytree(root, build, ignore=shutil.ignore_patterns('*.zip'))
    subprocess.run([sys.executable, 'package.py'], cwd=build, check=True)
    with ZipFile(plugin) as shipped, ZipFile(build / plugin.name) as rebuilt:
        if sorted(shipped.namelist()) != sorted(rebuilt.namelist()):
            sys.exit('Shipped ZIP has different members. Run package.py.')
        for name in rebuilt.namelist():
            if shipped.read(name) != rebuilt.read(name):
                sys.exit(f'Shipped ZIP has stale {name}. Run package.py.')
    print('Shipped ZIP matches source.', flush=True)

    config = Path(tmp) / 'config'
    config.mkdir()
    env = dict(os.environ, CALIBRE_CONFIG_DIRECTORY=str(config), QT_QPA_PLATFORM='offscreen')
    env.pop('VOICEBOX_SAMPLE_DIR', None)
    subprocess.run(['calibre-customize', '-a', plugin], env=env, check=True)
    if (config / 'plugins' / plugin.name).read_bytes() != plugin.read_bytes():
        sys.exit('Installed plugin differs from shipped ZIP.')
    subprocess.run(['calibre-debug', '-e', root / 'tests/smoke.py'], env=env, check=True)
