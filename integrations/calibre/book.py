import json
import os
import re
from time import monotonic
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from calibre.ebooks.oeb.polish.container import get_container
from calibre.ebooks.oeb.polish.toc import get_toc
from lxml.etree import QName

from .job import Chapter, Source, fingerprint


FORMATS = ('EPUB', 'AZW3', 'MOBI', 'AZW', 'FB2', 'DOCX', 'RTF', 'HTML', 'HTMLZ', 'TXT', 'PDF')
HEADING = re.compile(r'^(?:chapter|part|book)\s+\S+|^(?:prologue|epilogue|introduction)$', re.I)


OCR_HOME = Path.home() / '.local' / 'share' / 'voicebox-ocr'
OCR_PYTHON = OCR_HOME / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
OCR_SETUP = (f'Install local PDF OCR with uv, then reopen the book:\n'
             f'uv venv --python 3.12 "{OCR_HOME}"\n'
             f'uv pip install --python "{OCR_PYTHON}" rapidocr==3.10.1 onnxruntime==1.23.2 pymupdf==1.26.7')


def prepare(db, book_id, progress=lambda message: None, stop=None, notices=None):
    formats = db.formats(book_id)
    if 'M4B' in formats:
        raise ValueError('This book already has an M4B. It will not be replaced.')
    fmt = next((f for f in FORMATS if f in formats), None)
    if not fmt:
        raise ValueError('Select a book with a DRM-free EPUB, convertible ebook or PDF.')
    meta = db.get_metadata(book_id)
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / ('source.' + fmt.lower())
        db.copy_format_to(book_id, fmt, str(path))
        source = Source(db.library_id, book_id, meta.uuid, fingerprint(path), meta.title,
                        ' & '.join(meta.authors))
        if fmt == 'PDF':
            chapters, missing = pdf(path, progress, stop, notices)
        else:
            if fmt != 'EPUB':
                epub_path = path.with_suffix('.epub')
                convert = shutil.which('ebook-convert') or 'ebook-convert'
                result = subprocess.run([convert, str(path), str(epub_path)], capture_output=True)
                if result.returncode:
                    raise ValueError('Calibre conversion failed. Check for DRM.\n' +
                                     (result.stderr or result.stdout)[-700:].decode(errors='replace'))
                path = epub_path
            chapters, missing = epub(path), []
    if not chapters:
        if missing:
            if not OCR_PYTHON.is_file():
                raise ValueError('PDF has no readable text. ' + OCR_SETUP)
            raise ValueError('Local OCR found no readable text. Check the PDF orientation and scan quality.')
        raise ValueError('No readable chapters found. Check the source for DRM or image-only text.')
    if stop and stop.is_set():
        raise InterruptedError('Stopped reading. Close and reopen to retry.')
    return source, chapters, missing, db.cover(book_id)


