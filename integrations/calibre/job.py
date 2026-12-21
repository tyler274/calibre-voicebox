import hashlib
import json
import re
import shutil
from dataclasses import asdict, dataclass, field, replace
from http.client import HTTPException
from itertools import groupby
import wave

from . import audio, delivery, director, math_speech, navigation, readalong, study
from .document import Block
from pathlib import Path

from calibre.utils.lock import ExclusiveFile

from .audio import assemble, check_tools, speech
from .delivery import NeedsReview


@dataclass(frozen=True)
class Chapter:
    title: str
    text: str
    blocks: tuple = ()


def technical(chapters):
    return any(b.kind in ('equation', 'proof', 'table', 'figure') or b.warning
               for chapter in chapters for b in chapter.blocks)


@dataclass(frozen=True)
class BlockTake:
    block: Block
    text: str  # Actual narration, including any spoken warning, never substituted source.
    path: Path
    reason: str
    additional_sources: tuple[tuple[Block, str], ...] = ()
    transcript_issue: str = ''  # Independent of the reason for substituting a spoken warning.

    @property
    def blocks(self):
        """Source anchors sharing this one playback interval, in reading order."""
        return (self.block,) + tuple(b for b, _ in self.additional_sources)

    @property
    def verified(self):
        return not self.reason and not self.transcript_issue


class UncheckedTake(ValueError):
    """The audio is cached. Retry transcription when the service recovers."""


def require_transcript(issue, location):
    if issue.startswith('Unchecked'):
        raise UncheckedTake(f'{location}: take saved but unchecked. Restore Whisper Base and resume.')
    if issue:
        raise NeedsReview(f'{location}: {issue}')


def preflight(root, chapters, languages, directed, profiles, *, unattended=False):
    check_tools()
    if any(lang.lower().split('-')[0] not in ('eng', 'en', 'und') for lang in languages if lang):
        raise ValueError('Only English books are supported. Check the book language in Calibre.')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Allow for cached takes, mastered PCM and AAC at roughly 12 characters per second.
    required = 64 * 1024**2 + sum(len(ch.text) for ch in chapters) * (9000 if directed else 5000)
    if shutil.disk_usage(root).free < required:
        raise ValueError(f'Allow about {required / 1024**3:.2f} GiB free in the Calibre cache for this book.')
    models = json.loads(audio.request('/models/status'))['models']

    def ready(model):
        return model.get('available', True) and model.get('downloaded') and not model.get('downloading')

    compatible = []
    for profile in profiles:
        if (profile.get('language') or 'en').lower().split('-')[0] not in ('eng', 'en'):
            continue
        engine = profile.get('default_engine') or profile.get('preset_engine') or 'qwen'
        kind = profile.get('voice_type', 'cloned')
        if kind == 'cloned' and not profile.get('sample_count', 1):
            continue
        if kind == 'preset' and (engine != profile.get('preset_engine') or not profile.get('preset_voice_id')):
            continue
        size = profile.get('default_model_size')
        model = next((m for m in models if m.get('engine') == engine and
                      (not size or size == 'default' or m['model_name'].endswith('-' + size))), None)
        if model and ready(model):
            compatible.append(profile)
    if not compatible:
        raise ValueError('Choose an English narrator with a voice sample or preset and download its model in Voicebox.')
    structured = technical(chapters)
    if directed or structured or unattended:
        if not any(m['model_name'] == 'whisper-base' and ready(m) for m in models):
            raise ValueError('Download Whisper Base in Voicebox to check narration.')
    if directed and not structured:
        try:
            if not any(m['name'] == director.MODEL for m in director.ollama('/api/tags')['models']):
                raise ValueError('Model missing')
        except (OSError, HTTPException, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f'Start local Ollama with {director.MODEL}, then retry or turn off direction in Review.') from exc
    return compatible


@dataclass(frozen=True)
class Narrator:
    profile: str
    engine: str
    revision: str
    size: str = ''


@dataclass(frozen=True)
class Source:
    library: str
    book_id: int
    uuid: str
    fingerprint: str
    title: str
    author: str
    format: str = ''

    def cache_identity(self):
        # Existing takes and cast settings already key on the input bytes.
        identity = asdict(self)
        del identity['format']
        return identity


