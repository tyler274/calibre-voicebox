"""Run with calibre-debug -e tests/test_document.py and a temporary Calibre config."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from calibre.customize.zipplugin import loader

assert os.environ.get('CALIBRE_CONFIG_DIRECTORY'), 'Use a temporary Calibre configuration.'
installed = Path(os.environ['CALIBRE_CONFIG_DIRECTORY']) / 'plugins' / 'Send to Voicebox.zip'
loader.load(str(installed if installed.exists() else Path(__file__).resolve().parents[1] / installed.name))
from calibre_plugins.voicebox import book


PASSAGE = '''<h1 id="motion">Motion</h1><p id="force">For <math xmlns="http://www.w3.org/1998/Math/MathML">
<semantics><mrow><mi>F</mi><mo>=</mo><mi>m</mi><mi>a</mi></mrow>
<annotation encoding="application/x-tex">F=ma</annotation></semantics></math>, see <a href="#fn1">1</a>.</p>
<aside id="fn1" role="doc-footnote"><p>Use SI.</p></aside>'''


def extract(path, notices=None, inventory=None):
    db = SimpleNamespace(library_id='test', formats=lambda _: [path.suffix[1:].upper()],
                         get_metadata=lambda _: SimpleNamespace(uuid='test', title='Motion', authors=['A']),
                         copy_format_to=lambda i, fmt, dest: shutil.copyfile(path, dest), cover=lambda _: None)
    _, chapters, missing, _ = book.prepare(db, 1, notices=notices, inventory=inventory)
    assert not missing
    return chapters


class DocumentTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def check_motion(self, path):
        blocks = [b for c in extract(path) for b in c.blocks]
        self.assertEqual(len({b.id for b in blocks}), len(blocks))
        self.assertEqual(blocks[0].kind, 'heading')
        self.assertEqual(blocks[0].text, 'Motion')
        equation, = [b for b in blocks if b.kind == 'equation']
        self.assertIn('mrow', equation.mathml)
        self.assertEqual(''.join(equation.tex.split()), 'F=ma')
        self.assertFalse(equation.warning)
        index = blocks.index(equation)
        self.assertEqual(blocks[index - 1].text, 'For')
        self.assertTrue(blocks[index + 1].text.startswith(', see'))
        self.assertIn('#fn1', [b.href for b in blocks])
        self.assertIn('Use SI.', [b.text for b in blocks if b.kind == 'note'])
        return equation

    def test_html_and_epub(self):
        html = self.root / 'motion.html'
        html.write_text(f'<html lang="en-GB"><body>{PASSAGE}</body></html>')
        equation = self.check_motion(html)
        self.assertEqual(equation.location, 'source.html#force')
        self.assertEqual(equation.language, 'en-GB')
        self.assertEqual(equation, self.check_motion(html))
        epub = html.with_suffix('.epub')
        with ZipFile(epub, 'w') as z:
            z.writestr('mimetype', 'application/epub+zip')
            z.writestr('META-INF/container.xml', '''<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">
                <rootfiles><rootfile full-path="book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>''')
            z.writestr('book.opf', '''<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
                <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">urn:test</dc:identifier>
                <dc:title>Motion</dc:title><dc:language>en</dc:language></metadata>
                <manifest><item id="a" href="motion.xhtml" media-type="application/xhtml+xml" properties="mathml"/></manifest>
                <spine><itemref idref="a"/></spine></package>''')
            z.writestr('motion.xhtml', f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Motion</title></head><body>{PASSAGE}</body></html>')
        self.assertEqual(self.check_motion(epub).location, 'motion.xhtml#force')

    @unittest.skipUnless(shutil.which('pandoc'), 'Pandoc required for Word fixtures')
    def test_docx(self):
        path = self.root / 'motion.docx'
        subprocess.run(['pandoc', '-f', 'markdown', '-o', path], check=True,
                       input=b'# Motion\n\nFor $F=ma$, see^[Use SI.].')
        self.check_motion(path)
        dropped = SimpleNamespace(returncode=0, stdout=b'<p>For, see 1.</p>')
        with patch.object(book.subprocess, 'run', return_value=dropped), self.assertRaisesRegex(ValueError, 'equation'):
            extract(path)
        with patch.object(book.shutil, 'which', return_value=None), self.assertRaisesRegex(ValueError, 'Pandoc'):
            extract(path)

    def test_prose_and_uncertainty(self):
        path = self.root / 'book.html'
        path.write_text(r'''<p>One <em>word</em>.</p><hr><p>Two.</p><figcaption lang="fr">Force.</figcaption>
            <p>Compare \(a &lt; b\) and $x^2$.</p><script>ignored()</script>
            <script type="math/tex">\frac{1}{2}</script><img class="equation" src="missing.png">
            <p>Incomplete \[x+1</p><span role="math">ambiguous</span>''')
        notices = []
        chapter, = extract(path, notices)
        self.assertTrue(chapter.text.startswith('One word.\n\n\nTwo.'))
        self.assertNotIn('ignored', chapter.text)
        self.assertIn('word', [b.text for b in chapter.blocks if b.emphasis])
        self.assertIn(('caption', 'fr'), [(b.kind, b.language) for b in chapter.blocks])
        math = [b for b in chapter.blocks if b.kind == 'equation']
        self.assertEqual([b.tex for b in math[:3]], ['a < b', 'x^2', r'\frac{1}{2}'])
        self.assertEqual(len(math), 6)
        for block in math[3:]:
            self.assertTrue(block.warning)
            self.assertTrue(any(block.location in notice for notice in notices))

    def test_plain_runs_preserve_inherited_metadata_and_spacing(self):
        body = book.parse('''<html><body><p id="line" lang="fr">Avant <a href="#n"><em>très   bien</em>
            ici</a> ! <span lang="ja">物語</span>。</p></body></html>''')
        chapter, = book.markup([('story.xhtml', body)], {}, 'en')
        self.assertEqual(chapter.text, 'Avant très bien ici ! 物語。')
        self.assertEqual([b.id for b in chapter.blocks], [f'story.xhtml#line:{i}' for i in range(1, 7)])
        ref, tail = chapter.blocks[1:3]
        self.assertEqual((ref.kind, ref.href, ref.language, ref.emphasis), ('reference', '#n', 'fr', True))
        self.assertEqual((tail.kind, tail.href, tail.emphasis), ('reference', '#n', False))
        self.assertEqual([b.language for b in chapter.blocks[-2:]], ['ja', 'fr'])

    def test_plain_marker_guard_preserves_notation(self):
        for expression in ('a + b', 'x / y', 'v_i', 'x - y', 'α≤β', 'x²', '∫', 'x₀', 'a→b'):
            with self.subTest(expression=expression):
                doc = book.parse(f'<html><body><p>Voir {expression} ici.</p></body></html>')
                chapter, = book.markup([('story.xhtml', doc)], {}, 'fr')
                self.assertTrue(any(b.kind == 'equation' and b.warning for b in chapter.blocks))

    def test_notation_prices_and_inline_tex(self):
        path = self.root / 'book.html'
        prices = 'Item A-1. Pay $10–$25, $15-$20 or $1,000.50/$2,000, then $5 and $6.'
        path.write_text(f'<p>{prices} Compare $x^2$, $2x+3$ and $5$.</p>')
        chapter, = extract(path)
        self.assertTrue(chapter.text.startswith(prices))
        self.assertEqual([b.tex for b in chapter.blocks if b.kind == 'equation'], ['x^2', '2x+3', '5'])

    def test_notation_runaway_delimiters(self):
        path = self.root / 'book.html'
        prose = 'This sentence must remain in the reading. ' * 70
        path.write_text(f'<p>$10. {prose}End.$15 and $x$.</p><p>\\({prose}End.\\) Now $y$.</p>')
        chapter, = extract(path)
        self.assertEqual(chapter.text.count('This sentence'), 140)
        self.assertEqual([b.tex for b in chapter.blocks if b.tex], ['x', 'y'])
        self.assertTrue(any(b.warning for b in chapter.blocks))

    def test_notation_unstructured(self):
        path = self.root / 'book.html'
        path.write_text('''<p id="force">Use F = ma here, then x² ≤ y and ∫f(x) dx.</p>
            <p id="energy">Recall <i>E</i> = mc<sup>2</sup> in vacuum.</p>
            <p id="index">Let v<sub>i</sub> denote speed.</p>
            <p>Read <a href="#n"><sup>1</sup></a> on the 21<sup>st</sup>. Compare $a=b$.</p>''')
        notices = []
        chapter, = extract(path, notices)
        for phrase in ('Use', 'here, then', 'Recall', 'in vacuum.', 'Let', 'denote speed.', '21st'):
            self.assertIn(phrase, chapter.text)
        warnings = [b for b in chapter.blocks if b.warning]
        self.assertEqual([b.tex for b in chapter.blocks if b.tex], ['a=b'])
        self.assertTrue(all(b.kind == 'equation' and not b.tex and not b.mathml for b in warnings))
        self.assertEqual({b.location for b in warnings}, {f'source.html#{s}' for s in ('force', 'energy', 'index')})
        self.assertTrue(all(any(b.location in n for n in notices) for b in warnings))
        self.assertTrue(any('F = ma' in b.text for b in warnings))
        self.assertTrue(any('≤' in b.text for b in warnings))
        self.assertTrue(any('∫' in b.text for b in warnings))
        self.assertTrue(any('<sup>2</sup>' in b.text for b in warnings))
        self.assertTrue(any('<sub>i</sub>' in b.text for b in warnings))

    def test_notation_notice_limit(self):
        path = self.root / 'book.html'
        path.write_text('<p>$x$ is structured.</p>' + ''.join(f'<p id="f{i}">x = {i}.</p>' for i in range(25)))
        notices = []
        chapter, = extract(path, notices)
        self.assertIn('25 of 26', notices[0])
        self.assertEqual(len(notices), 21)
        self.assertTrue(any(b.location.endswith('#f24') and b.warning for b in chapter.blocks))

    def test_linear_scan_between_chapters_and_exclusions(self):
        epub = self.root / 'mixed.epub'
        documents = dict(first='<body><p>First.</p><img src="divider.png"/></body>',
                         scan='<body><h1>Chapter two</h1><img src="page.png" alt=""/></body>',
                         third='<body><p>Last.</p></body>', extra='<body><p>Appendix.</p></body>',
                         ornament='<body><img src="swirl.png" role="presentation"/></body>',
                         blank='<body/>', broken='')
        with ZipFile(epub, 'w') as z:
            z.writestr('mimetype', 'application/epub+zip')
            z.writestr('META-INF/container.xml', '''<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">
                <rootfiles><rootfile full-path="book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>''')
            manifest = ''.join(f'<item id="{name}" href="{name}.xhtml" media-type="application/xhtml+xml"/>'
                               for name in documents)
            spine = ''.join(f'<itemref idref="{name}" linear="{"no" if name == "extra" else "yes"}"/>'
                            for name in documents)
            z.writestr('book.opf', f'''<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
                <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">urn:test</dc:identifier>
                <dc:title>Mixed</dc:title><dc:language>en</dc:language></metadata>
                <manifest>{manifest}</manifest><spine>{spine}<itemref idref="lost"/></spine></package>''')
            for name, body in documents.items():
                z.writestr(f'{name}.xhtml', f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Mixed</title></head>{body}</html>')
        notices, items = [], []
        chapters = extract(epub, notices, items)
        self.assertEqual([item.status for item in items], ['readable', 'unresolved', 'readable', 'excluded',
                                                          'excluded', 'blank', 'unresolved', 'unresolved'])
        self.assertEqual([chapters[0].text, chapters[2].text], ['First.', 'Last.'])
        self.assertIn('Chapter two', chapters[1].text)
        self.assertNotIn('Appendix', ' '.join(c.text for c in chapters))
        self.assertEqual(len(notices), 3)
        self.assertRegex(notices[0], 'scan.xhtml.*Image-only')
        self.assertRegex(notices[1], 'broken.xhtml.*Missing document body')
        self.assertRegex(notices[2], 'lost.*Missing spine')

    def test_mixed_pdf_sparse_page_keeps_its_readable_text(self):
        from qt.core import QPainter, QPdfWriter, Qt
        from calibre.gui2 import Application
        app = Application.instance() or Application([])
        path = self.root / 'mixed.pdf'
        writer = QPdfWriter(str(path))
        writer.setResolution(72)
        painter = QPainter(writer)
        painter.drawText(20, 40, 'Opening.')
        writer.newPage()
        painter.drawText(20, 40, 'Only a header.')
        painter.fillRect(40, 140, 250, 400, Qt.GlobalColor.black)
        writer.newPage()
        writer.newPage()
        painter.fillRect(40, 140, 250, 400, Qt.GlobalColor.black)
        writer.newPage()
        painter.drawText(20, 40, 'The end.')
        painter.end()
        notices, items = [], []
        with patch.object(book, 'OCR_PYTHON', self.root / 'no-ocr'):
            chapters, missing = book.pdf(path, notices=notices, inventory=items)
        self.assertEqual(missing, [4])
        self.assertEqual([item.status for item in items], ['readable', 'unresolved', 'blank', 'unresolved', 'readable'])
        self.assertIn('Only a header.', chapters[0].text)
        self.assertEqual([b.location for c in chapters for b in c.blocks if b.warning], ['page 2', 'page 4'])
        self.assertIn('page 2: Sparse text.', '\n'.join(notices))
        self.assertIn('page 4: No readable text.', '\n'.join(notices))

    def test_ordinary_conversion(self):
        path = self.root / 'source.txt'
        path.write_text('For an ordinary book, retain the prose.')
        notices = []
        self.assertIn('retain the prose.', ' '.join(c.text for c in extract(path, notices)))
        self.assertFalse(notices, 'A Calibre-generated cover must not block unattended narration.')

    def test_real_converters(self):
        html = self.root / 'ordinary.html'
        html.write_text('<html><head><title>Motion</title></head><body><p>A moving pendulum.</p></body></html>')
        for fmt in ('html', 'mobi', 'azw', 'azw3', 'fb2', 'rtf', 'docx', 'htmlz', 'odt'):
            with self.subTest(fmt=fmt):
                path = html.with_suffix('.' + fmt)
                if fmt == 'odt':
                    if not shutil.which('pandoc'):
                        continue
                    subprocess.run(['pandoc', html, '-o', path], check=True, capture_output=True)
                elif fmt == 'azw':
                    shutil.copyfile(html.with_suffix('.mobi'), path)
                elif fmt != 'html':
                    subprocess.run(['ebook-convert', html, path], check=True, capture_output=True)
                text = ' '.join(c.text for c in extract(path))
                self.assertEqual(text.count('A moving pendulum.'), 1, text)

    def test_corrupt_word(self):
        path = self.root / 'book.docx'
        path.write_bytes(b'not a zip file')
        with self.assertRaisesRegex(ValueError, 'encrypted|corrupt'):
            extract(path)


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(DocumentTest)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful() or not result.testsRun)
