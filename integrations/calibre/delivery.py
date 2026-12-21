"""Independent Calibre outputs. Never infer ownership from a filename alone."""
import hashlib
import io
import json
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


EXTRAS = {'study': 'data/voicebox/study.m4b', 'companion': 'data/voicebox/companion.html'}
_RECEIPTS = 'voicebox.delivery.v1'
_PUBLICATION = 'voicebox.publication.v1'


class NeedsReview(ValueError):
    """The input or an authorized destination changed. Do not retry unattended."""


def _folder(db, book_id):
    return Path(db.backend.library_path) / db.get_book_path(book_id)


def _format(db, book_id, fmt):
    # format_abspath may rename an unrelated loose file to replace a missing one.
    name = db.format_files(book_id).get(fmt)
    if name:
        return _folder(db, book_id) / f'{name}.{fmt.lower()}'


def outputs(db, book_id):
    """Current playback paths by edition, including occupied third-party slots."""
    with db.safe_read_lock:
        if not db.has_id(book_id):
            raise NeedsReview('Book no longer exists.')
        result = {}
        faithful = _format(db, book_id, 'M4B')
        if faithful and faithful.is_file():
            result['faithful'] = faithful
        for key, name in EXTRAS.items():
            path = _folder(db, book_id) / name
            if path.is_file():
                result[key] = path
        return result


def _digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _identity(source):
    return [source.library, source.uuid, source.fingerprint, source.format]


def _receipts(db, source):
    book_id = source.book_id
    if (db.library_id != source.library or not db.has_id(book_id)
            or db.field_for('uuid', book_id) != source.uuid):
        raise NeedsReview('Library or book changed. Review the book before publishing.')
    fmt = getattr(source, 'format', '')
    path = _format(db, book_id, fmt) if fmt else None
    if not path or not path.is_file() or path.is_symlink() or _digest(path) != source.fingerprint:
        raise NeedsReview(f'Source {fmt} changed or missing. Review the book before publishing.')
    return db.get_custom_book_data(_RECEIPTS, [book_id])[book_id] or {}


def _receipt(receipts, source, key):
    receipt = receipts.get(key, {})
    identity = _identity(source)
    # The 1.2 receipts predate format pinning. The original bytes still have to match.
    return receipt if receipt.get('source') in (identity, identity[:3]) else {}


def _slot(db, book_id, key):
    folder = _folder(db, book_id)
    if key == 'faithful':
        path = _format(db, book_id, 'M4B')
        registered = path is not None
        loose = [p for p in folder.iterdir() if p.suffix.lower() == '.m4b']
        if len(loose) > 1 or (registered and path not in loose):
            raise NeedsReview('Missing or ambiguous M4B. Check the book folder.')
        path = next(iter(loose), None)
    else:
        registered = False
        path = folder / EXTRAS[key]
        if any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
            raise NeedsReview(f'Unsafe {key} destination.')
        if not path.exists():
            path = None
    if path and (path.is_symlink() or not path.is_file()):
        raise NeedsReview(f'Unsafe {key} destination.')
    return path, registered, _digest(path) if path else None


def repairable(db, source):
    """Return owned slots whose bytes still match. Rechecked during attach."""
    with db.safe_read_lock:
        receipts = _receipts(db, source)
        result = set()
        for key in ('faithful', *EXTRAS):
            receipt = _receipt(receipts, source, key)
            if receipt:
                _, _, actual = _slot(db, source.book_id, key)
                if actual and actual in (receipt['digest'], receipt.get('before')):
                    result.add(key)
        return result


def _journal(db, book_id):
    return db.get_custom_book_data(_PUBLICATION, [book_id])[book_id]


def _reconcile(intent, key, receipt, actual, registered):
    """Only the approved preimage or this run's own delivery is safe to resume."""
    before = intent['before'][key]
    if receipt.get('publication') == intent['id']:
        if actual == receipt['digest']:
            return (key != 'faithful' or registered) and not receipt.get('provisional')
        # A second crash can leave a provisional companion in place while the
        # receipt already describes its replacement with study timestamps.
        if key in intent['pending'] and 'before' in receipt and actual == receipt['before']:
            return False
    if (key not in intent['pending'] or actual != before
            or (actual and actual not in (receipt.get('digest'), receipt.get('before')))):
        raise NeedsReview(f'Ownership of {key} changed. Review the book before resuming.')
    return False


@dataclass
class Publication:
    existing: dict
    saved: dict | None
    intent: dict

    def record(self, db, source):
        """Commit the verified edits and all permissions together before publishing."""
        if self.saved != self.intent:
            with db.write_lock:
                receipts = _receipts(db, source)
                if _journal(db, source.book_id) != self.saved:
                    raise NeedsReview('Another publication changed this book. Review before resuming.')
                # Retire the pre-copy hash after a crash between copy and acknowledgment.
                if self.saved and self.saved['id'] == self.intent['id']:
                    for key in set(self.saved['pending']) - set(self.intent['pending']):
                        receipt = _receipt(receipts, source, key)
                        _, registered, actual = _slot(db, source.book_id, key)
                        if not _reconcile(self.saved, key, receipt, actual, registered):
                            raise NeedsReview(f'Check the interrupted {key} attachment.')
                        receipt.pop('before', None)
                    db.add_custom_book_data(_RECEIPTS, {source.book_id: receipts})
                db.add_custom_book_data(_PUBLICATION, {source.book_id: self.intent})