@dataclass(frozen=True)
class BookJob:
    source: Source
    narrator: Narrator
    chapters: tuple[Chapter, ...]
    unattended: bool = False
    approved_warnings: frozenset[str] = frozenset()
    # Populated on the render thread and presented by the completion callback.
    timing_issues: list[str] = field(default_factory=list, compare=False, repr=False)

    def selection(self, selected):
        indices = tuple(range(len(self.chapters)) if selected is None else selected)
        if (not indices or len(set(indices)) != len(indices)
                or any(i < 0 or i >= len(self.chapters) for i in indices)
                or self.unattended and indices != tuple(sorted(indices))):
            raise NeedsReview('Check the selected chapters and their reading order.')
        return indices

    def scripts(self):
        # Keep 1.1 and 1.2 cache keys stable when only source metadata changes.
        return [dict(title=c.title, text=c.text) for c in self.chapters]

    def directory(self, root):
        return Path(root) / digest(dict(source=self.source.cache_identity(), narrator=asdict(self.narrator),
                                        chapters=self.scripts()))

    def block_takes(self, root, stop, progress, selected=None, scene=None):
        """Return [(chapter title, [BlockTake, ...])] in reading order, or None on cancel.

        Play each take once; index every source in take.blocks at its timestamp.
        Grouped warnings are unverified for every member. Repeated IDs denote
        consecutive chunks; check all before study use. WAVs live in directory(root).
        """
        folder = self.directory(root)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with ExclusiveFile(str(folder / 'render.lock'), timeout=0):
            return self._blocks(folder, stop, progress, selected, scene)

    def _blocks(self, folder, stop, progress, selected, scene):
        tracks = []
        for i in self.selection(selected):
            chapter = self.chapters[i]
            blocks = chapter.blocks or (Block(f'chapter:{i+1}', 'paragraph', chapter.title, chapter.text),)
            expected = list(spoken_blocks(blocks, i, scene))
            if self.unattended:
                for _, block in expected:
                    if block.warning and block.id not in self.approved_warnings:
                        raise NeedsReview(f'{block.location}: {block.warning} Review or exclude this passage.')
            results = []
            warnings = []

            def flush_warnings():
                if warnings:
                    first, reason = warnings[0]
                    text = math_speech.warning_text(first)
                    for take in narrate_text(folder, first, text, reason, self.narrator, stop, strict=self.unattended):
                        results.append(replace(take, additional_sources=tuple(warnings[1:])))
                    warnings.clear()

            previous = -1
            for j, block in expected:
                if stop.is_set():
                    return None
                if warnings and (block.kind != 'equation' or not block.location
                                 or block.location != warnings[0][0].location
                                 or any('\n' in b.separator or b.kind == 'scene-break' for b in blocks[previous+1:j+1])):
                    flush_warnings()
                previous = j
                if not warnings:
                    progress(f'Chapter {i+1}/{len(self.chapters)}: {chapter.title} · {block.location}')
                if block.kind == 'equation':
                    context = ' '.join(b.text[:500] for b in blocks[max(0, j-1):j+2]
                                       if b.kind == 'paragraph' and not b.warning)
                    take, reason = equation_take(folder, block, context, self.narrator, stop, strict=self.unattended)
                    if stop.is_set():
                        return None
                    if reason:
                        if self.unattended and block.id not in self.approved_warnings:
                            require_transcript(reason, block.location)
                        warnings.append((block, reason))
                        continue
                    flush_warnings()
                    results.append(take)
                else:
                    text = f'Passage at {block.location} could not be verified.' if block.warning else block.text
                    results.extend(narrate_text(folder, block, text, block.warning, self.narrator, stop,
                                                strict=self.unattended))
            flush_warnings()
            if stop.is_set():
                return None
            if not results:
                raise ValueError(f'No speakable content in {chapter.title}.')
            check_block_coverage(expected, results, chapter.title)
            tracks.append((chapter.title, results))
        return tracks

    def editions(self, db, root, cover, stop, progress, *, repair=(), correction=None):
        """Publish independently. Keep takes, indexes and corrections under one render lock."""
        check_tools()
        folder = self.directory(root)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with ExclusiveFile(str(folder / 'render.lock'), timeout=0):
            selection = [digest(asdict(chapter)) for chapter in self.chapters]
            plan = delivery.publication(db, self.source, selection, asdict(self.narrator),
                                        repair, correction, folder / 'corrections.json')
            existing = plan.existing
            wanted = set(plan.intent['pending'])
            edits = plan.intent['edits']
            chapters = corrected_chapters(self.chapters, edits)
            if not wanted:
                plan.record(db, self.source)
                return 'All output slots are occupied. Use Review to repair Voicebox files.'
            notes = []
            tracks = replace(self, chapters=chapters)._blocks(folder, stop, progress, None, None)
            if tracks is None or stop.is_set():
                return None
            flagged = [t for _, items in tracks for t in items if not t.verified]
            if any(t.reason.startswith('Unchecked') and t.block.kind != 'equation' for t in flagged):
                raise ValueError('Take saved but unchecked. Restore Whisper Base and start again to resume.')
            if edits:
                verified = {b.id for _, items in tracks for t in items if t.verified for b in t.blocks}
                if edits.keys() - verified or any(b.id in edits for t in flagged for b in t.blocks):
                    raise ValueError('Correction could not be verified. No recordings changed.')
            plan.record(db, self.source)
            if flagged:
                notes.append(f'{len(flagged)} flagged takes. See companion for locations.')

            def publish(name, value, provisional=False):
                if stop.is_set():
                    return False
                try:
                    delivery.attach(db, self.source, publication=plan.intent['id'],
                                    provisional=provisional, **{name: value})
                except delivery.NeedsReview:
                    raise
                except Exception as exc:
                    notes.append(f'{name}: {exc}')
                    return False
                notes.append(f'{name.capitalize()} attached.')
                return True

            def recording(name, commentary=None, scripts=None):
                progress(f'Mastering and checking {name} edition…')
                edition = navigation.assemble_edition(folder, self.source, tracks, cover,
                                                     study=name == 'study', commentary=commentary)
                if name in wanted:
                    try:
                        retained = readalong.retain_edition(root, self.source, name, tracks, edition, scripts)
                    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                        retained = None
                        notes.append(f'{name}: unable to retain exact timings: {exc}')
                    if publish(name, edition.path):
                        if retained:
                            try:
                                readalong.save_edition(root, self.source, name, tracks, edition, scripts,
                                                       retained=retained)
                            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                                notes.append(f'{name}: {exc}. Open Read along to repair timings offline.')
                        return edition
                elif fingerprint(existing[name]) == fingerprint(edition.path):
                    # Never claim timestamps for another narrator, selection or book.
                    return edition
                else:
                    notes.append(f'Existing {name} differs; its timestamps are unavailable.')

            faithful = other = None
            if 'faithful' in wanted or 'companion' in wanted:
                faithful = recording('faithful')
                if 'faithful' in wanted and not faithful:
                    return ' '.join(notes)
            text = {}
            if not stop.is_set() and wanted & {'study', 'companion'}:
                try:
                    paths, text, issues = self._commentary(folder, tracks, stop, progress)
                    if issues:
                        notes.append(f'{len(issues)} study omissions. {next(iter(issues.values()))}')
                    if paths and not stop.is_set():
                        other = recording('study', paths, text)
                    elif 'study' in wanted:
                        notes.append('No verified commentary. No study edition published.')
                except delivery.NeedsReview:
                    raise
                except Exception as exc:
                    notes.append(f'Study unavailable: {exc}')
            if not stop.is_set() and 'companion' in wanted:
                # Display original source alongside explicit corrections, not two copies of the edit.
                originals = {b.id: b for ch in self.chapters for b in ch.blocks if b.id in edits}
                indexed = [(title, [replace(t, block=originals.get(t.block.id, t.block)) for t in items])
                           for title, items in tracks]
                html = navigation.companion_html(self.source, indexed, faithful, other,
                                                 commentary=text if other else {}, corrections=edits)
                publish('companion', html, provisional='study' in wanted and not other)
            elif other and 'companion' in existing and 'study' in wanted:
                notes.append('Existing companion unchanged. Use Review to refresh owned timestamps.')
            return ' '.join(notes)

    def _commentary(self, folder, tracks, stop, progress):
        plan = study.plan(tracks, folder, stop, progress)
        paths, text = {}, {}
        if plan is None:
            return paths, text, {}
        # Navigation suppresses inserts for grouped warnings and failed chunks.
        # Apply the same rule before deciding there is a distinct study recording.
        excluded = {b.id for _, items in tracks for t in items if t.additional_sources or not t.verified
                    for b in t.blocks}
        eligible = {t.block.id for _, items in tracks for t in items} - excluded
        for key, script in plan.commentary.items():
            if stop.is_set():
                break
            if key not in eligible or not re.fullmatch(r'Study commentary\. .+\. Return to the source\.', script):
                plan.issues[key] = 'Unlabelled commentary omitted.'
                continue
            # Check both boundaries and every word, not just average prose error.
            take = Take(script, self.narrator, 1, .95, 400, False)
            result = checked_take(folder, take, stop, critical=True, strict=self.unattended)
            if result and not result[1]:
                paths[key], text[key] = [result[0]], script
            else:
                plan.issues[key] = 'Commentary transcript not verified.'
        return paths, text, plan.issues

    def _faithful(self, root, cover, stop, progress, selected=None, scene=None, require_complete=False):
        folder = self.directory(root)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with ExclusiveFile(str(folder / 'render.lock'), timeout=0):
            chapters = self._blocks(folder, stop, progress, selected, scene)
            if chapters is None or stop.is_set():
                return None
            if require_complete:
                for _, items in chapters:
                    for take in items:
                        require_transcript(take.transcript_issue, take.block.location)
            tracks = [(title, [t.path for t in items]) for title, items in chapters]
            review = [(title, t.text, t.reason, t.path) for title, items in chapters for t in items if t.reason]
            progress('Matching chapter loudness and checking M4B…')
            output = assemble(folder, self.source, audio.master(folder, tracks), cover,
                              'preview.m4b' if scene else 'audiobook.m4b')
            return None if stop.is_set() else (output, review)

    def render(self, root, cover, stop, progress):
        check_tools()
        if technical(self.chapters):
            result = self._faithful(root, cover, stop, progress)
            return result[0] if result else None
        folder = self.directory(root)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with ExclusiveFile(str(folder / 'render.lock'), timeout=0):
            completed = folder / 'completed.json'
            hashes = json.loads(completed.read_text()) if completed.exists() else {}
            passages = []
            for index, chapter in enumerate(self.chapters, 1):
                parts = list(split_text(chapter.text))
                check_spans(chapter.text, parts, chapter.title)
                playlist = []
                for number, part in enumerate(parts, 1):
                    if stop.is_set():
                        return None
                    progress(f'Chapter {index}/{len(self.chapters)}: {chapter.title} '
                             f'(part {number}/{len(parts)})')
                    key = hashlib.sha256(part.encode()).hexdigest()
                    path = folder / f'{index}-{number}-{key}.wav'
                    take = Take(part, self.narrator, 1, 1, 0, False)
                    result = checked_take(folder, take, stop, plain_path=path,
                                          prior_hash=hashes.get(path.name), strict=self.unattended)
                    if result is None:
                        return None
                    if self.unattended:
                        require_transcript(result[1], f'{chapter.title}, part {number}')
                    playlist.append((part, path))
                passages.append((chapter.title, playlist))
            if stop.is_set():
                return None
            tracks = fiction_tracks(self.chapters, passages)
            progress('Encoding and checking M4B…' if self.unattended else 'Encoding M4B with unchecked narration…')
            output = assemble(folder, self.source, tracks, cover, unchecked=not self.unattended)
            if stop.is_set():
                return None
            self._index_fiction(root, output, passages, progress, [] if self.unattended else None)
            return output

    def _index_fiction(self, root, output, passages, progress, directions):
        self.timing_issues.clear()
        retained = None
        try:
            retained = readalong.retain_fiction(root, self.source, output, passages, directions)
            readalong.save_fiction(root, self.source, output, passages, retained=retained)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            remedy = ('Open Read along to repair timings offline.' if retained else
                      'Exact sync unavailable. Check FFprobe and profile space.')
            self.timing_issues.append(f'Read along: {exc}. {remedy}')
            progress(self.timing_issues[-1])

    def plan_directory(self, root):
        key = digest([director.MODEL, self.source.cache_identity(), self.scripts()])
        folder = readalong.state_root(root) / 'direction' / key
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        legacy = Path(root) / key / 'plan.json'
        target = folder / 'plan.json'
        if not target.exists() and legacy.is_file():
            with ExclusiveFile(str(folder / 'render.lock'), timeout=0):
                if not target.exists():
                    director.NarrationPlan(**json.loads(legacy.read_text('utf-8'))).save(target)
        return folder

    def direct(self, root, stop, progress):
        if technical(self.chapters):
            return director.NarrationPlan()
        folder = self.plan_directory(root)
        with ExclusiveFile(str(folder / 'render.lock'), timeout=0):
            return director.analyze(list(director.passages(self.chapters)), folder / 'plan.json', stop, progress)

    def update_cast(self, root, overrides, *, pronunciations=None):
        folder = self.plan_directory(root)
        with ExclusiveFile(str(folder / 'render.lock'), timeout=0):
            path = folder / 'plan.json'
            plan = director.NarrationPlan(**json.loads(path.read_text(encoding='utf-8')))
            plan.overrides = overrides
            if pronunciations is not None:
                plan.pronunciations = pronunciations
                plan.spoken_text('')  # Validate the entire book lexicon before replacing either setting.
            plan.save(path)

    def directed(self, root, cover, stop, progress, voices, selected, scene=None, *, require_complete=False):
        check_tools()
        selected = self.selection(selected)
        require_complete = require_complete or self.unattended
        if technical(self.chapters):
            return self._faithful(root, cover, stop, progress, selected, scene, require_complete)
        settings = self.plan_directory(root)
        folder = Path(root) / settings.name
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        parts = list(director.passages(self.chapters))
        with ExclusiveFile(str(settings / 'render.lock'), timeout=0):
            plan = director.analyze(parts, settings / 'plan.json', stop, progress)
            if plan is None or stop.is_set():
                return None
            # Only successful director batches are checkpointed, including genuinely ambiguous cues.
            checkpoint = settings / 'plan.json'
            saved = json.loads(checkpoint.read_text(encoding='utf-8')) if checkpoint.exists() else {}
            degraded = set(saved.get('cues', {})) != {p.id for p in parts}
            if degraded and require_complete:
                raise ValueError('Direction incomplete. Check local Ollama and start again to resume.')
            review, passages, directions = [], [], []
            verified = True
            by_chapter = {}
            for p in parts:
                if not scene or p.scene == scene:
                    by_chapter.setdefault(int(p.scene.split('.')[0])-1, []).append(p)
            for i in selected:
                chapter = self.chapters[i]
                originals = []
                passages.append((chapter.title, originals))
                script = list(takes(by_chapter.get(i, ()), chapter.text, plan, self.narrator, voices))
                if not scene:
                    check_spans(chapter.text, script, chapter.title, plan)
                for take in script:
                    if stop.is_set():
                        return None
                    progress(f'Chapter {i+1}/{len(self.chapters)}: {chapter.title} · {take.text[:65]}')
                    result = checked_take(folder, take, stop, strict=require_complete)
                    if result is None:
                        return None
                    path, reason = result
                    originals.append((chapter.text[take.source_start:take.source_end], path))
                    verified = verified and not reason
                    directions.append(dict(scene=take.scene, speaker=take.speaker, mood=take.mood,
                                           intensity=take.intensity, uncertain=take.uncertain or degraded))
                    reasons = [reason] if reason else []
                    if require_complete:
                        require_transcript(reason, f'{chapter.title}, character {take.source_start}')
                    if degraded:
                        reasons.append('Incomplete Ollama direction')
                    elif take.uncertain:
                        reasons.append('Uncertain direction, read neutrally')
                    if reasons:
                        review.append((chapter.title, take.text, '; '.join(reasons), path))
            if stop.is_set():
                return None
            tracks = fiction_tracks((self.chapters[i] for i in selected), passages, scene)
            progress('Matching chapter loudness and checking M4B…')
            output = assemble(folder, self.source, audio.master(folder, tracks), cover,
                              'preview.m4b' if scene else 'audiobook.m4b')
            if stop.is_set():
                return None
            if not scene:
                self._index_fiction(root, output, passages, progress, directions if verified else None)
            return output, review

    def attach(self, db, output):
        delivery.attach(db, self.source, faithful=output)


