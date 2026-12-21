"""Run with calibre-debug -e tests/test_math_speech.py, or against an installed test ZIP."""
import os
import sys
import unittest
from pathlib import Path

from lxml import etree

installed = Path(os.environ['CALIBRE_CONFIG_DIRECTORY']) / 'plugins' / 'Send to Voicebox.zip'
if installed.exists():
    from calibre.customize.zipplugin import loader
    loader.load(str(installed))
    from calibre_plugins.voicebox.document import Block
    from calibre_plugins.voicebox.math_speech import render, script_matches, transcript_matches, warning_text
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from document import Block
    from math_speech import render, script_matches, transcript_matches, warning_text


def equation(tex='', **kwargs):
    return Block('eq:1', 'equation', 'page 9, region 2', 'private source', tex=tex, **kwargs)


class MathTest(unittest.TestCase):
    def check(self, tex, expected, *wrong, context=''):
        block = equation(tex)
        speech = render(block, context)
        self.assertFalse(speech.warning, tex)
        self.assertEqual(speech.text, expected)
        self.assertTrue(script_matches(block, expected, context))
        self.assertTrue(transcript_matches(expected, expected.upper() + '.'))
        for changed in wrong:
            with self.subTest(changed=changed):
                self.assertFalse(script_matches(block, changed, context))
                self.assertFalse(transcript_matches(expected, changed))
        return speech

    def test_opposites(self):
        for op, right, wrong in [('<', 'less than', 'greater than'), ('>', 'greater than', 'less than'),
                                 (r'\leq', 'less than or equal to', 'less than'),
                                 (r'\ge', 'greater than or equal to', 'less than or equal to'),
                                 ('+', 'plus', 'minus'), ('-', 'minus', 'plus'), ('=', 'equals', 'not equal to')]:
            self.check(f'x {op} y', f'x {right} y', f'x {wrong} y')
        for bad in ('', None, 'x > y', 'x minus y', 'x + y', 'x < y'):
            self.assertFalse(transcript_matches('x y', bad))
        self.assertFalse(transcript_matches('minus 2', '2'))
        self.assertFalse(transcript_matches('2', '-2'))
        self.assertTrue(transcript_matches('x less than 2', 'X less than two.'))
        self.assertFalse(transcript_matches('1.5', '15'))

    def test_structure(self):
        fraction = self.check(r'\frac{a}{\frac{b}{c}}', 'start fraction a over start fraction b over c end fraction end fraction',
                              'start fraction start fraction a over b end fraction over c end fraction')
        root = etree.fromstring(fraction.mathml.encode())
        self.assertEqual(len(root.xpath('//*[local-name()="mfrac"]')), 2)
        self.assertEqual(render(equation(mathml=fraction.mathml)).text, fraction.text)
        self.check(r'\int_0^1 x\,dx', 'integral from 0 to 1 of x d x', 'integral from 1 to 0 of x d x')
        self.check(r'x^2', 'x superscript 2 end superscript', 'x subscript 2 end subscript')
        self.check(r'T^{\mu}_{\nu}', 'capital t subscript nu end subscript superscript mu end superscript',
                   'capital t subscript mu end subscript superscript nu end superscript')
        self.check(r'\vec{v}', 'vector v end vector', 'v')
        self.check(r'\frac{\partial f}{\partial x}', 'start fraction partial f over partial x end fraction',
                   'start fraction partial x over partial f end fraction')
        self.check(r'\langle\psi|\phi\rangle', 'left angle psi vertical bar phi right angle')
        self.check(r'\ket{\psi}', 'vertical bar psi right angle')

    def test_newton_keeps_definitions_out_of_the_equation(self):
        context = ("For constant mass, Newton's second law relates net force to acceleration. "
                   'F is net force, m is mass, and a is acceleration.')
        block = equation(mathml='<math xmlns="http://www.w3.org/1998/Math/MathML" display="block">'
                         '<mrow><mi>F</mi><mo>=</mo><mi>m</mi><mo>×</mo><mi>a</mi></mrow></math>')
        script = 'capital f equals m times a'
        self.assertEqual(render(block, context).text, script)
        self.assertTrue(script_matches(block, script, context))
        self.assertTrue(transcript_matches(script, 'Capital F equals M times A.'))
        for changed in ('capital f equals m mass times a', 'capital f equals meters times a',
                        'capital f equals m plus a'):
            self.assertFalse(script_matches(block, changed, context))
            self.assertFalse(transcript_matches(script, changed))
        self.check(r'F=m\times a', script, context=context)
        self.check(r'm=3\,\mathrm{m}', 'm equals 3 meters', context=context)

    def test_local_meanings(self):
        self.check(r'9.8\,\mathrm{m/s^2}', '9.8 meters per second squared',
                   '9.8 meters per second cubed', '9.8 meters per second')
        self.check(r'\unit{kg\cdot m/s^2}', 'kilograms dot meters per second squared')
        self.check('c', 'c', context='c denotes the speed of light. Here c is concentration.')
        self.check('m', 'm')
        self.check('c', 'c', 'c speed of light', context='Here c denotes the speed of light.')
        self.check('c', 'c', context='The speed of light is unknown.')
        self.check(r'\hbar', 'h bar')
        self.check(r'\text{Schrödinger}', 'shroe ding er')

    def test_word_mathml(self):
        xml = '''<math xmlns="http://www.w3.org/1998/Math/MathML"><semantics><mrow>
            <msubsup><mo>∫</mo><mn>0</mn><mn>1</mn></msubsup><mi>x</mi><mspace width="0.167em"/>
            <mi>d</mi><mi>x</mi></mrow><annotation encoding="application/x-tex">ignore</annotation></semantics></math>'''
        self.assertEqual(render(equation(mathml=xml)).text, 'integral from 0 to 1 of x d x')

    def test_no_guesses(self):
        for block in (equation(r'\input{/etc/passwd}'), equation(r'\def\foo{x}\foo'), equation('x^'),
                      equation('x', warning='secret'), equation('x', language='fr'), equation('x^{2'),
                      equation(mathml='<math><mi>x</mi> + <mi>y</mi></math>'),
                      equation(mathml='<math><mfrac><mi>x</mi></mfrac></math>'),
                      equation(mathml='<!DOCTYPE math [<!ENTITY xx "x">]><math><mi>&xx;</mi></math>')):
            speech = render(block)
            self.assertTrue(speech.warning)
            self.assertEqual(speech.text, warning_text(block))
            self.assertIn('page 9', speech.text)
            self.assertNotIn('secret', speech.text)
            self.assertNotIn('private', speech.text)
            self.assertFalse(script_matches(block, speech.text))
        warning = warning_text(Block('x', 'equation', '/private/user/book.pdf:page 3<script>', ''))
        self.assertNotIn('private', warning)
        self.assertNotIn('<', warning)


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(MathTest)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful() or not result.testsRun)
