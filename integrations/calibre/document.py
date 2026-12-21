"""Source records. No speech, generated explanations or executable document content."""
import re
from collections import Counter
from dataclasses import dataclass, replace

from lxml import etree


@dataclass(frozen=True)
class SourceItem:
    location: str
    status: str  # readable, excluded, blank or unresolved
    reason: str = ''


@dataclass(frozen=True)
class Block:
    id: str
    kind: str
    location: str
    text: str
    language: str = 'en'
    mathml: str = ''
    tex: str = ''
    warning: str = ''
    emphasis: bool = False
    href: str = ''
    separator: str = '\n\n'
    bbox: tuple[float, float, float, float] | None = None  # Displayed PDF points, top-left origin
    confidence: float | None = None  # OCR score, not mathematical correctness


PARAGRAPHS = {'p', 'div', 'li', 'section', 'article', 'aside', 'br', 'tr', 'blockquote',
              'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'caption', 'figcaption', 'pre', 'dt', 'dd'}
SCENE = re.compile(r'(?:[*#•⁂❦]\s*){3,}|[⁂❦]')
TEX = re.compile(r'(?<!\\)(\\\(|\\\[|\$\$|\$(?=\S))')
MAX_INLINE = 512
# These are review signals, not a grammar for inferring speech or grouping.
OPERATOR = r'[=<>≤≥≠≈±∓∑∫√∞∇∂∏∝∈∉≡⊗∮∧∨∀∃∣∥∠∼≃≅≪≫⊂⊃⊆⊇∪∩⇒⇔→↔×÷−∗⋅^⁰¹²³⁴-⁹₀-₉]'
VARIABLE = r'[a-zA-Zα-ωΑ-Ω𝒜-𝟿]'
ATOM = rf'(?:\b(?!(?:is|in|of|an|to|as|at|on|by|or|it|if|we|be)\b){VARIABLE}{{1,2}}(?![a-zA-Zα-ωΑ-Ω])|\b\d+(?:\.\d+)?)'
NOTATION = re.compile(rf'https?://\S+|(?:{ATOM}\s*)?{OPERATOR}+(?:\s*{ATOM})?'
                      rf'|{ATOM}\s*\+\s*{ATOM}|\b{VARIABLE}(?:\s+[-/]\s+|_)(?:{VARIABLE}|\d+)\b')
# Every TeX opener or NOTATION match contains one of these characters.
MARKER = re.compile(OPERATOR + r'|[\\$+_/-]')
CLOSERS = {r'\(': r'\)', r'\[': r'\]', '$$': '$$', '$': '$'}
XML_LANG = '{http://www.w3.org/XML/1998/namespace}lang'
EPUB_TYPE = '{http://www.idpf.org/2007/ops}type'


def _plain(text, source):
    start = 0
    for match in NOTATION.finditer(text):
        if match.group().startswith(('https://', 'http://')):
            continue
        if match.start() > start:
            yield replace(source, text=text[start:match.start()])
        yield replace(source, kind='equation', text=match.group(), warning='Unstructured notation')
        start = match.end()
    if start < len(text):
        yield replace(source, text=text[start:])


def _parts(text, source):
    start = search = 0
    while match := TEX.search(text, search):
        opener = match.group()
        search = match.end()
        closer = CLOSERS[opener]
        end = text.find(closer, search, search + MAX_INLINE + len(closer))
        if opener == '$':
            # A rejected price must not consume the start of a later expression.
            if end <= search or text[end - 1].isspace() or text[end - 1] == '\\':
                continue
            candidate = text[search:end]
            if (text[end + 1:end + 2].isdigit() or '\n' in candidate
                    or re.search(r'\b[A-Za-z]{3,}\s+[A-Za-z]{3,}\b', candidate) and '\\' not in candidate
                    or candidate[0].isdigit() and re.search(r'[,;:–—]|\s+[A-Za-z]{2,}\b|[-/]$', candidate)):
                continue
        yield from _plain(text[start:match.start()], source)
        if end < 0:
            yield replace(source, kind='equation', text=opener, warning='Unclosed or oversized TeX expression')
            start = search
            continue
        start = search = end + len(closer)
        tex = text[match.end():end].strip()
        yield replace(source, kind='equation', text=text[match.start():start], tex=tex,
                      warning='' if tex else 'Empty TeX expression')
    yield from _plain(text[start:], source)


def sections(body, name, anchors, language='en'):
    """Yield (TOC title or None, block tuple) in document order, including inline runs."""
    counts = Counter()
    blocks = []
    title = None
    separator = '\n\n'

    def emit(block, text=None):
        nonlocal separator
        plain = text is not None
        if not plain:
            text = block.text
        trailing_space = text and text[-1].isspace()
        if block.kind not in ('equation', 'scene-break'):
            if not text.strip():
                separator = separator or (' ' if text else '')
                return
            if text[0].isspace():
                separator = separator or ' '
            text = ' '.join(text.split())
        if (block.warning == 'Unstructured notation' and blocks and '\n' not in separator
                and blocks[-1].warning in ('Unstructured notation', 'Unclosed or oversized TeX expression')
                and blocks[-1].location == block.location and len(blocks[-1].text) + len(text) < MAX_INLINE):
            blocks[-1] = replace(blocks[-1], text=blocks[-1].text + separator + text)
            separator = ''
            return
        counts[block.location] += 1
        key = f'{block.location}:{counts[block.location]}'
        if plain:
            blocks.append(Block(key, block.kind, block.location, text, block.language,
                                emphasis=block.emphasis, href=block.href, separator=separator))
        else:
            blocks.append(replace(block, id=key, text=text, separator=separator))
        separator = ' ' if trailing_space else ''
        if block.kind == 'scene-break':
            separator = '\n\n\n'

    def emit_text(text, source):
        if not MARKER.search(text):
            emit(source, text)
        else:
            for part in _parts(text, source):
                emit(part)

    image = None

    def finish_section():
        nonlocal image
        if image and not any(b.kind not in ('caption', 'heading', 'scene-break') for b in blocks):
            emit(replace(image, kind='warning', text='Warning. Check the image in the original book.',
                         warning='Image-only section. Check the original for scanned text.'))
        image = None
        return title, tuple(blocks)

    def visit(node, source):
        nonlocal title, separator, image
        if not isinstance(node.tag, str):
            return
        tag = etree.QName(node).localname.lower()
        classes = node.get('class', '').lower().split()
        role = node.get('role', '')
        script = tag == 'script' and node.get('type', '').lower().startswith('math/tex')
        if (tag in ('nav', 'style', 'noscript') or (tag == 'script' and not script)
                or 'hidden' in node.attrib or role == 'doc-backlink'):
            return
        anchor = node.get('id') or node.get('name')
        label = anchors.get((name, anchor)) if anchor else None
        if label:
            yield finish_section()
            blocks.clear()
            title = label
            separator = '\n\n'
        location = source.location
        if anchor:
            location = f'{name}#{anchor}'
        elif '#' not in location and (tag in PARAGRAPHS or not location):
            location = f'{name}:line {node.sourceline or 1}'
        kind = source.kind
        if tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            kind = 'heading'
        elif (role in ('doc-footnote', 'doc-endnotes', 'doc-endnote', 'note') or 'footnotes' in classes
              or {'footnote', 'endnote', 'rearnote', 'note'}.intersection(node.get(EPUB_TYPE, '').split())):
            kind = 'note'
        elif tag in ('caption', 'figcaption') or 'caption' in classes:
            kind = 'caption'
        elif tag == 'a' and node.get('href'):
            kind = 'reference'
        source = Block('', kind, location, '', href=node.get('href', source.href),
                       language=node.get(XML_LANG) or node.get('lang') or source.language,
                       emphasis=source.emphasis or tag in ('strong', 'em', 'i', 'b'))
        if tag == 'hr' or 'scene-break' in classes:
            emit(replace(source, kind='scene-break'))
            return
        if (tag in ('sub', 'sup') and kind != 'reference' and blocks and not separator
                and not node.xpath('.//*[local-name()="a" or local-name()="math"]')):
            value = ''.join(node.itertext()).strip()
            previous = blocks[-1]
            base = re.search(ATOM + '$', previous.text) if previous.kind != 'equation' else None
            if (base or previous.warning == 'Unstructured notation') and value and value.lower() not in ('st', 'nd', 'rd', 'th'):
                notation = f'<{tag}>{value}</{tag}>'
                if base and base.start():
                    prefix = previous.text[:base.start()]
                    blocks[-1] = replace(previous, text=prefix.rstrip())
                    separator = ' ' if prefix[-1].isspace() else ''
                    emit(replace(source, kind='equation', text=base.group() + notation, warning='Unstructured notation'))
                else:
                    blocks[-1] = replace(previous, kind='equation', text=previous.text + notation,
                                         warning='Unstructured notation')
                return
        if tag == 'math':
            xml = etree.tostring(node, encoding='unicode', with_tail=False)
            tex = next((a.text.strip() for a in node.xpath('.//*[local-name()="annotation"]')
                        if a.text and a.get('encoding', '').lower().endswith('tex')), '')
            alt = node.get('alttext') or tex or ''.join(node.itertext()).strip()
            emit(replace(source, kind='equation', text=alt, mathml=xml, tex=tex,
                         warning='' if len(node) and alt else 'Incomplete MathML'))
            return
        tex = node.get('data-tex') or node.get('data-latex') or (node.text if script else '')
        if script or tex:
            emit(replace(source, kind='equation', text=tex or '', tex=(tex or '').strip(),
                         warning='' if tex and tex.strip() else 'Empty TeX expression'))
            return
        marked_math = role == 'math' or {'math', 'equation', 'formula'}.intersection(classes)
        if tag in ('img', 'svg', 'object'):
            alt = node.get('alt') or node.get('aria-label') or ''
            if TEX.match(alt):
                for part in _parts(alt, source):
                    emit(part)
            elif marked_math or re.search(r'(?:math|equation|formula)', ' '.join(classes + [alt, node.get('src', '')]), re.I):
                emit(replace(source, kind='equation', text=alt, warning='Equation image without structured notation'))
            elif (role not in ('presentation', 'none', 'doc-cover') and node.get('aria-hidden') != 'true'
                  and not {'decorative', 'ornament', 'spacer', 'cover'}.intersection(classes)):
                image = source
                if alt:
                    emit(replace(source, kind='caption', text=alt))
            return
        if marked_math and not node.xpath('.//*[local-name()="math" or @data-tex or @data-latex or local-name()="script"]'):
            raw = ''.join(node.itertext()).strip()
            if not TEX.search(raw):
                emit(replace(source, kind='equation', text=raw, warning='Unstructured equation'))
                return
        if tag in PARAGRAPHS and separator != '\n\n\n':
            separator = '\n\n'
        if tag in ('td', 'th'):
            separator = separator or ' '
        if not len(node) and SCENE.fullmatch((node.text or '').strip()):
            emit(replace(source, kind='scene-break', text=node.text.strip()))
            return
        if node.text:
            emit_text(node.text, source)
        for child in node:
            yield from visit(child, source)
            if child.tail:
                emit_text(child.tail, source)
        if tag in PARAGRAPHS and separator != '\n\n\n':
            separator = '\n\n'

    yield from visit(body, Block('', 'paragraph', '', '', language))
    yield finish_section()


def chapter_text(blocks):
    return ''.join(b.separator + (b.text if b.kind != 'equation' else f'[Equation at {b.location}]')
                   for b in blocks if b.kind != 'scene-break').strip()