def spoken_blocks(blocks, index, scene):
    number = 1
    for j, block in enumerate(blocks):
        if block.kind == 'scene-break':
            continue
        if j and '\n\n\n' in block.separator:
            number += 1
        if scene and scene != f'{index+1}.{number}':
            continue
        if block.kind != 'equation' and not block.warning and re.fullmatch(r'[.,;:!?\s]+', block.text):
            continue  # A pause covers punctuation-only inline fragments.
        yield j, block


def check_spans(source, parts, location, plan=None):
    """Match speech to ordered, non-overlapping source intervals, allowing only whitespace gaps."""
    cursor = 0
    for part in parts:
        while cursor < len(source) and source[cursor].isspace():
            cursor += 1
        if plan is not None:
            end = part.source_end
            if (part.source_start != cursor or not end or not cursor < end <= len(source)
                    or part.text != plan.spoken_text(source[cursor:end])):
                raise NeedsReview(f'{location}: directed passage out of order or altered at character {cursor}.')
            cursor = end
        else:
            if not part or not source.startswith(part, cursor):
                raise NeedsReview(f'{location}: missing or repeated passage at character {cursor}.')
            cursor += len(part)
    if source[cursor:].strip():
        raise NeedsReview(f'{location}: missing narration after character {cursor}.')


