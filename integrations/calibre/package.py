"""Run with python3 or calibre-debug -e package.py to build the installable ZIP."""
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


root = Path(__file__).resolve().parent
members = (
    '__init__.py', 'action.py', 'audio.py', 'book.py', 'delivery.py', 'director.py',
    'document.py', 'elyos_bridge.py', 'fictionary.py', 'fictionary_ui.py', 'follow.py',
    'job.py', 'math_speech.py', 'navigation.py', 'ocr_worker.py', 'performance.py',
    'queue_store.py', 'queue_ui.py', 'readalong.py', 'study.py', 'aha.png',
)


def build(destination):
    # Read the allowlist before replacing an existing build. ZipInfo fixes timestamps.
    files = {'plugin-import-name-voicebox.txt': b''}
    files.update((name, (root / name).read_bytes()) for name in members)
    with ZipFile(destination, 'w') as archive:
        for name, data in files.items():
            archive.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)


if __name__ == '__main__':
    plugin = root / 'Send to Voicebox.zip'
    build(plugin)
    print(plugin)
