"""Offline Fictionary snapshots. No checkout, networking or Calibre library writes.

Use Store.for_book(db.new_api, book_id), then versions(), activate(id or None),
lookup(selection) or search(prefix). Results are plain (headword, definition)
pairs. import_file(path, label, series=False) returns an INACTIVE snapshot id.
Series sharing makes snapshots available, never active, on other books.
"""
import gzip
import hashlib
import io
import re
import sqlite3
import struct
import unicodedata
import zipfile
from contextlib import closing, contextmanager
from html.parser import HTMLParser
from pathlib import Path

CATALOG = 'https://www.thefictionary.net/fictionaries'
LIMIT = 128 * 1024 * 1024
MAX_WORDS = 500_000
HELP = 'Choose one StarDict ZIP or .ifo with its .idx and .dict(.dz) files, or a DRM-free Kindle MOBI dictionary.'


class InvalidDictionary(ValueError):
    pass


def normalize(text):
    text = unicodedata.normalize('NFKC', text).casefold()
    text = text.translate(str.maketrans('', '', "'’‘ʼ\u00ad"))
    return ' '.join(re.findall(r'[^\W_]+', text))


class _Text(HTMLParser):
    """Extract text only; no renderer, resource fetches or XML entity expansion."""
    hidden = {'script', 'style', 'head', 'iframe', 'object', 'svg', 'idx:infl'}
    blocks = {'br', 'p', 'div', 'li', 'tr', 'hr', 'h1', 'h2', 'h3', 'h4', 'blockquote'}

    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = None

    def handle_starttag(self, tag, attrs):
        if not self.skip:
            if tag in self.hidden:
                self.skip = tag
            elif tag in self.blocks:
                self.parts.append('\n')
            elif tag in ('th', 'td'):
                self.parts.append(' ')

    def handle_endtag(self, tag):
        if tag == self.skip:
            self.skip = None
        elif tag in self.blocks:
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _plain(text):
    parser = _Text()
    parser.feed(text)
    parser.close()
    return '\n'.join(' '.join(line.split()) for line in ''.join(parser.parts).splitlines() if line.strip())


def _bounded(stream):
    data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise InvalidDictionary('Dictionary component exceeds 128 MiB. Choose a smaller snapshot.')
    return data


def _unpack(data, name):
    if name.endswith(('.dz', '.gz')):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            return _bounded(stream)
    return data


def _components(path):
    if path.suffix.lower() == '.zip':
        with zipfile.ZipFile(path) as archive:
            members = [m for m in archive.namelist() if '__MACOSX' not in m and not Path(m).name.startswith('._')]
            names = {m.lower(): m for m in members}
            roots = [m[:-4] for m in names if m.endswith('.ifo')]
            if len(roots) != 1 or len(names) != len(members):
                raise InvalidDictionary('ZIP must contain one unambiguous StarDict snapshot. Unzip and select one .ifo file.')
            # Never extract paths from the archive onto disk.
            for ext in ('.ifo', '.idx', '.idx.gz', '.dict', '.dict.dz', '.syn'):
                if roots[0] + ext in names:
                    with archive.open(names[roots[0] + ext]) as stream:
                        yield ext, _unpack(_bounded(stream), ext)
    else:
        for ext in ('.ifo', '.idx', '.idx.gz', '.dict', '.dict.dz', '.syn'):
            component = path if ext == '.ifo' else path.with_suffix(ext)
            if component.is_file():
                with component.open('rb') as stream:
                    yield ext, _unpack(_bounded(stream), ext)


def _fields(raw, sequence):
    parts = []
    pos = 0
    for i in range(len(sequence) if sequence else len(raw)):
        if not sequence and pos == len(raw):
            break
        if sequence:
            kind = sequence[i]
        else:
            kind = chr(raw[pos])
            pos += 1
        start = pos
        if sequence and i == len(sequence) - 1:
            end = pos = len(raw)
        elif kind.isupper():
            start += 4
            end = pos = start + struct.unpack_from('>I', raw, pos)[0]
        else:
            end = raw.index(b'\0', pos)
            pos = end + 1
        if pos > len(raw):
            raise InvalidDictionary('Truncated StarDict field.')
        if kind in 'mhgxwltkyrn':
            text = raw[start:end].decode('utf-8').strip('\0')
            parts.append(_plain(text) if kind in 'hgxw' else text)
    return '\n'.join(parts).strip()