def fiction_tracks(chapters, passages, scene=None):
    tracks = []
    for chapter, (title, playlist) in zip(chapters, passages, strict=True):
        if not playlist or title != chapter.title:
            raise NeedsReview(f'Missing or unexpected chapter: {chapter.title}.')
        if not scene:
            check_spans(chapter.text, (text for text, _ in playlist), title)
        tracks.append((title, [path for _, path in playlist]))
    return tracks


def check_block_coverage(expected, results, title):
    cursor = 0
    for _, chunks in groupby(results, lambda take: take.block.id):
        first, *rest = chunks
        sources = first.blocks
        if (sources != tuple(b for _, b in expected[cursor:cursor+len(sources)])
                or any(t.blocks != sources for t in rest)):
            raise NeedsReview(f'{title}: source blocks missing or out of order at {first.block.location}.')
        cursor += len(sources)
        block = first.block
        if block.kind == 'equation':
            if first.verified:
                if rest or len(sources) != 1:
                    raise NeedsReview(f'{block.location}: duplicated equation.')
                continue
            text = math_speech.warning_text(block)
        else:
            text = f'Passage at {block.location} could not be verified.' if block.warning else block.text
        check_spans(text, (t.text for t in (first, *rest)), block.location)
    if cursor != len(expected):
        raise NeedsReview(f'{title}: missing narration at {expected[cursor][1].location}.')


