"""Offline chapter navigation and searchable companion for block-aligned recordings."""
import re
import tempfile
import wave
from dataclasses import dataclass
from html import escape
from itertools import groupby
from pathlib import Path

from lxml import etree

from . import audio, math_speech


@dataclass(frozen=True)
class Edition:
    path: Path
    starts: dict[str, float]  # All source blocks, in seconds; first chunk only.
    chapters: tuple[tuple[float, float, str], ...]  # Probed M4B jumps.


KINDS = {'heading': 'Section', 'section': 'Section', 'equation': 'Equation',
         'proof': 'Proof', 'figure': 'Figure', 'caption': 'Caption'}


def _groups(items):
    for _, chunks in groupby(items, lambda t: t.block.id):
        takes = list(chunks)
        blocks = takes[0].blocks
        if any(not b.id for b in blocks) or any(t.blocks != blocks for t in takes):
            raise ValueError('Inconsistent block identity.')
        verified = len(blocks) == 1 and all(t.verified for t in takes)
        yield blocks, takes, verified


def _sources(items):
    # Expand only the text index, never the audio playlist.
    for blocks, chunks, verified in _groups(items):
        for index, block in enumerate(blocks):
            reasons = [t.additional_sources[index - 1][1] if index else t.reason for t in chunks]
            yield block, chunks, reasons, verified


def _public(value):
    # Diagnostics can include full paths (including spaces) from OS and encoder errors.
    return re.sub(r'(?i)(?:file:/{1,3}|[a-z]:[\\/]|\\\\|(?<!\w)/(?![ >]))[^\n]*',
                  '[local path omitted]', value)


def _label(block, index):
    kind = KINDS.get(block.kind)
    if block.kind == 'paragraph' and re.match(r'^\s*proof(?:\s+of\b|[.:\s]*$|[.:])', block.text, re.I):
        kind = 'Proof'
    if block.kind == 'paragraph' and re.match(r'^\s*fig(?:ure|\.)\s+\d', block.text, re.I):
        kind = 'Figure'
    if not kind:
        return ''
    text = ' '.join(block.text.split())[:60]
    return f'{kind} {index}: {text or _public(block.location)}'


def _append(output, path):
    # Copy only validated PCM, never filenames or arbitrary containers into FFmpeg.
    frames, layout = audio.wav_info(path)
    if layout != (24000, 1, 2):
        raise ValueError('Expected adjusted 24 kHz mono 16-bit WAV takes.')
    with wave.open(str(path), 'rb') as source:
        while data := source.readframes(24000):
            output.writeframesraw(data)
    return frames


def assemble_edition(folder, source, tracks, cover=None, *, study=False, commentary=None):
    """Use BookJob.block_takes tracks. commentary maps block IDs to ordered WAV paths
    played after the last source chunk. Use a private job folder under the render lock.
    """
    commentary = commentary or {}
    if commentary and not study:
        raise ValueError('Commentary belongs only in the study edition.')
    folder = Path(folder)
    name = 'study.m4b' if study else 'audiobook.m4b'
    starts, markers, jumps, mastered = {}, [], {}, []
    total = 0
    with tempfile.TemporaryDirectory(dir=folder) as work:
        work = Path(work)
        for title, items in tracks:
            raw = work / 'input.wav'
            with wave.open(str(raw), 'wb') as out:
                out.setparams((1, 2, 24000, 0, 'NONE', ''))
                frames = 0
                for blocks, chunks, verified in _groups(items):
                    label = ''
                    for block in blocks:
                        if block.id in starts:
                            raise ValueError('Block IDs must be unique and chunks consecutive.')
                        starts[block.id] = (total + frames) / 24000
                        label = label or _label(block, len(starts))
                    if not frames or label:
                        if not frames:
                            label = ' — '.join(filter(None, (' '.join(title.split()), label)))
                        for block in blocks:
                            jumps[block.id] = len(markers)
                        markers.append((total + frames, label or f'Chapter {len(mastered) + 1}'))
                    for take in chunks:
                        frames += _append(out, take.path)
                    if verified:
                        for path in commentary.get(blocks[0].id, ()):
                            frames += _append(out, path)
            if not frames:
                raise ValueError('Empty chapter.')
            # Loudness is matched per chapter, not per sentence. These filters do
            # not change tempo. Reject duration drift instead of scaling offsets.
            _, paths = audio.master(work, [(title, [raw])])[0]
            path = paths[0].replace(work / f'mastered-{len(mastered)}.wav')
            count, layout = audio.wav_info(path)
            if layout != (24000, 1, 2) or abs(count - frames) > 24:
                raise ValueError('Mastering changed the chapter time base.')
            total += count
            mastered.append((title, [path]))
        if commentary.keys() - starts.keys():
            raise ValueError('Unknown commentary anchor.')
        output, chapters = audio.assemble_indexed(work, source, mastered, cover, name, markers)
        for key, index in jumps.items():
            starts[key] = chapters[index][0]
        return Edition(output.replace(folder / name), starts, chapters)


