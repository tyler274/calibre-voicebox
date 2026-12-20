"""Run with python3 or calibre-debug -e package.py to build the installable ZIP."""
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


root = Path(__file__).resolve().parent
with ZipFile(root / 'Send to Voicebox.zip', 'w', ZIP_DEFLATED) as archive:
    archive.writestr('plugin-import-name-voicebox.txt', b'')
    for name in ('__init__.py', 'action.py', 'audio.py', 'book.py', 'director.py', 'job.py', 'ocr_worker.py', 'aha.png'):
        archive.write(root / name, name)
    print(archive.filename)