def corrected_chapters(chapters, edits):
    remaining = set(edits)
    result = []
    for chapter in chapters:
        blocks = []
        for block in chapter.blocks:
            if block.id in edits:
                remaining.remove(block.id)
                value = edits[block.id].strip()
                if not value or block.kind == 'scene-break':
                    raise ValueError('Enter a nonempty correction for a spoken passage.')
                equation = block.kind == 'equation'
                block = replace(block, text=value, warning='', mathml='', tex=value if equation else '')
            blocks.append(block)
        result.append(replace(chapter, blocks=tuple(blocks)))
    if remaining:
        raise ValueError('Correction no longer matches this chapter selection.')
    return tuple(result)


@dataclass(frozen=True)
class Take:
    text: str
    voice: Narrator
    pitch: float
    tempo: float
    pause: int
    uncertain: bool
    # Half-open Python character offsets into Chapter.text for directed fiction only.
    source_start: int | None = None
    source_end: int | None = None
    scene: str = ''
    speaker: str = 'narrator'
    mood: str = 'neutral'
    intensity: int = 0


def takes(parts, text, plan, narrator, voices):
    def finish(take, start):
        # Merge using the original chapter, then key synthesis and transcription on speech.
        return replace(take, text=plan.spoken_text(take.text), source_start=start, source_end=start+len(take.text))

    baselines = {'neutral': (0, 0), 'bright': (4, 2), 'low': (-4, -2), 'brisk': (2, 5), 'measured': (-2, -5)}
    moods = {'neutral': (0, 0), 'relief': (1, -2), 'suspicion': (-1, -3), 'joy': (2, 2),
             'fear': (1, 3), 'anger': (-1, 2), 'sadness': (-1, -2)}
    current = None
    for index, p in enumerate(parts):
        cue = plan.cues[p.id]
        speaker = cue['speaker']
        profile = plan.overrides.get(speaker)
        if profile and profile not in voices:
            raise ValueError(f'Choose a new voice for {speaker} in Edit cast.')
        voice = voices[profile] if profile else narrator
        pitch, speed = baselines[plan.cast[speaker]['baseline']] if speaker in plan.cast else (0, 0)
        dp, ds = moods[cue['mood']]
        pitch += dp * cue['intensity']
        speed += ds * cue['intensity'] + {'slow': -5, 'normal': 0, 'fast': 5}[cue['pace']]
        end_scene = index+1 == len(parts) or parts[index+1].scene != p.scene
        gap = max(cue['pause'], 850 if end_scene else 250 if p.paragraph_end else 0)
        take = Take(p.text, voice, 1+pitch/100, 1+speed/100, gap, cue['uncertain'],
                    scene=p.scene, speaker=speaker, mood=cue['mood'], intensity=cue['intensity'])
        if (current and not current.pause and speaker == previous and p.start+len(p.text)-start <= 400
                and replace(current, text=p.text, pause=gap) == take):
            current = replace(take, text=text[start:p.start+len(p.text)])
        else:
            if current:
                yield finish(current, start)
            current, start = take, p.start
        previous = speaker
    if current:
        yield finish(current, start)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


