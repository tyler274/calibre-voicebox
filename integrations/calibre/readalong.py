"""Local, recording-bound read-along indexes. Times and progress are milliseconds.

Pass the same Voicebox cache root to the writers and open_reader. Write after
encoding, while the render lock still protects the WAVs. A sidecar alone never
selects an audio file: only the current book's matching library outputs play.
"""
import hashlib
import json
from bisect import bisect_right
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import audio, delivery, navigation


@dataclass(frozen=True)
class Passage:
    start: int
    keys: tuple[str, ...]
    chapter: str
    text: str
    kind: str = 'Source'


class Timeline:
    def __init__(self, path, digest, passages):
        self.path, self.digest = Path(path), digest
        self.rows = passages
        self.starts = [p.start for p in passages]
        self.anchors = {}
        if not passages or self.starts[0] != 0:
            raise ValueError('Missing first read-along passage.')
        previous = -1
        for i, p in enumerate(passages):
            if (type(p.start) is not int or not previous < p.start < 2**31
                    or not isinstance(p.keys, (list, tuple)) or not p.keys
                    or not all(isinstance(s, str) for s in (*p.keys, p.chapter, p.text))
                    or p.kind not in ('Source', 'Warning', 'Commentary')):
                raise ValueError('Invalid read-along passage.')
            previous = p.start
            if p.kind == 'Commentary':
                if not i or passages[i - 1].kind != 'Source' or passages[i - 1].keys != p.keys:
                    raise ValueError('Missing commentary anchor.')
            else:
                for key in p.keys:
                    if not key or key in self.anchors:
                        raise ValueError('Invalid source anchor.')
                    self.anchors[key] = i

    def index(self, ms):
        return max(0, bisect_right(self.starts, ms) - 1)

    def position(self, mark):
        """Reuse exact offsets only on identical bytes. Notes return to their source."""
        if not isinstance(mark, dict) or not isinstance(mark.get('key'), str):
            return 0
        i = self.anchors.get(mark['key'])
        if i is None:
            return 0
        ms = mark.get('ms')
        if (mark.get('digest') == self.digest and type(ms) is int and 0 <= ms < 2**31
                and mark['key'] in self.rows[self.index(ms)].keys):
            return ms
        return self.starts[i]

    def mark(self, name, ms):
        return dict(name=name, digest=self.digest, ms=ms, key=self.rows[self.index(ms)].keys[0])

    def transfer(self, other, ms):
        """Keep the offset within a shared take, never inside an omitted study note."""
        mark = other.mark('', ms)
        target = self.position(mark)
        src = other.rows[other.index(ms)]
        i = self.index(target)
        dst = self.rows[i]
        if (src.kind == 'Source' and dst.kind == 'Source' and src.keys == dst.keys
                and src.text == dst.text and self.digest != other.digest):
            target += ms - src.start
            if i + 1 < len(self.rows):
                target = min(target, self.starts[i + 1] - 1)
        return target

    def approximate(self, fraction):
        # Viewer fraction is a layout estimate, not an audio-time fraction.
        lengths = [(p.start, max(1, len(p.text))) for p in self.rows if p.kind != 'Commentary']
        remaining = fraction * sum(n for _, n in lengths)
        for start, n in lengths:
            if remaining < n:
                return start
            remaining -= n
        return lengths[-1][0]


def state_root(root):
    """Keep user state under the Calibre profile, not in the disposable render cache."""
    from calibre.constants import cache_dir, config_dir
    state = Path(config_dir) / 'voicebox'
    if Path(root) == Path(cache_dir()) / 'voicebox':
        return state
    # Isolate callers using a separate render workspace (previews and test libraries).
    return state / 'workspaces' / hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()


def _legacy(root, source):
    identity = json.dumps([source.library, source.uuid, source.fingerprint]).encode()
    return Path(root) / 'readalong-v1' / hashlib.sha256(identity).hexdigest()


