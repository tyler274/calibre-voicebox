"""After packaging, run CALIBRE_CONFIG_DIRECTORY=$(mktemp -d) QT_QPA_PLATFORM=offscreen calibre-debug -e tests/smoke.py."""
import io
import json
import os
import subprocess
import tempfile
import unittest
import wave
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from calibre.customize.zipplugin import loader
from calibre.db.legacy import LibraryDatabase
from calibre.ebooks.metadata.book.base import Metadata
from calibre.gui2 import Application
from PyQt6.QtGui import QFont, QPainter, QPdfWriter
from qt.core import QRect
from qt.core import QImage, QWidget, Qt

assert os.environ.get('CALIBRE_CONFIG_DIRECTORY'), 'Use a temporary Calibre configuration.'
app = Application([])
installed = Path(os.environ['CALIBRE_CONFIG_DIRECTORY']) / 'plugins' / 'Send to Voicebox.zip'
loader.load(str(installed if installed.exists() else Path(__file__).resolve().parents[1] / 'Send to Voicebox.zip'))
from calibre_plugins.voicebox import audio, book
from calibre_plugins.voicebox.action import Review
from calibre_plugins.voicebox.job import BookJob, Chapter, Narrator, split_text


def make_epub(path):
    with ZipFile(path, 'w') as z:
        z.writestr('mimetype', 'application/epub+zip')
        z.writestr('META-INF/container.xml', '''<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">
            <rootfiles><rootfile full-path="book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>''')
        z.writestr('book.opf', '''<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
            <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">urn:test</dc:identifier>
            <dc:title>Example</dc:title><dc:language>en</dc:language><dc:creator>Reader</dc:creator></metadata>
            <manifest><item id="nav" href="nav.xhtml" properties="nav" media-type="application/xhtml+xml"/>
            <item id="a" href="a.xhtml" media-type="application/xhtml+xml"/>
            <item id="b" href="b.xhtml" media-type="application/xhtml+xml"/></manifest>
            <spine><itemref idref="nav"/><itemref idref="b"/><itemref idref="a"/></spine></package>''')
        for name, body in [('nav', '''<nav epub:type="toc"><ol><li><a href="b.xhtml#x">First</a></li>
                            <li><a href="b.xhtml#y">Next</a></li></ol></nav>'''),
                           ('b', '<p id="x">Alpha <em>one</em>.</p><p id="y">Beta two.</p>'),
                           ('a', '<p>Gamma three.</p>')]:
            z.writestr(name + '.xhtml', f'''<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
                <head><title>Ignore</title></head><body>{body}</body></html>''')


def make_pdf(path, pages):
    writer = QPdfWriter(str(path))
    writer.setResolution(72)
    painter = QPainter(writer)
    for i, lines in enumerate(pages):
        if i:
            writer.newPage()
        if not lines:
            painter.fillRect(10, 10, 100, 100, 1)
        for j, text in enumerate(lines):
            painter.drawText(30, 40 + j * 40, text)
    painter.end()


def make_scan(path, mixed=False, overlay=False):
    writer = QPdfWriter(str(path))
    writer.setResolution(72)
    painter = QPainter(writer)
    painter.setFont(QFont('DejaVu Sans', 16))
    if mixed:
        painter.drawText(40, 60, 'Native opening.')
        writer.newPage()
    image = QImage(1500, 1800, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.white)
    ink = QPainter(image)
    font = QFont('DejaVu Sans')
    font.setPixelSize(48)
    ink.setFont(font)
    ink.drawText(120, 240, 'The silver river meets the ocean.')
    ink.drawText(120, 390, 'A small boat sails away.')
    ink.end()
    painter.drawImage(QRect(0, 0, 500, 600), image)
    if overlay:
        painter.drawText(40, 80, 'The silver river meets the ocean.')
    if mixed:
        painter.drawText(40, 35, 'Native heading.')
        painter.drawText(40, 700, 'Native closing.')
        writer.newPage()
        painter.drawText(40, 60, 'Final page.')
    painter.end()


class Voice(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        assert self.path == '/profiles'
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'[{"id":"id","name":"Test","default_engine":"qwen","updated_at":"now"}]')

    def do_POST(self):
        assert self.path == '/v1/audio/speech'
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.sent.append(data)
        if len(self.server.sent) == 1:
            self.server.stop.set()
        buf = io.BytesIO()
        with wave.open(buf, 'wb') as wav:
            wav.setparams((1, 2, 24000, 0, 'NONE', ''))
            wav.writeframes(b'\x00\x20\x00\xe0' * 6000)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(buf.getvalue())