# Adapted from Voicebox PR 1318 (42246040), script_text.py and services/audiobook.py.
# Compare words only; course-specific rewrites would change a book's meaning.
def score(expected, heard):
    def words(text):
        return re.findall(r'\w+', text.casefold().replace('’', '').replace("'", ''))
    source, actual = words(expected), words(heard)
    if source == actual:
        return 0
    row = list(range(len(actual)+1))
    for i, word in enumerate(source, 1):
        prev, row = row, [i]
        for j, other in enumerate(actual, 1):
            row.append(min(row[-1]+1, prev[j]+1, prev[j-1]+(word != other)))
    return row[-1] / max(1, len(source))


NUMBERS = dict(zip('zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen '
                   'fifteen sixteen seventeen eighteen nineteen twenty'.split(), map(str, range(21))))
QUANTITIES = set('thirty forty fifty sixty seventy eighty ninety hundred thousand million billion trillion dozen '
                 'percent half quarter double triple twice point minus plus negative positive'.split())
NEGATIONS = set('no not never none nothing neither nor nobody nowhere without hardly scarcely'.split())


def transcript_words(text):
    text = text.casefold().replace('’', "'").replace('cannot', 'can not')
    text = text.replace("can't", 'can not').replace("won't", 'will not').replace("n't", ' not')
    text = re.sub(r'(?<=\d),(?=\d{3}\b)', '', text)
    text = re.sub(r'(?<!\w)-(?=\s*[$£€]?\d)', ' minus ', text)
    text = text.replace('−', ' minus ').replace('+', ' plus ').replace('%', ' percent ')
    return [NUMBERS.get(w, w) for w in re.findall(r'\d+(?:\.\d+)?|[^\W\d_]+|[±∓$£€]', text.replace("'", ''))]