def _stardict(path):
    files = dict(_components(path))
    idx = files.get('.idx', files.get('.idx.gz'))
    data = files.get('.dict', files.get('.dict.dz'))
    if idx is None or data is None:
        raise InvalidDictionary('Missing StarDict companion files. ' + HELP)
    lines = files['.ifo'].decode('utf-8-sig').splitlines()
    if not lines or not lines[0].startswith("StarDict's dict ifo file"):
        raise InvalidDictionary('Not a StarDict .ifo file. ' + HELP)
    meta = dict(line.split('=', 1) for line in lines if '=' in line)
    record = struct.Struct({'32': '>II', '64': '>QI'}[meta.get('idxoffsetbits', '32')])
    if int(meta['idxfilesize']) != len(idx) or not 0 < int(meta['wordcount']) <= MAX_WORDS:
        raise InvalidDictionary('StarDict index size or word count is invalid or too large.')
    entries = []
    pos = 0
    while pos < len(idx):
        end = idx.index(b'\0', pos)
        word = idx[pos:end].decode('utf-8')
        offset, size = record.unpack_from(idx, end + 1)
        if offset + size > len(data) or len(entries) >= MAX_WORDS:
            raise InvalidDictionary('Invalid StarDict definition offset or entry count.')
        entries.append(([word], offset, size))
        pos = end + 1 + record.size
    if len(entries) != int(meta['wordcount']):
        raise InvalidDictionary('StarDict word count mismatch.')
    syn = files.get('.syn', b'')
    pos = count = 0
    while pos < len(syn):
        end = syn.index(b'\0', pos)
        target, = struct.unpack_from('>I', syn, end + 1)
        entries[target][0].append(syn[pos:end].decode('utf-8'))
        pos = end + 5
        count += 1
        if count > MAX_WORDS:
            raise InvalidDictionary('Too many StarDict synonyms.')
    if count != int(meta.get('synwordcount', count)):
        raise InvalidDictionary('Missing or mismatched .syn synonym file.')
    for names, offset, size in entries:
        yield names, _fields(data[offset:offset + size], meta.get('sametypesequence', ''))


def _mobi(path):
    from calibre.ebooks.mobi.reader.index import (
        get_tag_section_start, parse_index_record, parse_indx_header, parse_tagx_section,
    )
    from calibre.ebooks.mobi.reader.mobi6 import MobiReader

    with path.open('rb') as stream:
        reader = MobiReader(io.BytesIO(_bounded(stream)))
    if reader.book_header.encryption_type:
        raise InvalidDictionary('Encrypted MOBI is not supported. Obtain a licensed StarDict edition instead.')
    reader.check_for_drm()
    header = reader.sections[0][0]
    orth, = struct.unpack_from('>I', header, 40)
    if reader.kf8_type or not 0 < orth < len(reader.sections) or reader.sections[orth][0][:4] != b'INDX':
        raise InvalidDictionary('No supported legacy MOBI dictionary index. Choose StarDict ZIP instead of an ebook or KF8.')
    if struct.unpack_from('>I', header, 4)[0] > LIMIT:
        raise InvalidDictionary('MOBI text exceeds 128 MiB.')
    reader.extract_text()
    data = reader.mobi_html
    codec = reader.book_header.codec
    # Calibre's read_index returns a mapping that collapses homographs. Use
    # its record parser with a sink that retains every distinct definition.
    spans = {}

    class Orthography:
        def __setitem__(self, name, tags):
            if 1 in tags:
                # Tag 1 is a byte offset; tag 2 (length) is optional.
                key = (tags[1][0], tags.get(2, [0])[0])
                spans.setdefault(key, []).append(name)

    raw = reader.sections[orth][0]
    info = parse_indx_header(raw)
    control, tags = parse_tagx_section(raw[get_tag_section_start(raw, info):])
    sink = Orthography()
    for i in range(orth + 1, orth + info['count'] + 1):
        parse_index_record(sink, reader.sections[i][0], control, tags, codec, info['ordt_map'])
    next_start = len(data)
    for (start, size), names in sorted(spans.items(), reverse=True):
        end = start + size if size else next_start
        if not 0 <= start < end <= len(data):
            raise InvalidDictionary('Invalid MOBI dictionary offsets. Try the StarDict edition.')
        yield names, _plain(data[start:end].decode(codec, 'replace'))
        next_start = start


def entries(path):
    path = Path(path)
    ext = path.suffix.lower()
    if ext not in ('.ifo', '.zip', '.mobi', '.prc', '.azw'):
        raise InvalidDictionary('Unsupported file. ' + HELP)
    try:
        yield from (_stardict(path) if ext in ('.ifo', '.zip') else _mobi(path))
    except InvalidDictionary:
        raise
    except Exception as error:
        raise InvalidDictionary('Cannot read this dictionary: %s. %s' % (error, HELP)) from error


