"""Run with CALIBRE_CONFIG_DIRECTORY=$(mktemp -d) calibre-debug -e tests/test_pdf.py."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

assert os.environ.get('CALIBRE_CONFIG_DIRECTORY'), 'Use a temporary Calibre configuration.'
root = Path(__file__).resolve().parents[1]
package = sys.modules['pdf_test_plugin'] = ModuleType('pdf_test_plugin')
package.__path__ = [str(root)]
from pdf_test_plugin import book


PAPER = '''
page = doc.new_page(width=600, height=760)
for x, y, text in [(220, 40, 'Chapter One: Motion'), (40, 80, 'Left opening.'),
                   (340, 80, 'Right opening.'), (40, 110, 'Left conclusion.'),
                   (340, 110, 'Right conclusion.'), (40, 200, 'Figure 1. A pendulum.'),
                   (40, 240, 'Table 1. Timing'), (40, 270, 'Mass'), (340, 270, 'Time'),
                   (40, 290, '5 kg'), (340, 290, '2 s'), (40, 340, 'Note: Ignore friction.'),
                   (40, 700, 'F = ma +')]:
    page.insert_text((x, y), text, fontsize=15)
page = doc.new_page(width=600, height=760)
page.insert_text((40, 50), 'k x (2)', fontsize=15)
page.insert_text((40, 90), 'The spring stretches.', fontsize=15)
doc.new_page()
'''

SCAN = '''
with pdf.open() as source:
    page = source.new_page(width=540, height=300)
    page.insert_text((32, 80), 'The first law of motion.', fontsize=24)
    page.insert_text((32, 180), 'A body remains at rest.', fontsize=24)
    image = page.get_pixmap(matrix=pdf.Matrix(2, 2)).tobytes('png')
for angle in (0, 90, 270):
    page = doc.new_page(width=300 if angle else 540, height=540 if angle else 300)
    page.insert_image(page.rect, stream=image, rotate=angle)
    if not angle:
        page.insert_text((32, 80), 'The first law of motion.', fontsize=24, render_mode=3)
'''


@unittest.skipUnless(book.OCR_PYTHON.exists(), 'Requires the isolated PDF worker')
class PaperTest(unittest.TestCase):
    def read(self, fixture, embedded_only=False):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'paper.pdf'
            script = 'import pymupdf as pdf, sys\ndoc = pdf.open()\n' + fixture + '\ndoc.save(sys.argv[1])'
            subprocess.run([book.OCR_PYTHON, '-I', '-c', script, path], check=True)
            notices = []
            python = Path(tmp) / 'missing' if embedded_only else book.OCR_PYTHON
            with patch.object(book, 'OCR_PYTHON', python), patch.object(
                    book, 'get_resources', lambda name: (root / name).read_bytes(), create=True):
                chapters, missing = book.pdf(path, notices=notices)
            return chapters, missing, notices

    def test_unusable_bookmarks(self):
        fixture = '''
for i in range(23):
    doc.new_page().insert_text((50, 50), f'Page content {i}.')
doc.set_toc([[1, f'Broken {i}', -1] for i in range(20)])
'''
        for qt in (True, False):
            with self.subTest(qt=qt):
                chapters, missing, _ = self.read(fixture, qt)
                self.assertFalse(missing)
                self.assertEqual([c.title for c in chapters], ['Pages 1–10', 'Pages 11–20', 'Pages 21–23'])

    def test_valid_children_of_broken_bookmarks(self):
        fixture = '''
for i in range(12):
    doc.new_page().insert_text((50, 50), f'Page content {i}.')
doc.set_toc([[1, 'Broken parent', -1], [2, 'Introduction', 1], [2, 'Methods', 4]])
'''
        chapters, _, _ = self.read(fixture, embedded_only=True)
        self.assertEqual([c.title for c in chapters], ['Introduction', 'Methods'])

    def test_isolated_gap_and_blank(self):
        fixture = '''
doc.new_page().insert_text((50, 50), 'Beginning.')
doc.new_page()
doc.new_page().draw_circle((180, 180), 100, fill=(0, 0, 0))
doc.new_page().insert_text((50, 50), 'Ending.')
'''
        for qt in (True, False):
            with self.subTest(qt=qt):
                chapters, missing, notices = self.read(fixture, qt)
                self.assertEqual(missing, [3])
                self.assertEqual(len(chapters[0].blocks), 3)
                gap = chapters[0].blocks[1]
                self.assertEqual(gap.location, 'page 3')
                self.assertIn('page 3', gap.text)
                self.assertIn(gap.text, chapters[0].text)
                self.assertTrue(any(gap.location in n and gap.warning in n for n in notices))

    def test_most_pages_unreadable(self):
        fixture = '''
for i in range(25):
    page = doc.new_page(width=150, height=150)
    if i in (0, 24):
        page.insert_text((10, 40), 'Readable page.')
    else:
        page.draw_rect((20, 20, 100, 100), fill=(0, 0, 0))
'''
        for qt in (True, False):
            with self.subTest(qt=qt), self.assertRaisesRegex(ValueError, '23 of 25.*OCR'):
                self.read(fixture, qt)

    def test_embedded_only(self):
        fixture = '''
for number, chapter in enumerate(('One', 'Two'), 1):
    page = doc.new_page()
    for i, text in enumerate(('Header', 'Chapter ' + chapter, 'wrap-', 'ped line.', 'Footer', str(number))):
        page.insert_text((30, 40 + i * 40), text)
'''
        chapters, missing, notices = self.read(fixture, embedded_only=True)
        self.assertEqual([c.text for c in chapters], ['Chapter One wrapped line.', 'Chapter Two wrapped line.'])
        self.assertFalse(missing)
        self.assertIn('Scanned text', notices[0])
        self.assertIsNone(chapters[0].blocks[0].bbox)

    def test_paper(self):
        chapters, missing, notices = self.read(PAPER)
        self.assertFalse(missing)
        self.assertFalse(any('PP-OCR' in notice for notice in notices))
        blocks = chapters[0].blocks
        self.assertEqual([b.text for b in blocks[:5]], ['Chapter One: Motion', 'Left opening.',
                         'Left conclusion.', 'Right opening.', 'Right conclusion.'])
        self.assertEqual([b.kind for b in blocks[5:10]], ['caption', 'caption', 'table', 'table', 'note'])
        self.assertEqual([b.text.split() for b in blocks[7:9]], [['Mass', 'Time'], ['5', 'kg', '2', 's']])
        self.assertEqual([b.text for b in blocks if b.kind == 'equation'], ['F = ma +', 'k x (2)'])
        self.assertTrue(all(b.warning and not b.tex and not b.mathml for b in blocks[10:12]))
        self.assertNotIn('F = ma', chapters[0].text)
        self.assertEqual(len({b.id for b in blocks}), len(blocks))
        self.assertTrue(all(b.bbox and b.confidence is None for b in blocks))
        self.assertIn('page 2', blocks[-1].location)

    def test_raster_formula_is_not_a_transcription(self):
        chapters, missing, notices = self.read('''
with pdf.open() as source:
    page = source.new_page(width=540, height=300)
    page.insert_text((32, 80), 'The second law of motion.', fontsize=24)
    page.insert_text((32, 180), 'F = ma', fontsize=32)
    image = page.get_pixmap(matrix=pdf.Matrix(2, 2)).tobytes('png')
page = doc.new_page(width=540, height=300)
page.insert_image(page.rect, stream=image)
''')
        self.assertFalse(missing)
        formula = chapters[0].blocks[-1]
        self.assertEqual(formula.kind, 'equation')
        self.assertTrue(formula.warning and formula.confidence and formula.bbox)
        self.assertIn(formula.location, notices[-1])
        self.assertNotIn(formula.text, chapters[0].text)

    def test_searchable_and_sideways(self):
        chapters, missing, notices = self.read(SCAN)
        self.assertFalse(missing)
        blocks = chapters[0].blocks
        self.assertEqual([b.text for b in blocks], ['The first law of motion.', 'A body remains at rest.'] * 3)
        self.assertIsNone(blocks[0].confidence)
        self.assertTrue(all(0 < b.confidence <= 1 for b in blocks[1:]))
        self.assertLess(blocks[2].bbox[0], blocks[3].bbox[0])
        self.assertGreater(blocks[4].bbox[0], blocks[5].bbox[0])


class ClassificationTest(unittest.TestCase):
    def test_embedded_and_worker_lines(self):
        texts = ['物語', 'Pay $25 + tax.', 'Note: début', 'FOOTNOTE 3', '† remarque', 'Fig. ２', 'TABLE A',
                 'α × β', 'x ÷ 3', '３−２', 'x + 1', '±', '字\ue001', '+ unrelated =', 'F = ma +', 'k x', 'Fin.']
        lines = [{'text': t} for t in texts]
        lines[0].update(confidence=.6, bbox=[1, 2, 3, 4])
        lines[6]['table'] = True
        chapters, missing = book.pdf_chapters([lines], {})
        self.assertFalse(missing)
        blocks = chapters[0].blocks
        self.assertEqual([b.text for b in blocks], texts)
        self.assertEqual([b.kind for b in blocks], ['paragraph', 'equation', 'note', 'note', 'note', 'caption',
                                                    'table'] + ['equation'] * 9 + ['paragraph'])
        self.assertEqual((blocks[0].confidence, blocks[0].bbox, blocks[0].warning),
                         (.6, (1, 2, 3, 4), 'Low OCR confidence'))
        self.assertTrue(all(b.warning == 'Unverified PDF notation' for b in blocks[7:-1]))

    def test_standalone_signs_and_prices_are_prose(self):
        for text in ('Pay $25.', '+ bonus', 'Price: −$15', '×', '÷'):
            with self.subTest(text=text):
                self.assertFalse(book.pdf_notation(text))


if __name__ == '__main__':
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(case)
                               for case in (PaperTest, ClassificationTest))
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
