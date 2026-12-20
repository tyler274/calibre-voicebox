import hashlib
import json
import re
from dataclasses import asdict, dataclass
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

    def attach(self, db, output):
        source = self.source
        if (db.library_id != source.library or not db.has_id(source.book_id)
                or db.field_for('uuid', source.book_id) != source.uuid):
            raise ValueError('Library or book changed. The audiobook was not attached.')
        if not db.add_format(source.book_id, 'M4B', str(output), replace=False, run_hooks=False):
            raise ValueError('Could not attach M4B. No existing format was replaced.')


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
