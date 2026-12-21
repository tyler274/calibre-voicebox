import json
import os
import re
from time import monotonic
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from zipfile import BadZipFile, ZipFile

from calibre.customize.ui import available_input_formats
from calibre.ebooks.oeb.polish.container import get_container
from calibre.ebooks.oeb.polish.parsing import parse
from calibre.ebooks.oeb.polish.toc import get_toc
from lxml import etree

from .document import Block, SourceItem, XML_LANG, chapter_text, sections
from .job import Chapter, Source, fingerprint


FORMATS = ('EPUB', 'AZW3', 'MOBI', 'AZW', 'FB2', 'DOCX', 'RTF', 'HTML', 'HTMLZ', 'TXT', 'PDF')
EXTRA_FORMATS = ('ODT', 'XHTML', 'HTM', 'MD', 'LIT', 'PRC', 'TXTZ', 'FBZ')
HEADING = re.compile(r'^(?:chapter|part|book)\s+\S+|^(?:prologue|epilogue|introduction)$', re.I)


OCR_HOME = Path.home() / '.local' / 'share' / 'voicebox-ocr'
OCR_PYTHON = OCR_HOME / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
OCR_SETUP = (f'Install local PDF OCR with uv, then reopen the book:\n'
             f'uv venv --python 3.12 "{OCR_HOME}"\n'
             f'uv pip install --python "{OCR_PYTHON}" rapidocr==3.10.1 onnxruntime==1.23.2 pymupdf==1.26.7')


def prepare(db, book_id, progress=lambda message: None, stop=None, notices=None, *, inventory=None):
    formats = db.formats(book_id)
    available = available_input_formats()
    fmt = next((f for f in FORMATS + EXTRA_FORMATS if f in formats and f.lower() in available), None)
    if not fmt:
        raise ValueError(f'No supported DRM-free ebook or PDF. Available formats: {", ".join(formats) or "none"}.')
    meta = db.get_metadata(book_id)
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / ('source.' + fmt.lower())
        db.copy_format_to(book_id, fmt, str(path))
        source = Source(db.library_id, book_id, meta.uuid, fingerprint(path), meta.title,
                        ' & '.join(meta.authors), format=fmt)
        if fmt == 'PDF':
            chapters, missing = pdf(path, progress, stop, notices, inventory=inventory)
        else:
            language = getattr(meta, 'language', None) or 'en'
            if language == 'eng' or language == 'und':
                language = 'en'
            chapters, missing = read_book(path, fmt, language, inventory=inventory), []
            if notices is not None:
                notices.extend(f'{b.location}: {b.warning}' for c in chapters for b in c.blocks if b.kind == 'warning')
                equations = [b for c in chapters for b in c.blocks if b.kind == 'equation']
                uncertain = [b for b in equations if b.warning]
                if uncertain:
                    notices.append(f'{len(uncertain)} of {len(equations)} notation spans need review. '
                                   'Source locations follow (first 20).')
                    notices.extend(f'{b.location}: {b.warning}' for b in uncertain[:20])
    if not chapters:
        if missing:
            if not OCR_PYTHON.is_file():
                raise ValueError('PDF has no readable text. ' + OCR_SETUP)
            raise ValueError('Local OCR found no readable text. Check the PDF orientation and scan quality.')
        raise ValueError('No readable chapters found. Check the source for DRM or image-only text.')
    if stop and stop.is_set():
        raise InterruptedError('Stopped reading. Close and reopen to retry.')
    return source, chapters, missing, db.cover(book_id)


def word_equations(path):
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    try:
        with ZipFile(path) as docx:
            count = 0
            for name in ('word/document.xml', 'word/footnotes.xml', 'word/endnotes.xml'):
                if name != 'word/document.xml' and name not in docx.namelist():
                    continue
                root = etree.fromstring(docx.read(name), parser)
                count += len(root.xpath('//*[local-name()="oMath"]'))
            return count
    except (BadZipFile, KeyError, RuntimeError, etree.XMLSyntaxError) as exc:
        raise ValueError('Cannot read DOCX. Check for encrypted or corrupt input.') from exc


