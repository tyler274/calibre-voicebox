"""Per-library queue. Only the controller claims work; a worker owns one render at a time."""
import errno
import json
import os
import shutil
from dataclasses import asdict, dataclass, field, replace
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from time import monotonic, time
from uuid import uuid4

from . import audio, book, delivery, director, job, readalong


BACKOFF = (30, 120, 600, 1800)
STATES = ('ready', 'running', 'waiting for service', 'needs review', 'paused', 'partial', 'complete', 'cancelled')


@dataclass(frozen=True)
class Run:
    id: str
    book_id: int
    uuid: str
    title: str
    profile: str
    directed: bool
    state: str = 'ready'
    checkpoint: str = 'Queued'
    issues: str = ''
    retries: int = 0
    retry_at: float = 0
    input_stamp: dict = field(default_factory=dict)
    source: dict = field(default_factory=dict)
    voices: dict = field(default_factory=dict)
    settings: dict = field(default_factory=dict)
    selected: list = field(default_factory=list)
    editions: list = field(default_factory=list)
    approved_warnings: list = field(default_factory=list)
    publication: str = ''
    pending_digest: str = ''
    receipts: dict = field(default_factory=dict)


class Queue:
    def __init__(self, root, library):
        self.root, self.library = Path(root), library
        self.path = readalong.state_root(root) / 'queues' / (job.digest(library) + '.json')
        self.lock = RLock()
        self.runs = {}
        if self.path.exists():
            data = json.loads(self.path.read_text('utf-8'))
            if data['version'] != 1 or data['library'] != library:
                raise ValueError('Incompatible audiobook queue. Keep the queue file for recovery.')
            for item in data['runs']:
                run = Run(**item)
                if run.state not in STATES or run.id in self.runs:
                    raise ValueError('Invalid audiobook queue. Keep the queue file for recovery.')
                if run.state == 'running':
                    run = replace(run, state='ready', issues='Interrupted. Checking saved work.')
                self.runs[run.id] = run

    def _commit(self, *updates):
        # Never expose an in-memory state transition that failed to reach disk.
        runs = {**self.runs, **{r.id: r for r in updates}}
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        f = NamedTemporaryFile(dir=self.path.parent, mode='w', encoding='utf-8', delete=False)
        tmp = Path(f.name)
        try:
            with f:
                json.dump(dict(version=1, library=self.library, runs=[asdict(r) for r in runs.values()]), f,
                          ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(self.path)
            self.runs = runs
        finally:
            tmp.unlink(missing_ok=True)

    def enqueue(self, db, ids, profile, directed):
        if not profile:
            raise ValueError('Choose a narrator and Save defaults in Review before queuing books.')
        if db.library_id != self.library:
            raise ValueError('Library changed. Select the books again.')
        with self.lock:
            known = {r.uuid for r in self.runs.values() if r.state != 'cancelled'}
            additions = []
            for key in ids:
                uuid = db.field_for('uuid', key)
                if uuid and uuid not in known:
                    run = Run(uuid4().hex, key, uuid, db.field_for('title', key), profile, directed)
                    try:
                        run = replace(run, input_stamp=_stamp(db, key))
                    except Exception as exc:
                        run = replace(run, state='needs review', issues=str(exc))
                    additions.append(run)
                    known.add(uuid)
            if additions:
                self._commit(*additions)
            return len(additions)

    def claim(self):
        with self.lock:
            if any(r.state == 'running' for r in self.runs.values()):
                return
            for r in self.runs.values():
                if r.state == 'ready' or (r.retry_at and r.retry_at <= time() and
                                          r.state in ('waiting for service', 'partial')):
                    active = replace(r, state='running', retry_at=0)
                    self._commit(active)
                    return active

    def control(self, key, state):
        with self.lock:
            r = self.runs[key]
            if r.state in ('complete', 'cancelled') or state not in ('ready', 'paused', 'cancelled'):
                return
            if state == 'ready' and r.state == 'running':
                return
            self._commit(replace(r, state=state, retry_at=0, retries=0 if state == 'ready' else r.retries))

    def update(self, key, **fields):
        with self.lock:
            r = self.runs[key]
            if r.state != 'running':
                raise InterruptedError('This queue item was stopped.')
            r = replace(r, **fields)
            self._commit(r)
            return r

    def _pin_batch(self, db, stop):
        # Pin all new inputs before the first long render, not hours later when a book's turn arrives.
        pending = [r for r in self.runs.values() if r.state in ('running', 'ready') and not r.source]
        updates = []
        for r in pending:
            if stop.is_set():
                return
            try:
                source = readalong.identify(db, r.book_id)[0]
                if source.uuid != r.uuid or source.library != self.library or _stamp(db, r.book_id) != r.input_stamp:
                    raise delivery.NeedsReview('Library, book or input changed. Cancel and requeue the book.')
                fields = dict(source=asdict(source))
            except Exception as exc:
                fields = dict(state='needs review', issues=str(exc))
            updates.append((r, fields))
        with self.lock:
            if updates and not stop.is_set():
                self._commit(*(replace(r, **fields) for r, fields in updates if self.runs[r.id] is r))

    def _profiles(self, run):
        profiles = audio.profiles()
        current = {p['id']: asdict(job.Narrator(p['id'], p.get('default_engine') or p.get('preset_engine'),
                                               p['updated_at'], p.get('default_model_size') or '')) for p in profiles
                   if p.get('updated_at') and (p.get('default_engine') or p.get('preset_engine'))}
        with self.lock:
            if self.runs[run.id].state != 'running':
                raise InterruptedError('Stopped.')
            # Keep revisions for potential cast overrides until the book's plan is known.
            new = [replace(r, voices=current if r.directed else {r.profile: current[r.profile]})
                   for r in self.runs.values() if r.profile in current
                   and not r.voices and r.state in ('running', 'ready') and r.source]
            if new:
                self._commit(*new)
        pinned = self.runs[run.id].voices
        if run.profile not in pinned or pinned[run.profile] != current.get(run.profile):
            raise delivery.NeedsReview('Saved narrator unavailable or changed. Review the voice and requeue.')
        return profiles, current, pinned

    def work(self, db, key, stop):
        try:
            if db.library_id != self.library:
                raise delivery.NeedsReview('Wrong library for this queue.')
            self._pin_batch(db, stop)
            r = self.runs[key]
            if r.state == 'running' and not stop.is_set():
                self._render(db, r, stop)
        except Exception as exc:
            with self.lock:
                r = self.runs[key]
                if r.state != 'running' or stop.is_set():
                    return
                message = str(exc) or type(exc).__name__
                if isinstance(exc, (job.NeedsReview, delivery.NeedsReview)):
                    self.update(key, state='needs review', issues=message)
                elif (isinstance(exc, MemoryError) or getattr(exc, 'errno', None) in (errno.ENOSPC, errno.ENOMEM,
                                                                                   getattr(errno, 'EDQUOT', -1))
                      or 'No space left' in message or 'free in the Calibre cache' in message):
                    self.update(key, state='paused', issues=message)
                elif isinstance(exc, (job.UncheckedTake, ConnectionError, TimeoutError, HTTPException)) or \
                        message.startswith(('Start local Ollama', 'Direction incomplete', 'Download Whisper Base')):
                    self._retry(r, message)
                else:
                    self.update(key, state='needs review', issues=message)

    def _retry(self, r, message):
        if r.retries < len(BACKOFF):
            self.update(r.id, state='partial' if r.receipts else 'waiting for service', issues=message,
                        retries=r.retries + 1, retry_at=time() + BACKOFF[r.retries])
        else:
            self.update(r.id, state='partial' if r.receipts else 'paused',
                        issues=f'{message} Retry limit reached. Resume manually.')

    def _render(self, db, r, stop):
        source = job.Source(**r.source)
        if source.library != self.library or source.uuid != r.uuid or source.book_id != r.book_id:
            raise delivery.NeedsReview('Queue identity changed.')
        existing = delivery.outputs(db, r.book_id)
        if existing and not (r.pending_digest or r.publication):
            raise delivery.NeedsReview('Output already exists. Use Review to inspect or repair it.')
        if r.pending_digest or r.publication:
            r = self._reconcile(db, r, source)
            if r.state != 'running':
                return  # All audio attached: repair timing evidence offline, without speech or conversion.
        profiles, current, pinned = self._profiles(r)
        narrator = job.Narrator(**pinned[r.profile])
        inventory = []
        last = 0

        def progress(message):
            nonlocal last, r
            if stop.is_set():
                raise InterruptedError('Stopped.')
            mastering = message.startswith(('Matching chapter loudness', 'Encoding M4B', 'Encoding and checking',
                                            'Mastering and checking'))
            if mastering:
                audio.check_tools()
                _space(self.root, db, chapters, structured, r.directed, mastering=True)
                if structured and not r.publication:
                    # BookJob commits its intent only after strict take verification. Do not
                    # leave a pending repair in Calibre if a scan or transcript fails first.
                    intent = delivery._journal(db, r.book_id)
                    if not _matches(intent, r):
                        raise delivery.NeedsReview('Publication changed. Review the existing editions.')
                    r = self.update(r.id, publication=intent['id'])
            if mastering or monotonic() - last >= 3:
                self.update(r.id, checkpoint=message.split(' · ')[0][:250])
                last = monotonic()

        progress('Reading source…')
        prepared, chapters, missing, cover = book.prepare(db, r.book_id, progress, stop, inventory=inventory)
        if source != prepared:
            raise delivery.NeedsReview('Source or metadata changed. Review and requeue this book.')
        structured = job.technical(chapters)
        task = job.BookJob(source, narrator, tuple(chapters), unattended=True,
                           approved_warnings=frozenset(r.approved_warnings))
        selected = [job.digest(asdict(ch)) for ch in chapters]
        editions = ['faithful', 'study', 'companion'] if structured else ['faithful']
        settings = dict(model=director.MODEL if r.directed or structured else '', overrides={}, pronunciations={})
        if r.directed and not structured:
            path = task.plan_directory(self.root) / 'plan.json'
            if path.exists():
                plan = director.NarrationPlan(**json.loads(path.read_text('utf-8')))
                plan.spoken_text('')
                settings.update(overrides=plan.overrides, pronunciations=plan.pronunciations)
        if r.selected and (selected != r.selected or settings != r.settings or editions != r.editions):
            raise delivery.NeedsReview('Chapters, direction, cast or pronunciations changed. Review and requeue.')
        required = {r.profile, *settings['overrides'].values()}
        if any(p not in pinned or pinned[p] != current.get(p) for p in required):
            raise delivery.NeedsReview('A cast voice changed or is unavailable. Check Edit cast before requeuing.')
        voices = {p: pinned[p] for p in required}
        r = self.update(r.id, voices=voices, selected=selected, settings=settings, editions=editions)
        unresolved = [f'{i.location}: {i.reason}' for i in inventory if i.status == 'unresolved']
        if unresolved or missing:
            locations = '; '.join(unresolved[:20]) or f'Unreadable PDF pages: {book.page_numbers(missing)}'
            raise delivery.NeedsReview(locations + '. Review the original before narrating.')
        if stop.is_set():
            return
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _space(self.root, db, chapters, structured, r.directed)
        compatible = job.preflight(self.root, chapters, db.field_for('languages', r.book_id) or (), r.directed,
                                   [p for p in profiles if p['id'] in required], unattended=True)
        if required != {p['id'] for p in compatible}:
            raise delivery.NeedsReview('Check narrator and cast models in Voicebox. A required voice is unavailable.')
        if stop.is_set():
            return
        args = self.root, cover, stop, progress
        notes = ''
        if structured:
            plan = delivery.publication(db, source, selected, asdict(narrator), (), None,
                                        task.directory(self.root) / 'corrections.json')
            if r.publication and plan.intent['id'] != r.publication:
                raise delivery.NeedsReview('Publication changed. Review the existing editions.')
            if not r.publication and (plan.existing or plan.saved and not _matches(plan.saved, r)):
                raise delivery.NeedsReview('Existing publication. Finish or repair it in Review.')
            notes = task.editions(db, *args) or ''
        else:
            if r.directed:
                result = task.directed(*args, {p: job.Narrator(**v) for p, v in voices.items()},
                                       range(len(chapters)), require_complete=True)
                if not result:
                    return
                output, flags = result
                if flags:
                    notes = f'{len(flags)} uncertain direction cues, read neutrally. First: {flags[0][0]}.'
            else:
                output = task.render(*args)
            if not output or stop.is_set():
                return
            r = self.update(r.id, pending_digest=job.fingerprint(output), checkpoint='Attaching faithful edition…')
            if not stop.is_set():
                task.attach(db, output)
        if not stop.is_set():
            self._reconcile(db, r, source, notes)

    def _reconcile(self, db, r, source, notes=None):
        # Check ownership as well as bytes. An occupied slot alone proves nothing about this run.
        owned = delivery.repairable(db, source)
        outputs = delivery.outputs(db, source.book_id)
        receipts = db.get_custom_book_data(delivery._RECEIPTS, [source.book_id])[source.book_id] or {}
        actual = {}
        for name in r.editions:
            if name not in outputs:
                if name in r.receipts:
                    raise delivery.NeedsReview(f'Previously attached {name} is missing.')
                continue
            receipt = receipts.get(name, {})
            digest = receipt.get('digest')
            if (name not in owned or not digest or (r.publication and receipt.get('publication') != r.publication)
                    or (r.pending_digest and digest != r.pending_digest)):
                raise delivery.NeedsReview(f'{name.capitalize()} ownership changed. Check the existing file.')
            # An interrupted provisional companion refresh may still have its pre-copy bytes.
            # The publication journal below determines whether that slot still needs work.
            actual[name] = job.fingerprint(outputs[name]) if 'before' in receipt else digest
            if actual[name] != digest and (name != 'companion' or not r.publication):
                raise delivery.NeedsReview(f'Unexpected {name} contents. Check the existing file.')
        missing = set(r.editions) - actual.keys()
        if r.publication:
            intent = delivery._journal(db, r.book_id)
            if not intent or intent['id'] != r.publication:
                raise delivery.NeedsReview('Another publication changed this book.')
            if intent['pending']:
                plan = delivery.publication(db, source, r.selected, r.voices[r.profile], (), None, None)
                plan.record(db, source)
                missing.update(plan.intent['pending'])
        r = self.update(r.id, receipts=actual)
        if missing:
            if notes is None:
                return r
            message = f'Missing: {", ".join(sorted(missing))}. {notes}'
            if 'No space left' in message or 'free in the Calibre' in message:
                raise OSError(errno.ENOSPC, message)
            if any(s in message for s in ('service or cache unavailable', 'Study unavailable:', 'Voicebox HTTP',
                                          'Whisper Base', 'Check local Voicebox')):
                self._retry(r, message)
                return self.runs[r.id]
            return self.update(r.id, state='partial' if actual else 'needs review', issues=message)
        problems = []
        try:
            timings = readalong.load(self.root, source, outputs, issues=problems)
        except ValueError as exc:
            timings = {}
            if not problems:
                problems.append(str(exc))
        absent = actual.keys() - {'companion'} - timings.keys()
        if absent:
            return self.update(r.id, state='partial', checkpoint='Audio attached',
                               issues=f'Missing timings: {", ".join(sorted(absent))}. ' + ' '.join(problems))
        if 'study omissions.' in (notes or r.issues) and 'study' in actual:
            return self.update(r.id, state='partial', checkpoint='Recordings attached; study omissions',
                               issues=(notes or r.issues) + (' Use Review to repair study.' if notes else ''))
        return self.update(r.id, state='complete', checkpoint='Audio and timings checked', issues=notes or '')


def _stamp(db, key):
    # Stat only on the GUI thread. The worker hashes the entire batch before rendering.
    available = book.available_input_formats()
    formats = db.formats(key)
    for fmt in book.FORMATS + book.EXTRA_FORMATS:
        if fmt in formats and fmt.lower() in available:
            metadata = db.format_metadata(key, fmt, allow_cache=False)
            return dict(format=fmt, size=metadata['size'], mtime=str(metadata['mtime']))
    raise ValueError('No supported ebook or PDF. Check the book formats.')


def _matches(intent, run):
    # Recover a crash between the database checkpoint and the queue checkpoint only
    # for a fresh publication, never an authorized replacement from a different job.
    return (intent and intent['selection'] == run.selected and intent['narrator'] == run.voices[run.profile]
            and intent['before'] == dict.fromkeys(run.editions) and set(intent['pending']) == set(run.editions))


def _space(root, db, chapters, structured, directed, mastering=False):
    # Allow for 24 kHz PCM, mastered chapters and 96 kbps output(s), including publication copies.
    chars = sum(len(c.text) for c in chapters)
    copies = 2 if structured else 1
    pcm = (0 if mastering else 4000) + (4000 if directed or structured else 0)
    cache = 64 * 1024**2 + chars * (pcm + copies * 1000)
    destination = Path(db.backend.library_path)
    library = 32 * 1024**2 + chars * copies * 1000
    if root.stat().st_dev == destination.stat().st_dev:
        cache += library
    for path, required, name in ((root, cache, 'cache'), (destination, library, 'library')):
        if shutil.disk_usage(path).free < required:
            raise OSError(errno.ENOSPC, f'Allow about {required / 1024**3:.2f} GiB free in the Calibre {name}.')