def assessment(text, heard):
    source, actual = transcript_words(text), transcript_words(heard)
    error = score(' '.join(source), ' '.join(actual))
    if source == actual and source:
        return 0, ''
    def critical(words):
        return [w for w in words if w in NEGATIONS or w in QUANTITIES or not w.isalpha()]

    issue = ''
    if critical(source) != critical(actual):
        issue = 'Changed negation, sign or quantity. '
    elif not source or source[-2:] != actual[-2:]:
        issue = 'Missing or changed ending. '
    elif error <= .12:
        # Whisper may repunctuate. Require each original sentence ending in order, not its punctuation.
        cursor = 0
        for sentence in re.split(r'''[.!?][”"’']?\s+''', text):
            ending = transcript_words(sentence)[-2:]
            if not ending:
                continue
            while cursor < len(actual) and actual[cursor:cursor+len(ending)] != ending:
                cursor += 1
            if cursor == len(actual):
                issue = 'Missing or changed sentence ending. '
                break
            cursor += len(ending)
    if issue or error > .12:
        return error, f'{issue}Word error {error:.0%}. Heard: {heard[:160]}'
    return error, ''


def equation_take(folder, block, context, narrator, stop, *, strict=False):
    if block.warning:
        return None, block.warning
    reading = math_speech.render(block, context)
    if reading.warning or not math_speech.script_matches(block, reading.text, context):
        return None, 'Equation script not verified'
    take = Take(reading.text, narrator, 1, .95, 400, False)
    try:
        result = checked_take(folder, take, stop, critical=True, strict=strict)
    except ValueError as exc:
        return None, f'Equation synthesis failed: {exc}'
    if result is None:
        return None, 'Cancelled'
    path, reason = result
    return (None, reason) if reason else (BlockTake(block, reading.text, path, ''), '')


