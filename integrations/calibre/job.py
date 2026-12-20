import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from http.client import HTTPException
import wave

from . import audio, director
from pathlib import Path

from calibre.utils.lock import ExclusiveFile

from .audio import assemble, check_tools, speech


@dataclass(frozen=True)
class Chapter:
    title: str
    text: str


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


@dataclass(frozen=True)
class BookJob:
    source: Source
    narrator: Narrator
    chapters: tuple[Chapter, ...]

    def directory(self, root):
        key = json.dumps(asdict(self), sort_keys=True).encode()
        return Path(root) / hashlib.sha256(key).hexdigest()

    def render(self, root, cover, stop, progress):
        check_tools()
        folder = self.directory(root)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with ExclusiveFile(str(folder / 'render.lock'), timeout=0):
            completed = folder / 'completed.json'
            hashes = json.loads(completed.read_text()) if completed.exists() else {}
            tracks = []
            for index, chapter in enumerate(self.chapters, 1):
                parts = list(split_text(chapter.text))
                files = []
                for number, part in enumerate(parts, 1):
                    if stop.is_set():
                        return None
                    progress(f'Chapter {index}/{len(self.chapters)}: {chapter.title} '
                             f'(part {number}/{len(parts)})')
                    key = hashlib.sha256(part.encode()).hexdigest()
                    path = folder / f'{index}-{number}-{key}.wav'
                    if not path.exists() or hashes.get(path.name) != fingerprint(path):
                        speech(self.narrator, part, path)
                        hashes[path.name] = fingerprint(path)
                        pending = completed.with_suffix('.tmp')
                        pending.write_text(json.dumps(hashes))
                        pending.replace(completed)
                    files.append(path)
                tracks.append((chapter.title, files))
            if stop.is_set():
                return None
            progress('Encoding and checking M4B…')
            return assemble(folder, self.source, tracks, cover)

    def plan_directory(self, root):
        key = digest([director.MODEL, asdict(self.source), [asdict(c) for c in self.chapters]])
        folder = Path(root) / key
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        return folder

    def direct(self, root, stop, progress):
        folder = self.plan_directory(root)
        with ExclusiveFile(str(folder / 'render.lock'), timeout=0):
            return director.analyze(list(director.passages(self.chapters)), folder / 'plan.json', stop, progress)

    def update_cast(self, root, overrides):
        folder = self.plan_directory(root)
        with ExclusiveFile(str(folder / 'render.lock'), timeout=0):
            path = folder / 'plan.json'
            plan = director.NarrationPlan(**json.loads(path.read_text(encoding='utf-8')))
            plan.overrides = overrides
            plan.save(path)

    def directed(self, root, cover, stop, progress, voices, selected, scene=None):
        check_tools()
        folder = self.plan_directory(root)
        parts = list(director.passages(self.chapters))
        with ExclusiveFile(str(folder / 'render.lock'), timeout=0):
            plan = director.analyze(parts, folder / 'plan.json', stop, progress)
            if plan is None or stop.is_set():
                return None
            tracks, review = [], []
            by_chapter = {}
            for p in parts:
                if not scene or p.scene == scene:
                    by_chapter.setdefault(int(p.scene.split('.')[0])-1, []).append(p)
            for i in selected:
                chapter = self.chapters[i]
                files = []
                for take in takes(by_chapter[i], chapter.text, plan, self.narrator, voices):
                    if stop.is_set():
                        return None
                    progress(f'{chapter.title} · {take.text[:65]}')
                    result = checked_take(folder, take, stop)
                    if result is None:
                        return None
                    path, reason = result
                    files.append(path)
                    reasons = [reason] if reason else []
                    if take.uncertain:
                        reasons.append('Uncertain direction, read neutrally')
                    if reasons:
                        review.append((chapter.title, take.text, '; '.join(reasons), path))
                tracks.append((chapter.title, files))
            if stop.is_set():
                return None
            progress('Matching chapter loudness and checking M4B…')
            output = assemble(folder, self.source, audio.master(folder, tracks), cover,
                              'preview.m4b' if scene else 'audiobook.m4b')
            return None if stop.is_set() else (output, review)

    def attach(self, db, output):
        source = self.source
        if (db.library_id != source.library or not db.has_id(source.book_id)
                or db.field_for('uuid', source.book_id) != source.uuid):
            raise ValueError('Library or book changed. The audiobook was not attached.')
        if not db.add_format(source.book_id, 'M4B', str(output), replace=False, run_hooks=False):
            raise ValueError('Could not attach M4B. No existing format was replaced.')


@dataclass(frozen=True)
class Take:
    text: str
    voice: Narrator
    pitch: float
    tempo: float
    pause: int
    uncertain: bool


def takes(parts, text, plan, narrator, voices):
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
        take = Take(p.text, voice, 1+pitch/100, 1+speed/100, gap, cue['uncertain'])
        if (current and not current.pause and speaker == previous and p.start+len(p.text)-start <= 400
                and replace(current, text=p.text, pause=gap) == take):
            current = replace(take, text=text[start:p.start+len(p.text)])
        else:
            if current:
                yield current
            current, start = take, p.start
        previous = speaker
    if current:
        yield current


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


# Adapted from Voicebox PR 1318 (42246040), script_text.py and services/audiobook.py.
# Compare words only; course-specific rewrites would change a book's meaning.
def score(expected, heard):
    def words(text):
        return re.findall(r'\w+', text.casefold().replace('’', '').replace("'", ''))
    source, actual = words(expected), words(heard)
    row = list(range(len(actual)+1))
    for i, word in enumerate(source, 1):
        prev, row = row, [i]
        for j, other in enumerate(actual, 1):
            row.append(min(row[-1]+1, prev[j]+1, prev[j-1]+(word != other)))
    return row[-1] / max(1, len(source))


def checked_take(folder, take, stop):
    key = digest([take.text, asdict(take.voice), take.pitch, take.tempo, take.pause])
    target = folder / f'{key}.wav'
    record = target.with_suffix('.json')
    if target.exists() and record.exists():
        saved = json.loads(record.read_text())
        if saved['hash'] == fingerprint(target):
            return target, saved['reason']
    raw = folder / 'raw.wav'
    best = None
    for attempt in range(3):
        if stop.is_set():
            return None
        candidate = folder / f'trial-{attempt}.wav'
        try:
            speech(take.voice, take.text, raw)
            audio.adjust(raw, candidate, take.pitch, take.tempo, take.pause)
            with wave.open(str(candidate)) as wav:
                if not any(wav.readframes(wav.getnframes())):
                    raise ValueError('Silent audio')
        except (wave.Error, EOFError, ValueError, RuntimeError, HTTPException) as error:
            if attempt == 2 and not best:
                raise ValueError(f'No playable take for {take.text[:80]}: {error}') from error
            continue
        try:
            heard = audio.transcribe(candidate)
        except (RuntimeError, ValueError, HTTPException):
            if not best:
                best = (None, candidate, 'Unchecked: Whisper Base unavailable')
            break
        error = score(take.text, heard)
        reason = f'Word error {error:.0%}. Heard: {heard[:160]}' if error > 0.12 else ''
        if not best or error < best[0]:
            best = error, candidate, reason
        if not reason:
            break
    _, candidate, reason = best
    candidate.replace(target)
    director.save(record, {'hash': fingerprint(target), 'reason': reason})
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
