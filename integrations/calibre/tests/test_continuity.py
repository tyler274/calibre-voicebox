"""Run with calibre-debug -e tests/test_continuity.py. No plugin, model or audio service."""
import json
import os
import shutil
import sys
import tempfile
import unittest
import wave
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

package = ModuleType('_continuity_test')
package.__path__ = [str(Path(__file__).resolve().parents[1])]
sys.modules[package.__name__] = package
from _continuity_test import director, job


def novel():
    yield job.Chapter('Departure', '“Listen,” said Niamh O’Brien. “I’ll return.”')
    for n in range(2, 32):
        yield job.Chapter(str(n), ('The lamps burned until morning. ' * 90) + '\n“Still waiting,” said Will.')
    yield job.Chapter('Return', '“Listen, ' + 'the night was quiet. ' * 270 +
                      'he said, ‘I heard “Wait!” twice.’” said Captain O’Brien.\n“Welcome!” said Will.')


class Continuity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'plan.json'
        self.stop = Event()
        self.calls = []
        self.failure = None
        self.cancel = None
        self.chapters = list(novel())
        self.parts = list(director.passages(self.chapters))
        self.initial = director.NarrationPlan(overrides={'Niamh O’Brien': 'captain'},
                                               pronunciations={'Niamh': 'Neev', 'Will': 'Will'})
        self.initial.save(self.path)

    def model(self, route, body=None):
        if route == '/api/ps':
            return {'models': [{'name': director.MODEL}]}
        self.assertEqual(route, '/api/chat')
        context = json.loads(body['messages'][1]['content'])
        if 'excerpt' in context:
            excerpt = ' '.join(context['excerpt'])
            characters = []
            if 'Niamh' in excerpt:
                characters.append(dict(id='Niamh O’Brien', aliases=['Niamh'], baseline='low'))
            if 'Still waiting' in excerpt:
                characters.append(dict(id='Will', aliases=[], baseline='brisk'))
            if 'Captain' in excerpt:
                self.assertIn('Niamh O’Brien', context['known'])
                characters.append(dict(id="NIAMH  O'BRIEN", aliases=['Captain O’Brien'], baseline='bright'))
            result = dict(characters=characters)
            self.calls.append('cast')
        else:
            key = context['passages'][0][0]
            self.calls.append(key)
            if self.failure == key:
                raise ConnectionRefusedError
            if self.cancel == key:
                self.stop.set()
            cues = []
            for pid, kind, text in context['passages']:
                speaker = 'narrator'
                if kind == 'dialogue':
                    # Deliberately switch to Will mid-quotation, including after a batch split.
                    speaker = "captain o'brien" if text.startswith('“Listen') else 'Will'
                    if text.startswith('“I’ll'):
                        speaker = 'Niamh'
                cues.append(dict(id=pid, speaker=speaker, mood='neutral', intensity=0,
                                 pace='normal', pause=0, uncertain=False))
            result = dict(cues=cues, continuity=key)
        return {'message': {'content': json.dumps(result)}}

    def analyze(self):
        with patch.object(director, 'ollama', self.model):
            return director.analyze(self.parts, self.path, self.stop, lambda _: None)

    def test_long_return_and_override(self):
        plan = self.analyze()
        self.assertEqual(plan.cast['Niamh O’Brien'], dict(aliases=['Captain O’Brien', 'Niamh'], baseline='low'))
        self.assertEqual(set(plan.cast), {'Niamh O’Brien', 'Will'})
        self.assertEqual(set(plan.cues), {p.id for p in self.parts})
        final = [p for p in self.parts if p.scene == '32.1']
        self.assertGreater(len(list(director.batches(final))), 1)
        narrator, captain = object(), object()
        takes = list(job.takes(final, self.chapters[-1].text, plan, narrator, {'captain': captain}))
        self.assertTrue(all(t.voice is captain for t in takes[:-3]))
        self.assertTrue(all(t.voice is narrator for t in takes[-3:]))
        self.assertEqual(' '.join(t.text for t in takes), self.chapters[-1].text.replace('\n', ' '))
        with self.assertRaisesRegex(ValueError, 'Niamh'):
            list(job.takes(final, self.chapters[-1].text, plan, narrator, {}))
        self.calls.clear()
        self.assertEqual(self.analyze(), plan)
        self.assertEqual(self.calls, [])

    def test_recover_mid_turn_and_stale_cache(self):
        expected = self.analyze()
        groups = list(director.batches(self.parts))
        self.initial.save(self.path)
        self.cancel = groups[-2][0].id
        self.assertIsNone(self.analyze())
        self.stop.clear()
        self.cancel = None
        self.failure = groups[-1][0].id
        self.assertTrue(self.analyze().cues[self.failure]['uncertain'])
        self.failure = None
        self.calls.clear()
        self.assertEqual(self.analyze(), expected)
        self.assertEqual(self.calls, [groups[-1][0].id])
        stale = dict(expected.cues)
        stale['obsolete'] = stale.pop(self.parts[0].id)
        replace(expected, cues=stale).save(self.path)
        self.assertEqual(self.analyze(), expected)
        replace(expected, unresolved=['legacy']).save(self.path)
        self.assertEqual(self.analyze(), expected)

    def test_nested_quotes_and_technical_bypass(self):
        for quoted in ('“She whispered ‘I can’t say “Go!” now.’”', '‘He said “Don’t.”’',
                       '"She said ‘Stay.’"', "'He didn't go.'", "“'Tis late.”"):
            text = f'{quoted} said Will. “Really?”'
            chapter = job.Chapter('Test', text)
            parts = list(director.passages([chapter]))
            self.assertEqual([p.text for p in parts], [quoted, 'said Will.', '“Really?”'])
            self.assertEqual([p.kind for p in parts], ['dialogue', 'attribution', 'dialogue'])
            for p in parts:
                self.assertEqual(text[p.start:p.start+len(p.text)], p.text)
            block = SimpleNamespace(kind='proof', warning='')
            technical = list(director.passages([replace(chapter, blocks=(block,))]))
            self.assertEqual([(p.kind, p.text) for p in technical], [('narration', text)])

    def test_ambiguous_alias_does_not_steal_override(self):
        cast = {key: dict(aliases=[], baseline='low') for key in ('Niamh', 'Will')}
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            director.merge_cast(cast, dict(characters=[dict(id='NIAMH', aliases=[' Will '], baseline='low')]))
        self.assertEqual(cast['Niamh']['aliases'], [])

    def test_preview_render_and_transcript_use_only_changed_speech(self):
        root = self.path.parent
        chapter = job.Chapter('Home', 'Niamh said “Wait.”\nNobody moved.\n\n\nNiamh left.')
        book = job.BookJob(job.Source('test', 1, 'uuid', 'hash', 'Home', 'Author'),
                           job.Narrator('voice', 'qwen', 'now'), (chapter,))
        parts = list(director.passages([chapter]))
        cues = {p.id: dict(speaker='narrator', mood='neutral', intensity=0, pause=0,
                           pace='normal', uncertain=False) for p in parts}
        path = book.plan_directory(root) / 'plan.json'
        director.NarrationPlan(cues=cues).save(path)
        spoken = []

        def synth(voice, text, target):
            spoken.append(text)
            with wave.open(str(target), 'wb') as out:
                out.setparams((1, 2, 16000, 0, 'NONE', ''))
                out.writeframes(b'\x01\x00' * 160)

        def render(scene=None):
            result, issues = book.directed(root, None, self.stop, lambda _: None, {}, [0], scene)
            self.assertEqual(result, 'preview.m4b' if scene else 'audiobook.m4b')
            self.assertEqual(issues, [])

        with patch.object(director, 'ollama', side_effect=AssertionError('unexpected analysis')), \
             patch.object(job, 'check_tools'), patch.object(job, 'speech', synth), \
             patch.object(job.audio, 'adjust', lambda src, dst, *args: shutil.copyfile(src, dst)), \
             patch.object(job.audio, 'master'), patch.object(job, 'assemble', lambda *args: args[-1]), \
             patch.object(job.audio, 'transcribe', lambda _: spoken[-1]):
            render()
            self.assertEqual(spoken, ['Niamh said “Wait.”', 'Nobody moved.', 'Niamh left.'])
            spoken.clear()
            book.update_cast(root, {}, pronunciations={'Niamh': 'Neev'})
            book.update_cast(root, {'Will': 'other'})
            with self.assertRaises(ValueError):
                book.update_cast(root, {}, pronunciations={'Niamh': '<invalid>'})
            plan = book.direct(root, self.stop, lambda _: None)
            self.assertEqual(plan.overrides, {'Will': 'other'})
            takes = list(job.takes(parts, chapter.text, plan, book.narrator, {}))
            self.assertEqual([chapter.text[t.source_start:t.source_end] for t in takes],
                             ['Niamh said “Wait.”', 'Nobody moved.', 'Niamh left.'])
            render('1.1')
            self.assertEqual(spoken, ['Neev said “Wait.”'])
            render()
            self.assertEqual(spoken, ['Neev said “Wait.”', 'Neev left.'])
            spoken.clear()
            book.update_cast(root, {}, pronunciations={})
            render()
            self.assertEqual(spoken, [])

    @unittest.skipUnless(os.environ.get('CALIBRE_CONFIG_DIRECTORY'), 'Use a disposable Calibre config')
    def test_keyboard_pronunciation_editor_without_cast(self):
        from calibre.gui2 import Application
        from qt.core import QComboBox, QDialog, QLabel, QPlainTextEdit
        from _continuity_test import action

        app = Application.instance() or Application([])
        review = QDialog()
        review.source = job.Source('test', 1, 'uuid', 'hash', 'Home', 'Author')
        review.chapters = (job.Chapter('Home', 'Niamh left.'),)
        review.voice = QComboBox()
        review.voice.addItem('Voice', job.Narrator('voice', 'qwen', 'now'))
        review.stop = self.stop
        review.status = QLabel()
        review.submit = lambda label, work, done, **kwargs: done(work())
        book = job.BookJob(review.source, review.voice.currentData(), review.chapters)
        root = self.path.parent / 'voicebox'
        path = book.plan_directory(root) / 'plan.json'
        director.NarrationPlan(cues={'1.1.0': {}}).save(path)
        edits = iter(['Niamh = Neev\nNiamh = Nev', 'Niamh = Neev', ''])

        def edit(dialog):
            field = dialog.findChild(QPlainTextEdit)
            self.assertEqual(field.accessibleName(), 'Book pronunciations')
            self.assertTrue(field.tabChangesFocus())
            field.setPlainText(next(edits))
            return True

        with patch.object(action, 'cache_dir', return_value=str(self.path.parent)), \
             patch.object(action, 'error_dialog') as error, patch.object(QDialog, 'exec', edit), \
             patch.object(director, 'ollama', side_effect=AssertionError('unexpected analysis')):
            action.Review.edit_cast(review)
            error.assert_called_once()
            self.assertEqual(json.loads(path.read_text())['pronunciations'], {'Niamh': 'Neev'})
            action.Review.edit_cast(review)
            self.assertEqual(json.loads(path.read_text())['pronunciations'], {})
        app.processEvents()

    def test_reviewed_pronunciations_are_local_and_nonrecursive(self):
        plan = self.analyze()
        for text, expected in [('Niamh will visit Niamhville.', 'Neev will visit Niamhville.'),
                               ('Niamh’s coat belongs to Niamh.', 'Neev’s coat belongs to Neev.')]:
            self.assertEqual(plan.spoken_text(text), expected)
            self.assertEqual(director.NarrationPlan().spoken_text(text), text)
        plan.pronunciations.update({'Niamh Rose': 'Neev Roze', 'Neev': 'Never'})
        self.assertEqual(plan.spoken_text('Niamh Rose and Niamh'), 'Neev Roze and Neev')
        plan.pronunciations['Niamh'] = '<audio>'
        with self.assertRaises(ValueError):
            plan.spoken_text('Niamh')


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Continuity)
    if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
        raise SystemExit(1)
