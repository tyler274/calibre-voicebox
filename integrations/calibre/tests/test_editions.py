"""Offline installed-ZIP integration. Use a disposable CALIBRE_CONFIG_DIRECTORY."""
import io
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
from zipfile import ZipFile

from calibre.customize.zipplugin import loader
from calibre.db.legacy import LibraryDatabase
from calibre.ebooks.metadata.book.base import Metadata
from calibre.gui2 import Application
from qt.core import QCheckBox, QComboBox, QPlainTextEdit, QTimer, QWidget

app = Application([])
loader.load(str(Path(os.environ['CALIBRE_CONFIG_DIRECTORY']) / 'plugins' / 'Send to Voicebox.zip'))
from calibre_plugins.voicebox import action, audio, book, delivery, director, document, job, readalong, study


class Editions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = db = LibraryDatabase(str(self.root / 'library')).new_api
        self.addCleanup(db.close)
        self.id = db.create_book_entry(Metadata('Equality', ['Example']))
        html = b'<html><body><p>Consider the equality.</p><p>\\(x=y\\)</p><p>This concludes the argument.</p></body></html>'
        db.add_format(self.id, 'HTML', io.BytesIO(html), run_hooks=False)
        source, chapters, _, _ = book.prepare(db, self.id)
        self.job = job.BookJob(source, job.Narrator('aha', 'qwen', 'now'), tuple(chapters))
        self.eq = next(b for ch in chapters for b in ch.blocks if b.kind == 'equation')
        self.spoken = []
        self.stop = Event()

        def speak(voice, text, path):
            self.spoken.append(text)
            with wave.open(str(path), 'wb') as wav:
                wav.setparams((1, 2, 24000, 0, 'NONE', ''))
                wav.writeframes((b'\x00\x20' * 20 + b'\x00\xe0' * 20) * (300 + len(text)))

        def ask(task, context, schema, parse, **kwargs):
            if task == study.REVIEW:
                return parse({'supported': True})
            return parse(dict(anchors=[context['target']], uncertain=False,
                              text='Here the two sides are equal.'))

        self.enterContext(patch.object(job, 'speech', side_effect=speak))
        self.enterContext(patch.object(audio, 'transcribe', side_effect=lambda _: self.spoken[-1]))
        self.enterContext(patch.object(director, 'ask', side_effect=ask))

    def render(self, **kwargs):
        return self.job.editions(self.db, self.root, None, self.stop, lambda _: None, **kwargs)

    def outputs(self):
        return delivery.outputs(self.db, self.id)

    def reopen(self):
        self.db.close()
        self.db = LibraryDatabase(str(self.root / 'library')).new_api
        self.addCleanup(self.db.close)
        source, chapters, _, _ = book.prepare(self.db, self.id)
        self.job = job.BookJob(source, self.job.narrator, tuple(chapters))

    def test_same_uuid_epub_replaced_before_publication(self):
        def put(text):
            path = self.root / 'paper.epub'
            with ZipFile(path, 'w') as epub:
                epub.writestr('mimetype', 'application/epub+zip')
                epub.writestr('META-INF/container.xml', '''<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">
                    <rootfiles><rootfile full-path="book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>''')
                epub.writestr('book.opf', '''<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
                    <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">urn:test</dc:identifier>
                    <dc:title>Equality</dc:title><dc:language>en</dc:language></metadata>
                    <manifest><item id="a" href="book.xhtml" media-type="application/xhtml+xml"/></manifest>
                    <spine><itemref idref="a"/></spine></package>''')
                epub.writestr('book.xhtml', f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Equality</title></head><body><p>{text}</p></body></html>')
            self.db.add_format(self.id, 'EPUB', str(path), run_hooks=False)

        put('The sides are equal.')
        source, chapters, _, _ = book.prepare(self.db, self.id)
        self.assertEqual(readalong.identify(self.db, self.id), (source, 'EPUB'))
        self.assertEqual(source.format, 'EPUB')
        self.job = replace(self.job, source=source, chapters=tuple(chapters))
        path = self.root / 'faithful.m4b'
        path.write_bytes(b'original')
        self.job.attach(self.db, path)
        put('The sides are unequal.')
        self.assertEqual(source.uuid, self.db.field_for('uuid', self.id))
        with self.assertRaises(delivery.NeedsReview):
            self.render(repair={'faithful'})
        with self.assertRaises(delivery.NeedsReview):
            self.job.attach(self.db, path)
        self.assertEqual(self.db.format(self.id, 'M4B'), b'original')
        self.assertFalse(self.spoken)

    def test_crash_during_faithful_repair_and_double_reopen(self):
        self.render()
        before = self.outputs()['faithful'].read_bytes()
        with patch.object(self.db, 'add_format', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.render(repair=set(self.outputs()), correction=(self.eq.id, 'x=123'))
        self.assertNotIn('faithful', self.outputs())
        count = len(self.spoken)
        self.reopen()
        with patch.object(self.db, 'add_format', wraps=self.db.add_format) as add:
            self.render()
            add.assert_called_once()
            self.assertFalse(add.call_args.kwargs['replace'])
        result = {k: v.read_bytes() for k, v in self.outputs().items()}
        self.assertNotEqual(before, result['faithful'])
        self.assertIn(b'Correction:</strong> x=123', result['companion'])
        self.assertNotIn(b'not available', result['companion'])
        self.reopen()
        with patch.object(self.db, 'add_format', wraps=self.db.add_format) as add, \
                patch.object(self.db, 'add_extra_files', wraps=self.db.add_extra_files) as extras:
            self.render()
            add.assert_not_called()
            extras.assert_not_called()
        self.assertEqual(len(self.spoken), count)
        self.assertEqual(result, {k: v.read_bytes() for k, v in self.outputs().items()})

    def test_crash_after_copy_retires_previous_ownership(self):
        self.render()
        previous = self.outputs()['faithful'].read_bytes()
        add = self.db.add_format

        def copied(*args, **kwargs):
            add(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(self.db, 'add_format', side_effect=copied), self.assertRaises(KeyboardInterrupt):
            self.render(repair=set(self.outputs()), correction=(self.eq.id, 'x=123'))
        self.reopen()
        with patch.object(self.db, 'add_format', wraps=self.db.add_format) as added:
            self.render()
            added.assert_not_called()
        self.assertNotEqual(previous, self.outputs()['faithful'].read_bytes())
        self.assertIn('Correction:</strong> x=123', self.outputs()['companion'].read_text('utf-8'))
        self.outputs()['faithful'].write_bytes(previous)
        self.reopen()
        self.assertNotIn('faithful', delivery.repairable(self.db, self.job.source))

    def test_failed_study_repair_after_faithful_then_restart(self):
        self.render()
        before = self.outputs()['study'].read_bytes()
        rename = self.db.rename_extra_files

        def unavailable(book_id, mapping, **kwargs):
            if delivery.EXTRAS['study'] in mapping.values():
                raise OSError('study unavailable')
            return rename(book_id, mapping, **kwargs)

        with patch.object(self.db, 'rename_extra_files', side_effect=unavailable):
            message = self.render(repair=set(self.outputs()), correction=(self.eq.id, 'x=123'))
            self.assertIn('study unavailable', message)
        self.assertEqual(self.outputs()['study'].read_bytes(), before)
        self.assertIn('Study: not available', self.outputs()['companion'].read_text('utf-8'))
        count = len(self.spoken)
        self.reopen()
        with patch.object(self.db, 'add_format', wraps=self.db.add_format) as add:
            self.render()
            add.assert_not_called()
        self.reopen()
        self.render()
        self.assertEqual(len(self.spoken), count)
        self.assertNotEqual(self.outputs()['study'].read_bytes(), before)
        companion = self.outputs()['companion'].read_text('utf-8')
        self.assertIn('Correction:</strong> x=123', companion)
        self.assertNotIn('not available', companion)

    def test_second_crash_before_companion_refresh(self):
        with patch.object(study, 'plan', side_effect=RuntimeError('offline')):
            self.render()
        self.reopen()
        rename = self.db.rename_extra_files

        def interrupt(book_id, mapping, **kwargs):
            if delivery.EXTRAS['companion'] in mapping.values():
                raise KeyboardInterrupt
            return rename(book_id, mapping, **kwargs)

        with patch.object(self.db, 'rename_extra_files', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.render()
        self.assertIn('Study: not available', self.outputs()['companion'].read_text('utf-8'))
        count = len(self.spoken)
        self.reopen()
        with patch.object(self.db, 'add_format', wraps=self.db.add_format) as add, \
                patch.object(self.db, 'add_extra_files', wraps=self.db.add_extra_files) as extras:
            self.render()
            add.assert_not_called()
            extras.assert_called_once()
        self.assertEqual(len(self.spoken), count)
        self.assertNotIn('not available', self.outputs()['companion'].read_text('utf-8'))

    def test_pending_approval_is_not_transferable(self):
        self.render()
        with patch.object(study, 'plan', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.render(repair=set(self.outputs()), correction=(self.eq.id, 'x=123'))
        self.reopen()
        approved = self.job
        self.job = replace(approved, narrator=replace(approved.narrator, revision='new'))
        with self.assertRaises(delivery.NeedsReview):
            self.render()
        self.job = replace(approved, chapters=(replace(approved.chapters[0], title='other'),))
        with self.assertRaises(delivery.NeedsReview):
            self.render()
        self.job = approved
        self.outputs()['companion'].write_bytes(b'my edits')
        original = {k: v.read_bytes() for k, v in self.outputs().items()}
        for _ in range(2):
            self.reopen()
            with self.assertRaises(delivery.NeedsReview):
                self.render()
        self.assertEqual(original, {k: v.read_bytes() for k, v in self.outputs().items()})

    def test_corrections_survive_disposable_cache_loss(self):
        self.render()
        self.render(repair=set(self.outputs()), correction=(self.eq.id, 'x=123'))
        self.reopen()
        with tempfile.TemporaryDirectory() as clean:
            self.job.editions(self.db, Path(clean), None, self.stop, lambda _: None, repair={'companion'})
        self.assertIn('Correction:</strong> x=123', self.outputs()['companion'].read_text('utf-8'))

    def test_one_click_and_keyboard_repair(self):
        gui = QWidget()
        gui.current_db = SimpleNamespace(new_api=self.db)
        gui.library_view = SimpleNamespace(model=lambda: SimpleNamespace(refresh_ids=lambda ids: None),
                                           get_selected_ids=lambda: [self.id])
        gui.current_view = lambda: gui.library_view
        gui.job_manager = SimpleNamespace(run_threaded_job=lambda task: task.start_work())
        gui.keyboard = SimpleNamespace(register_shortcut=lambda *args, **kwargs: None)
        plugin = action.SendToVoicebox(gui, '')
        plugin.interface_action_base_plugin = SimpleNamespace(name=action.NAME)
        plugin.do_genesis()
        self.enterContext(patch.object(action, 'JSONConfig', return_value={'directed': True}))
        self.enterContext(patch.object(action, 'cache_dir', return_value=str(self.root)))
        profile = dict(name='Aha', id='aha', default_engine='qwen', updated_at='now')
        self.enterContext(patch.object(action, 'profiles', return_value=[profile]))
        models = [dict(model_name='qwen', engine='qwen', downloaded=True),
                  dict(model_name='whisper-base', downloaded=True)]
        self.enterContext(patch.object(audio, 'request', return_value=json.dumps({'models': models})))
        plugin.qaction.trigger()
        for _ in range(5):
            app.processEvents()
        dialog = plugin.review
        paths = self.outputs()
        self.assertEqual(set(paths), {'faithful', 'study', 'companion'}, dialog.status.text())
        self.assertNotEqual(paths['faithful'].read_bytes(), paths['study'].read_bytes())
        html = paths['companion'].read_text('utf-8')
        self.assertNotIn('not available', html)
        self.assertIn('Return to the source.', html)
        self.assertEqual(len(self.spoken), 4, self.spoken)
        with patch.object(action, 'QDesktopServices') as player:
            for item in plugin.qaction.menu().actions():
                if 'study edition' in item.text() or 'companion' in item.text():
                    item.trigger()
            self.assertEqual({c.args[0].toLocalFile() for c in player.openUrl.call_args_list},
                             {str(paths['study']), str(paths['companion'])})

        def correct():
            modal = app.activeModalWidget()
            for box in modal.findChildren(QCheckBox):
                box.setChecked(True)
            combo = modal.findChild(QComboBox)
            combo.setCurrentIndex(next(i for i in range(1, combo.count()) if combo.itemData(i).id == self.eq.id))
            modal.findChild(QPlainTextEdit).setPlainText('x=z')
            modal.accept()

        dialog.repair.click()
        QTimer.singleShot(5, correct)
        for _ in range(5):
            app.processEvents()
        self.assertIn('Correction:</strong> x=z', paths['companion'].read_text('utf-8'), dialog.status.text())
        self.assertEqual(len(self.spoken), 5, self.spoken)
        dialog.reject()

    def test_offline_then_recover_only_missing_audio(self):
        with patch.object(study, 'plan', side_effect=RuntimeError('offline')):
            self.assertIn('offline', self.render())
        before = self.outputs()
        self.assertEqual(set(before), {'faithful', 'companion'})
        original = before['faithful'].read_bytes()
        self.assertIn('Study: not available', before['companion'].read_text('utf-8'))
        count = len(self.spoken)
        with patch.object(self.db, 'add_format', side_effect=AssertionError('duplicate')):
            self.render()
            self.render()
        self.assertEqual(len(self.spoken), count + 1)
        self.assertIn('study', self.outputs())
        self.assertEqual(original, before['faithful'].read_bytes())
        self.assertNotIn('not available', before['companion'].read_text('utf-8'))
        before['faithful'].write_bytes(b'other')
        with self.assertRaises(ValueError):
            self.render(repair={'faithful'}, correction=(self.eq.id, 'x=z'))
        self.assertEqual(before['faithful'].read_bytes(), b'other')

    def test_unrelated_audio_and_bad_commentary(self):
        self.db.add_format(self.id, 'M4B', io.BytesIO(b'other'), run_hooks=False)
        def heard(_):
            return self.spoken[-1].replace('Study commentary.', '')
        with patch.object(audio, 'transcribe', side_effect=heard):
            self.render()
        self.assertEqual(self.db.format(self.id, 'M4B'), b'other')
        self.assertNotIn('study', self.outputs())
        self.assertIn('Faithful: not available', self.outputs()['companion'].read_text('utf-8'))

    def test_cancel_after_faithful(self):
        def cancel(*args):
            self.stop.set()
        with patch.object(study, 'plan', side_effect=cancel):
            self.render()
        self.assertEqual(set(self.outputs()), {'faithful'})
        self.stop.clear()
        self.render()
        self.assertEqual(len(self.outputs()), 3)

    def test_unverified_chunks_and_grouped_warnings_never_explained(self):
        proof = document.Block('proof', 'proof', 'page 2', 'Proof. ' + 'One step. ' * 60)
        a = document.Block('a', 'equation', 'page 3', 'A', warning='Unreadable')
        b = document.Block('b', 'equation', 'page 3', 'B', warning='Unreadable', separator=' ')
        chapter = job.Chapter('Proof', document.chapter_text((proof, a, b)), (proof, a, b))
        self.job = job.BookJob(self.job.source, self.job.narrator, (chapter,))
        def heard(_):
            return 'Wrong.' if self.spoken[-1].startswith('Proof.') else self.spoken[-1]
        with patch.object(audio, 'transcribe', side_effect=heard), patch.object(study, '_explain') as explain:
            self.render()
            explain.assert_not_called()
        self.assertEqual(set(self.outputs()), {'faithful', 'companion'})
        self.assertEqual(self.spoken.count(job.math_speech.warning_text(a)), 1)


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Editions)
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
