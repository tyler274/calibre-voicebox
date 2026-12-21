"""English equation readings. Input is presentation MathML or a closed subset of TeX."""
import re
from dataclasses import dataclass

from lxml import etree


@dataclass(frozen=True)
class Reading:
    text: str
    mathml: str = ''
    warning: str = ''


GREEK = dict(zip('αβγδεζηθικλμνξοπρστυφχψω',
                 'alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon phi chi psi omega'.split()))
GREEK.update({'ϕ': 'variant phi', 'ϵ': 'variant epsilon', 'ϑ': 'variant theta', 'ς': 'final sigma'})
OPERATORS = {
    '+': 'plus', '-': 'minus', '−': 'minus', '±': 'plus or minus', '∓': 'minus or plus',
    '=': 'equals', '≠': 'not equal to', '≈': 'approximately equal to', '≡': 'identical to',
    '<': 'less than', '>': 'greater than', '≤': 'less than or equal to', '≥': 'greater than or equal to',
    '×': 'times', '⋅': 'dot', '·': 'dot', '/': 'divided by', '÷': 'divided by',
    '(': 'open parenthesis', ')': 'close parenthesis', '[': 'open bracket', ']': 'close bracket',
    '⟨': 'left angle', '⟩': 'right angle', '|': 'vertical bar', '∣': 'vertical bar',
    '∂': 'partial', '∇': 'nabla', '∞': 'infinity', '∫': 'integral', '∑': 'sum', '∏': 'product',
    '→': 'approaches', '′': 'prime', ',': 'comma', ':': 'colon', '∝': 'proportional to',
    '\u2062': 'times', '\u2061': 'of',
}
COMMANDS = dict(le='≤', leq='≤', ge='≥', geq='≥', lt='<', gt='>', ne='≠', neq='≠', approx='≈',
                equiv='≡', times='×', cdot='⋅', div='÷', pm='±', mp='∓', partial='∂', nabla='∇',
                infty='∞', int='∫', sum='∑', prod='∏', to='→', propto='∝', hbar='ℏ',
                langle='⟨', rangle='⟩', vert='|', mid='∣', varphi='ϕ', varepsilon='ϵ', vartheta='ϑ')
COMMANDS.update({name: char for char, name in GREEK.items() if ' ' not in name})
COMMANDS.update({name.title(): char.upper() for char, name in GREEK.items() if ' ' not in name})
UNITS = {'m': 'meters', 's': 'seconds', 'kg': 'kilograms', 'g': 'grams', 'A': 'amperes', 'K': 'kelvin',
         'mol': 'moles', 'cd': 'candelas', 'Hz': 'hertz', 'N': 'newtons', 'J': 'joules', 'W': 'watts',
         'V': 'volts', 'Pa': 'pascals', 'C': 'coulombs', 'T': 'teslas', 'eV': 'electron volts',
         'km': 'kilometers', 'cm': 'centimeters', 'ms': 'milliseconds', 'nm': 'nanometers'}
NAMES = {'Schrödinger': 'shroe ding er', 'Euler': 'oiler', 'Fourier': 'foor ee ay', 'Gauss': 'gauss'}
FUNCTIONS = {'sin': 'sine', 'cos': 'cosine', 'tan': 'tangent', 'log': 'log', 'ln': 'natural log',
             'exp': 'exponential', 'lim': 'limit', 'ℏ': 'h bar', 'ℎ': 'h', 'ⅆ': 'differential'}
NUMBER = re.compile(r'[0-9]+(?:\.[0-9]+)?')
MATH_NS = 'http://www.w3.org/1998/Math/MathML'


def _node(tag, *children, text=None, **attributes):
    node = etree.Element(tag, **attributes)
    node.text = text
    node.extend(children)
    return node


