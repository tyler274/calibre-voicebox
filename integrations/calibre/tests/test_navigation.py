"""Run from checkout via calibre-debug -e, with an isolated CALIBRE_CONFIG_DIRECTORY."""
import math
import subprocess
import sys
import tempfile
import unittest
import wave
from array import array
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from lxml import html

# Load the checkout without installing or modifying the user's plugin.
package = ModuleType('_navigation_test')
package.__path__ = [str(Path(__file__).resolve().parents[1])]
sys.modules[package.__name__] = package
from _navigation_test import audio, navigation
from _navigation_test.document import Block
from _navigation_test.job import BlockTake


class Navigation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.source = SimpleNamespace(title='A & B', author='Author', library='/private/books')
        self.first = Block('p', 'paragraph', 'Page 1', 'Text')
        self.eq = Block('e', 'equation', 'Page 2', 'x < y', mathml='<math><mi>x</mi><mo>&lt;</mo><mi>y</mi></math>')

    def tone(self, frequency):
        path = self.folder / f'tone {frequency}.wav'
        with wave.open(str(path), 'wb') as out:
            out.setparams((1, 2, 24000, 0, 'NONE', ''))
            out.writeframes(array('h', (int(9000 * math.sin(i * math.tau * frequency / 24000))
                                        for i in range(12000))).tobytes())
        return path

    def test_independent_seeks(self):
        def take(block, tone):
            return BlockTake(block, block.text, self.tone(tone), '')
        tracks = [('First', [take(self.first, 330), take(self.first, 330), take(self.eq, 880),
                             take(Block('proof', 'proof', 'Page 3', 'Proof'), 660)]),
                  ('Second', [take(Block('s', 'heading', 'Page 4', 'Section'), 440),
                              take(Block('fig', 'figure', 'Page 5', 'Figure'), 550)])]
        faithful = navigation.assemble_edition(self.folder, self.source, tracks)
        study = navigation.assemble_edition(self.folder, self.source, tracks, study=True,
                                             commentary={'p': [self.tone(220)]})
        self.assertNotEqual(faithful.path, study.path)
        for edition, delay in [(faithful, 0), (study, .5)]:
            self.assertEqual(len(edition.chapters), 5)
            for index, (key, frequency) in enumerate([('e', 880), ('proof', 660), ('s', 440), ('fig', 550)], 1):
                start = edition.starts[key]
                self.assertAlmostEqual(start, .5 + index * .5 + delay, delta=.002)
                self.assertEqual(start, edition.chapters[index][0])
                # Decode at the actual chapter point, then identify the tone by zero crossings.
                samples = array('h', subprocess.check_output([audio.tool('ffmpeg'), '-v', 'error',
                    '-ss', str(start), '-i', str(edition.path), '-t', '0.3', '-f', 's16le', '-']))
                self.assertGreater(len(samples), 6900)
                crossings = sum(a < 0 <= b for a, b in zip(samples[1200:], samples[1201:]))
                self.assertAlmostEqual(crossings * 24000 / (len(samples) - 1200), frequency, delta=10)
        page = navigation.companion_html(self.source, tracks, faithful, study)
        self.assertIn('Faithful: 00:00:01.000', page)
        self.assertIn('Study: 00:00:01.500', page)

    def test_grouped_warning_and_individual_repair(self):
        first = BlockTake(self.first, 'Intro', self.tone(220), '')
        other = Block('other', 'equation', 'Page 2', 'z = 3')
        last = BlockTake(Block('last', 'heading', 'Page 3', 'Next'), 'Next', self.tone(440), '')
        warning = BlockTake(self.eq, 'Check page two', self.tone(330), 'First issue',
                            ((other, 'Second issue'),))
        tracks = [('Chapter', [first, warning, last])]
        notes = {'p': [self.tone(550)], 'e': [self.tone(660)], 'other': [self.tone(770)]}
        faithful = navigation.assemble_edition(self.folder, self.source, tracks)
        study = navigation.assemble_edition(self.folder, self.source, tracks, study=True, commentary=notes)
        for edition, start in [(faithful, .5), (study, 1.)]:
            self.assertEqual(len(edition.chapters), 3)
            self.assertEqual(edition.starts['e'], edition.starts['other'])
            self.assertEqual(edition.starts['e'], start)
            self.assertEqual(edition.starts['last'], start + .5)
        corrections = {'other': 'Repair z only'}
        page = navigation.companion_html(self.source, tracks, faithful, study, corrections=corrections,
                                         commentary={'e': 'stale', 'other': 'stale'})
        articles = html.fromstring(page).xpath('//article')
        self.assertEqual(len(articles), 4)
        self.assertNotIn('stale', page)
        self.assertIn('First issue', articles[1].text_content())
        self.assertNotIn('Second issue', articles[1].text_content())
        self.assertNotIn('First issue', articles[2].text_content())
        self.assertIn('Second issue', articles[2].text_content())
        self.assertIn('Repair z only', articles[2].text_content())
        self.assertNotIn('Repair z only', articles[1].text_content())
        for article in articles[1:3]:
            self.assertIn('Faithful: 00:00:00.500', article.text_content())
            self.assertIn('Study: 00:00:01.000', article.text_content())

        repaired = [('Chapter', [first, BlockTake(self.eq, warning.text, warning.path, warning.reason),
                                 BlockTake(other, 'z equals three', self.tone(880), ''), last])]
        updated = navigation.assemble_edition(self.folder, self.source, repaired, study=True, commentary=notes)
        self.assertEqual(updated.starts, {'p': 0., 'e': 1., 'other': 1.5, 'last': 2.5})
        page = navigation.companion_html(self.source, repaired, None, updated, corrections=corrections,
                                         commentary={'e': 'stale', 'other': 'fresh'})
        self.assertIn('First issue', page)
        self.assertNotIn('Second issue', page)
        self.assertNotIn('stale', page)
        self.assertIn('fresh', page)
        self.assertIn('Repair z only', page)

    def test_plain_block_offsets_and_legacy_api(self):
        tone = self.tone(440)
        odd = self.folder / 'odd.wav'
        with wave.open(str(odd), 'wb') as out:
            out.setparams((1, 2, 24000, 0, 'NONE', ''))
            out.writeframes(b'\x00\x00' * 9617)
        second = Block('second', 'paragraph', 'Page 2', 'More')
        tracks = [('Chapter', [BlockTake(self.first, 'Text', odd, ''), BlockTake(second, 'More', tone, '')])]
        result = navigation.assemble_edition(self.folder, self.source, tracks)
        self.assertEqual(len(result.chapters), 1)
        self.assertAlmostEqual(result.starts['second'], 9617 / 24000)
        legacy = audio.assemble(self.folder, self.source, [('Chapter', [odd])], None, 'legacy.m4b')
        self.assertTrue(legacy.is_file())

    def test_reject_drift_and_unrelated_notes(self):
        tracks = [('Title', [BlockTake(self.first, 'text', self.tone(220), '')])]
        with self.assertRaises(ValueError):
            navigation.assemble_edition(self.folder, self.source, tracks, commentary={'p': []})
        with patch.object(navigation, '_append', return_value=12000), patch.object(audio, 'master',
                return_value=[('Title', [self.tone(330)])]), patch.object(audio, 'wav_info', return_value=(5000, (24000, 1, 2))):
            with self.assertRaisesRegex(ValueError, 'time base'):
                navigation.assemble_edition(self.folder, self.source, tracks)
        self.assertFalse((self.folder / 'audiobook.m4b').exists())

    def test_hostile_source_and_partial_companion(self):
        attack = '<script>alert(1)</script><img src="https://evil" onerror="foo()">'
        evil = Block('" onclick="1', 'equation', 'Page 4', attack, href='file:///private/books',
                     mathml=f'<math><mtext>{attack}</mtext></math>')
        other = Block('other', 'equation', 'Page 6', 'z', mathml='<math onclick="bad()"><mi href="https://evil">z</mi></math>')
        tracks = [(attack, [BlockTake(b, b.text, self.folder / 'secret.wav', '') for b in (self.eq, evil, other)] +
                   [BlockTake(other, 'second', self.folder / 'secret.wav', 'Bad take /home/private/secret.wav')])]
        page = navigation.companion_html(self.source, tracks, None, commentary={'e': attack}, corrections={'e': 'corrected'})
        tree = html.fromstring(page)
        self.assertEqual(len(tree.xpath('//math')), 2)
        self.assertFalse(tree.xpath('//script|//img|//*[@onclick or @onerror or @src or @style]'))
        for link in tree.xpath('//@href'):
            self.assertTrue(link.startswith('#'))
            self.assertEqual(len(tree.xpath('//*[@id=$id]', id=link[1:])), 1)
        self.assertIn('Bad take', tree.text_content())
        self.assertIn('Optional study commentary (not source)', tree.text_content())
        self.assertIn('corrected', tree.text_content())
        self.assertIn('not available', page)
        self.assertNotIn('/private/', page)
        self.assertNotIn('secret.wav', page)
        self.assertIn('default-src', page)


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Navigation)
    if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
        raise SystemExit(1)