def read_book(path, fmt, language, *, inventory=None):
    count = word_equations(path) if fmt == 'DOCX' else 0
    if count:
        pandoc = shutil.which('pandoc')
        if not pandoc:
            raise ValueError('Install Pandoc to read native Word equations without flattening them.')
        result = subprocess.run([pandoc, '--sandbox', '-f', 'docx', '-t', 'html5', '--mathml', '--wrap=none'],
                                input=path.read_bytes(), capture_output=True, timeout=300)
        if result.returncode:
            raise ValueError('Pandoc could not read Word equations. ' + result.stderr[-700:].decode(errors='replace'))
        chapters = markup([(path.name, parse(result.stdout.decode('utf-8')))], {}, language, inventory=inventory)
        if sum(bool(b.mathml) for c in chapters for b in c.blocks) != count:
            raise ValueError('Pandoc could not preserve every Word equation. Check the original DOCX.')
        return chapters
    if fmt in ('HTML', 'HTM', 'XHTML'):
        doc = parse(path.read_bytes())
        if doc.xpath('//*[local-name()="math" or @data-tex or @data-latex or @role="math"]') or re.search(
                r'\\[\[(]|\$|math/tex|equation|formula|\bmath\b', etree.tostring(doc, encoding='unicode'), re.I):
            return markup([(path.name, doc)], {}, language, inventory=inventory)
    if fmt != 'EPUB':
        epub_path = path.with_suffix('.epub')
        convert = shutil.which('ebook-convert')
        if not convert:
            raise ValueError(f'Install ebook-convert to read {fmt}.')
        result = subprocess.run([convert, str(path), str(epub_path)], capture_output=True, timeout=600)
        if result.returncode:
            raise ValueError('Calibre conversion failed. Check for DRM.\n' +
                             (result.stderr or result.stdout)[-700:].decode(errors='replace'))
        path = epub_path
    return epub(path, language, inventory=inventory)


def epub(path, language='en', *, inventory=None):
    try:
        container = get_container(str(path), tdir=str(path.parent / 'unpacked'))
    except Exception as exc:
        raise ValueError('Cannot open EPUB. Check for DRM or a corrupt archive.') from exc
    language = container.opf.xpath('string(//*[local-name()="language"][1])').strip() or language
    anchors = {}
    for entry in get_toc(container).iterdescendants():
        if entry.dest and entry.title:
            anchors.setdefault((entry.dest, entry.frag or ''), ' '.join(entry.title.split()))
    nav = set(container.manifest_items_with_property('nav'))
    covers = {container.href_to_name(href.split('#')[0], container.opf_name)
              for href in container.opf_xpath('//opf:guide/opf:reference[@type="cover"]/@href')}
    manifest = container.manifest_id_map
    items = [] if inventory is None else inventory

    def documents():
        # Calibre's spine_names silently drops broken references and its parser can insert a body.
        seen = set()
        for index, ref in enumerate(container.opf_xpath('//opf:spine/opf:itemref'), 1):
            key = ref.get('idref')
            name = manifest.get(key)
            location = name or f'spine item {index} ({key or "missing idref"})'
            if ref.get('linear') == 'no' or name in nav:
                items.append(SourceItem(location, 'excluded', 'navigation' if name in nav else 'nonlinear'))
                continue
            if not name or name not in container.name_path_map:
                yield location, 'Missing spine document.'
            elif name in seen:
                yield f'{location} (spine item {index})', 'Repeated linear document. Check the reading order.'
            elif container.mime_map.get(name) not in ('application/xhtml+xml', 'text/html'):
                yield name, 'Non-text spine document. Check the original.'
            else:
                data = container.raw_data(name, decode=False)
                if not re.search(rb'<(?:[\w.-]+:)?body\b', data.replace(b'\0', b''), re.I):
                    yield name, 'Missing document body.'
                else:
                    doc = container.parse_xhtml(data, name)
                    if name in covers or doc.xpath('//*[local-name()="meta" and @name="calibre:cover" and @content="true"]'):
                        bodies = doc.xpath('//*[local-name()="body"]')
                        if len(bodies) == 1 and not ''.join(bodies[0].itertext()).strip():
                            items.append(SourceItem(name, 'excluded', 'cover'))
                            continue
                    yield name, doc
            seen.add(name)

    return markup(documents(), anchors, language, inventory=items)