class Store:
    def __init__(self, root, library, book, series=''):
        if not library or not book:
            raise ValueError('A library and stable book identifier are required.')
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = root / (hashlib.sha256(str(library).encode()).hexdigest() + '.sqlite')
        self.book = str(book)
        self.series = (series or '').strip()
        with self._open() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS snapshots(id INTEGER PRIMARY KEY, book TEXT, series TEXT, label TEXT, total INTEGER);
                CREATE TABLE IF NOT EXISTS active(book TEXT PRIMARY KEY, snapshot INTEGER REFERENCES snapshots ON DELETE CASCADE);
                CREATE TABLE IF NOT EXISTS definitions(id INTEGER PRIMARY KEY, snapshot INTEGER REFERENCES snapshots ON DELETE CASCADE, word TEXT, body TEXT);
                CREATE INDEX IF NOT EXISTS by_snapshot ON definitions(snapshot);
                CREATE TABLE IF NOT EXISTS terms(snapshot INTEGER, term TEXT, rank INTEGER, entry INTEGER REFERENCES definitions ON DELETE CASCADE,
                    PRIMARY KEY(snapshot,term,rank,entry)) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS by_entry ON terms(entry);
            ''')

    @classmethod
    def for_book(cls, db, book_id):
        from calibre.constants import config_dir
        return cls(Path(config_dir) / 'plugins' / 'voicebox-fictionaries', db.library_id,
                   db.field_for('uuid', book_id), db.field_for('series', book_id))

    @contextmanager
    def _open(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            yield db

    def import_file(self, path, label, series=False):
        if not label.strip() or (series and not self.series):
            raise ValueError('Specify snapshot coverage and a valid assignment.')
        with self._open() as db:
            sid = db.execute('INSERT INTO snapshots(book,series,label) VALUES(?,?,?)',
                             (None if series else self.book, self.series if series else None, label.strip())).lastrowid
            count = total = 0
            for names, body in entries(path):
                if not body.strip():
                    continue
                keys = {}
                for name in names:
                    key = normalize(name)
                    if key:
                        keys[key] = 0
                        for token in key.split():
                            keys.setdefault(token, 1)
                if not keys:
                    continue
                total += len(body) + sum(map(len, keys))
                if total > LIMIT or count >= MAX_WORDS:
                    raise InvalidDictionary('Expanded dictionary is too large.')
                eid = db.execute('INSERT INTO definitions(snapshot,word,body) VALUES(?,?,?)', (sid, names[0], body)).lastrowid
                db.executemany('INSERT INTO terms VALUES(?,?,?,?)', ((sid, key, rank, eid) for key, rank in keys.items()))
                count += 1
            if not count:
                raise InvalidDictionary('No readable text definitions. ' + HELP)
            db.execute('UPDATE snapshots SET total=? WHERE id=?', (count, sid))
            return sid

    def versions(self):
        """Return (id, coverage label, series or None, entry count, active) rows."""
        with self._open() as db:
            return db.execute('''SELECT id,label,series,total,a.book IS NOT NULL FROM snapshots s
                LEFT JOIN active a ON a.snapshot=s.id AND a.book=? WHERE s.book=? OR series=? ORDER BY id''',
                              (self.book, self.book, self.series)).fetchall()

    def activate(self, sid):
        with self._open() as db:
            db.execute('DELETE FROM active WHERE book=?', (self.book,))
            if sid is not None and not db.execute('''INSERT INTO active SELECT ?,id FROM snapshots
                    WHERE id=? AND (book=? OR series=?)''', (self.book, sid, self.book, self.series)).rowcount:
                raise ValueError('Snapshot not available for this book.')

    def remove(self, sid):
        with self._open() as db:
            db.execute('DELETE FROM snapshots WHERE id=? AND (book=? OR series=?)', (sid, self.book, self.series))

    def lookup(self, selection, limit=50):
        return self._query(selection, False, limit)

    def search(self, prefix, limit=50):
        return self._query(prefix, True, limit)

    def _query(self, text, prefix, limit):
        key = normalize(text)
        if not key:
            return []
        predicate = 't.term >= ? AND t.term < ?' if prefix else 't.term = ?'
        params = (key, key + '\U0010ffff') if prefix else (key,)
        with self._open() as db:
            return db.execute(f'''SELECT d.word,d.body FROM active a JOIN snapshots s ON s.id=a.snapshot
                JOIN terms t ON t.snapshot=s.id JOIN definitions d ON d.id=t.entry
                WHERE a.book=? AND (s.book=? OR s.series=?) AND {predicate}
                GROUP BY d.id ORDER BY min(CASE WHEN t.term=? THEN 0 ELSE 2 END + t.rank),d.word,d.id LIMIT ?''',
                              (self.book, self.book, self.series, *params, key, max(1, min(200, limit)))).fetchall()
