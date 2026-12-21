"""Verify the shipped ZIP offline. Run real model samples separately with smoke.py."""
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile


root = Path(__file__).resolve().parents[1]
plugin = root / 'Send to Voicebox.zip'
# calibre-debug -e does not reliably register the script as sys.modules['__main__']
# for unittest.main(). Use a real script namespace and a clean argv per suite.
runner = '''
import faulthandler, os, runpy, sys
# A Qt call can block inside native code, beyond the reach of QTimer.
faulthandler.dump_traceback_later(int(sys.argv[1]) - 15)
sys.argv = sys.argv[2:]
sys.path.insert(0, os.path.dirname(sys.argv[0]))
runpy.run_path(sys.argv[0], run_name='__main__')
'''

if os.environ.get('CI') and not shutil.which('pandoc'):
    sys.exit('CI requires Pandoc for Word conversion tests.')

with TemporaryDirectory() as tmp:
    rebuilt = Path(tmp) / plugin.name
    runpy.run_path(str(root / 'package.py'))['build'](rebuilt)
    # Compare payloads, not compressor-specific DEFLATE output across platforms.
    with ZipFile(plugin) as shipped, ZipFile(rebuilt) as fresh:
        if sorted(shipped.namelist()) != sorted(fresh.namelist()):
            sys.exit('Shipped ZIP has different members. Run package.py.')
        for name in fresh.namelist():
            if shipped.read(name) != fresh.read(name):
                sys.exit(f'Shipped ZIP has stale {name}. Run package.py.')
    print('Shipped ZIP matches source.', flush=True)

    config = Path(tmp) / 'config'
    config.mkdir()
    env = dict(os.environ, CALIBRE_CONFIG_DIRECTORY=str(config), QT_QPA_PLATFORM='offscreen')
    # Exercise Qt's real decoder and playback clock without a desktop audio server.
    env.update(QT_MEDIA_BACKEND='ffmpeg', PULSE_SERVER=f'unix:{tmp}/no-pulse',
               PIPEWIRE_REMOTE=f'{tmp}/no-pipewire')
    env.pop('VOICEBOX_SAMPLE_DIR', None)
    probe = subprocess.run(
        ['calibre-debug', '-c',
         'from PyQt6.QtMultimedia import QMediaPlayer; raise SystemExit(0 if QMediaPlayer().isAvailable() else 1)'],
        cwd=tmp, env=env, timeout=30)
    if probe.returncode:
        sys.exit('Qt Multimedia playback is unavailable. Point QT_PLUGIN_PATH at the Qt multimedia plugins.')
    subprocess.run(['calibre-customize', '-a', plugin], cwd=tmp, env=env, check=True, timeout=90)
    installed = config / 'plugins' / plugin.name
    if installed.read_bytes() != plugin.read_bytes():
        sys.exit('Installed plugin differs from shipped ZIP.')

    # Some unit suites import relative to tests/ rather than via Calibre's loader.
    # Give those suites only the installed modules, never the checkout.
    runtime = Path(tmp) / 'runtime'
    with ZipFile(installed) as archive:
        archive.extractall(runtime)
    tests = root / 'tests'
    staged = runtime / 'tests'
    staged.mkdir()
    suites = [tests / 'smoke.py', *sorted(tests.glob('test_*.py'))]
    for suite in suites:
        shutil.copyfile(suite, staged / suite.name)
    failed = []
    for suite in suites:
        print(f'Running {suite.name}', flush=True)
        timeout = 90 if suite.name == 'test_readalong.py' else 300
        try:
            result = subprocess.run(['calibre-debug', '-c', runner, '--', str(timeout), staged / suite.name],
                                    cwd=runtime, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            print(f'{suite.name} timed out after {timeout}s', file=sys.stderr, flush=True)
            failed.append(suite.name)
            continue
        if result.returncode:
            failed.append(suite.name)
    if failed:
        sys.exit('Failed suites: ' + ', '.join(failed))