def markup(documents, anchors, language, *, inventory=None):
    chapters, buf = [], []
    title = 'Opening'

    def flush():
        text = chapter_text(buf)
        if text:
            chapters.append(Chapter(title, text, tuple(buf)))
        buf.clear()

    for name, doc in documents:
        bodies = [] if isinstance(doc, str) else doc.xpath('//*[local-name()="body"]')
        label = anchors.get((name, ''))
        if len(bodies) != 1:
            reason = doc if isinstance(doc, str) else 'Missing or ambiguous document body.'
            flush()
            title = label or name
            buf.append(Block(f'{name}:gap', 'warning', name, 'Warning. Check the original document.', warning=reason))
            flush()
            title = 'Opening'
            if inventory is not None:
                inventory.append(SourceItem(name, 'unresolved', reason))
            continue
        body = bodies[0]
        if not anchors:
            heading = body.xpath('//*[local-name()="h1" or local-name()="h2"]')
            label = ' '.join(''.join(heading[0].itertext()).split()) if heading else f'Section {len(chapters) + 1 + bool(buf)}'
        if label:
            flush()
            title = label
        lang = doc.get(XML_LANG) or doc.get('lang') or language
        status = 'excluded' if len(body) or (body.text or '').strip() else 'blank'
        reason = ''
        for section, blocks in sections(body, name, anchors, lang):
            problem = next((b.warning for b in blocks if b.kind == 'warning'), '')
            if problem:
                status, reason = 'unresolved', problem
            elif status != 'unresolved' and any(b.kind != 'scene-break' for b in blocks):
                status = 'readable'
            if section or problem:
                flush()
                title = section or label or name
            buf.extend(blocks)
            if problem:
                flush()
                title = 'Opening'
        if inventory is not None:
            inventory.append(SourceItem(name, status, reason))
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
            regions, used_ocr = json.loads(bytes(process.readLine()))
            if (regions is not None and not isinstance(regions, list)) or not isinstance(used_ocr, bool):
                raise ValueError('Invalid page from OCR worker.')
            pages.append(regions)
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


def _unread_ink(doc, i, bounds):
    from qt.core import QImage, QPainter, QSize, Qt

    page = doc.pagePointSize(i)
    size = page.toSize().scaled(QSize(1600, 1600), Qt.AspectRatioMode.KeepAspectRatio)
    image = doc.render(i, size)
    if image.isNull():
        return True
    white = QImage(size, QImage.Format.Format_RGB32)
    white.fill(Qt.GlobalColor.white)
    painter = QPainter(white)
    painter.drawImage(0, 0, image)
    painter.scale(size.width() / page.width(), size.height() / page.height())
    for rect in bounds:
        painter.fillRect(rect.adjusted(-2, -2, 2, 2), Qt.GlobalColor.white)
    painter.end()
    pixels = white.constBits().asstring(white.sizeInBytes())
    # A blank must be entirely white. Allow minor glyph overhang on a page with text.
    return len(pixels) - pixels.count(b'\xff') > (600 if bounds else 0)


