"""Installed ZIP, isolated Calibre configuration, real database and Qt decoder."""
import io
import json
import os
import shutil
import tempfile
import unittest
import wave
from pathlib import Path
from threading import Event, Thread, get_ident
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from calibre.customize.zipplugin import loader
from calibre.db.legacy import LibraryDatabase
from calibre.ebooks.metadata.book.base import Metadata
from calibre.gui2 import Application
from qt.core import QTimer, QWidget

app = Application([])
plugin_path = Path(os.environ['CALIBRE_CONFIG_DIRECTORY']) / 'plugins' / 'Send to Voicebox.zip'
with ZipFile(plugin_path) as plugin_zip:
    assert 'fictionary_ui.py' in plugin_zip.namelist()
loader.load(str(plugin_path))
from calibre_plugins.voicebox import action, audio, delivery, director, document, job, performance, readalong


class ReaderIntegration(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp) / 'voicebox'
        self.db = db = LibraryDatabase(str(Path(tmp) / 'library')).new_api
        self.addCleanup(db.close)
        self.id = db.create_book_entry(Metadata('Example', ['Author']))
        db.add_format(self.id, 'TXT', io.BytesIO(b'Mara arrived.\n\nMara left.'), run_hooks=False)
        self.source, self.fmt = readalong.identify(db, self.id)
        self.voice = job.Narrator('aha', 'qwen', 'now')
        self.book = job.BookJob(self.source, self.voice, (job.Chapter('One', 'Mara arrived.'),
                                                          job.Chapter('Two', 'Mara left.')))
        self.args = self.root, None, Event(), lambda _: None
        self.spoken = []

        def speak(voice, text, path):
            self.spoken.append(text)
            with wave.open(str(path), 'wb') as wav:
                wav.setparams((1, 2, 24000, 0, 'NONE', ''))
                wav.writeframes(b'\x00\x20\x00\xe0' * 12000)

        self.enterContext(patch.object(job, 'speech', side_effect=speak))
        self.enterContext(patch.object(audio, 'transcribe', side_effect=lambda _: self.spoken[-1]))
        self.enterContext(patch.object(action, 'cache_dir', return_value=tmp))
        self.errors = self.enterContext(patch.object(action, 'error_dialog'))
        self.gui = gui = QWidget()
        self.addCleanup(gui.close)
        gui.current_db = SimpleNamespace(new_api=db)
        gui.library_view = SimpleNamespace(get_selected_ids=lambda: [self.id])
        gui.current_view = lambda: gui.library_view
        self.tasks = []
        gui.job_manager = SimpleNamespace(run_threaded_job=self.tasks.append)
        gui.keyboard = SimpleNamespace(register_shortcut=lambda *args, **kwargs: None)
        self.plugin = action.SendToVoicebox(gui, '')
        self.plugin.interface_action_base_plugin = SimpleNamespace(name=action.NAME)
        self.plugin.do_genesis()
        self.menu = {a.text().replace('&', ''): a for a in self.plugin.qaction.menu().actions()}

    def run_worker(self):
        worker = Thread(target=self.tasks.pop().start_work)
        worker.start()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        app.processEvents()

    def timelines(self):
        return readalong.load(self.root, self.source, delivery.outputs(self.db, self.id))

    def test_offline_plain_repair_and_audio_only_export(self):
        with patch.object(readalong, 'save_fiction', side_effect=OSError('index unavailable')):
            self.book.attach(self.db, self.book.render(*self.args))
        self.assertIn('repair timings offline', self.book.timing_issues[0])
        path = delivery.outputs(self.db, self.id)['faithful']
        original = path.read_bytes()
        shutil.rmtree(self.root)
        with patch.object(job, 'speech') as synth, patch.object(audio, 'run') as probe, \
             patch.object(action, 'info_dialog') as report:
            self.menu['Repair read-along timings…'].trigger()
            self.run_worker()
            self.errors.assert_not_called()
            self.assertIn('faithful', report.call_args.args[2])
            self.assertEqual(self.timelines()['faithful'].starts, [0, 1000])
            args = self.root, self.source, 'faithful', path, self.root.parent
            with self.assertRaisesRegex(ValueError, 'Audio only'):
                performance.export(*args)
            folder = performance.export(*args, audio_only=True)
            self.assertEqual([p.name for p in folder.iterdir()], ['recording.m4b'])
            self.assertEqual((folder / 'recording.m4b').read_bytes(), original)
            self.assertEqual(path.read_bytes(), original)
            synth.assert_not_called()
            probe.assert_not_called()

    def test_legacy_progress_migrates_and_survives_disposable_cache(self):
        self.book.attach(self.db, self.book.render(*self.args))
        timeline = self.timelines()['faithful']
        state = readalong._folder(self.root, self.source)
        legacy = readalong._legacy(self.root, self.source)
        legacy.mkdir(parents=True)
        index = f'faithful-{timeline.digest}.json'
        readalong._write(legacy / index, json.loads((state / index).read_text())['index']['rows'])
        (state / index).unlink()
        shutil.rmtree(state / 'recordings')
        mark = timeline.mark('faithful', 1420)
        readalong._write(legacy / 'progress.json', mark)
        self.timelines()
        shutil.rmtree(self.root)
        self.assertEqual(self.timelines()['faithful'].position(json.loads((state / 'progress.json').read_text())), 1420)
        (state / index).unlink()
        with self.assertRaisesRegex(ValueError, 'no retained passage durations'):
            self.timelines()

    def test_corrupt_index_repairs_but_corrupt_evidence_cannot_invent_timings(self):
        self.book.attach(self.db, self.book.render(*self.args))
        timeline = self.timelines()['faithful']
        index = readalong._folder(self.root, self.source) / f'faithful-{timeline.digest}.json'
        truncated = json.loads(index.read_text())
        truncated['index']['rows'].pop()
        readalong._write(index, truncated)
        self.assertEqual(self.timelines()['faithful'].rows, timeline.rows)
        index.unlink()
        evidence = readalong._evidence(self.root, self.source, 'faithful', timeline.digest)
        modified = json.loads(evidence.read_text())
        modified['record']['intervals'][0]['ms'] -= 30
        modified['record']['intervals'][1]['ms'] += 30
        readalong._write(evidence, modified)
        with self.assertRaisesRegex(ValueError, 'Damaged timing evidence'):
            self.timelines()
        self.assertFalse(index.exists())

    def test_directed_repair_and_private_export(self):
        plan = director.NarrationPlan(pronunciations={'Mara': 'Mah rah'})
        for i, p in enumerate(director.passages(self.book.chapters)):
            plan.cues[p.id] = dict(speaker=['Mara', 'Ivo'][i], mood=['joy', 'fear'][i], intensity=2,
                                   pace='normal', pause=0, uncertain=False)
        legacy = self.root / self.book.plan_directory(self.root).name
        legacy.mkdir(parents=True)
        plan.save(legacy / 'plan.json')
        with patch.object(director, 'analyze', return_value=plan), \
             patch.object(readalong, 'save_fiction', side_effect=ValueError('interrupt')):
            output, _ = self.book.directed(*self.args, {}, [0, 1], require_complete=True)
        self.book.attach(self.db, output)
        shutil.rmtree(self.root)
        self.assertEqual(json.loads((self.book.plan_directory(self.root) / 'plan.json').read_text())['pronunciations'],
                         plan.pronunciations)
        with patch.object(job, 'speech') as synth, patch.object(audio, 'run') as probe:
            timeline = self.timelines()['faithful']
            args = self.root, self.source, 'faithful', timeline.path, self.root.parent
            folder = performance.export(*args)
            data = json.loads((folder / 'performance.json').read_text())
            self.assertEqual(data['recordingSha256'], job.fingerprint(folder / 'recording.m4b'))
            self.assertEqual(data['recordingSha256'], timeline.digest)
            self.assertEqual([c['startMs'] for c in data['cues']], timeline.starts)
            self.assertEqual([c['role'] for c in data['cues']], ['r1', 'r2'])
            self.assertEqual([c['mood'] for c in data['cues']], ['joy', 'fear'])
            self.assertEqual(data['cues'][-1]['endMs'], data['durationMs'])
            for text in ['Mara', 'Mah rah', 'Ivo', 'arrived', 'Author', str(self.root)]:
                self.assertNotIn(text, json.dumps(data))
            timeline.path.write_bytes(b'unrelated')
            with self.assertRaisesRegex(ValueError, 'Audio only'):
                performance.export(*args)
            with self.assertRaisesRegex(ValueError, 'No matching'):
                self.timelines()
            synth.assert_not_called()
            probe.assert_not_called()

    def test_different_pronunciation_keeps_original_words(self):
        plan = director.NarrationPlan(pronunciations={'Mara': 'Mah rah'})
        for p in director.passages(self.book.chapters):
            plan.cues[p.id] = dict(speaker='narrator', mood='neutral', intensity=0, pace='normal',
                                   pause=0, uncertain=False)
        plan.save(self.book.plan_directory(self.root) / 'plan.json')
        with patch.object(director, 'analyze', return_value=plan):
            output, _ = self.book.directed(*self.args, {}, [1, 0])
        self.book.attach(self.db, output)
        self.assertEqual(self.spoken, ['Mah rah left.', 'Mah rah arrived.'])
        rows = self.timelines()['faithful'].rows
        self.assertEqual([(r.chapter, r.text) for r in rows], [('Two', 'Mara left.'), ('One', 'Mara arrived.')])
        self.assertGreater(rows[1].start, 1000)

    def test_edition_scripts_and_failed_delivery(self):
        block = document.Block('a', 'proof', 'p1', 'Mara arrived.')
        book = job.BookJob(self.source, self.voice, (job.Chapter('Proof', block.text, (block,)),))
        script = 'Study commentary. Consider the arrival. Return to the source.'
        plan = SimpleNamespace(commentary={'a': script}, issues={})
        with patch.object(job.study, 'plan', return_value=plan):
            book.editions(self.db, *self.args)
            timelines = self.timelines()
            self.assertEqual([p.text for p in timelines['faithful'].rows], [block.text])
            self.assertEqual([p.text for p in timelines['study'].rows], [block.text, script])
            with patch.object(delivery, 'attach', side_effect=ValueError('blocked')), \
                 patch.object(readalong, 'save_edition') as save:
                book.editions(self.db, *self.args, repair={'faithful', 'study'})
                save.assert_not_called()
            self.assertEqual(self.timelines()['study'].rows, timelines['study'].rows)
            for name, timeline in timelines.items():
                (readalong._folder(self.root, self.source) / f'{name}-{timeline.digest}.json').unlink()
            shutil.rmtree(self.root)
            with patch.object(job, 'speech') as synth:
                repaired = self.timelines()
                for name, timeline in repaired.items():
                    self.assertEqual(timeline.rows, timelines[name].rows)
                    folder = performance.export(self.root, self.source, name, timeline.path, self.root.parent)
                    data = json.loads((folder / 'performance.json').read_text())
                    self.assertEqual(data['edition'], name)
                    self.assertEqual(data['recordingSha256'], timeline.digest)
                    self.assertEqual([c['kind'] for c in data['cues']], [p.kind.lower() for p in timeline.rows])
                self.assertEqual(repaired['faithful'].transfer(repaired['study'], repaired['study'].starts[1]), 0)
                synth.assert_not_called()

    def test_identical_audio_cannot_displace_existing_text(self):
        self.book.attach(self.db, self.book.render(*self.args))
        original = self.timelines()['faithful'].rows
        # The fixture synthesizes identical bytes for every line. Even a rejected
        # second render with different text must leave the attached index intact.
        other = job.BookJob(self.source, self.voice, (job.Chapter('One', 'Another.'),
                                                      job.Chapter('Two', 'Selection.')))
        with patch.object(delivery, 'attach', side_effect=ValueError('blocked')):
            with self.assertRaisesRegex(ValueError, 'blocked'):
                other.attach(self.db, other.render(*self.args))
        self.assertEqual(self.timelines()['faithful'].rows, original)

    def test_missing_and_stale_selection(self):
        read = self.menu['Read along…']
        read.trigger()
        self.run_worker()
        self.assertIn('Generate or repair', self.errors.call_args.args[2])
        self.errors.reset_mock()
        self.book.attach(self.db, self.book.render(*self.args))
        with patch.object(readalong, 'open_reader') as opened:
            read.trigger()
            self.gui.library_view.get_selected_ids = lambda: [999]
            self.run_worker()
            self.gui.library_view.get_selected_ids = lambda: [self.id]
            read.trigger()
            self.gui.current_db = SimpleNamespace(new_api=None)
            self.run_worker()
            opened.assert_not_called()
        self.errors.assert_not_called()

    def test_playback_lookup_and_progress(self):
        self.book.attach(self.db, self.book.render(*self.args))
        self.assertEqual(self.timelines()['faithful'].starts, [0, 1000])
        self.menu['Fictionary…'].trigger()
        standalone = self.plugin.fictionary[1]
        self.menu['Fictionary…'].trigger()
        self.assertIs(self.plugin.fictionary[1], standalone)
        standalone.close()
        app.processEvents()
        main = get_ident()
        hashed, opened, failures = [], [], []
        digest = readalong._digest
        make_dialog = readalong.reader_dialog

        def check(path):
            hashed.append(get_ident())
            return digest(path)

        def create(*args):
            opened.append(get_ident())
            d = make_dialog(*args)
            d.output.setMuted(True)
            deadline = monotonic() + 6

            def exercise():
                try:
                    self.assertLess(monotonic(), deadline, d.status.text())
                    if not d.ready:
                        return QTimer.singleShot(20, exercise)
                    if not d.player.isPlaying():
                        d.play.click()
                    if d.ms < 100:
                        return QTimer.singleShot(20, exercise)
                    d.text.selectAll()
                    self.assertFalse(d.player.isPlaying())
                    d.lookup.click()
                    dialog = self.plugin.fictionary[1]
                    self.assertIs(dialog.parent(), d)
                    self.assertEqual(dialog.query.text(), 'Mara arrived.')
                    d.lookup.click()
                    self.assertIs(self.plugin.fictionary[1], dialog)
                    dialog.close()
                    d.seek(1234)
                except Exception as exc:
                    failures.append(exc)
                d.reject()

            QTimer.singleShot(20, exercise)
            return d

        with patch.object(readalong, '_digest', side_effect=check), \
             patch.object(readalong, 'reader_dialog', side_effect=create):
            self.menu['Read along…'].trigger()
            self.run_worker()
        self.errors.assert_not_called()
        if failures:
            raise failures[0]
        self.assertEqual(opened, [main])
        self.assertTrue(hashed and main not in hashed)
        progress = readalong._folder(self.root, self.source) / 'progress.json'
        self.assertEqual(json.loads(progress.read_text())['ms'], 1234)


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ReaderIntegration)
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