def epub(path):
    container = get_container(str(path), tdir=str(path.parent / 'unpacked'))
    anchors = {}
    for entry in get_toc(container).iterdescendants():
        if entry.dest and entry.title:
            anchors.setdefault((entry.dest, entry.frag or ''), ' '.join(entry.title.split()))
    skip = set(container.manifest_items_with_property('nav'))
    chapters, buf = [], []
    title = 'Opening'

    def flush():
        paragraphs = (' '.join(s.split()) for s in ''.join(buf).split('\0'))
        text = ''
        separator = ''
        for line in filter(None, paragraphs):
            if re.fullmatch(r'(?:[*#•⁂❦]\s*){3,}|[⁂❦]', line) or line == '\x01':
                separator = '\n\n\n'
            else:
                text += (separator if text else '') + line
                separator = '\n\n'
        if text:
            chapters.append(Chapter(title, text))
        buf.clear()

    def visit(node):
        nonlocal title
        if not isinstance(node.tag, str):
            return
        tag = QName(node).localname.lower()
        if tag in ('nav', 'script', 'style', 'svg', 'noscript') or 'hidden' in node.attrib:
            return
        if tag == 'hr' or 'scene-break' in node.get('class', '').split():
            buf.append('\0\x01\0')
        anchor = node.get('id') or node.get('name')
        label = anchors.get((name, anchor)) if anchor else None
        if label:
            flush()
            title = label
        block = tag in ('p', 'div', 'li', 'section', 'br', 'tr', 'blockquote', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6')
        if block:
            buf.append('\0')
        buf.append(node.text or '')
        for child in node:
            visit(child)
            buf.append(child.tail or '')
        if block:
            buf.append('\0')

    for name, linear in container.spine_names:
        if not linear or name in skip:
            continue
        skip.add(name)
        doc = container.parsed(name)
        bodies = doc.xpath('//*[local-name()="body"]')
        if not bodies:
            continue
        body = bodies[0]
        label = anchors.get((name, ''))
        if not anchors:
            heading = body.xpath('//*[local-name()="h1" or local-name()="h2"]')
            label = ' '.join(''.join(heading[0].itertext()).split()) if heading else f'Section {len(chapters) + 1 + bool(buf)}'
        if label:
            flush()
            title = label
        buf.append('\0')
        visit(body)
    flush()
    return chapters


def local_pages(path, count, progress, stop):
    from qt.core import QProcess, QProcessEnvironment

    worker = get_resources('ocr_worker.py').decode('utf-8')
    process = QProcess()
    env = QProcessEnvironment.systemEnvironment()
    env.insert('OPENBLAS_NUM_THREADS', '1')
    process.setProcessEnvironment(env)
    process.start(str(OCR_PYTHON), ['-I', '-u', '-c', worker, str(path)])
    pages, scanned = [], []
    try:
        if not process.waitForStarted():
            raise ValueError(process.errorString())
        for number in range(1, count + 1):
            progress(f'Reading PDF with local OCR as needed · page {number} of {count}…')
            deadline = monotonic() + 180
            while not process.canReadLine():
                if stop and stop.is_set():
                    raise InterruptedError('Stopped reading PDF. Close and reopen to retry.')
                if monotonic() > deadline:
                    raise ValueError('Timed out after three minutes on one page.')
                if process.state() == QProcess.ProcessState.NotRunning:
                    raise ValueError('Worker exited before finishing the PDF.')
                process.waitForReadyRead(200)
            text, used_ocr = json.loads(bytes(process.readLine()))
            if not isinstance(text, str) or not isinstance(used_ocr, bool):
                raise ValueError('Invalid page from OCR worker.')
            pages.append(text)
            if used_ocr:
                scanned.append(number)
        if process.state() != QProcess.ProcessState.NotRunning and not process.waitForFinished(10000):
            raise ValueError('Worker did not finish.')
        if process.exitCode() or process.canReadLine():
            raise ValueError('Worker failed or PDF page counts disagree.')
    except ValueError as exc:
        detail = bytes(process.readAllStandardError()).decode(errors='replace').strip()[-400:]
        raise ValueError(f'Local OCR failed on page {min(len(pages) + 1, count)}. {exc}\n{detail}\n{OCR_SETUP}') from exc
    finally:
        if process.state() != QProcess.ProcessState.NotRunning:
            process.kill()
            process.waitForFinished(5000)
    return pages, scanned


def page_numbers(numbers):
    return ', '.join(map(str, numbers[:20])) + (f' and {len(numbers) - 20} more' if len(numbers) > 20 else '')


def pdf(path, progress=lambda message: None, stop=None, notices=None):
    from PyQt6.QtPdf import QPdfBookmarkModel, QPdfDocument
    from qt.core import QModelIndex

    doc = QPdfDocument(None)
    if doc.load(str(path)) != QPdfDocument.Error.None_:
        raise ValueError('Cannot read PDF. Check for password protection or corruption.')
    bookmarks = QPdfBookmarkModel(None)
    bookmarks.setDocument(doc)
    labels = {}

    def walk(parent):
        for row in range(bookmarks.rowCount(parent)):
            index = bookmarks.index(row, 0, parent)
            page = index.data(bookmarks.Role.Page)
            title = index.data(bookmarks.Role.Title)
            if title and page is not None:
                labels.setdefault(page, ' '.join(title.split()))
            walk(index)

    walk(QModelIndex())
    count = doc.pageCount()
    if OCR_PYTHON.is_file():
        doc.close()
        pages, scanned = local_pages(path, count, progress, stop)
        if scanned and notices is not None:
            notices.append(f'Local PP-OCRv6 ran on pages {page_numbers(scanned)}. Check the text and reading order before narration.')
    else:
        pages = [doc.getAllText(i).text() for i in range(count)]
        doc.close()
        if not any(text.strip() for text in pages):
            raise ValueError('PDF has no embedded text. ' + OCR_SETUP)
        if notices is not None:
            notices.append('Embedded text only. Scanned text and images may be missing. ' + OCR_SETUP)
    return pdf_chapters(pages, labels)


def pdf_chapters(pages, labels):
    cleaned = []
    edges = Counter()
    for page in pages:
        lines = [line.strip() for line in page.replace('\ufffe', '').splitlines() if line.strip()]
        for i in (-1, 0):
            if lines and re.fullmatch(r'(?:page\s*)?[-–]?\s*\d+(?:\s*(?:/|of)\s*\d+)?\s*[-–]?', lines[i], re.I):
                lines.pop(i)
        if len(lines) > 1:
            edges.update({lines[0], lines[-1]})
        cleaned.append(lines)
    missing, chapters, paragraphs = [], [], []
    title = 'Opening'
    start = 0
    for i, lines in enumerate(cleaned):
        for edge in (-1, 0):
            if lines and edges[lines[edge]] >= max(2, len(pages) / 2):
                lines.pop(edge)
        if not lines:
            missing.append(i + 1)
        label = labels.get(i)
        if not labels and lines and HEADING.search(lines[0]) and len(lines[0]) < 100:
            label = lines[0]
        if label or (not labels and i - start >= 10):
            if paragraphs:
                chapters.append(Chapter(title if title != 'Opening' else f'Pages {start + 1}–{i}', '\n\n'.join(paragraphs)))
            start, title, paragraphs = i, label or 'Opening', []
        if lines:
            paragraphs.append(re.sub(r'(?<=\w)-\n(?=[a-z])', '', '\n'.join(lines)).replace('\n', ' '))
    if paragraphs:
        chapters.append(Chapter(title if title != 'Opening' else f'Pages {start + 1}–{len(pages)}', '\n\n'.join(paragraphs)))
    return chapters, missing