def pdf(path, progress=lambda message: None, stop=None, notices=None, *, inventory=None):
    from PyQt6.QtPdf import QPdfBookmarkModel, QPdfDocument
    from qt.core import QModelIndex, QRectF

    doc = QPdfDocument(None)
    if doc.load(str(path)) != QPdfDocument.Error.None_:
        raise ValueError('Cannot read PDF. Check for password protection or corruption.')
    bookmarks = QPdfBookmarkModel(None)
    bookmarks.setDocument(doc)
    count = doc.pageCount()
    labels = {}

    def walk(parent):
        for row in range(bookmarks.rowCount(parent)):
            index = bookmarks.index(row, 0, parent)
            page = index.data(bookmarks.Role.Page)
            title = index.data(bookmarks.Role.Title)
            if isinstance(page, int) and 0 <= page < count and title and title.strip():
                labels.setdefault(page, ' '.join(title.split()))
            walk(index)

    walk(QModelIndex())
    sparse = set()
    try:
        if OCR_PYTHON.is_file():
            pages, scanned = local_pages(path, count, progress, stop)
            if scanned and notices is not None:
                notices.append(f'Local PP-OCRv6 ran on pages {page_numbers(scanned)}. Check the text and reading order before narration.')
            for i, lines in enumerate(pages):
                if stop and stop.is_set():
                    raise InterruptedError('Stopped reading PDF. Close and reopen to retry.')
                if lines and sum(len(line['text']) for line in lines) < 120:
                    bounds = [QRectF(x, y, r-x, b-y) for x, y, r, b in (line['bbox'] for line in lines)]
                    if _unread_ink(doc, i, bounds):
                        sparse.add(i + 1)
        else:
            pages = []
            for i in range(count):
                if stop and stop.is_set():
                    raise InterruptedError('Stopped reading PDF. Close and reopen to retry.')
                selection = doc.getAllText(i)
                text = selection.text().replace('\ufffe', '')
                lines = [{'text': t.strip()} for t in text.splitlines() if t.strip()]
                if not lines:
                    if not _unread_ink(doc, i, []):
                        lines = None
                elif len(text) < 120 and _unread_ink(doc, i, [p.boundingRect() for p in selection.bounds()]):
                    sparse.add(i + 1)
                pages.append(lines)
            if notices is not None:
                notices.append('Embedded text only. Scanned text and images may be missing. ' + OCR_SETUP)
    finally:
        doc.close()
    chapters, missing = pdf_chapters(pages, labels, sparse=sparse, inventory=inventory)
    if notices is not None:
        notices.extend(f'{b.location}: {b.warning}' for c in chapters for b in c.blocks if b.warning)
    return chapters, missing


PDF_SYMBOL = re.compile(r'[\ufffd\ue000-\uf8ff=<>≤≥≠≈±∑∫√∞∇∂^²³]')
PDF_INFIX = re.compile(r'\w\s*[+−×÷]\s*\w')
PDF_CAPTION = re.compile(r'(?:fig(?:ure)?\.?|table)\s+\w+', re.I)
PDF_NOTE = re.compile(r'(?:footnote|note)\b|[*†‡]\s', re.I)


def pdf_notation(text):
    if PDF_SYMBOL.search(text):
        return True
    if '+' in text or '−' in text or '×' in text or '÷' in text:
        return bool(PDF_INFIX.search(text))
    return False


PAGE_NUMBER = re.compile(r'(?:page\s*)?[-–]?\s*\d+(?:\s*(?:/|of)\s*\d+)?\s*[-–]?', re.I)


