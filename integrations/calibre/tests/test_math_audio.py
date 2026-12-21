"""Run via calibre-debug -e with an isolated plugin installation."""
import os
import tempfile
import unittest
import wave
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

from calibre.customize.zipplugin import loader

loader.load(str(Path(os.environ['CALIBRE_CONFIG_DIRECTORY']) / 'plugins' / 'Send to Voicebox.zip'))
from calibre_plugins.voicebox import audio, director, document, job, math_speech
from calibre_plugins.voicebox.audio import transcribe


def synthesize(voice, text, path):
    with wave.open(str(path), 'wb') as wav:
        wav.setparams((1, 2, 24000, 0, 'NONE', ''))
        wav.writeframes(b'\x00\x20\x00\xe0' * 6000)


class MathAudio(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.stop = Event()
        self.equation = document.Block('e', 'equation', 'page 7', 'x<2', tex='x<2')
        self.script = math_speech.render(self.equation).text
        self.warning = math_speech.warning_text(self.equation)
        self.book = self.make_book(self.equation)
        for module, attr, effect in [(job, 'speech', synthesize), (audio, 'transcribe', None),
                                     (director, 'ollama', AssertionError('Unexpected casting'))]:
            mock = patch.object(module, attr, side_effect=effect)
            setattr(self, attr, mock.start())
            self.addCleanup(mock.stop)

    def make_book(self, *blocks):
        chapter = job.Chapter('Laws', document.chapter_text(blocks), blocks)
        return job.BookJob(job.Source('lib', 1, 'id', 'hash', 'Laws', 'Author'),
                           job.Narrator('aha', 'qwen', 'now'), (chapter,))

    def take(self):
        return self.book.block_takes(self.root, self.stop, print)[0][1][0]

    def test_critical_mutation_retries_even_at_zero_word_error(self):
        self.transcribe.side_effect = [self.script + '−', self.script.replace('less', 'greater'), self.script]
        self.assertEqual(job.score(self.script, self.script + '−'), 0)
        result = self.take()
        self.assertTrue(result.verified)
        self.assertEqual(result.block, self.equation)
        self.assertEqual(self.take(), result)
        self.assertEqual(self.speech.call_count, 3)
        self.assertEqual(self.transcribe.call_count, 3)

    def test_scope_limit_index_and_unit_mutations(self):
        for tex, wrong in [(r'x^2', 'x subscript 2 end subscript'),
                           (r'\frac{a}{\frac{b}{c}}', 'start fraction start fraction a over b end fraction over c end fraction'),
                           (r'\int_0^1 x\,dx', 'integral from 1 to 0 of x d x'),
                           (r'T^{\mu}_{\nu}', 'capital t subscript mu end subscript superscript nu end superscript'),
                           (r'9.8\,\mathrm{m/s^2}', '9.8 meters per second cubed')]:
            with self.subTest(tex=tex):
                block = document.Block('e', 'equation', 'page 7', tex, tex=tex)
                self.book = self.make_book(block)
                expected = math_speech.render(block).text
                self.transcribe.side_effect = [wrong, expected]
                self.speech.reset_mock()
                self.assertTrue(self.take().verified)
                self.assertEqual(self.speech.call_count, 2)

    def test_whisper_rejects_empty_api_response(self):
        wav = self.root / 'take.wav'
        synthesize(None, '', wav)
        with patch.object(audio, 'request', return_value=b'{"text": "  "}'):
            with self.assertRaises(ValueError):
                transcribe(wav)

    def test_mismatched_script_never_synthesized(self):
        with patch.object(math_speech, 'script_matches', return_value=False):
            self.transcribe.return_value = self.warning
            result = self.take()
        self.assertFalse(result.verified)
        self.assertEqual(result.text, self.warning)
        self.assertEqual([call.args[1] for call in self.speech.call_args_list], [self.warning])

    def test_rejected_equation_is_not_in_master(self):
        self.transcribe.side_effect = ['x greater than two'] * 3 + [self.warning]
        result = self.take()
        self.assertFalse(result.verified)
        self.assertIn('page 7', result.text)
        self.assertEqual(result, self.take())
        self.assertEqual(self.speech.call_count, 4)
        with patch.object(audio, 'master', wraps=audio.master) as master:
            output, issues = self.book.directed(self.root, None, self.stop, print, {}, [0], require_complete=True)
            self.assertTrue(output.exists())
            self.assertEqual(master.call_args.args[1], [('Laws', [result.path])])
            self.assertEqual(issues[0][-1], result.path)

    def test_missing_transcript_recovers_without_resynthesis(self):
        self.transcribe.side_effect = ['', RuntimeError(), self.script]
        result = self.take()
        self.assertFalse(result.verified)
        self.assertEqual(result.text, self.warning)
        self.assertTrue(self.take().verified)
        self.assertEqual(self.speech.call_count, 2)

    def test_grouped_warning_keeps_sources_and_repairs_one_member(self):
        a, b, c = [replace(self.equation, id=i, text='unknown', tex='', warning='Unstructured notation',
                           separator=' ') for i in 'abc']
        comma = document.Block('comma', 'paragraph', 'page 7', ',', separator='')
        self.book = self.make_book(a, comma, b, c)
        self.transcribe.side_effect = [self.warning, self.script]
        takes = self.book.block_takes(self.root, self.stop, print)[0][1]
        self.assertEqual(len(takes), 1)
        self.assertEqual(takes[0].blocks, (a, b, c))
        self.assertFalse(takes[0].verified)
        self.speech.assert_called_once()
        with patch.object(audio, 'master', wraps=audio.master) as master:
            self.book.render(self.root, None, self.stop, print)
            self.assertEqual(master.call_args.args[1], [('Laws', [takes[0].path])])
        repaired = replace(self.equation, id='b', separator=' ')
        self.book = self.make_book(a, comma, repaired, c)
        takes = self.book.block_takes(self.root, self.stop, print)[0][1]
        self.assertEqual([t.blocks for t in takes], [(a,), (repaired,), (c,)])
        self.assertEqual([t.verified for t in takes], [False, True, False])
        self.assertEqual(self.speech.call_count, 2)

    def test_dense_warning_run_includes_transcript_failure_and_isolated_preview(self):
        bad = replace(self.equation, tex='', text='unknown', warning='Unstructured notation', separator=' ')
        blocks = [replace(bad, id=str(i)) for i in range(2000)]
        blocks[500] = replace(self.equation, separator=' ')
        self.book = self.make_book(*blocks)
        self.transcribe.side_effect = ['x greater than two'] * 3 + [self.warning]
        takes = self.book.block_takes(self.root, self.stop, print)[0][1]
        self.assertEqual(len(takes), 1)
        self.assertEqual(takes[0].blocks, tuple(blocks))
        self.assertIn('transcript mismatch', takes[0].additional_sources[499][1])
        self.assertFalse(takes[0].verified)
        self.assertEqual(self.speech.call_count, 4)
        # Cursor preview isolates the middle block as a scene while keeping its context.
        window = [replace(b, separator='\n\n\n') for b in blocks[500:503]]
        preview = self.make_book(*window)
        self.transcribe.side_effect = [self.warning]
        items = preview.block_takes(self.root, self.stop, print, scene='1.2')[0][1]
        self.assertEqual([t.blocks for t in items], [(window[1],)])
        self.assertEqual(items[0].text, self.warning)
        self.assertFalse(items[0].verified)

    def test_warning_boundaries_and_safe_preview(self):
        a = replace(self.equation, id='a', tex='', warning='Unknown', separator=' ')
        prose = document.Block('p', 'paragraph', 'page 7', 'First consider this.', separator=' ')
        b = replace(a, id='b')
        c = replace(a, id='c', separator='\n\n')
        d = replace(a, id='d', location='page 8')
        e = replace(d, id='e', separator='\n\n\n')
        f = replace(d, id='f')
        self.book = self.make_book(a, prose, b, c, d, e, f)
        self.book = replace(self.book, chapters=self.book.chapters + self.make_book(replace(d, id='g')).chapters)
        self.transcribe.side_effect = lambda path: self.speech.call_args.args[1]
        first, second = self.book.block_takes(self.root, self.stop, print)
        self.assertEqual([t.blocks for t in first[1]], [(a,), (prose,), (b,), (c,), (d,), (e, f)])
        self.assertEqual([t.block.id for t in second[1]], ['g'])
        self.assertEqual(first[1][1].text, prose.text)
        with patch.object(audio, 'master', wraps=audio.master) as master:
            output, issues = self.book.directed(self.root, None, self.stop, print, {}, [0], '1.2')
            self.assertEqual(output.name, 'preview.m4b')
            self.assertEqual(master.call_args.args[1], [('Laws', [first[1][-1].path])])
            self.assertEqual(len(issues), 1)
        self.assertNotIn(a.text, [call.args[1] for call in self.speech.call_args_list])

    def test_cancel_and_resume_across_modes(self):
        prose = document.Block('p', 'paragraph', 'page 7', '“A bound,” she said.')
        self.book = self.make_book(prose, self.equation)
        self.transcribe.side_effect = [prose.text, self.script]
        def cancel_after_first(voice, text, path):
            synthesize(voice, text, path)
            self.stop.set()
        self.speech.side_effect = cancel_after_first
        self.assertIsNone(self.book.render(self.root, None, self.stop, print))
        self.stop.clear()
        self.speech.side_effect = synthesize
        self.assertTrue(self.book.render(self.root, None, self.stop, print).exists())
        self.assertEqual(self.book.direct(self.root, self.stop, print).cast, {})
        output, issues = self.book.directed(self.root, None, self.stop, print, {}, [0])
        self.assertTrue(output.exists())
        self.assertFalse(issues)
        self.assertEqual([c.args[1] for c in self.speech.call_args_list], [prose.text, self.script])


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(MathAudio)
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
