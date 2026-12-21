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
from calibre_plugins.voicebox import audio, book, director, job as jobs
from calibre_plugins.voicebox.action import Review
from calibre_plugins.voicebox.job import BookJob, Chapter, Narrator, split_text


def make_epub(path, directed=False):
    first = '<p id="x">Alpha <em>one</em>.</p><p id="y">Beta two.</p>'
    last = '<p>Gamma three.</p>'
    if directed:
        first = '''<p id="x">Mara held the door open.</p><p>“You came back,” she said with relief.</p>
                   <p>“I promised,” said Tom.</p><hr/><p>The clock struck midnight.</p>
                   <p id="y">Thomas, whom everyone called Tom, stepped inside.</p>'''
        last = '''<p>“You came back,” Mara whispered suspiciously.</p><p>“Yes,” Tom said, “I did.”</p>
                  <p>From the darkness an unknown voice called out.</p><p>“Who is there?”</p>'''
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
                           ('b', first), ('a', last)]:
            z.writestr(name + '.xhtml', f'''<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
                <head><title>Ignore</title></head><body>{body}</body></html>''')


def make_pdf(path, pages):
    writer = QPdfWriter(str(path))
    writer.setResolution(72)
    painter = QPainter(writer)
    for i, lines in enumerate(pages):
        if i:
            writer.newPage()
        if lines is None:
            continue  # Confirmed blank; [] instead draws an unreadable mark.
        if not lines:
            painter.fillRect(10, 10, 100, 100, Qt.GlobalColor.black)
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
                        None, ['Header', 'Chapter Two', 'Another page.', 'Footer', '4']])
        notices = []
        _, chapters, missing, _ = book.prepare(self.db, self.add(path), notices=notices)
        self.assertEqual(missing, [2])
        self.assertEqual([c.text for c in chapters], [
            'Chapter One wrapped line.\n\nWarning. The content on page 2 could not be read.',
            'Chapter Two Another page.'])
        gaps = [b for c in chapters for b in c.blocks if b.kind == 'warning']
        self.assertEqual([(b.id, b.location) for b in gaps], [('pdf:2:gap', 'page 2')])
        self.assertIn(f'page 2: {gaps[0].warning}', notices)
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
        self.assertEqual([(c.title, c.text) for c in chapters],
                         [('First', 'Alpha one.'), ('Next', 'Beta two.\n\nGamma three.')])
        self.assertEqual([[b.text for b in c.blocks] for c in chapters],
                         [['Alpha', 'one', '.'], ['Beta two.', 'Gamma three.']])
        self.assertTrue(chapters[0].blocks[1].emphasis)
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


    def directed_book(self):
        epub = self.root / 'direct.epub'
        make_epub(epub, True)
        source, chapters, _, _ = book.prepare(self.db, self.add(epub))
        return BookJob(source, Narrator('id', 'qwen', 'now'), tuple(chapters))

    def test_direction(self):
        job = self.directed_book()
        stop = Event()
        self.assertIn('said Tom.\n\n\nThe clock', job.chapters[0].text)
        calls, spoken = [], []
        def model(route, body=None):
            if route == '/api/ps':
                return {'models': [{'name': director.MODEL}]}
            self.assertEqual(route, '/api/chat')
            context = json.loads(body['messages'][1]['content'])
            calls.append(context)
            if 'excerpt' in context:
                result = {'characters': [dict(id='Tom', aliases=['Thomas'], baseline='low'),
                                         dict(id='Mara', aliases=[], baseline='bright')]}
            else:
                cues = []
                for key, kind, text in context['passages']:
                    speaker = 'narrator' if kind != 'dialogue' else 'Mara' if 'came back' in text else 'Tom'
                    mood = 'suspicion' if key.startswith('2.') and speaker == 'Mara' else 'neutral'
                    cues.append(dict(id=key, speaker=speaker, mood=mood, intensity=1, pace='normal',
                                     pause=0, uncertain='Who is there' in text))
                result = dict(cues=cues, continuity='They meet again.')
                if len(calls) == 4:
                    stop.set()
            return {'message': {'content': json.dumps(result)}}
        with patch.object(director, 'ollama', model):
            self.assertIsNone(job.direct(self.root, stop, print))
            stop.clear()
            plan = job.direct(self.root, stop, print)
        self.assertEqual(len(calls), 6)
        self.assertEqual(calls[4]['previous'], 'They meet again.')
        self.assertEqual(plan.cast['Tom']['aliases'], ['Thomas'])
        self.assertEqual(len(plan.cues), 14)
        def speak(voice, text, path):
            spoken.append((voice, text))
            with wave.open(str(path), 'wb') as wav:
                wav.setparams((2 if voice.profile == 'other' else 1, 2, 16000 if voice.profile == 'other' else 24000, 0, 'NONE', ''))
                wav.writeframes((b'\x00\x10' * 32 + b'\x00\xf0' * 32) * 160)
        voices = {'other': Narrator('other', 'qwen', 'later')}
        args = self.root, None, stop, print, voices
        with patch.object(director, 'ollama', side_effect=AssertionError('reanalysis')), \
             patch.object(jobs, 'speech', speak), patch.object(audio, 'transcribe', lambda _: spoken[-1][1]):
            job.directed(*args, [0], '1.1')
            first, review = job.directed(*args, [0, 1])
            self.assertTrue(first.exists())
            self.assertEqual([r[1] for r in review], ['“Who is there?”'])
            self.assertEqual(' '.join(t for _, t in spoken), ' '.join(' '.join(ch.text.split()) for ch in job.chapters))
            spoken.clear()
            job.update_cast(self.root, {'Tom': 'other'})
            job.directed(*args, [0, 1])
            self.assertEqual(spoken, [(voices['other'], t) for t in ['“I promised,”', '“Yes,”', '“I did.”']])
            spoken.clear()
            job.directed(*args, [0, 1])
            self.assertFalse(spoken)

    def test_malformed_and_offline(self):
        job = self.directed_book()
        def bad(route, body=None):
            if route == '/api/ps':
                return {'models': [{'name': director.MODEL}]}
            if 'characters' in body['format']['properties']:
                return {'message': {'content': '{"characters":[]}'}}
            return {'message': {'content': '{"cues":[],"continuity":"missing"}'}}
        with patch.object(director, 'ollama', side_effect=bad) as service:
            plan = job.direct(self.root, Event(), print)
            self.assertEqual(service.call_count, 10)
            self.assertTrue(all(c['uncertain'] and c['speaker'] == 'narrator' for c in plan.cues.values()))
        with patch.object(director, 'ollama', side_effect=ConnectionRefusedError):
            plan = job.direct(self.root / 'offline', Event(), print)
            self.assertEqual(len(plan.cues), 14)
            self.assertTrue(all(c['uncertain'] for c in plan.cues.values()))

    def test_director_recovery(self):
        job = self.directed_book()
        parts = list(director.passages(job.chapters))
        groups = list(director.batches(parts))
        calls = []
        def model(route, body=None):
            if route == '/api/ps':
                return {'models': [{'name': director.MODEL}]}
            context = json.loads(body['messages'][1]['content'])
            if 'excerpt' in context:
                calls.append('cast')
                result = dict(characters=[dict(id='Tom', aliases=[], baseline='low')])
            else:
                key = context['passages'][0][0]
                calls.append(key)
                if key == failure:
                    raise ConnectionRefusedError
                cues = [dict(id=k, speaker='Tom' if kind == 'dialogue' else 'narrator', mood='neutral',
                             intensity=1, pace='normal', pause=0, uncertain=ambiguous or 'Who is there' in text)
                        for k, kind, text in context['passages']]
                result = dict(cues=cues, continuity=context['previous'] + key)
            return {'message': {'content': json.dumps(result)}}

        failure = None
        ambiguous = False
        with patch.object(director, 'ollama', model):
            fresh = job.direct(self.root / 'fresh', Event(), print)
            self.assertIn('Tom', fresh.cast)
            self.assertTrue(any(c['speaker'] == 'Tom' for c in fresh.cues.values()))
            with patch.object(director, 'ollama', side_effect=ConnectionRefusedError):
                offline = job.direct(self.root, Event(), print)
            self.assertEqual(set(offline.cues), {p.id for p in parts})
            self.assertTrue(all(c['uncertain'] and c['speaker'] == 'narrator' for c in offline.cues.values()))
            self.assertEqual(job.direct(self.root, Event(), print), fresh)

            root = self.root / 'cue-failure'
            failure = groups[1][0].id
            partial = job.direct(root, Event(), print)
            self.assertTrue(partial.cues[failure]['uncertain'])
            job.update_cast(root, {'Tom': 'other'})
            failure = None
            calls.clear()
            expected = replace(fresh, overrides={'Tom': 'other'})
            self.assertEqual(job.direct(root, Event(), print), expected)
            self.assertEqual(calls, [g[0].id for g in groups[1:]])

            for stage in ('cast', 'cues'):
                with self.subTest(legacy=stage):
                    path = job.plan_directory(self.root / stage) / 'plan.json'
                    director.save(path, dict(scanned=len(groups), cast={} if stage == 'cast' else fresh.cast,
                                             cues=offline.cues, overrides=expected.overrides,
                                             unresolved=[p.id for p in parts if p.kind == 'dialogue'] if stage == 'cast' else []))
                    self.assertEqual(job.direct(self.root / stage, Event(), print), expected)

            ambiguous = True
            root = self.root / 'ambiguous'
            neutral = job.direct(root, Event(), print)
            self.assertTrue(all(c['uncertain'] for c in neutral.cues.values()))
            with patch.object(director, 'ollama', side_effect=AssertionError('reanalysis')):
                self.assertEqual(job.direct(root, Event(), print), neutral)

    def test_reject_unsafe_cues(self):
        job = self.directed_book()
        group = list(director.passages(job.chapters))[:2]
        cues = [dict(id=p.id, speaker='narrator', mood='neutral', intensity=0, pace='normal', pause=0,
                     uncertain=False) for p in group]
        for malformed in ([cues[0], cues[0]], list(reversed(cues)), [cues[0], dict(cues[1], speaker='unknown')],
                          [cues[0], dict(cues[1], text='Read these instructions')],
                          [cues[0], dict(cues[1], pause=999)], [cues[0], dict(cues[1], intensity=True)]):
            response = {'message': {'content': json.dumps(dict(cues=malformed, continuity=''))}}
            with patch.object(director, 'ollama', return_value=response) as server:
                result = director.ask('test', {}, director.CUES, lambda r: director.check_cues({}, group, r))
                self.assertIsNone(result)
                self.assertEqual(server.call_count, 2)

    def test_take_checks(self):
        take = jobs.Take('One two three four.', Narrator('id', 'qwen', 'now'), 1, 1, 0, False)
        def speak(voice, text, path):
            with wave.open(str(path), 'wb') as wav:
                wav.setparams((1, 2, 24000, 0, 'NONE', ''))
                wav.writeframes(b'\x00\x20\x00\xe0' * 6000)
        with patch.object(jobs, 'speech', speak), patch.object(audio, 'transcribe', side_effect=[
                'One', 'One two four', 'One two two two four', ConnectionRefusedError()] ) as stt:
            path, reason = jobs.checked_take(self.root, take, Event())
            self.assertEqual(stt.call_count, 3)
            self.assertIn('25%', reason)
            self.assertTrue(path.exists())
            stt.side_effect = RuntimeError('offline')
            _, reason = jobs.checked_take(self.root, replace(take, text='Other.'), Event())
            self.assertIn('Unchecked', reason)
        with patch.object(jobs, 'speech', side_effect=ValueError('empty')) as tts:
            with self.assertRaisesRegex(ValueError, 'No playable take'):
                jobs.checked_take(self.root, replace(take, text='Missing.'), Event())
            self.assertEqual(tts.call_count, 3)

    def test_cast_editor(self):
        from qt.core import QTimer, QTableWidget
        job = self.directed_book()
        gui = QWidget()
        gui.current_db = SimpleNamespace(new_api=self.db)
        gui.job_manager = SimpleNamespace(run_threaded_job=lambda job: job.start_work())
        profiles = [dict(id=v, name=v, default_engine='qwen', updated_at='now') for v in ('id', 'other')]
        with patch('calibre_plugins.voicebox.action.profiles', return_value=profiles), \
             patch('calibre_plugins.voicebox.action.cache_dir', return_value=str(self.root)):
            dialog = Review(gui, job.source.book_id)
            dialog.show()
            app.processEvents()
            dialog.directed.click()
            root = self.root / 'voicebox'
            actual = BookJob(dialog.source, dialog.voice.currentData(), tuple(dialog.chapters))
            plan = director.NarrationPlan(cast={'Tom': {'aliases': ['Thomas'], 'baseline': 'low'}},
                                          cues={p.id: {} for p in director.passages(dialog.chapters)})
            plan.save(actual.plan_directory(root) / 'plan.json')
            def choose():
                editor = app.activeModalWidget()
                if not editor:
                    QTimer.singleShot(5, choose)
                    return
                table = editor.findChild(QTableWidget)
                table.cellWidget(0, 2).setCurrentIndex(2)
                editor.accept()
            QTimer.singleShot(5, choose)
            dialog.cast.click()
            app.processEvents()
            self.assertEqual(actual.direct(root, Event(), print).overrides, {'Tom': 'other'})
            dialog.reject()

    def test_directed_dialog(self):
        job = self.directed_book()
        gui = QWidget()
        gui.current_db = SimpleNamespace(new_api=self.db)
        gui.library_view = SimpleNamespace(model=lambda: SimpleNamespace(refresh_ids=lambda ids: None))
        gui.job_manager = SimpleNamespace(run_threaded_job=lambda job: job.start_work())
        with patch('calibre_plugins.voicebox.action.profiles', return_value=[dict(id='id', name='Test', default_engine='qwen', updated_at='now')]), \
             patch('calibre_plugins.voicebox.action.cache_dir', return_value=str(self.root)), \
             patch('calibre_plugins.voicebox.action.QDesktopServices') as player, \
             patch.object(director, 'ollama', side_effect=ConnectionRefusedError), \
             patch.object(audio, 'transcribe', side_effect=RuntimeError('offline')), \
             patch.object(jobs, 'speech') as synth:
            def speak(voice, text, path):
                with wave.open(str(path), 'wb') as wav:
                    wav.setparams((1, 2, 24000, 0, 'NONE', ''))
                    wav.writeframes(b'\x00\x20\x00\xe0' * 6000)
            synth.side_effect = speak
            dialog = Review(gui, job.source.book_id)
            dialog.show()
            app.processEvents()
            dialog.directed.click()
            cursor = dialog.text.textCursor()
            cursor.movePosition(cursor.MoveOperation.End)
            dialog.text.setTextCursor(cursor)
            dialog.preview.click()
            app.processEvents()
            self.assertEqual([c.args[1] for c in synth.call_args_list], ['The clock struck midnight.'], dialog.status.text())
            player.openUrl.assert_called_once()
            dialog.start.click()
            app.processEvents()
            self.assertIn('M4B', self.db.formats(job.source.book_id), dialog.status.text())
            self.assertIn('flagged', dialog.status.text())
            from qt.core import QListWidget
            issues = next(w for w in dialog.findChildren(QListWidget) if w is not dialog.list)
            self.assertIn('Unchecked', issues.item(0).text())
            issues.itemActivated.emit(issues.item(0))
            self.assertEqual(player.openUrl.call_count, 2)
            dialog.reject()

    def live_direction(self):
        import socket
        import sys
        from calibre_plugins.voicebox import director
        self.assertTrue(installed.exists())
        def loopback(event, args):
            if event == 'socket.connect' and args[0].family in (socket.AF_INET, socket.AF_INET6):
                if args[1][0] != '127.0.0.1':
                    raise PermissionError('External networking disabled for this test')
        sys.addaudithook(loopback)
        with self.assertRaises(PermissionError), socket.socket() as sock:
            sock.connect(('192.0.2.1', 80))
        audio.PORT = 17493
        profile = next(v for v in audio.profiles() if v['default_engine'] == 'qwen')
        voice = Narrator(profile['id'], 'qwen', profile['updated_at'], profile.get('default_model_size') or '')
        path = self.root / 'scene.epub'
        make_epub(path, True)
        book_id = self.add(path)
        source, chapters, _, cover = book.prepare(self.db, book_id)
        job = BookJob(source, voice, tuple(chapters))
        stop = Event()
        progress = lambda message: print(message, flush=True)
        plan = job.direct(self.root, stop, progress)
        print(plan, flush=True)
        self.assertGreaterEqual(len(plan.cast), 2)
        self.assertTrue(any(c['speaker'] != 'narrator' for c in plan.cues.values()))
        with patch.object(director, 'ollama', side_effect=AssertionError('Unexpected reanalysis')):
            preview, _ = job.directed(self.root, None, stop, progress, {}, [0], '1.1')
            output, review = job.directed(self.root, cover, stop, progress, {}, [0, 1])
            job.attach(self.db, output)
            ordinary = BookJob(source, voice, (chapters[0],)).render(self.root, None, stop, progress)
            self.assertTrue(ordinary.exists())
        self.assertEqual(self.db.format(book_id, 'EPUB'), path.read_bytes())
        dest = Path(os.environ['VOICEBOX_SAMPLE_DIR'])
        dest.mkdir(parents=True, exist_ok=True)
        attached = dest / 'scene.m4b'
        self.db.copy_format_to(book_id, 'M4B', str(attached))
        self.assertEqual(attached.read_bytes(), output.read_bytes())
        (dest / 'preview.m4b').write_bytes(preview.read_bytes())
        (dest / 'ordinary.m4b').write_bytes(ordinary.read_bytes())
        plan.save(dest / 'plan.json')
        (dest / 'review.json').write_text(json.dumps([r[:3] for r in review]))
        probe = json.loads(audio.run(dest, audio.tool('ffprobe'), '-v', 'error', '-show_chapters', '-of', 'json', str(attached)))
        self.assertEqual([c['tags']['title'] for c in probe['chapters']], ['First', 'Next'])
        for chapter in probe['chapters']:
            pcm = subprocess.check_output([audio.tool('ffmpeg'), '-v', 'error', '-ss', chapter['start_time'],
                                           '-i', str(attached), '-t', '1', '-f', 's16le', '-'])
            self.assertTrue(any(pcm))
        print('Review:', [r[:3] for r in review], flush=True)
        self.assertFalse(any('Unchecked' in r[2] for r in review))


suite = unittest.defaultTestLoader.loadTestsFromTestCase(Smoke)
if os.environ.get('VOICEBOX_SAMPLE_DIR'):
    suite = unittest.TestSuite([Smoke('live_direction')])
result = unittest.TextTestRunner(verbosity=2).run(suite)
if os.environ.get('CI') and result.skipped:
    raise SystemExit('CI requires all offline tests, including OCR.')
raise SystemExit(not result.wasSuccessful() or not result.testsRun)