def pdf_chapters(pages, labels, *, sparse=(), inventory=None):
    # None means confirmed white, [] means no readable text on a potentially inked page.
    sparse = set(sparse)
    for i, lines in enumerate(pages):
        if lines and not any(re.search(r'[\w=<>≤≥≠≈±∑∫√∞∇∂]', line['text']) for line in lines):
            pages[i] = lines = []  # A detected bullet or shape alone is not a readable page.
        if lines and all(PAGE_NUMBER.fullmatch(line['text']) for line in lines):
            sparse.add(i + 1)
        if inventory is not None:
            status = 'blank' if lines is None else 'unresolved' if not lines or i+1 in sparse else 'readable'
            reason = 'Sparse text' if i+1 in sparse else 'No readable text' if lines == [] else ''
            inventory.append(SourceItem(f'page {i + 1}', status, reason))
    missing = [i for i, lines in enumerate(pages, 1) if lines == []]
    nonblank = sum(lines is not None for lines in pages)
    if not nonblank or len(missing) * 2 > nonblank:
        remedy = ('Check scan quality and orientation or supply a searchable PDF.' if OCR_PYTHON.is_file()
                  else OCR_SETUP)
        detail = (f'{len(missing)} of {nonblank} nonblank PDF pages have no readable text '
                  f'(pages {page_numbers(missing)}).' if nonblank else 'All PDF pages appear blank.')
        raise ValueError(f'{detail} Cannot narrate reliably with the current OCR setup. {remedy}')
    edges = Counter()
    for lines in pages:
        if not lines:
            continue
        for i in (-1, 0):
            if len(lines) > 1 and not lines[i].get('table') and PAGE_NUMBER.fullmatch(lines[i]['text']):
                lines.pop(i)
        if len(lines) > 2:
            edges.update({lines[0]['text'], lines[-1]['text']})
    chapters, blocks = [], []
    title = 'Opening'
    start = 0
    continuation = False

    def finish(end):
        if blocks:
            name = title if title != 'Opening' else f'Pages {start + 1}–{end}'
            text = re.sub(r'(?<=\w)-\n(?=[a-z])', '', chapter_text(blocks))
            text = re.sub(r'(?<!\n)\n(?!\n)', ' ', text)
            chapters.append(Chapter(name, text, tuple(blocks)))

    for i, lines in enumerate(pages):
        if lines and len(lines) > 2:
            for edge in (-1, 0):
                if edges[lines[edge]['text']] >= max(2, len(pages) / 2):
                    lines.pop(edge)
        label = labels.get(i)
        if not labels and lines and HEADING.search(lines[0]['text']) and len(lines[0]['text']) < 100:
            label = lines[0]['text']
        if label or (not labels and i - start >= 10):
            finish(i)
            start, title, blocks = i, label or 'Opening', []
        if lines is None:
            continue
        if not lines or i + 1 in sparse:
            continuation = False
            location = f'page {i + 1}'
            reason = 'Sparse text. Check for missing content.' if lines else 'No readable text. Check the original PDF or retry OCR.'
            text = f'Check the original {location}.' if lines else f'The content on {location} could not be read.'
            blocks.append(Block(f'pdf:{i + 1}:gap', 'warning', location, f'Warning. {text}', warning=reason))
        for n, line in enumerate(lines, 1):
            text = line['text']
            score = line.get('confidence')
            warning = 'Low OCR confidence' if score is not None and score < .8 else ''
            kind = 'paragraph'
            if continuation or pdf_notation(text):
                kind, warning = 'equation', 'Unverified PDF notation'
            elif line.get('table'):
                kind = 'table'
            elif text.startswith(('F', 'f', 'T', 't')) and PDF_CAPTION.match(text):
                kind = 'caption'
            elif text.startswith(('F', 'f', 'N', 'n', '*', '†', '‡')) and PDF_NOTE.match(text):
                kind = 'note'
            elif text == label:
                kind = 'heading'
            continuation = kind == 'equation' and text.endswith(('+', '-', '−', '=', '×', '/'))
            location = f'page {i + 1}, region {n}'
            blocks.append(Block(f'pdf:{i + 1}:{n}', kind, location, text, warning=warning,
                                separator='\n' if n > 1 else '\n\n', confidence=score,
                                bbox=tuple(line['bbox']) if 'bbox' in line else None))
    finish(len(pages))
    return chapters, missing