class _TeX:
    # No expansion, file access, TeX interpreter, or pass-through commands.
    def __init__(self, source):
        self.tokens = re.findall(r'\\[a-zA-Z]+|\\.|\S', source)
        self.i = 0

    def peek(self):
        return self.tokens[self.i] if self.i < len(self.tokens) else ''

    def pop(self):
        token = self.tokens[self.i]
        self.i += 1
        return token

    def row(self):
        children = []
        while self.peek() and self.peek() != '}':
            if self.peek() in (r'\,', r'\;', r'\!', r'\ ', r'\quad', r'\qquad', r'\left', r'\right'):
                self.pop()
                continue
            if self.peek().isascii() and self.peek().isdigit():
                digits = self.pop()
                while self.peek().isdigit() or (self.peek() == '.' and '.' not in digits):
                    digits += self.pop()
                base = _node('mn', text=digits)
            else:
                base = self.atom()
            if self.peek() == r'\limits' and base.text in ('∫', '∑', '∏'):
                self.pop()
            scripts = {}
            while self.peek() in ('_', '^'):
                marker = self.pop()
                if marker in scripts:
                    raise ValueError
                scripts[marker] = self.atom()
            if len(scripts) == 2:
                base = _node('msubsup', base, scripts['_'], scripts['^'])
            elif scripts:
                base = _node('msub' if '_' in scripts else 'msup', base, *scripts.values())
            children.append(base)
        if not children:
            raise ValueError
        return children[0] if len(children) == 1 else _node('mrow', *children)

    def atom(self):
        token = self.pop()
        if token == '{':
            value = self.row()
            if self.pop() != '}':
                raise ValueError
            return value
        if token in (r'\frac', r'\dfrac', r'\tfrac'):
            return _node('mfrac', self.atom(), self.atom())
        if token == r'\sqrt':
            if self.peek() == '[':
                raise ValueError
            return _node('msqrt', self.atom())
        if token in (r'\vec', r'\overrightarrow'):
            return _node('mover', self.atom(), _node('mo', text='→'))
        if token in (r'\bra', r'\ket'):
            left, right = ('⟨', '|') if token == r'\bra' else ('|', '⟩')
            return _node('mrow', _node('mo', text=left), self.atom(), _node('mo', text=right))
        if token in (r'\mathrm', r'\text', r'\unit', r'\si'):
            if self.pop() != '{':
                raise ValueError
            start = self.i
            while self.peek().isalpha():
                self.pop()
            word = ''.join(self.tokens[start:self.i])
            if self.peek() == '}' and (word in NAMES or word in UNITS or word == 'd'):
                self.pop()
                return _node('mi', text=word, mathvariant='normal')
            if token == r'\text' or word not in UNITS:
                raise ValueError
            children = [_node('mi', text=word)]
            while self.peek() != '}':
                op = self.pop()
                if op == '^' and children[-1].tag == 'mi':
                    children[-1] = _node('msup', children[-1], self.atom())
                elif op in ('/', r'\cdot'):
                    start = self.i
                    while self.peek().isalpha():
                        self.pop()
                    unit = ''.join(self.tokens[start:self.i])
                    if unit not in UNITS:
                        raise ValueError
                    children.extend((_node('mo', text='/' if op == '/' else '⋅'), _node('mi', text=unit)))
                else:
                    raise ValueError
            self.pop()
            return _node('mstyle', *children, mathvariant='normal')
        if token.startswith('\\'):
            command = token[1:]
            token = command if command in FUNCTIONS else COMMANDS[command]
        if token in OPERATORS:
            return _node('mo', text=token)
        if token.isdigit():
            return _node('mn', text=token)
        if token.isalpha() or token in FUNCTIONS:
            return _node('mi', text=token)
        raise ValueError


def _expression(block):
    if block.warning or block.kind != 'equation' or block.language.lower().split('-')[0] != 'en':
        raise ValueError
    if block.mathml:
        if len(block.mathml) > 65536 or '<!' in block.mathml:
            raise ValueError
        root = etree.fromstring(block.mathml.encode(), etree.XMLParser(resolve_entities=False, no_network=True))
        if etree.QName(root).localname != 'math':
            raise ValueError
        for node in root.iter():
            if not isinstance(node.tag, str) or etree.QName(node).namespace not in (None, MATH_NS):
                raise ValueError
            node.tag = etree.QName(node).localname
            for key in list(node.attrib):
                if key not in ('mathvariant', 'linethickness', 'encoding', 'accent', 'display', 'width'):
                    del node.attrib[key]
        etree.cleanup_namespaces(root)
        root.set('xmlns', MATH_NS)
        return root
    if not block.tex or len(block.tex) > 4096:
        raise ValueError
    parser = _TeX(block.tex)
    root = _node('math', parser.row(), xmlns=MATH_NS)
    if parser.peek():
        raise ValueError
    return root


def _identifier(word, upright):
    if upright and word in UNITS:
        return UNITS[word]
    if word in NAMES:
        return NAMES[word]
    if word in FUNCTIONS:
        return FUNCTIONS[word]
    if len(word) != 1 or not (word.lower() in GREEK or re.fullmatch('[a-zA-Z]', word)):
        raise ValueError
    return ('capital ' if word.isupper() else '') + GREEK.get(word.lower(), word.lower())


