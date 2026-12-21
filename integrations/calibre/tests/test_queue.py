"""Offline, installed Calibre plugin. Real libraries, Qt jobs, EPUB/PDF import and AAC delivery."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from calibre.customize.zipplugin import loader
from calibre.db.legacy import LibraryDatabase
from calibre.ebooks.metadata.book.base import Metadata
from calibre.gui2 import Application
from qt.core import QPainter, QPdfWriter, Qt, QWidget

app = Application([])
loader.load(str(Path(os.environ['CALIBRE_CONFIG_DIRECTORY']) / 'plugins' / 'Send to Voicebox.zip'))
from calibre_plugins.voicebox import action, audio, book, delivery, director, job, queue_store, queue_ui, readalong, study


PROFILE = dict(id='aha', name='Aha', default_engine='qwen', updated_at='v1', default_model_size='1.7B')
MODELS = [dict(model_name='qwen-tts-1.7B', engine='qwen', downloaded=True),
          dict(model_name='whisper-base', downloaded=True)]


class Overnight(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / 'voicebox'
        self.db = self.library('library')
        self.reopen()
        self.spoken = []

        def speak(voice, text, path):
            self.spoken.append(text)
            with wave.open(str(path), 'wb') as wav:
                wav.setparams((1, 2, 24000, 0, 'NONE', ''))
                wav.writeframes((b'\x00\x20' * 20 + b'\x00\xe0' * 20) * (300 + len(text)))

        def ask(task, context, schema, parse, **kwargs):
            if task == study.REVIEW:
                return parse({'supported': True})
            return parse(dict(anchors=[context['target']], uncertain=False, text='Both sides are equal.'))

        self.enterContext(patch.object(job, 'speech', side_effect=speak))
        self.enterContext(patch.object(audio, 'transcribe', side_effect=lambda _: self.spoken[-1]))
        self.profiles = self.enterContext(patch.object(audio, 'profiles', return_value=[PROFILE]))
        self.enterContext(patch.object(audio, 'request', return_value=json.dumps({'models': MODELS})))
        self.enterContext(patch.object(director, 'ask', side_effect=ask))
        self.enterContext(patch.object(director, 'ollama', return_value={'models': [{'name': director.MODEL}]}))
        self.enterContext(patch.object(book, 'OCR_PYTHON', self.tmp / 'no-ocr'))
        self.novel = self.add('Novel', 'Mara arrived.')

    def library(self, name):
        db = LibraryDatabase(str(self.tmp / name)).new_api
        self.addCleanup(db.close)
        return db

    def reopen(self):
        self.queue = queue_store.Queue(self.root, self.db.library_id)

    def add(self, name, text=None, db=None):
        db = db or self.db
        key = db.create_book_entry(Metadata(name, ['Author']))
        path = self.tmp / f'{name}.epub'
        if text:
            with ZipFile(path, 'w') as z:
                z.writestr('mimetype', 'application/epub+zip')
                z.writestr('META-INF/container.xml', '''<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">
                    <rootfiles><rootfile full-path="book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>''')
                z.writestr('book.opf', '''<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
                    <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">urn:test</dc:identifier>
                    <dc:title>Book</dc:title><dc:language>en</dc:language></metadata>
                    <manifest><item id="a" href="chapter.xhtml" media-type="application/xhtml+xml"/></manifest>
                    <spine><itemref idref="a"/></spine></package>''')
                z.writestr('chapter.xhtml', f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Book</title></head><body><p>{text}</p></body></html>')
        else:
            path = path.with_suffix('.pdf')
            writer = QPdfWriter(str(path))
            painter = QPainter(writer)
            painter.fillRect(10, 10, 100, 100, Qt.GlobalColor.black)
            painter.end()
            del writer
        db.add_format(key, path.suffix[1:].upper(), str(path), run_hooks=False)
        return key

    def enqueue(self, *ids, directed=False):
        return self.queue.enqueue(self.db, ids or [self.novel], 'aha', directed)

    def run_one(self):
        r = self.queue.claim()
        self.assertIsNotNone(r)
        self.assertIsNone(self.queue.claim())
        self.queue.work(self.db, r.id, Event())
        return self.queue.runs[r.id]

    def test_blocked_scan_and_novel_dedup_crash_and_recovery(self):
        scan = self.add('Scan')
        self.assertEqual(self.enqueue(scan, self.novel, scan), 2)
        self.assertEqual(self.enqueue(self.novel), 0)
        r = self.run_one()
        self.assertEqual(r.state, 'needs review', r)
        self.assertIn('page', r.issues.lower())
        self.assertFalse(self.spoken)
        add = self.db.add_format

        def crash(*args, **kwargs):
            add(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(self.db, 'add_format', side_effect=crash), self.assertRaises(KeyboardInterrupt):
            self.run_one()
        self.db.close()
        self.db = self.library('library')
        self.reopen()
        shutil.rmtree(self.root)
        with patch.object(self.db, 'add_format', side_effect=AssertionError('duplicate')):
            self.profiles.side_effect = AssertionError('offline recovery must not need speech')
            r = self.run_one()
            self.assertEqual(r.state, 'complete', r)
            self.assertEqual(r.receipts['faithful'], self.db.format_hash(self.novel, 'M4B'))
            self.assertEqual(self.spoken, ['Mara arrived.'])
            self.reopen()
            self.assertEqual(self.enqueue(), 0)
            self.assertIsNone(self.queue.claim())
            self.assertNotIn('Mara arrived.', self.queue.path.read_text('utf-8'))

    def test_source_replaced_before_worker_and_foreign_output_are_not_accepted(self):
        other = self.add('Other', 'Mara went home.')
        self.enqueue(self.novel, other)
        self.db.add_format(self.novel, 'EPUB', str(self.tmp / 'Other.epub'), run_hooks=False)
        self.db.add_format(other, 'M4B', str(self.tmp / 'Novel.epub'), run_hooks=False)
        self.assertEqual(self.run_one().state, 'needs review')
        self.assertEqual(self.run_one().state, 'needs review')
        self.assertFalse(self.spoken)
        self.assertEqual(self.db.format(other, 'M4B'), (self.tmp / 'Novel.epub').read_bytes())

    def test_strict_technical_failure_does_not_reserve_outputs(self):
        paper = self.add('Paper', 'Consider the equality.</p><p>\\(x=y\\)</p><p>This concludes the argument.')
        self.enqueue(paper)
        with patch.object(audio, 'transcribe', return_value='Wrong.'):
            r = self.run_one()
        self.assertEqual(r.state, 'needs review', r)
        self.assertFalse(delivery._journal(self.db, paper))
        self.assertFalse(delivery.outputs(self.db, paper))

    def test_study_outage_recovers_only_missing_outputs(self):
        paper = self.add('Paper', 'Consider the equality.</p><p>\\(x=y\\)</p><p>This concludes the argument.')
        self.enqueue(paper)
        with patch.object(director, 'ask', side_effect=ConnectionError('offline')):
            r = self.run_one()
        self.assertEqual(r.state, 'partial', r)
        self.assertTrue(r.retry_at)
        self.assertEqual(set(r.receipts), {'faithful', 'companion'})
        before = list(self.spoken)
        self.reopen()
        with patch.object(self.db, 'add_format', side_effect=AssertionError('duplicate faithful')), \
             patch.object(queue_store, 'time', return_value=r.retry_at + 1):
            recovered = self.run_one()
        self.assertEqual(recovered.state, 'complete', recovered)
        self.assertEqual(recovered.receipts['faithful'], r.receipts['faithful'])
        self.assertEqual(set(recovered.receipts), {'faithful', 'study', 'companion'})
        self.assertEqual(len(self.spoken), len(before) + 1)
        self.assertTrue(self.spoken[-1].startswith('Study commentary.'))

    def test_attached_study_with_omissions_is_not_complete(self):
        paper = self.add('Paper', 'Consider the equality.</p><p>\\(x=y\\)</p><p>This concludes the argument.')
        self.enqueue(paper)
        original = study.plan

        def partial(*args):
            plan = original(*args)
            plan.issues['other'] = 'Uncertain commentary omitted.'
            return plan

        with patch.object(study, 'plan', side_effect=partial):
            r = self.run_one()
        self.assertEqual(r.state, 'partial', r)
        self.assertIn('study omissions', r.issues)
        self.assertIn('study', r.receipts)
        self.queue.control(r.id, 'ready')
        self.assertEqual(self.run_one().state, 'partial')

    def test_retry_backoff_works_offline_and_cannot_starve_next_book(self):
        other = self.add('Other', 'Mara went home.')
        self.enqueue(self.novel, other)
        self.profiles.side_effect = audio.ServiceUnavailable('offline')
        clock = 100
        with patch.object(queue_store, 'time', side_effect=lambda: clock):
            for i, delay in enumerate(queue_store.BACKOFF):
                r = self.run_one()
                self.assertEqual(r.state, 'waiting for service')
                self.assertEqual(r.retry_at, clock + delay)
                if i == 0:
                    self.profiles.side_effect = None
                    self.assertEqual(self.run_one().state, 'complete')
                    self.profiles.side_effect = audio.ServiceUnavailable('offline')
                self.reopen()
                self.assertIsNone(self.queue.claim())
                clock += delay
            self.assertEqual(self.run_one().state, 'paused')
            self.assertIsNone(self.queue.claim())
            self.reopen()
            self.assertIsNone(self.queue.claim())
            self.profiles.side_effect = None
            self.queue.control(r.id, 'ready')
            self.assertEqual(self.run_one().state, 'complete')

    def test_unchecked_take_retried_without_repeat_speech_and_failed_take_not_published(self):
        other = self.add('Other', 'Mara did not go home.')
        self.enqueue(self.novel, other)
        with patch.object(audio, 'transcribe', side_effect=ConnectionError('Whisper offline')):
            r = self.run_one()
        self.assertEqual(r.state, 'waiting for service', r)
        self.assertEqual(r.voices['aha']['revision'], 'v1')
        self.reopen()
        with patch.object(audio, 'transcribe', return_value='Mara arrived.'), \
             patch.object(queue_store, 'time', return_value=r.retry_at + 1):
            self.assertEqual(self.run_one().state, 'complete')
        self.assertEqual(self.spoken, ['Mara arrived.'])
        with patch.object(audio, 'transcribe', return_value='Mara did go home.'):
            failed = self.run_one()
        self.assertEqual(failed.state, 'needs review', failed)
        self.assertNotIn('M4B', self.db.formats(other))

    def test_changed_source_and_unavailable_or_revised_voice_never_fall_back(self):
        other = self.add('Other', 'Mara left.')
        self.enqueue(self.novel, other)
        with patch.object(audio, 'transcribe', side_effect=ConnectionError('offline')):
            r = self.run_one()
        self.db.add_format(other, 'EPUB', str(self.tmp / 'Novel.epub'), run_hooks=False)
        self.assertEqual(self.run_one().state, 'needs review')
        for profiles in ([dict(PROFILE, updated_at='v2')], [dict(PROFILE, id='other')]):
            self.profiles.return_value = profiles
            self.queue.control(r.id, 'ready')
            self.reopen()
            self.assertEqual(self.run_one().state, 'needs review')
        self.assertEqual(self.spoken, ['Mara arrived.'])
        self.assertFalse(delivery.outputs(self.db, self.novel))

    def test_cast_and_pronunciation_settings_pinned(self):
        source, chapters, *_ = book.prepare(self.db, self.novel)
        task = job.BookJob(source, job.Narrator('aha', 'qwen', 'v1', '1.7B'), tuple(chapters))
        plan = director.NarrationPlan(overrides={'Mara': 'actor'}, pronunciations={'Mara': 'Mah rah'})
        path = task.plan_directory(self.root) / 'plan.json'
        plan.save(path)
        self.profiles.return_value = [PROFILE, dict(PROFILE, id='actor')]
        self.enqueue(directed=True)
        with patch.object(job.BookJob, 'directed', side_effect=job.UncheckedTake('offline')):
            r = self.run_one()
        self.assertEqual(r.settings['pronunciations'], plan.pronunciations)
        self.assertEqual(r.voices['actor']['revision'], 'v1')
        self.profiles.return_value = [PROFILE, dict(PROFILE, id='actor', updated_at='v2')]
        self.queue.control(r.id, 'ready')
        self.assertIn('cast voice', self.run_one().issues)
        self.profiles.return_value = [PROFILE, dict(PROFILE, id='actor')]
        plan.pronunciations = {}
        plan.save(path)
        self.queue.control(r.id, 'ready')
        self.assertIn('pronunciations changed', self.run_one().issues)
        self.assertFalse(self.spoken)

    def test_timing_repair_is_offline_and_missing_evidence_stays_partial(self):
        self.enqueue()
        with patch.object(readalong, '_save', side_effect=OSError('profile full')):
            r = self.run_one()
        self.assertEqual(r.state, 'partial', r)
        self.assertIn('timings', r.issues)
        self.profiles.side_effect = AssertionError('unexpected speech call')
        self.queue.control(r.id, 'ready')
        with patch.object(self.db, 'add_format', side_effect=AssertionError('duplicate')):
            self.assertEqual(self.run_one().state, 'complete')
        self.assertEqual(self.spoken, ['Mara arrived.'])

    def test_low_space_before_mastering_and_retained_pause_and_cancel(self):
        other = self.add('Other', 'Mara left.')
        self.enqueue(self.novel, other)
        usage = shutil.disk_usage
        def low(path):
            return SimpleNamespace(free=1) if self.spoken else usage(path)
        with patch.object(shutil, 'disk_usage', side_effect=low):
            r = self.run_one()
        self.assertEqual(r.state, 'paused', r)
        self.assertFalse(delivery.outputs(self.db, self.novel))
        self.queue.control(self.queue.claim().id, 'cancelled')
        self.reopen()
        self.assertIsNone(self.queue.claim())
        self.assertEqual([r.state for r in self.queue.runs.values()], ['paused', 'cancelled'])
        self.queue.control(r.id, 'ready')
        self.assertEqual(self.run_one().state, 'complete')
        self.assertEqual(self.spoken, ['Mara arrived.'])

    def test_finite_converter_and_ffmpeg_timeouts_and_http_errors(self):
        def stalled(args, **kwargs):
            self.assertGreater(kwargs['timeout'], 0)
            self.assertLessEqual(kwargs['timeout'], 1800)
            raise subprocess.TimeoutExpired(args, kwargs['timeout'])
        with patch.object(subprocess, 'run', side_effect=stalled), patch.object(shutil, 'which', return_value='tool'):
            with self.assertRaises(subprocess.TimeoutExpired):
                book.read_book(self.tmp / 'book.txt', 'TXT', 'en')
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                audio.run(self.tmp, 'ffmpeg', '-f', 'concat')
        with patch.object(audio, 'HTTPConnection') as connection, patch.object(audio, 'Timer') as timer:
            conn = connection.return_value
            conn.getresponse.return_value.status = 503
            conn.getresponse.return_value.read.return_value = b'unavailable'
            with self.assertRaises(audio.ServiceUnavailable):
                self.request('/v1/audio/speech', {'input': 'Test'})
            timer.assert_called_once()
            self.assertLessEqual(timer.call_args.args[0], 300)
            timer.return_value.cancel.assert_called_once()
            conn.close.assert_called_once()

    request = staticmethod(audio.request)

    def test_actions_single_worker_switch_shutdown_and_keyboard_controls(self):
        gui = QWidget()
        self.addCleanup(gui.close)
        tasks, refreshed = [], []
        gui.current_db = original = SimpleNamespace(new_api=self.db)
        gui.library_view = SimpleNamespace(get_selected_ids=lambda: [self.novel],
                                           model=lambda: SimpleNamespace(refresh_ids=refreshed.append))
        gui.current_view = lambda: gui.library_view
        gui.job_manager = SimpleNamespace(run_threaded_job=tasks.append)
        gui.keyboard = SimpleNamespace(register_shortcut=lambda *args, **kwargs: None)
        self.enterContext(patch.object(action, 'cache_dir', return_value=str(self.tmp)))
        self.enterContext(patch.object(queue_ui, 'JSONConfig', return_value={'profile': 'aha'}))
        errors = self.enterContext(patch.object(queue_ui, 'error_dialog'))
        plugin = action.SendToVoicebox(gui, '')
        plugin.interface_action_base_plugin = SimpleNamespace(name=action.NAME)
        plugin.do_genesis()
        plugin.initialization_complete()
        self.addCleanup(plugin.shutting_down)
        menu = {a.text().replace('&', ''): a for a in plugin.qaction.menu().actions()}
        controller = plugin.queue
        def finish():
            worker = Thread(target=tasks.pop(0).start_work)
            worker.start()
            worker.join(15)
            self.assertFalse(worker.is_alive())
            app.processEvents()
        menu['Queue selected books'].trigger()
        menu['Queue selected books'].trigger()
        menu['Audiobook queue…'].trigger()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(controller.dialog.table.rowCount(), 1)
        self.assertTrue(controller.dialog.table.accessibleName())
        plugin.qaction.trigger()
        self.assertIsNone(plugin.review)
        alternate = SimpleNamespace(new_api=self.library('alternate'))
        plugin.library_about_to_change(original, alternate)
        gui.current_db = alternate
        plugin.library_changed(alternate)
        self.assertEqual(len(controller.store.runs), 0)
        gui.current_db = original
        plugin.library_changed(original)
        self.assertEqual(len(tasks), 1)
        finish()
        self.assertFalse(self.spoken)
        self.assertEqual(len(tasks), 1)
        menu['Audiobook queue…'].trigger()
        controller.dialog.actions['paused'].click()
        finish()
        self.assertEqual(controller.dialog.selected().state, 'paused')
        controller.dialog.actions['ready'].click()
        plugin.shutting_down()
        finish()
        self.assertFalse(self.spoken)
        plugin.initialization_complete()
        finish()
        self.assertEqual(self.spoken, ['Mara arrived.'])
        self.assertEqual(len(tasks), 0)
        self.assertEqual(refreshed[-1], [self.novel])
        self.assertFalse(errors.called, errors.call_args)


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Overnight)
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