def publication(db, source, selection, narrator, repair, correction, legacy):
    """Plan missing outputs and explicit replacements, or reopen the exact prior run."""
    book_id = source.book_id
    repair = set(repair)
    with db.safe_read_lock:
        receipts = _receipts(db, source)
        existing = outputs(db, book_id)
        saved = _journal(db, book_id)
        prior = dict(saved or {})
        if prior and prior['source'] != _identity(source):
            raise NeedsReview('Publication belongs to a different source. Review the book.')
        pending = set(prior.get('pending', ()))
        if pending and (prior['selection'] != selection or prior['narrator'] != narrator):
            raise NeedsReview('Resume with the original chapter selection and narrator.')
        hashes, owned = {}, set()
        for key in ('faithful', *EXTRAS):
            receipt = _receipt(receipts, source, key)
            path, registered, actual = _slot(db, book_id, key)
            hashes[key] = actual
            if actual and actual in (receipt.get('digest'), receipt.get('before')):
                owned.add(key)
            if path and key == 'faithful' and not registered and (
                    key not in owned or 'before' not in receipt):
                raise NeedsReview('Unrecognized loose M4B. Check the book folder.')
            if pending and key in prior['before']:
                if _reconcile(prior, key, receipt, actual, registered):
                    pending.discard(key)
        if repair - owned:
            raise NeedsReview('Output ownership changed. Review the book before repairing.')
        if pending and not repair and not correction:
            prior['pending'] = sorted(pending)
            return Publication(existing, saved, prior)
        if (pending & owned) - repair:
            raise NeedsReview('Finish the pending repair before starting a different one.')
        edits = prior.get('edits', {})
        if not prior and legacy and legacy.is_file():
            edits = json.loads(legacy.read_text('utf-8'))
        if correction:
            if 'faithful' not in repair or repair != owned:
                raise NeedsReview('Corrections require explicit repair of all owned files including faithful.')
            key, value = correction
            edits = {**edits, key: value}
        wanted = (hashes.keys() - existing.keys()) | repair
        intent = dict(source=_identity(source), selection=selection, narrator=narrator, edits=edits,
                      before={k: hashes[k] for k in wanted}, pending=sorted(wanted), id=uuid4().hex)
        if not wanted and saved:
            prior['pending'] = []
            intent = prior
        return Publication(existing, saved, intent)


def _store(db, book_id, key, value, current, registered):
    if key == 'faithful':
        # Keep the old file until Calibre installs the new one. Never register
        # an orphan in an exception handler: it might be a partial copy.
        if registered:
            db.remove_formats({book_id: ['M4B']}, db_only=True)
        ok = db.add_format(book_id, 'M4B', str(value), replace=False, run_hooks=False)
    else:
        name = EXTRAS[key]
        stream = io.BytesIO(value) if key == 'companion' else str(value)
        # Publish by rename so a truncated copy can never look playable.
        staged = f'data/voicebox/{uuid4().hex}.pending'
        ok = db.add_extra_files(book_id, {staged: stream}, replace=False, auto_rename=False).get(staged)
        if ok:
            try:
                ok = staged in db.rename_extra_files(book_id, {staged: name}, replace=current is not None)
            finally:
                if (_folder(db, book_id) / staged).exists():
                    db.remove_extra_files(book_id, [staged], permanent=True)
    if not ok:
        raise ValueError(f'Could not attach {key}. Check the existing file and retry.')


def attach(db, source, *, faithful=None, study=None, companion=None, repair=(), publication=None, provisional=False):
    """Attach missing or authorized outputs. A retry with identical content is a no-op."""
    requested = {'faithful': faithful, 'study': study, 'companion': companion}
    repair = set(repair)
    if not repair <= {key for key, value in requested.items() if value is not None}:
        raise ValueError('Specify an output for each requested repair.')
    book_id = source.book_id
    for key, value in requested.items():
        if value is None:
            continue
        if key == 'companion':
            value = value.encode('utf-8')
            digest = hashlib.sha256(value).hexdigest()
        else:
            value = Path(value)
            digest = _digest(value)
        if digest == hashlib.sha256(b'').hexdigest():
            raise ValueError(f'Empty {key} output.')
        with db.write_lock:
            receipts = _receipts(db, source)
            previous = _receipt(receipts, source, key)
            current, registered, actual = _slot(db, book_id, key)
            if publication:
                intent = _journal(db, book_id)
                if (not intent or intent['id'] != publication or intent['source'] != _identity(source)
                        or key not in intent['pending']):
                    raise NeedsReview(f'No pending authorization for {key}. Review the book.')
                _reconcile(intent, key, previous, actual, registered)
            elif actual == digest and (key != 'faithful' or registered):
                # An identical file without a receipt grants no ownership.
                if previous.get('digest') == digest and 'before' in previous:
                    del previous['before']
                    db.add_custom_book_data(_RECEIPTS, {book_id: receipts})
                continue
            elif actual is not None:
                owned = actual in (previous.get('digest'), previous.get('before'))
                retry = 'before' in previous and previous['digest'] == digest
                if not owned or not (retry or key in repair):
                    raise NeedsReview(f'Existing {key} file will not be replaced.')
            elif key in repair:
                raise NeedsReview(f'Missing {key}. Review the book before repairing.')

            receipt = {'source': _identity(source), 'digest': digest}
            if publication:
                receipt['publication'] = publication
                if provisional:
                    receipt['provisional'] = True
            receipts[key] = receipt
            if actual != digest or (key == 'faithful' and not registered):
                receipt['before'] = actual
                db.add_custom_book_data(_RECEIPTS, {book_id: receipts})
                _store(db, book_id, key, value, current, registered)
                path = outputs(db, book_id).get(key)
                if path is None or _digest(path) != digest:
                    raise ValueError(f'Could not verify attached {key}.')
                del receipt['before']
            db.add_custom_book_data(_RECEIPTS, {book_id: receipts})
            if publication and not provisional:
                intent['pending'].remove(key)
                db.add_custom_book_data(_PUBLICATION, {book_id: intent})
    return outputs(db, book_id)