def _speak(node, upright=False):
    tag = node.tag
    word = (node.text or '').strip()
    upright = node.get('mathvariant', 'normal' if upright else '') == 'normal'
    if tag in ('mi', 'mn', 'mo', 'mtext') and not len(node):
        if tag == 'mn' and NUMBER.fullmatch(word):
            return word
        if tag in ('mi', 'mtext') and word not in OPERATORS:
            return _identifier(word, upright or tag == 'mtext')
        if tag in ('mo', 'mi'):
            return 'per' if upright and word == '/' else OPERATORS[word]
        raise ValueError
    if word or any((child.tail or '').strip() for child in node):
        raise ValueError
    if tag == 'mspace' and not len(node):
        return ''
    if tag == 'semantics' and len(node) and all(c.tag == 'annotation' and not len(c) for c in node[1:]):
        return _speak(node[0], upright)
    if tag == 'mover' and len(node) == 2 and node[1].tag == 'mo' and node[1].text in ('→', '⃗') and not len(node[1]):
        return f'vector {_speak(node[0], upright)} end vector'
    parts = [_speak(c, upright) for c in node]
    if tag in ('math', 'mrow', 'mstyle', 'msqrt'):
        row = ' '.join(filter(None, parts)).replace('per seconds squared', 'per second squared')
        if not row:
            raise ValueError
        return f'start square root {row} end square root' if tag == 'msqrt' else row
    if not all(parts):
        raise ValueError
    if tag == 'mfrac' and len(parts) == 2 and node.get('linethickness') not in ('0', '0pt'):
        return f'start fraction {parts[0]} over {parts[1]} end fraction'
    if tag in ('msubsup', 'munderover') and len(parts) == 3 and parts[0] in ('integral', 'sum', 'product'):
        return f'{parts[0]} from {parts[1]} to {parts[2]} of'
    if tag in ('msub', 'msup', 'msubsup') and len(parts) == (3 if tag == 'msubsup' else 2):
        base = parts[0]
        if node[0].tag == 'mrow' and len(node[0]) > 1:
            base = f'start group {base} end group'
        if tag != 'msup':
            base += f' subscript {parts[1]} end subscript'
        if tag == 'msup' and base in UNITS.values() and parts[-1] in ('2', '3'):
            return base + (' squared' if parts[-1] == '2' else ' cubed')
        if tag != 'msub':
            base += f' superscript {parts[-1]} end superscript'
        return base
    raise ValueError


def warning_text(block):
    location = re.split(r'[/\\]', block.location)[-1]
    location = ' '.join(re.sub(r'[^\w .,:#-]', ' ', location).split())[:100]
    return f'Equation at {location or "unknown location"} could not be verified.'


def render(block, context=''):
    """Read notation alone. Nearby definitions belong in the prose, not among operands."""
    try:
        root = _expression(block)
        spoken = _speak(root)
        return Reading(spoken, etree.tostring(root, encoding='unicode', with_tail=False))
    except (ValueError, IndexError, KeyError, RecursionError, etree.XMLSyntaxError):
        warning = warning_text(block)
        return Reading(warning, warning=warning)


_SIGNS = {'+': 'plus', '-': 'minus', '−': 'minus', '=': 'equals', '<': 'less than', '>': 'greater than',
          '≤': 'less than or equal to', '≥': 'greater than or equal to', '≠': 'not equal to',
          '±': 'plus or minus', '∓': 'minus or plus'}
_SIGN_WORDS = re.compile(r'\b(?:' + '|'.join(sorted(_SIGNS.values(), key=len, reverse=True)) + r')\b')


def script_matches(block, script, context=''):
    """Check exact scope against source, and sign polarity separately from the renderer."""
    reading = render(block, context)
    if reading.warning or reading.text != script:
        return False
    root = _expression(block)
    signs = [_SIGNS[n.text.strip()] for n in root.iter('mi', 'mo') if (n.text or '').strip() in _SIGNS]
    return signs == _SIGN_WORDS.findall(script)


_DIGITS = dict(zip('zero one two three four five six seven eight nine'.split(), '0123456789'))


def _tokens(text):
    for token in re.findall(r'[0-9]+(?:\.[0-9]+)?|[^\W\d_]+|[^\s]', text.casefold()):
        if token not in ('.', ',', '?', '!', ';', ':'):
            yield _DIGITS.get(token, OPERATORS.get(token, token))


def transcript_matches(script, transcript):
    """Treat the whole equation as critical. Never apply a prose WER threshold."""
    if not script or not transcript:
        return False
    expected = tuple(_tokens(script))
    return bool(expected) and expected == tuple(_tokens(transcript))