def narrate_text(folder, block, text, reason, narrator, stop, *, strict=False):
    for part in split_text(text, 400):
        take = Take(part, narrator, 1, 1, 250 if '\n' in block.separator else 80, False)
        result = checked_take(folder, take, stop, strict=strict)
        if result is None:
            return
        path, issue = result
        if strict:
            require_transcript(issue, block.location)
        yield BlockTake(block, part, path, '; '.join(filter(None, (reason, issue))), transcript_issue=issue)


def check_transcript(path, text, critical):
    heard = audio.transcribe(path)
    if not isinstance(heard, str) or not heard.strip():
        raise ValueError('Missing transcript')
    if critical:
        if math_speech.transcript_matches(text, heard):
            return 0, ''
        return 1, f'Equation transcript mismatch. Heard: {heard[:160]}'
    return assessment(text, heard)


TRANSCRIPT_POLICY = 2


def checked_take(folder, take, stop, *, critical=False, strict=False, plain_path=None, prior_hash=None):
    # Keep the old synthesis key. Verification changes invalidate the receipt, not the sound.
    identity = [take.text, asdict(take.voice), take.pitch, take.tempo, take.pause]
    if critical:
        identity.append('equation-transcript-v1')
    target = plain_path or folder / f'{digest(identity)}.wav'
    record = target.with_suffix('.json')
    verify = strict or plain_path is None
    best = None
    if target.is_file():
        saved = json.loads(record.read_text(encoding='utf-8')) if record.exists() else {'hash': prior_hash}
        if saved.get('hash') == fingerprint(target):
            try:
                audio.check_signal(target)
            except (wave.Error, EOFError, ValueError):
                pass  # Regenerate even when the old receipt blessed a silent or incomplete WAV.
            else:
                if not verify:
                    return target, saved.get('reason', 'Unchecked: manual narration')
                if saved.get('policy') == TRANSCRIPT_POLICY:
                    if saved.get('status') == 'passed' and saved.get('reason') == '':
                        return target, ''
                    if saved.get('status') == 'failed' and not strict:
                        return target, saved['reason']
                if stop.is_set():
                    return None
                try:
                    error, reason = check_transcript(target, take.text, critical)
                except (OSError, RuntimeError, ValueError, HTTPException):
                    return target, 'Unchecked: Whisper Base unavailable'
                if not reason:
                    director.save(record, dict(saved, policy=TRANSCRIPT_POLICY, status='passed', reason=''))
                    return target, ''
                best = error, target, reason
    raw = folder / 'raw.wav'
    for attempt in range(3):
        if stop.is_set():
            return None
        candidate = folder / f'trial-{attempt}.wav'
        try:
            if plain_path is None:
                speech(take.voice, take.text, raw)
                audio.adjust(raw, candidate, take.pitch, take.tempo, take.pause)
            else:
                speech(take.voice, take.text, candidate)
            audio.check_signal(candidate)
        except (wave.Error, EOFError, ValueError, RuntimeError, HTTPException) as error:
            if attempt == 2 and not best:
                raise ValueError(f'No playable take for {take.text[:80]}: {error}') from error
            continue
        if not verify:
            best = None, candidate, 'Unchecked: manual narration'
            break
        try:
            error, reason = check_transcript(candidate, take.text, critical)
        except (OSError, RuntimeError, ValueError, HTTPException):
            best = None, candidate, 'Unchecked: Whisper Base unavailable'
            break
        if not reason or not best or error < best[0]:
            best = error, candidate, reason
        if not reason:
            break
    error, candidate, reason = best
    if candidate != target:
        candidate.replace(target)
    status = 'unchecked' if error is None else 'failed' if reason else 'passed'
    director.save(record, dict(hash=fingerprint(target), policy=TRANSCRIPT_POLICY, status=status, reason=reason))
    return target, reason


def fingerprint(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def split_text(text, limit=3000):
    while len(text) > limit:
        chunk = text[:limit]
        end = chunk.rfind('\n\n')
        if end < limit // 2:
            end = max((m.end() for m in re.finditer(r'''[.!?][”"’']?\s+''', chunk)), default=0)
        if not end:
            end = max(chunk.rfind(' '), chunk.rfind('\n'))
        if end <= 0:
            end = limit
        yield text[:end].strip()
        text = text[end:].lstrip()
    if text.strip():
        yield text.strip()