# Rebuild presentation elements only. Never serialize input markup, namespaces,
# event handlers, styles, annotations, URLs or arbitrary attributes into HTML.
_MATH = set('math mrow mi mn mo mtext msup msub msubsup mfrac msqrt mroot mover munder '
            'munderover mtable mtr mtd mspace mstyle'.split())


def _math(block):
    xml = block.mathml or math_speech.render(block).mathml
    if not xml or len(xml) > 65536 or '<!' in xml or '<?' in xml:
        return ''

    def clean(node):
        tag = etree.QName(node)
        name = tag.localname
        if tag.namespace not in (None, math_speech.MATH_NS) or name not in _MATH:
            raise ValueError
        attrs = ''
        if node.get('mathvariant') in ('normal', 'italic', 'bold', 'double-struck', 'script'):
            attrs = f' mathvariant="{node.get("mathvariant")}"'
        body = escape(node.text or '') + ''.join(clean(c) + escape(c.tail or '') for c in node)
        return f'<{name}{attrs}>{body}</{name}>'

    try:
        root = etree.fromstring(xml.encode(), etree.XMLParser(no_network=True, resolve_entities=False))
        return clean(root) if etree.QName(root).localname == 'math' else ''
    except (ValueError, TypeError, etree.XMLSyntaxError, RecursionError):
        return ''


def _clock(seconds):
    minutes, ms = divmod(round(seconds * 1000), 60000)
    hours, minutes = divmod(minutes, 60)
    return f'{hours:02}:{minutes:02}:{ms // 1000:02}.{ms % 1000:03}'


def companion_html(source, tracks, faithful, study=None, *, commentary=None, corrections=None):
    """Return HTML text. Editions may be missing; notes are block ID -> plain text."""
    commentary, corrections = commentary or {}, corrections or {}
    toc, body, review = [], [], []
    number = 0
    for chapter, (title, items) in enumerate(tracks, 1):
        toc.append(f'<li><a href="#c{chapter}">{escape(title)}</a><ul>')
        body.append(f'<h2 tabindex="-1" id="c{chapter}">{escape(title)}</h2>')
        for block, chunks, reasons, verified in _sources(items):
            number += 1
            key = block.id
            label = _label(block, number)
            anchor = f'b{number}'
            body.append(f'<article id="{anchor}" tabindex="-1">')
            if label:
                toc.append(f'<li><a href="#{anchor}">{escape(label)}</a></li>')
                body.append(f'<h3>{escape(label)}</h3>')
            body.append(f'<p>Source: {escape(_public(block.location))}</p>')
            for name, edition in [('Faithful', faithful), ('Study', study)]:
                time = _clock(edition.starts[key]) if edition and key in edition.starts else 'not available'
                body.append(f'<span>{name}: {time}</span> ')
            body.append(f'<p>{escape(block.text)}</p>')
            if block.kind == 'equation':
                body.append(_math(block))
                body.append(f'<p>Narration: {escape(" ".join(t.text for t in chunks))}</p>')
            warnings = list(dict.fromkeys(filter(None, [block.warning, *reasons])))
            if warnings or key in corrections:
                review.append(f'<li><a href="#{anchor}">Passage {number}: {escape(_public(block.location))}</a></li>')
            for warning in warnings:
                body.append(f'<p><strong>Warning:</strong> {escape(_public(warning))}</p>')
            if key in corrections:
                body.append(f'<p><strong>Correction:</strong> {escape(corrections[key])}</p>')
            if verified and key in commentary:
                body.append('<aside aria-label="Optional study commentary"><strong>Optional study '
                            f'commentary (not source):</strong> {escape(commentary[key])}</aside>')
            body.append('</article>')
        toc.append('</ul></li>')
        body.append('<a href="#contents">Back to contents</a>')
    title = escape(source.title)
    return ''.join(['<!doctype html><html lang="en"><head><meta charset="utf-8">',
                    '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; base-uri \'none\'">',
                    '<meta name="viewport" content="width=device-width,initial-scale=1">',
                    f'<title>{title} — Audio companion</title></head><body>',
                    '<a href="#reading">Skip to text</a> <a href="#review">Warnings and corrections</a>',
                    f'<h1>{title}</h1><p>{escape(source.author)}</p>',
                    '<nav aria-label="Contents"><h2 id="contents" tabindex="-1">Contents</h2><ol>',
                    *toc, '</ol></nav><nav aria-label="Review"><h2 id="review" tabindex="-1">',
                    'Warnings and corrections</h2><ul>', *review, '</ul></nav>',
                    '<main id="reading" tabindex="-1">', *body, '</main></body></html>'])