def _folder(root, source):
    return state_root(root) / 'readalong-v1' / _legacy(root, source).name


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    f = NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf-8', delete=False)
    tmp = Path(f.name)
    try:
        with f:
            json.dump(data, f, ensure_ascii=False)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _digest(path):
    with Path(path).open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def _evidence(root, source, name, digest):
    return _folder(root, source) / 'recordings' / f'{name}-{digest}.json'


def _checksum(record):
    return hashlib.sha256(json.dumps(record, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _restore(path, digest, name, record):
    if (not isinstance(record, dict) or record.get('version') != 1 or record.get('digest') != digest
            or record.get('edition') != name or type(record.get('duration')) is not int
            or not isinstance(record.get('intervals'), list)):
        raise ValueError('Timing evidence does not match this recording.')
    start = 0
    rows = []
    for item in record['intervals']:
        if not isinstance(item, dict) or type(item.get('ms')) is not int or item['ms'] <= 0:
            raise ValueError('Invalid retained passage duration.')
        passage = item['passage']
        if not isinstance(passage['keys'], (list, tuple)):
            raise ValueError('Invalid retained passage keys.')
        rows.append(Passage(start, **dict(passage, keys=tuple(passage['keys']))))
        start += item['ms']
    if start != record['duration']:
        raise ValueError('Incomplete recording evidence.')
    return Timeline(path, digest, rows)


def evidence(root, source, name, digest):
    data = json.loads(_evidence(root, source, name, digest).read_text('utf-8'))
    if not isinstance(data, dict) or data.get('checksum') != _checksum(data.get('record')):
        raise ValueError('Damaged timing evidence.')
    return data['record']


def retain(root, source, name, path, rows, duration, directions=None):
    """Write the measured playlist before indexing or publishing. No WAVs needed for repair."""
    digest = _digest(path)
    target = _evidence(root, source, name, digest)
    intervals = []
    for i, row in enumerate(rows):
        end = rows[i + 1].start if i + 1 < len(rows) else duration
        passage = asdict(row)
        start = passage.pop('start')
        intervals.append(dict(ms=end - start, passage=passage))
    record = dict(version=1, digest=digest, edition=name, duration=duration, intervals=intervals,
                  directions=directions)
    timeline = _restore(path, digest, name, record)
    if not rows or rows[0].start != 0:
        raise ValueError('Missing first passage.')
    # Homophones can produce identical bytes. Never relabel an earlier recording.
    if target.exists():
        prior = evidence(root, source, name, digest)
        return _restore(path, digest, name, prior)
    for folder in (_folder(root, source), _legacy(root, source)):
        index = folder / target.name
        if index.exists():
            previous = _read(index, path, digest)
            if previous.rows != timeline.rows:
                return previous
    _write(target, dict(record=record, checksum=_checksum(record)))
    return timeline


def _save(root, source, name, timeline):
    target = _folder(root, source) / f'{name}-{timeline.digest}.json'
    data = dict(version=2, digest=timeline.digest, edition=name, rows=[asdict(p) for p in timeline.rows])
    _write(target, dict(index=data, checksum=_checksum(data)))
    return timeline


def retain_edition(root, source, name, tracks, edition, commentary=None):
    """Index navigation.Edition; commentary is {block_id: spoken script}, NOT WAVs."""
    if name not in ('faithful', 'study') or (commentary and name != 'study'):
        raise ValueError('Invalid read-along edition.')
    rows = []
    for title, items in tracks:
        for blocks, takes, verified in navigation._groups(items):
            keys = tuple(b.id for b in blocks)
            start = edition.starts[keys[0]]
            if any(edition.starts[k] != start for k in keys):
                raise ValueError('Grouped warning has inconsistent timestamps.')
            text = '\n\n'.join(b.text or b.location for b in blocks)
            if not verified:
                text += '\n\nRecording: ' + ' '.join(t.text for t in takes)
            rows.append(Passage(round(start * 1000), keys, title, text, 'Source' if verified else 'Warning'))
            if verified and (script := (commentary or {}).get(keys[0])):
                # Navigation appends the note after ALL adjusted source chunks.
                frames = sum(audio.wav_info(t.path)[0] for t in takes)
                rows.append(Passage(round(start * 1000 + frames / 24), keys, title, script, 'Commentary'))
    if rows and rows[-1].start >= round(edition.chapters[-1][1] * 1000):
        raise ValueError('Read-along extends beyond the recording.')
    verified = all(not t.transcript_issue for _, items in tracks for t in items)
    return retain(root, source, name, edition.path, rows, round(edition.chapters[-1][1] * 1000),
                  [] if verified else None)


def save_edition(root, source, name, tracks, edition, commentary=None, *, retained=None):
    return _save(root, source, name, retained or retain_edition(root, source, name, tracks, edition, commentary))


def retain_fiction(root, source, path, tracks, directions=None):
    """Index [(title, [(source_text, final_take_wav), ...]), ...] in encoded order."""
    probe = json.loads(audio.run(Path(path).parent, audio.tool('ffprobe'), '-v', 'error',
                                 '-show_chapters', '-of', 'json', str(Path(path).resolve())))
    rows = []
    for title_and_takes, chapter in zip(tracks, probe['chapters'], strict=True):
        title, takes = title_and_takes
        seconds = float(chapter['start_time'])
        for text, wav in takes:
            key = f'fiction:{len(rows)}:{hashlib.sha256(text.encode()).hexdigest()}'
            rows.append(Passage(round(seconds * 1000), (key,), title, text))
            frames, layout = audio.wav_info(wav)
            seconds += frames / layout[0]
        if not takes or abs(seconds - float(chapter['end_time'])) > .025:
            raise ValueError('Fiction take durations do not match the mastered chapter.')
    if not rows:
        raise ValueError('No final playlist.')
    duration = round(float(probe['chapters'][-1]['end_time']) * 1000)
    return retain(root, source, 'faithful', path, rows, duration, directions)


def save_fiction(root, source, path, tracks, *, retained=None):
    return _save(root, source, 'faithful', retained or retain_fiction(root, source, path, tracks))


def identify(db, book_id):
    """Match book.prepare's input without conversion, OCR or a running TTS server."""
    from .book import FORMATS, EXTRA_FORMATS, available_input_formats
    from .job import Source
    formats = db.formats(book_id)
    available = available_input_formats()
    fmt = next((f for f in FORMATS + EXTRA_FORMATS if f in formats and f.lower() in available), None)
    if not fmt:
        raise ValueError('Restore the original ebook or PDF to use Read along.')
    meta = db.get_metadata(book_id)
    with db.format(book_id, fmt, as_file=True) as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    return Source(db.library_id, book_id, meta.uuid, digest, meta.title, ' & '.join(meta.authors), format=fmt), fmt


def _read(index, path, digest):
    data = json.loads(index.read_text('utf-8'))
    if isinstance(data, dict):
        value = data['index']
        if (value['version'] != 2 or value['digest'] != digest or data['checksum'] != _checksum(value)
                or index.name != f"{value['edition']}-{digest}.json"):
            raise ValueError('Damaged read-along index.')
        data = value['rows']
    rows = []
    for item in data:
        if not isinstance(item['keys'], list):
            raise ValueError('Invalid passage keys.')
        rows.append(Passage(**dict(item, keys=tuple(item['keys']))))
    return Timeline(path, digest, rows)


_INVALID = (OSError, ValueError, TypeError, KeyError, AttributeError)


def _migrate_mark(root, source, timelines):
    target = _folder(root, source) / 'progress.json'
    if target.exists():
        return
    try:
        mark = json.loads((_legacy(root, source) / 'progress.json').read_text('utf-8'))
        timeline = timelines[mark['name']]
        if (timeline.digest == mark['digest'] and mark['key'] in timeline.anchors
                and type(mark['ms']) is int and timeline.position(mark) == mark['ms']):
            _write(target, mark)
    except _INVALID:
        return  # Never discard or overwrite a legacy mark on an unavailable edition.


def load(root, source, outputs, *, issues=None):
    """Open or rebuild each attached recording independently, without FFmpeg or speech."""
    folder = _folder(root, source)
    result = {}
    problems = []
    for name in ('faithful', 'study'):
        path = outputs.get(name)
        if not path or not path.is_file() or path.is_symlink():
            continue
        try:
            digest = _digest(path)
            index = folder / f'{name}-{digest}.json'
            try:
                result[name] = _read(index, path, digest)
                continue
            except _INVALID:
                pass
            if _evidence(root, source, name, digest).exists():
                timeline = _restore(path, digest, name, evidence(root, source, name, digest))
            else:
                timeline = _read(_legacy(root, source) / index.name, path, digest)
            result[name] = _save(root, source, name, timeline)
        except FileNotFoundError:
            problems.append(f'{name}: no retained passage durations for these audio bytes. Exact sync unavailable.')
        except _INVALID as exc:
            problems.append(f'{name}: cannot restore timings: {exc}')
    if issues is not None:
        issues.extend(problems)
    if not result:
        raise ValueError('No matching read-along timings. Generate or repair this book’s audio with Voicebox. '
                         + ' '.join(problems))
    _migrate_mark(root, source, result)
    return result


def viewer_fraction(db, book_id, fmt):
    from calibre.db.constants import EBOOK_VIEWER_DEVICE, EBOOK_VIEWER_USER
    for item in db.get_last_read_positions(book_id, fmt, user=EBOOK_VIEWER_USER, order_by='epoch'):
        if item['device'] == EBOOK_VIEWER_DEVICE and 0 <= item['pos_frac'] <= 1:
            return item['pos_frac']


def open_reader(gui, root, source, fmt, lookup=None, *, timelines=None):
    """Open a modal player. Optional lookup(selected_text) and prevalidated load() result."""
    db = gui.current_db.new_api
    if db.library_id != source.library or db.field_for('uuid', source.book_id) != source.uuid:
        raise ValueError('The selected library or book changed.')
    if timelines is None:
        timelines = load(root, source, delivery.outputs(db, source.book_id))

    def handoff(text):
        query = ' '.join(text.split())[:100]
        gui.iactions['View'].view_format_by_id(source.book_id, fmt, open_at='search:' + query)

    dialog = reader_dialog(gui, source.title, timelines, _folder(root, source) / 'progress.json',
                           handoff, lambda: viewer_fraction(db, source.book_id, fmt), lookup)
    dialog.studio_book = root, source
    try:
        dialog.exec()
    finally:
        dialog.stop_studio()
        dialog.deleteLater()


def reader_dialog(parent, title, timelines, progress, handoff, fraction, lookup=None):
    from qt.core import (QComboBox, QDialog, QHBoxLayout, QLabel, QListWidget, QPushButton,
                         QSlider, Qt, QTextEdit, QTimer, QUrl, QVBoxLayout)
    try:
        from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer
    except ImportError as exc:
        raise RuntimeError('Read along requires Calibre with Qt Multimedia.') from exc

    class Reader(QDialog):
        def __init__(self):
            super().__init__(parent)
            self.setWindowTitle(f'Read along — {title}')
            self.resize(800, 640)
            self.player = QMediaPlayer(self)
            if not self.player.isAvailable():
                raise RuntimeError('Qt Multimedia playback is unavailable.')
            self.output = QAudioOutput(self)
            self.player.setAudioOutput(self.output)
            layout = QVBoxLayout(self)
            self.editions = QComboBox()
            self.editions.setAccessibleName('Recording')
            for name in timelines:
                self.editions.addItem(name.capitalize(), name)
            layout.addWidget(self.editions)
            self.list = QListWidget()
            self.list.setAccessibleName('Passages — select to seek')
            self.list.setTextElideMode(Qt.TextElideMode.ElideRight)
            layout.addWidget(self.list)
            self.text = QTextEdit()
            self.text.setReadOnly(True)
            self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByKeyboard |
                                              Qt.TextInteractionFlag.TextSelectableByMouse)
            self.text.setTabChangesFocus(True)
            self.text.setAccessibleName('Current passage')
            layout.addWidget(self.text)
            self.status = QLabel()
            self.status.setTextFormat(Qt.TextFormat.PlainText)
            self.status.setWordWrap(True)
            layout.addWidget(self.status)
            self.slider = QSlider(Qt.Orientation.Horizontal)
            self.slider.setAccessibleName('Playback position')
            self.slider.setSingleStep(5000)
            self.slider.setPageStep(30000)
            layout.addWidget(self.slider)
            controls = QHBoxLayout()
            layout.addLayout(controls)

            def button(label, action):
                b = QPushButton(label)
                b.setAutoDefault(False)
                b.clicked.connect(action)
                controls.addWidget(b)
                return b

            self.play = button('&Play', self.toggle)
            button('&Find in viewer', self.viewer)
            button('From &viewer (approx.)', self.resume_viewer)
            if lookup:
                self.lookup = button('&Look up selection', self.define)
                self.lookup.setEnabled(False)
                self.text.copyAvailable.connect(self.selection_changed)
            self.closing = False
            self.studio = None
            self.perform = button('Perform in &Studio', self.toggle_studio)
            self.pairing = QLabel()
            self.pairing.setWordWrap(True)
            self.pairing.setTextFormat(Qt.TextFormat.PlainText)
            self.pairing.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByKeyboard |
                                                Qt.TextInteractionFlag.TextSelectableByMouse)
            self.pairing.hide()
            layout.addWidget(self.pairing)
            button('&Close', self.accept)
            self.timer = QTimer(self)
            self.timer.setInterval(5000)
            self.timer.timeout.connect(self.save)
            self.player.positionChanged.connect(self.tick)
            self.player.mediaStatusChanged.connect(self.loaded)
            self.player.playbackStateChanged.connect(self.state)
            self.player.durationChanged.connect(self.duration)
            self.player.errorOccurred.connect(lambda _, msg: self.status.setText('Playback failed: ' + msg))
            self.list.currentRowChanged.connect(self.select)
            self.slider.valueChanged.connect(self.seek)
            try:
                mark = json.loads(progress.read_text('utf-8'))
            except (OSError, ValueError):
                mark = {}
            if not isinstance(mark, dict):
                mark = {}
            self.editions.setCurrentIndex(max(0, self.editions.findData(mark.get('name'))))
            self.editions.currentIndexChanged.connect(self.switch)
            self.change(mark, False)
            self.list.setFocus()

        def stop_studio(self):
            if self.studio:
                self.studio.close()

        def studio_status(self, message):
            if message is None:
                self.studio = None
                self.perform.setText('Perform in &Studio')
            self.pairing.setText(message or 'Studio disconnected. Pair again to resume.')
            self.pairing.show()

        def toggle_studio(self):
            if self.studio:
                return self.stop_studio()
            try:
                from .follow import Session
                self.studio = Session(self, *self.studio_book, self.studio_status)
            except (ImportError, RuntimeError, AttributeError) as exc:
                self.studio_status(f'Pairing unavailable: {exc}. Use Export for Studio instead.')
                return
            self.perform.setText('Disconnect &Studio')
            self.studio_status('Paste only in Bard mode on dabney.moe or in the desktop app. '
                               'Shares playback, anonymous cues and mouth levels, not audio. Expires in 90 seconds.\n'
                               + self.studio.code)

        def switch(self):
            name = self.editions.currentData()
            target = timelines[name]
            ms = target.transfer(self.timeline, self.ms)
            self.change(target.mark(name, ms), self.player.isPlaying())

        def change(self, mark, autoplay):
            self.ready = False
            self.player.stop()
            self.name = self.editions.currentData()
            self.timeline = timelines[self.name]
            self.ms = self.timeline.position(mark)
            self.autoplay = autoplay
            self.list.blockSignals(True)
            self.list.clear()
            self.list.addItems([f'{p.kind} · {p.chapter} — {" ".join(p.text[:150].split())}'
                                for p in self.timeline.rows])
            self.list.blockSignals(False)
            self.display(self.ms)
            self.play.setEnabled(False)
            self.player.setSource(QUrl.fromLocalFile(str(self.timeline.path.resolve())))

        def duration(self, ms):
            # Changing sources can reset the slider, which is not a user seek.
            self.slider.blockSignals(True)
            self.slider.setMaximum(ms)
            self.slider.blockSignals(False)

        def loaded(self, status):
            if self.closing:
                return
            if status == QMediaPlayer.MediaStatus.LoadedMedia and not self.ready:
                self.ready = True
                self.play.setEnabled(True)
                self.seek(min(self.ms, self.player.duration()))
                if self.autoplay:
                    self.player.play()

        def state(self, state):
            playing = state == QMediaPlayer.PlaybackState.PlayingState
            self.play.setText('&Pause' if playing else '&Play')
            if playing:
                self.timer.start()
            else:
                self.timer.stop()
                self.save()

        def toggle(self):
            if self.player.isPlaying():
                self.player.pause()
            else:
                self.player.play()

        def select(self, row):
            if row >= 0:
                self.seek(self.timeline.starts[row])

        def seek(self, ms):
            self.display(ms, force=True)
            if self.ready:
                self.player.setPosition(ms)

        def tick(self, ms):
            if self.ready and not self.slider.isSliderDown():
                self.display(ms)

        def display(self, ms, force=False):
            self.ms = ms
            i = self.timeline.index(ms)
            p = self.timeline.rows[i]
            if force or self.list.currentRow() != i:
                self.list.blockSignals(True)
                self.list.setCurrentRow(i)
                self.list.scrollToItem(self.list.item(i))
                self.list.blockSignals(False)
                self.text.setPlainText(p.text)
            self.slider.blockSignals(True)
            self.slider.setValue(ms)
            self.slider.blockSignals(False)
            self.status.setText(f'{navigation._clock(ms / 1000)} · {p.kind} · {p.chapter}')

        def viewer(self):
            self.player.pause()
            row = self.timeline.rows[self.timeline.index(self.ms)]
            handoff(self.timeline.rows[self.timeline.anchors[row.keys[0]]].text)

        def resume_viewer(self):
            self.player.pause()
            value = fraction()
            if value is None:
                self.status.setText('No saved Calibre viewer position for this format.')
            else:
                self.seek(self.timeline.approximate(value))

        def selection_changed(self, selected):
            self.lookup.setEnabled(selected)
            # Keep the passage from changing while the reader selects a term.
            if selected and self.player.isPlaying():
                self.player.pause()

        def define(self):
            term = self.text.textCursor().selectedText().strip()
            self.player.pause()
            self.save()
            lookup(term)

        def save(self):
            if self.ready:
                try:
                    _write(progress, self.timeline.mark(self.name, self.ms))
                except OSError as exc:
                    self.status.setText(f'Could not save position: {exc}')

        def done(self, result):
            # stop() can synchronously report LoadedMedia. Ignore that so close
            # does not re-enter seek/display while the dialog is tearing down.
            self.closing = True
            try:
                self.player.mediaStatusChanged.disconnect(self.loaded)
            except (TypeError, RuntimeError):
                pass
            self.stop_studio()
            self.save()
            self.ready = False
            self.player.stop()
            super().done(result)

    return Reader()
