"""Run with calibre-debug -e in a disposable configuration with the plugin installed."""
import json
import os
import tempfile
import unittest
import wave
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from calibre.customize.zipplugin import loader
from calibre.db.legacy import LibraryDatabase
from calibre.ebooks.metadata.book.base import Metadata
from calibre.gui2 import Application
from qt.core import QWidget

config = Path(os.environ['CALIBRE_CONFIG_DIRECTORY'])
app = Application([])
loader.load(str(config / 'plugins' / 'Send to Voicebox.zip'))
from calibre_plugins.voicebox import action, audio, director, document, job, math_speech


VOICE = job.Narrator('aha', 'qwen', 'now', '1.7B')
PROFILE = dict(id='aha', name='Aha', language='en', default_engine='qwen', updated_at='now',
               default_model_size='1.7B', sample_count=1)
MODELS = [dict(model_name='qwen-tts-1.7B', engine='qwen', downloaded=True),
          dict(model_name='whisper-base', downloaded=True)]


def speak(voice, text, path):
    with wave.open(str(path), 'wb') as wav:
        wav.setparams((1, 2, 24000, 0, 'NONE', ''))
        wav.writeframes(b'\x00\x20\x00\xe0' * 6000)


class Workflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.chapters = (job.Chapter('First', 'First.'), job.Chapter('Second', 'Second.'))
        self.book = job.BookJob(job.Source('lib', 1, 'uuid', 'hash', 'Title', 'Author'), VOICE, self.chapters)

    def test_transcript_meaning_and_sentence_boundaries(self):
        sentence = 'The sign at the station said we must not enter the chamber with minus five grams of water.'
        end = ' The final inspection took place at the gate before the train arrived.'
        source = sentence + end
        for heard in [source.replace('not ', ''), source.replace('five', 'six'), source.replace('minus', 'plus'),
                      source.replace('water.', ''), source.removesuffix(' arrived.')]:
            with self.subTest(heard=heard):
                self.assertLess(job.score(source, heard), .12)
                self.assertTrue(job.assessment(source, heard)[1])
        numeric = source.replace('minus five', '−5')
        self.assertTrue(job.assessment(numeric, numeric.replace('−', '+'))[1])
        self.assertTrue(job.assessment(numeric, numeric.replace('5', '6'))[1])
        self.assertFalse(job.assessment(numeric, source)[1])
        self.assertFalse(job.assessment(source, source.replace('station', 'platform'))[1])

    def test_old_plain_cache_rechecks_without_resynthesis_and_repairs_only_bad_middle(self):
        strict = replace(self.book, chapters=(*self.chapters, job.Chapter('Third', 'Last.')), unattended=True)
        args = self.root, None, Event(), lambda _: None
        with patch.object(job, 'speech', side_effect=speak) as synth, patch.object(audio, 'transcribe') as hear:
            output = replace(strict, unattended=False).render(*args)
            metadata = audio.run(output.parent, audio.tool('ffprobe'), '-v', 'error', '-show_format', str(output))
            self.assertIn('Unchecked narration', metadata)
            hear.assert_not_called()
            self.assertEqual(synth.call_count, 3)
            folder = strict.directory(self.root)
            # Recreate the 1.2 plain cache: only names and hashes, no transcript receipts.
            files = sorted(folder.glob('[123]-*.wav'))
            for path in files:
                path.with_suffix('.json').unlink()
            (folder / 'completed.json').write_text(json.dumps({p.name: job.fingerprint(p) for p in files}))
            synth.reset_mock()
            hear.side_effect = ['First.', 'Second.', 'Last.']
            self.assertTrue(strict.render(*args).exists())
            strict.render(*args)
            synth.assert_not_called()
            self.assertEqual(hear.call_count, 3)
            for silent in (True, False):
                with self.subTest(silent=silent):
                    with wave.open(str(files[1]), 'wb') as wav:
                        wav.setparams((1, 2, 24000, 0, 'NONE', ''))
                        wav.writeframes(b'\0\0' * 12000 if silent else b'\0\x20' * 2000)
                    hear.side_effect = ['Second.']
                    strict.render(*args)
                    self.assertEqual([c.args[1] for c in synth.call_args_list], ['Second.'])
                    synth.reset_mock()

    def test_legacy_pass_rechecked_and_a_valid_retry_beats_zero_word_error_sign_change(self):
        text = 'The scale must show −5 grams when the station is ready to open.'
        take = job.Take(text, VOICE, 1, 1, 0, False)
        wrong = text.replace('−', '+')
        with patch.object(job, 'speech', side_effect=speak) as synth, patch.object(audio, 'transcribe') as hear:
            hear.return_value = text
            path, _ = job.checked_take(self.root, take, Event())
            record = path.with_suffix('.json')
            record.write_text(json.dumps({'hash': job.fingerprint(path), 'reason': ''}))
            hear.side_effect = [wrong, text.replace('station', 'counter')]
            self.assertEqual(job.checked_take(self.root, take, Event(), strict=True), (path, ''))
            self.assertEqual(job.checked_take(self.root, take, Event(), strict=True), (path, ''))
            self.assertEqual(synth.call_count, 2)
            self.assertEqual(hear.call_count, 3)

    def test_strict_technical_failure_never_attaches(self):
        db = LibraryDatabase(str(self.root / 'library')).new_api
        self.addCleanup(db.close)
        path = self.root / 'book.txt'
        path.write_text('A long proof.')
        ids, _ = db.add_books([(Metadata('Proof', ['Author']), {'TXT': str(path)})])
        source = job.Source(db.library_id, ids[0], db.field_for('uuid', ids[0]), job.fingerprint(path),
                            'Proof', 'Author', format='TXT')
        block = document.Block('p', 'proof', 'page 8', 'This is not the final step of our proof after all.')
        chapter = job.Chapter('Chapter', block.text, (block,))
        strict = job.BookJob(source, VOICE, (chapter,), unattended=True)
        with patch.object(job, 'speech', side_effect=speak) as synth, \
                patch.object(audio, 'transcribe', return_value=block.text.replace('not ', '')):
            with self.assertRaises(job.NeedsReview):
                strict.editions(db, self.root, None, Event(), lambda _: None)
            self.assertEqual(synth.call_count, 3)
            self.assertEqual(db.formats(ids[0]), ('TXT',))

    def test_strict_plain_missing_then_persistent_failure_then_recovery(self):
        strict = replace(self.book, unattended=True)
        args = self.root, None, Event(), lambda _: None
        with patch.object(job, 'speech', side_effect=speak) as synth, patch.object(audio, 'transcribe') as hear:
            hear.side_effect = ['First.', RuntimeError('offline')]
            with self.assertRaises(job.UncheckedTake):
                strict.render(*args)
            self.assertEqual(synth.call_count, 2)
            hear.side_effect = ['Wrong.'] * 4
            with self.assertRaises(job.NeedsReview):
                strict.render(*args)
            self.assertFalse((strict.directory(self.root) / 'audiobook.m4b').exists())
            self.assertEqual([c.args[1] for c in synth.call_args_list], ['First.'] + ['Second.'] * 4)
            hear.side_effect = ['Second.']
            self.assertTrue(strict.render(*args).exists())
            self.assertEqual(synth.call_count, 5)

    def test_reordered_duplicated_and_truncated_plain_playlist(self):
        source = job.Chapter('Only', 'Start. Middle. End.')
        strict = replace(self.book, unattended=True, chapters=(source,))
        for parts in (['Start.', 'End.', 'Middle.'], ['Start.', 'Middle.', 'Middle.', 'End.'], ['Start.', 'Middle.']):
            with self.subTest(parts=parts), patch.object(job, 'split_text', return_value=parts), \
                    patch.object(job, 'speech') as synth, self.assertRaises(job.NeedsReview):
                strict.render(self.root, None, Event(), print)
        synth.assert_not_called()

    def test_strict_directed_uses_reviewed_speech_and_selected_chapters(self):
        chapters = self.chapters + (job.Chapter('Third', 'Niamh must not go back to the station until the first train leaves.'),)
        strict = replace(self.book, unattended=True, chapters=chapters)
        plan = director.NarrationPlan(pronunciations={'Niamh': 'Neev'})
        for part in director.passages(chapters):
            plan.cues[part.id] = dict(speaker='narrator', mood='neutral', intensity=0, pace='normal', pause=0, uncertain=False)
        plan.save(strict.plan_directory(self.root) / 'plan.json')
        args = self.root, None, Event(), lambda _: None, {}
        expected = chapters[-1].text.replace('Niamh', 'Neev')
        with patch.object(director, 'analyze', return_value=plan), patch.object(job, 'speech', side_effect=speak) as synth, \
                patch.object(audio, 'transcribe', side_effect=['First.'] + [expected.replace('not ', '')] * 3 + [expected]):
            for selected in ([0, 0], [2, 0]):
                with self.assertRaises(job.NeedsReview):
                    strict.directed(*args, selected)
            with self.assertRaises(job.NeedsReview):
                strict.directed(*args, [0, 2])
            output, review = strict.directed(*args, [0, 2])
            self.assertTrue(output.exists())
            self.assertFalse(review)
            self.assertEqual([c.args[1] for c in synth.call_args_list], ['First.'] + [expected] * 3)

    def test_strict_warning_requires_every_group_member_and_its_own_transcript(self):
        paragraph = document.Block('p', 'proof', 'page 1', 'This paragraph has several sentences. ' * 15)
        a = document.Block('a', 'equation', 'page 2', 'Unknown.', warning='Unstructured notation')
        b = replace(a, id='b', separator=' ')
        blocks = paragraph, a, b
        chapter = job.Chapter('Proof', document.chapter_text(blocks), blocks)
        strict = replace(self.book, chapters=(chapter,), unattended=True, approved_warnings=frozenset({'a'}))
        args = self.root, Event(), lambda _: None
        warning = math_speech.warning_text(a)
        with patch.object(job, 'speech', side_effect=speak) as synth, patch.object(audio, 'transcribe') as hear:
            with self.assertRaises(job.NeedsReview):
                strict.block_takes(*args)
            synth.assert_not_called()
            strict = replace(strict, approved_warnings=frozenset({'a', 'b'}))
            hear.side_effect = [*job.split_text(paragraph.text, 400), RuntimeError('offline')]
            with self.assertRaises(job.UncheckedTake):
                strict.block_takes(*args)
            hear.side_effect = [warning]
            tracks = strict.block_takes(*args)
            takes = tracks[0][1]
            self.assertEqual([t.blocks for t in takes], [(paragraph,), (paragraph,), (a, b)])
            self.assertFalse(takes[-1].verified)
            self.assertEqual(synth.call_count, 3)
            original = job.narrate_text
            def drop_second(*args, **kwargs):
                yield next(original(*args, **kwargs))
            with patch.object(job, 'narrate_text', side_effect=drop_second), self.assertRaises(job.NeedsReview):
                strict.block_takes(*args)

    def test_retry_unchecked_without_synthesis(self):
        take = job.Take('First.', VOICE, 1, 1, 0, False)
        with patch.object(job, 'speech', side_effect=speak) as synth, \
             patch.object(audio, 'transcribe', side_effect=[RuntimeError(), 'First.']) as check:
            path, reason = job.checked_take(self.root, take, Event())
            self.assertIn('Unchecked', reason)
            for _ in range(2):
                self.assertEqual(job.checked_take(self.root, take, Event()), (path, ''))
            self.assertEqual(check.call_count, 2)
            synth.assert_called_once()

    def test_preflight(self):
        with patch.object(audio, 'request', return_value=json.dumps({'models': MODELS})), \
             patch.object(director, 'ollama', return_value={'models': [{'name': director.MODEL}]}) as ollama:
            args = self.root, self.chapters, ['eng'], True
            self.assertEqual(job.preflight(*args, [PROFILE]), [PROFILE])
            for profile in (dict(PROFILE, language='fr'), dict(PROFILE, default_model_size='0.6B'),
                            dict(PROFILE, sample_count=0), dict(PROFILE, default_engine='missing')):
                with self.assertRaises(ValueError):
                    job.preflight(*args, [profile])
            with self.assertRaises(ValueError):
                job.preflight(self.root, self.chapters, ['deu'], False, [PROFILE])
            with patch('shutil.disk_usage', return_value=SimpleNamespace(free=1)):
                with self.assertRaises(ValueError):
                    job.preflight(*args, [PROFILE])
            ollama.side_effect = ConnectionRefusedError()
            with self.assertRaises(ValueError):
                job.preflight(*args, [PROFILE])
            with patch.object(audio, 'request', return_value=json.dumps({'models': MODELS[:1]})):
                with self.assertRaises(ValueError):
                    job.preflight(*args, [PROFILE])
                with self.assertRaises(ValueError):
                    job.preflight(self.root, self.chapters, ['en'], False, [PROFILE], unattended=True)
                self.assertEqual(job.preflight(self.root, self.chapters, ['en'], False, [PROFILE]), [PROFILE])

    def test_resume_after_service_failure(self):
        stop = Event()
        args = self.root, None, stop, print, {}, [0, 1]
        plan = director.NarrationPlan(overrides={'Tom': 'aha'})
        path = self.book.plan_directory(self.root) / 'plan.json'
        plan.save(path)
        with patch.object(director, 'ollama', side_effect=ConnectionRefusedError()), \
             patch.object(job, 'speech') as synth:
            with self.assertRaises(ValueError):
                self.book.directed(*args, require_complete=True)
            synth.assert_not_called()
        def restored(route, body=None):
            if route == '/api/ps':
                return {'models': [{'name': director.MODEL}]}
            context = json.loads(body['messages'][1]['content'])
            result = {'characters': []}
            if 'passages' in context:
                result = dict(continuity='', cues=[dict(id=p[0], speaker='narrator', mood='neutral', intensity=0,
                                                       pace='normal', pause=0, uncertain=True)
                                                  for p in context['passages']])
            return {'message': {'content': json.dumps(result)}}

        spoken = []

        def interrupt(voice, text, output):
            speak(voice, text, output)
            spoken.append(text)
            if len(spoken) == 1:
                stop.set()

        with patch.object(director, 'ollama', side_effect=restored), \
             patch.object(job, 'speech', side_effect=interrupt), \
             patch.object(audio, 'transcribe', side_effect=lambda _: spoken[-1]):
            self.assertIsNone(self.book.directed(*args, require_complete=True))
            stop.clear()
            output, issues = self.book.directed(*args, require_complete=True)
            self.assertTrue(output.exists())
            self.assertEqual(len(issues), 2)
            self.assertEqual(spoken, ['First.', 'Second.'])
            self.assertEqual(self.book.direct(self.root, stop, print).overrides, {'Tom': 'aha'})

    def test_technical_preview_checks_only_cursor_block(self):
        equation = document.Block('eq', 'equation', 'page 7', 'x<2', tex='x<2')
        blocks = (document.Block('intro', 'paragraph', 'page 6', 'Consider 𝑥. ' * 50 + 'Last sentence.'), equation,
                  document.Block('gap', 'warning', 'page 8', 'Warning. Page 8 is unreadable.',
                                 warning='No readable text.'))
        chapter = job.Chapter('Math', document.chapter_text(blocks), blocks)
        gui = QWidget()
        gui.current_db = SimpleNamespace(new_api=SimpleNamespace(field_for=lambda *args: ['eng']))
        gui.job_manager = SimpleNamespace(run_threaded_job=lambda task: task.start_work())
        script = math_speech.render(equation).text
        warning = math_speech.warning_text(equation)
        with patch.object(action, 'JSONConfig', return_value={}), \
             patch.object(action, 'cache_dir', return_value=str(self.root)), \
             patch.object(action, 'prepare', return_value=(self.book.source, (self.chapters[0], chapter), [8], None)), \
             patch.object(action, 'profiles', return_value=[PROFILE]), \
             patch.object(audio, 'request', return_value=json.dumps({'models': MODELS})), \
             patch.object(action, 'speech') as raw, patch.object(job, 'speech', side_effect=speak) as synth, \
             patch.object(audio, 'transcribe', side_effect=[RuntimeError(), warning, script]), \
             patch.object(action.Review, 'listen') as listen:
            dialog = action.Review(gui, 1, auto_start=True)
            app.processEvents()
            self.assertIn('pages: 8', dialog.warning.text())
            self.assertIn('announces a warning', dialog.warning.text())
            self.assertIn('blank pages are silent', dialog.warning.text())
            synth.assert_not_called()
            dialog.list.setCurrentRow(1)
            self.assertTrue(dialog.text.find('Equation'))
            dialog.preview.click()
            app.processEvents()
            self.assertEqual([c.args[1] for c in synth.call_args_list], [script, warning])
            listen.assert_called_once()
            rejected = listen.call_args.args[0]
            dialog.directed.click()
            dialog.preview.click()
            app.processEvents()
            self.assertEqual(listen.call_count, 2, dialog.status.text())
            self.assertNotEqual(listen.call_args.args[0], rejected)
            expected = list(job.split_text(blocks[0].text, 400))[-1]
            with patch.object(audio, 'transcribe', return_value=expected):
                dialog.text.moveCursor(dialog.text.textCursor().MoveOperation.Start)
                self.assertTrue(dialog.text.find('Last sentence.'))
                dialog.preview.click()
                app.processEvents()
                self.assertEqual(synth.call_args.args[1], expected)
                self.assertEqual(listen.call_count, 3)
            raw.assert_not_called()
            dialog.reject()

    def test_excluding_a_scan_restores_directed_fiction(self):
        from qt.core import Qt
        scan = document.Block('scan', 'warning', 'page 1', 'Warning.', warning='Image-only section')
        chapters = (job.Chapter('Scan', 'Warning.', (scan,)), *self.chapters)
        gui = QWidget()
        gui.current_db = SimpleNamespace(new_api=SimpleNamespace(field_for=lambda *args: ['en']))
        gui.job_manager = SimpleNamespace(run_threaded_job=lambda task: task.start_work())
        with patch.object(action, 'JSONConfig', return_value={'directed': True}), \
             patch.object(action, 'prepare', return_value=(self.book.source, chapters, [], None)), \
             patch.object(action, 'profiles', return_value=[PROFILE]), \
             patch.object(action, 'preflight', return_value=[PROFILE]), \
             patch.object(job.BookJob, 'editions') as technical, \
             patch.object(job.BookJob, 'directed', autospec=True, return_value=None) as directed:
            dialog = action.Review(gui, 1, auto_start=True)
            app.processEvents()
            technical.assert_not_called()
            directed.assert_not_called()
            self.assertTrue(dialog.technical)
            self.assertIn('Review:', dialog.list.item(0).text())
            dialog.list.item(0).setCheckState(Qt.CheckState.Unchecked)
            self.assertFalse(dialog.technical)
            dialog.list.setCurrentRow(2)
            dialog.preview.click()
            app.processEvents()
            self.assertEqual(directed.call_args.args[0].chapters, self.chapters)
            self.assertEqual(directed.call_args.args[-2:], ([1], '2.1'))
            dialog.reject()

    def test_one_click_attaches_and_respects_saved_profile(self):
        db = LibraryDatabase(str(self.root / 'library')).new_api
        self.addCleanup(db.close)
        source = self.root / 'source.txt'
        source.write_text('First.')
        ids, _ = db.add_books([(Metadata('Test', ['Author']), {'TXT': str(source)})])
        book_id = ids[0]
        record = job.Source(db.library_id, book_id, db.field_for('uuid', book_id), job.fingerprint(source),
                            'Test', 'Author', format='TXT')
        gui = QWidget()
        gui.current_db = SimpleNamespace(new_api=db)
        gui.library_view = SimpleNamespace(model=lambda: SimpleNamespace(refresh_ids=lambda ids: None),
                                           get_selected_ids=lambda: [book_id])
        gui.current_view = lambda: gui.library_view
        gui.job_manager = SimpleNamespace(run_threaded_job=lambda job: job.start_work())
        gui.statusBar = lambda: SimpleNamespace(showMessage=lambda *args: None)
        gui.keyboard = SimpleNamespace(register_shortcut=lambda *args, **kwargs: None)
        plugin = action.SendToVoicebox(gui, '')
        plugin.interface_action_base_plugin = SimpleNamespace(name=action.NAME)
        plugin.do_genesis()
        prefs = {'directed': True}
        with patch.object(action, 'JSONConfig', return_value=prefs), \
             patch.object(action, 'cache_dir', return_value=str(self.root)), \
             patch.object(action, 'prepare', return_value=(record, self.chapters, [], None)), \
             patch.object(action, 'profiles', return_value=[PROFILE, dict(PROFILE, id='saved', name='Other')]), \
             patch.object(audio, 'request', return_value=json.dumps({'models': MODELS})), \
             patch.object(job, 'speech', side_effect=speak) as synth, patch.object(action, 'info_dialog'):
            plugin.qaction.menu().actions()[-1].trigger()
            app.processEvents()
            self.assertTrue(plugin.review.isVisible())
            self.assertTrue(plugin.review.directed.isChecked())
            plugin.review.directed.click()
            plugin.review.voice.setCurrentIndex(1)
            plugin.review.save.click()
            self.assertEqual(prefs, {'profile': 'saved', 'directed': False})
            synth.assert_not_called()
            plugin.qaction.trigger()
            for _ in range(5):
                app.processEvents()
            self.assertIn('M4B', db.formats(book_id), plugin.review.status.text())
            self.assertEqual([call.args[0].profile for call in synth.call_args_list], ['saved', 'saved'])
            self.assertEqual(db.format(book_id, 'TXT'), source.read_bytes())
            with self.assertRaises(ValueError):
                job.BookJob(record, VOICE, self.chapters).attach(db, source)


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Workflow)
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