class Smoke(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = LibraryDatabase(str(self.root / 'library')).new_api
        self.addCleanup(self.db.close)

    def add(self, path):
        ids, _ = self.db.add_books([(Metadata('Book #1', ['Author']), {path.suffix[1:].upper(): str(path)})])
        return ids[0]

    def test_pdf(self):
        path = self.root / 'text.pdf'
        make_pdf(path, [['Header', 'Chapter One', 'wrap-', 'ped line.', 'Footer', '1'], [],
                        ['Header', 'Chapter Two', 'Another page.', 'Footer', '3']])
        _, chapters, missing, _ = book.prepare(self.db, self.add(path))
        self.assertEqual(missing, [2])
        self.assertEqual([c.text for c in chapters], ['Chapter One wrapped line.', 'Chapter Two Another page.'])
        make_pdf(path, [[]])
        with self.assertRaisesRegex(ValueError, 'OCR'):
            book.prepare(self.db, self.add(path))

    @unittest.skipUnless(book.OCR_PYTHON.exists(), 'Install local OCR first')
    def test_scans(self):
        path = self.root / 'scan.pdf'
        for mixed, overlay in ((False, False), (True, False), (True, True)):
            make_scan(path, mixed, overlay)
            progress, notices = [], []
            _, chapters, missing, _ = book.prepare(self.db, self.add(path), progress.append, notices=notices)
            self.assertFalse(missing)
            text = ' '.join(' '.join(ch.text for ch in chapters).split())
            expected = 'The silver river meets the ocean. A small boat sails away.'
            if mixed:
                expected = 'Native opening. Native heading. ' + expected + ' Native closing. Final page.'
            self.assertEqual(text, expected)
            self.assertIn('pages 2.' if mixed else 'pages 1.', notices[0])
            self.assertIn('3 of 3' if mixed else '1 of 1', progress[-1])

    @unittest.skipUnless(book.OCR_PYTHON.exists(), 'Install local OCR first')
    def test_ocr_failure_and_stop(self):
        path = self.root / 'scan.pdf'
        make_scan(path, True)
        book_id = self.add(path)
        stop = Event()
        with self.assertRaises(InterruptedError):
            book.prepare(self.db, book_id, lambda _: stop.set(), stop)
        with patch.object(book, 'get_resources', return_value=b'raise RuntimeError("broken installation")'):
            with self.assertRaisesRegex(ValueError, 'broken installation'):
                book.prepare(self.db, book_id)
        self.assertEqual(self.db.format(book_id, 'PDF'), path.read_bytes())

    def test_missing_ocr(self):
        path = self.root / 'scan.pdf'
        with patch.object(book, 'OCR_PYTHON', self.root / 'not-installed'):
            make_scan(path)
            with self.assertRaisesRegex(ValueError, 'uv pip install'):
                book.prepare(self.db, self.add(path))
            make_scan(path, True)
            notices = []
            _, chapters, _, _ = book.prepare(self.db, self.add(path), notices=notices)
            self.assertIn('Native heading.', chapters[0].text)
            self.assertIn('Scanned text', notices[0])

    def test_azw3(self):
        path = self.root / 'book.epub'
        make_epub(path)
        azw = path.with_suffix('.azw3')
        subprocess.run(['ebook-convert', str(path), str(azw)], check=True, capture_output=True)
        _, chapters, _, _ = book.prepare(self.db, self.add(azw))
        text = ' '.join(ch.text for ch in chapters)
        for phrase in ('Alpha one.', 'Beta two.', 'Gamma three.'):
            self.assertEqual(text.count(phrase), 1, text)

    def test_resume_and_attach(self):
        path = self.root / 'book.epub'
        make_epub(path)
        book_id = self.add(path)
        source, chapters, missing, _ = book.prepare(self.db, book_id)
        self.assertEqual(chapters, [Chapter('First', 'Alpha one.'), Chapter('Next', 'Beta two.\n\nGamma three.')])
        self.assertFalse(missing)
        cover = self.root / 'cover.jpg'
        img = QImage(100, 150, QImage.Format.Format_RGB32)
        img.fill(0)
        self.assertTrue(img.save(str(cover)))
        server = HTTPServer(('127.0.0.1', 0), Voice)
        server.sent, server.stop = [], Event()
        audio.PORT = server.server_port
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertEqual(audio.profiles()[0]['id'], 'id')
        narrator = Narrator('id', 'qwen', 'now')
        first = 'A new sentence. ' * 230
        job = BookJob(source, narrator, (Chapter('First #1', first), chapters[1]))
        args = (self.root, cover.read_bytes(), server.stop, print)
        self.assertIsNone(job.render(*args))
        self.assertEqual(len(server.sent), 1)
        server.stop.clear()
        output = job.render(*args)
        self.assertEqual(' '.join(d['input'] for d in server.sent), first + chapters[1].text)
        for d in server.sent:
            self.assertEqual((d['model'], d['voice'], d['response_format']), ('qwen', 'id', 'wav'))
        self.assertNotEqual(job.directory(self.root), replace(job, narrator=replace(narrator, revision='later')).directory(self.root))
        for field in ('uuid', 'library'):
            with self.assertRaises(ValueError):
                replace(job, source=replace(source, **{field: 'different'})).attach(self.db, output)
        job.attach(self.db, output)
        with self.assertRaises(ValueError):
            job.attach(self.db, cover)
        self.assertEqual(self.db.format(book_id, 'EPUB'), path.read_bytes())
        attached = self.root / 'attached.m4b'
        self.db.copy_format_to(book_id, 'M4B', str(attached))
        self.assertEqual(attached.read_bytes(), output.read_bytes())
        probe = json.loads(audio.run(self.root, audio.tool('ffprobe'), '-v', 'error', '-show_chapters',
                                     '-show_format', '-show_streams', '-of', 'json', str(attached)))
        self.assertEqual(probe['format']['tags']['title'], 'Book #1')
        self.assertEqual(probe['format']['tags']['artist'], 'Author')
        self.assertTrue(any(s['disposition']['attached_pic'] for s in probe['streams']))
        self.assertEqual([c['tags']['title'] for c in probe['chapters']], ['First #1', 'Next'])
        for chapter in probe['chapters']:
            pcm = subprocess.check_output([audio.tool('ffmpeg'), '-v', 'error', '-ss', chapter['start_time'],
                                          '-i', str(attached), '-t', '0.2', '-f', 's16le', '-'])
            self.assertTrue(any(pcm))

    def test_dialog(self):
        path = self.root / 'book.epub'
        make_epub(path)
        book_id = self.add(path)
        gui = QWidget()
        gui.current_db = SimpleNamespace(new_api=self.db)
        gui.library_view = SimpleNamespace(model=lambda: SimpleNamespace(refresh_ids=lambda ids: None))
        gui.job_manager = SimpleNamespace(run_threaded_job=lambda job: job.start_work())
        server = HTTPServer(('127.0.0.1', 0), Voice)
        server.sent, server.stop = [], Event()
        audio.PORT = server.server_port
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with patch('calibre_plugins.voicebox.action.QDesktopServices') as player, \
             patch('calibre_plugins.voicebox.action.info_dialog'), \
             patch('calibre_plugins.voicebox.action.cache_dir', return_value=str(self.root)):
            dialog = Review(gui, book_id)
            dialog.show()
            app.processEvents()
            self.assertEqual(dialog.text.toPlainText(), 'Alpha one.', dialog.status.text())
            dialog.preview.click()
            app.processEvents()
            player.openUrl.assert_called_once()
            dialog.list.item(0).setCheckState(Qt.CheckState.Unchecked)
            dialog.start.click()
            app.processEvents()
            self.assertIn('M4B', self.db.formats(book_id), dialog.status.text())
            self.assertEqual([d['input'] for d in server.sent], ['Alpha one.', 'Beta two.\n\nGamma three.'])

    def test_split(self):
        for text in ('one. two! ' * 4000, 'a' * 12000, 'short\n\n' + 'word ' * 5000):
            parts = list(split_text(text))
            self.assertTrue(all(0 < len(p) < 10000 for p in parts))
            self.assertEqual(''.join(''.join(parts).split()), ''.join(text.split()))


suite = unittest.defaultTestLoader.loadTestsFromTestCase(Smoke)
raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
