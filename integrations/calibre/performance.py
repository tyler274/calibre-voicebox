"""Local Studio interchange. Private read-along rows never leave the profile."""
import hashlib
import json
from pathlib import Path
from tempfile import mkdtemp

from . import readalong

MOODS = ('neutral', 'relief', 'suspicion', 'joy', 'fear', 'anger', 'sadness')


def script(root, source, edition, path, digest):
    record = readalong.evidence(root, source, edition, digest)
    timeline = readalong._restore(path, digest, edition, record)
    directions = record.get('directions')
    if directions is None:
        raise ValueError('Narration was not transcript-verified.')
    if not isinstance(directions, list) or directions and len(directions) != len(timeline.rows):
        raise ValueError('Incomplete direction evidence.')
    duration = record['duration']
    cues, roles, scenes, sources = [], {}, {}, {}
    for i, row in enumerate(timeline.rows):
        end = timeline.starts[i + 1] if i + 1 < len(timeline.rows) else duration
        turn = directions[i] if directions else {}
        role, scene = turn.get('speaker', 'narrator'), turn.get('scene', row.chapter)
        uncertain = turn.get('uncertain', row.kind != 'Source')
        mood, intensity = turn.get('mood', 'neutral'), turn.get('intensity', 0)
        if (type(uncertain) is not bool or mood not in MOODS or type(intensity) is not int
                or intensity not in (0, 1, 2) or not isinstance(role, str) or not isinstance(scene, str)):
            raise ValueError('Invalid direction evidence.')
        if uncertain or row.kind != 'Source':
            role, mood, intensity = 'narrator', 'neutral', 0
        # Use per-export ordinals rather than hashes of guessable names or passages.
        if role != 'narrator':
            role = roles.setdefault(role, f'r{len(roles) + 1}')
        cues.append(dict(startMs=row.start, endMs=end, role=role, mood=mood, intensity=intensity / 2,
                         uncertain=uncertain, kind=row.kind.lower(),
                         sourceId=sources.setdefault(tuple(row.keys), f'p{len(sources) + 1}'),
                         sceneId=scenes.setdefault(scene, f's{len(scenes) + 1}')))
    return dict(version=1, edition=edition, recordingSha256=digest, durationMs=duration, cues=cues)


def export(root, source, edition, path, destination, *, audio_only=False):
    """Create a fresh private subfolder, hashing exactly the bytes copied. Never clobber files."""
    path = Path(path)
    if edition not in ('faithful', 'study') or not path.is_file() or path.is_symlink():
        raise ValueError('Choose an available M4B edition.')
    folder = Path(mkdtemp(prefix=f'Voicebox-{edition}-', dir=destination))
    recording, cues = folder / 'recording.m4b', folder / 'performance.json'
    try:
        digest = hashlib.sha256()
        with path.open('rb') as src, recording.open('xb') as out:
            while chunk := src.read(1024 * 1024):
                digest.update(chunk)
                out.write(chunk)
        if not audio_only:
            try:
                data = script(root, source, edition, recording, digest.hexdigest())
            except (FileNotFoundError, ValueError, TypeError, KeyError, AttributeError) as exc:
                raise ValueError('No matching verified cues. Choose Audio only to export without acting.') from exc
            with cues.open('x', encoding='utf-8') as out:
                json.dump(data, out, separators=(',', ':'), allow_nan=False)
    except Exception:
        cues.unlink(missing_ok=True)
        recording.unlink(missing_ok=True)
        folder.rmdir()
        raise
    return folder
