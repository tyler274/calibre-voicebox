import re
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from calibre.constants import cache_dir
from calibre.gui2 import Dispatcher, error_dialog, info_dialog
from calibre.gui2.actions import InterfaceAction
from calibre.gui2.threaded_jobs import ThreadedJob
from calibre.utils.config import JSONConfig
from qt.core import (
    QCheckBox, QComboBox, QDesktopServices, QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QTableWidget, QTableWidgetItem, QAbstractItemView,
    QPlainTextEdit, QPushButton, QSplitter, Qt, QUrl, QVBoxLayout,
)

from . import delivery, fictionary_ui, readalong
from .audio import profiles, speech
from .book import page_numbers, prepare
from .document import chapter_text
from .job import BookJob, Narrator, preflight, split_text, technical


NAME = 'Send to Voicebox'


class SendToVoicebox(InterfaceAction):
    name = NAME
    action_spec = (NAME, None, 'Start or resume with saved settings', ())
    action_type = 'current'
    action_add_menu = True
    action_menu_clone_qaction = 'Start or resume audiobook'

    def genesis(self):
        icon = get_icons('aha.png', plugin_name=NAME)
        self.qaction.setIcon(icon)
        self.menuless_qaction.setIcon(icon)
        self.qaction.triggered.connect(lambda: self.open_review(auto_start=True))
        for key, label in [('study', '&Play study edition'), ('companion', '&Open companion')]:
            self.create_menu_action(self.qaction.menu(), key, label, shortcut=(),
                                    triggered=lambda checked=False, name=key: self.open_extra(name))
        self.create_menu_action(self.qaction.menu(), 'readalong', 'Read &along…',
                                shortcut=(), triggered=lambda: self.open_reader())
        self.create_menu_action(self.qaction.menu(), 'repair_sync', 'Repair read-along &timings…',
                                shortcut=(), triggered=lambda: self.open_reader(repair=True))
        self.create_menu_action(self.qaction.menu(), 'studio_export', 'E&xport for Studio…',
                                shortcut=(), triggered=lambda: self.export_studio())
        self.create_menu_action(self.qaction.menu(), 'fictionary', '&Fictionary…',
                                shortcut=(), triggered=lambda: self.open_reader(dictionary=True))
        self.fictionary = None
        from .queue_ui import Controller
        self.queue = Controller(self, Path(cache_dir()) / 'voicebox')
        self.create_menu_action(self.qaction.menu(), 'enqueue', '&Queue selected books',
                                shortcut=(), triggered=lambda: self.queue.show(add=True))
        self.create_menu_action(self.qaction.menu(), 'queue', 'Audiobook q&ueue…',
                                shortcut=(), triggered=lambda: self.queue.show())
        self.create_menu_action(self.qaction.menu(), 'review', '&Review, preview, repair and edit cast…',
                                shortcut=(), triggered=lambda: self.open_review())
        self.review = None

    def initialization_complete(self):
        self.queue.bind(self.gui.current_db.new_api)

    def library_about_to_change(self, olddb, db):
        self.queue.detach()

    def shutting_down(self):
        self.queue.detach()

    def library_changed(self, db):
        self.queue.bind(db.new_api)
        if self.fictionary:
            self.fictionary[1].close()
            self.fictionary = None

    def export_studio(self):
        from qt.core import QFileDialog, QInputDialog
        from . import performance
        gui = self.gui
        ids = gui.library_view.get_selected_ids()
        if len(ids) != 1 or gui.current_view() != gui.library_view:
            return error_dialog(gui, NAME, 'Select one book in the library.', show=True)
        db, book_id = gui.current_db.new_api, ids[0]
        uuid = db.field_for('uuid', book_id)
        available = delivery.outputs(db, book_id)
        choices = {f'{name.capitalize()} — {label}': (name, only)
                   for name in ('faithful', 'study') if name in available
                   for label, only in [('Recording and verified cues', False), ('Audio only', True)]}
        if not choices:
            return error_dialog(gui, NAME, 'This book has no M4B recording.', show=True)
        choice, ok = QInputDialog.getItem(gui, 'Export for Studio', 'Local files only. The M4B retains its metadata.',
                                          list(choices), 0, False)
        if not ok:
            return
        destination = QFileDialog.getExistingDirectory(gui, 'Save a new Studio folder in…')
        if not destination:
            return
        name, only = choices[choice]

        def copy(**kwargs):
            if not db.has_id(book_id) or db.field_for('uuid', book_id) != uuid:
                raise ValueError('Book changed. Select it again.')
            source = None if only else readalong.identify(db, book_id)[0]
            return performance.export(Path(cache_dir()) / 'voicebox', source, name, available[name], destination,
                                      audio_only=only)

        def finished(job):
            if job.failed:
                error_dialog(gui, NAME, str(job.exception), show=True)
            else:
                info_dialog(gui, NAME, f'Studio export saved in {job.result}', show=True)

        gui.job_manager.run_threaded_job(ThreadedJob('voicebox', 'Exporting for Studio…', copy, [], {},
                                                     Dispatcher(finished), killable=False))

    def open_reader(self, dictionary=False, repair=False):
        from qt.core import QApplication
        gui = self.gui
        ids = gui.library_view.get_selected_ids()
        if len(ids) != 1 or gui.current_view() != gui.library_view:
            error_dialog(gui, NAME, 'Select one book in the library.', show=True)
            return
        book_id = ids[0]
        db = gui.current_db.new_api
        uuid = db.field_for('uuid', book_id)
        root = Path(cache_dir()) / 'voicebox'

        def current():
            return (gui.current_db.new_api is db and gui.current_view() == gui.library_view
                    and list(gui.library_view.get_selected_ids()) == [book_id]
                    and db.field_for('uuid', book_id) == uuid)

        def lookup(term=''):
            parent = QApplication.activeModalWidget() or gui
            try:
                if not current():
                    raise ValueError('Book or library changed. Select the book and reopen Fictionary.')
                key = (db.library_id, uuid, parent)
                if self.fictionary:
                    if self.fictionary[0] == key and self.fictionary[1].isVisible():
                        self.fictionary[1].lookup(term)
                        return
                    self.fictionary[1].close()
                dialog = fictionary_ui.show_fictionary(parent, db, book_id, term)
                self.fictionary = key, dialog

                def clear():
                    if self.fictionary and self.fictionary[1] is dialog:
                        self.fictionary = None

                dialog.destroyed.connect(clear)
            except Exception as exc:
                error_dialog(parent, NAME, str(exc), show=True)

        if dictionary:
            return lookup()

        def load(**kwargs):
            source, fmt = readalong.identify(db, book_id)
            issues = []
            timelines = readalong.load(root, source, delivery.outputs(db, source.book_id), issues=issues)
            return source, fmt, timelines, issues

        def finished(job):
            if not current():
                return
            if job.failed:
                error_dialog(gui, NAME, f'Cannot open Read along: {job.exception}', show=True)
                return
            source, fmt, timelines, issues = job.result
            if repair or issues:
                info_dialog(gui, NAME, 'Timings available: ' + ', '.join(timelines) + '. Audio unchanged.\n'
                            + '\n'.join(issues), show=True)
            if repair or not current():
                return
            try:
                readalong.open_reader(gui, root, source, fmt, lookup, timelines=timelines)
            except Exception as exc:
                error_dialog(gui, NAME, str(exc), show=True)

        gui.job_manager.run_threaded_job(ThreadedJob('voicebox', 'Checking read-along timings…', load,
                                                     [], {}, Dispatcher(finished), killable=False))

    def open_extra(self, name):
        ids = self.gui.library_view.get_selected_ids()
        if len(ids) != 1 or self.gui.current_view() != self.gui.library_view:
            error_dialog(self.gui, NAME, 'Select one book in the library.', show=True)
            return
        try:
            path = delivery.outputs(self.gui.current_db.new_api, ids[0]).get(name)
            if not path or not path.is_file() or path.is_symlink():
                raise ValueError(f'No {name} available for this book.')
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                raise ValueError(f'Could not open {path}')
        except Exception as exc:
            error_dialog(self.gui, NAME, str(exc), show=True)

    def open_review(self, auto_start=False):
        if self.queue.active:
            self.queue.show()
            if self.queue.dialog:
                self.queue.dialog.summary.setText('Pause the active book and wait for it to stop before opening Review.')
            return
        if self.review and self.review.isVisible():
            if self.review.busy:
                self.review.raise_()
                self.review.activateWindow()
                return
            self.review.close()
        ids = self.gui.library_view.get_selected_ids()
        if len(ids) != 1 or self.gui.current_view() != self.gui.library_view:
            error_dialog(self.gui, NAME, 'Select one book in the library.', show=True)
            return
        self.review = Review(self.gui, ids[0], auto_start)
        self.review.show()


class Review(QDialog):
    def __init__(self, gui, book_id, auto_start=False):
        super().__init__(gui)
        self.auto_start = auto_start
        self.gui = gui
        self.setWindowTitle(NAME)
        self.resize(830, 530)
        self.prefs = JSONConfig('plugins/voicebox')
        self.temp = TemporaryDirectory()
        self.stop = Event()
        layout = QVBoxLayout(self)
        self.voice = QComboBox()
        layout.addWidget(QLabel('Narrator and model from local Voicebox'))
        layout.addWidget(self.voice)
        options = QHBoxLayout()
        self.directed = QCheckBox('Directed narration')
        self.directed.setToolTip('Use local Ollama for scene direction and Whisper Base to check each take.')
        self.cast = QPushButton('Edit &cast and pronunciations…')
        self.cast.hide()
        self.directed.toggled.connect(self.preview_label)
        self.cast.clicked.connect(self.edit_cast)
        options.addWidget(self.directed)
        options.addWidget(self.cast)
        options.addStretch()
        layout.addLayout(options)
        self.hint = QLabel('Uncheck sections to skip them. Select text to preview a passage.')
        layout.addWidget(self.hint)
        self.technical = False
        split = QSplitter()
        self.list = QListWidget()
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        split.addWidget(self.list)
        split.addWidget(self.text)
        split.setStretchFactor(1, 2)
        layout.addWidget(split)
        self.warning = QLabel()
        self.warning.setWordWrap(True)
        layout.addWidget(self.warning)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        row = QHBoxLayout()
        layout.addLayout(row)
        self.preview = QPushButton('Play preview')
        self.start = QPushButton('Start or resume')
        self.cancel = QPushButton('Close')
        self.repair = QPushButton('&Repair editions…')
        self.repair.hide()
        self.repair.clicked.connect(self.repair_editions)
        row.addWidget(self.repair)
        self.save = QPushButton('Save defaults')
        self.save.clicked.connect(self.save_defaults)
        for button in (self.preview, self.save, self.start, self.cancel):
            row.addWidget(button)
        self.cancel.clicked.connect(self.reject)
        self.preview.clicked.connect(self.play)
        self.start.clicked.connect(self.render)
        db = gui.current_db.new_api
        for label in (self.warning, self.status):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        progress = Dispatcher(self.status.setText)
        self.notices = []
        self.reading = True
        self.voice.setAccessibleName('Narrator and model')
        self.list.setAccessibleName('Chapters to include')
        self.text.setAccessibleName('Chapter text for preview')
        self.status.setAccessibleName('Audiobook progress')
        self.warning.setAccessibleName('Book warnings')
        self.directed.setChecked(self.prefs.get('directed', False))
        directed = self.directed.isChecked()

        def read():
            book = prepare(db, book_id, progress, self.stop, self.notices)
            progress('Checking local Voicebox…')
            voices = profiles()
            if auto_start:
                voices = preflight(Path(cache_dir()) / 'voicebox', book[1], db.field_for('languages', book_id) or (),
                                   directed, voices)
            return book, voices

        self.submit('Reading book…', read, self.populate)

    def submit(self, label, work, done, rendering=False):
        self.busy = True
        self.rendering = rendering
        self.status.setText(label)
        self.cancel.setText('Stop reading' if self.reading else 'Stop after current part' if rendering else 'Close')
        self.cancel.setEnabled(rendering or self.reading)
        for widget in (self.voice, self.list, self.preview, self.save, self.start, self.directed, self.cast, self.repair):
            widget.setEnabled(False)

        def finished(job):
            self.busy = self.rendering = self.reading = False
            self.cancel.setText('Close')
            self.cancel.setEnabled(True)
            for widget in (self.voice, self.list, self.preview, self.save, self.start, self.directed, self.cast, self.repair):
                widget.setEnabled(self.voice.count() > 0)
            self.status.clear()
            if self.stop.is_set():
                self.status.setText('Stopped. Start again with the same settings to resume.')
            elif job.failed:
                self.status.setText(str(job.exception))
            else:
                done(job.result)

        job = ThreadedJob('voicebox', f'{NAME}: {label}', lambda **kwargs: work(), [], {},
                          Dispatcher(finished), killable=False)
        self.gui.job_manager.run_threaded_job(job)

    def populate(self, result):
        (self.source, self.chapters, missing, self.cover), voices = result
        self.setWindowTitle(f'{NAME} — {self.source.title}')
        self.structured = {i for i, chapter in enumerate(self.chapters) if technical((chapter,))}
        if missing:
            self.notices.insert(0, f'Unreadable PDF pages: {page_numbers(missing)}. Narration announces a warning '
                                   'at each location. Confirmed blank pages are silent.')
        summary = self.notices[:3]
        if len(self.notices) > 3:
            summary.append(f'{len(self.notices) - 3} more notices. Select a flagged chapter for its locations.')
        self.warning.setText('\n'.join(summary))
        self.warning.setToolTip('\n'.join(self.notices))
        for chapter in self.chapters:
            problems = [f'{b.location}: {b.warning}' for b in chapter.blocks if b.warning]
            item = QListWidgetItem(('Review: ' if problems else '') + chapter.title, self.list)
            if problems:
                item.setToolTip('\n'.join(problems))
            item.setCheckState(Qt.CheckState.Checked)
        self.list.itemChanged.connect(self.selection_changed)
        self.selection_changed()
        self.list.currentRowChanged.connect(self.show_chapter)
        self.list.setCurrentRow(0)
        self.list.setEnabled(True)
        self.voices = {}
        for profile in voices:
            engine = profile.get('default_engine') or profile.get('preset_engine') or 'tts-1'
            size = profile.get('default_model_size') or ''
            narrator = Narrator(profile['id'], engine, profile['updated_at'], size)
            self.voices[narrator.profile] = narrator
            self.voice.addItem(f"{profile['name']} · {engine} {size}".strip(), narrator)
            if (narrator.profile == self.prefs.get('profile') or
                    (not self.prefs.get('profile') and engine == 'qwen' and profile['name'].startswith('Aha'))):
                self.voice.setCurrentIndex(self.voice.count() - 1)
        if self.voice.count():
            for widget in (self.voice, self.preview, self.save, self.start, self.directed, self.cast, self.repair):
                widget.setEnabled(True)
        else:
            self.status.setText('Create a narrator profile in Voicebox, then reopen this book.')
            return
        if self.auto_start:
            if self.prefs.get('profile') and self.prefs['profile'] not in self.voices:
                self.status.setText('Saved narrator unavailable. Choose a compatible narrator and start again.')
            elif missing or any(b.kind == 'warning' for ch in self.chapters for b in ch.blocks):
                self.status.setText('Review the unreadable sections before starting. Uncheck intentional exclusions.')
            elif not self.stop.is_set():
                self.render()

    def selection_changed(self):
        self.technical = any(self.list.item(i).checkState() == Qt.CheckState.Checked for i in self.structured)
        self.repair.setVisible(self.technical)
        self.hint.setText('Uncheck sections to skip them. ' + ('Place the cursor in a block to preview its narration.'
                          if self.technical else 'Select text to preview a passage.'))
        self.preview_label()
        if self.list.currentRow() >= 0:
            self.show_chapter(self.list.currentRow())

    def direction_chapters(self):
        # Excluded scans must not force a novel into technical mode or enter the director prompt.
        if getattr(self, 'structured', None) and not self.technical:
            return self.selected_chapters()
        return tuple(self.chapters)

    def edit_cast(self):
        job = BookJob(self.source, self.voice.currentData(), Review.direction_chapters(self))
        root = Path(cache_dir()) / 'voicebox'
        self.stop.clear()
        progress = Dispatcher(self.status.setText)

        def edit(plan):
            if plan is None:
                self.status.setText('Stopped.')
                return
            dialog = QDialog(self)
            dialog.setWindowTitle('Cast and pronunciations for this book')
            layout = QVBoxLayout(dialog)
            table = QTableWidget(len(plan.cast), 3)
            table.setHorizontalHeaderLabels(['Character and aliases', 'Delivery', 'Voice'])
            table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            choices = {}
            for row, (name, character) in enumerate(plan.cast.items()):
                table.setItem(row, 0, QTableWidgetItem(', '.join([name, *character['aliases']])))
                table.setItem(row, 1, QTableWidgetItem(character['baseline']))
                combo = QComboBox()
                combo.setAccessibleName(f'Voice for {name}')
                combo.addItem('Narrator impression', '')
                for i in range(self.voice.count()):
                    combo.addItem(self.voice.itemText(i), self.voice.itemData(i).profile)
                profile = plan.overrides.get(name, '')
                if combo.findData(profile) < 0:
                    combo.addItem('Unavailable voice (keep assignment)', profile)
                combo.setCurrentIndex(combo.findData(profile))
                table.setCellWidget(row, 2, combo)
                choices[name] = combo
            table.resizeColumnsToContents()
            table.horizontalHeader().setStretchLastSection(True)
            table.setAccessibleName('Character voices')
            if plan.cast:
                layout.addWidget(table)
            else:
                layout.addWidget(QLabel('No characters found. You can still edit pronunciations.'))
            instructions = QLabel('Book &pronunciations: one exact, case-sensitive spelling per line, '
                                  'for example Niamh = Neev. Delete a line to remove it. '
                                  'Applies to directed previews and narration only.')
            instructions.setWordWrap(True)
            readings = QPlainTextEdit()
            readings.setAccessibleName('Book pronunciations')
            readings.setAccessibleDescription(instructions.text().replace('&', ''))
            readings.setTabChangesFocus(True)
            readings.setPlainText('\n'.join(f'{name} = {value}' for name, value in plan.pronunciations.items()))
            instructions.setBuddy(readings)
            layout.addWidget(instructions)
            layout.addWidget(readings)
            save = QPushButton('&Save cast and pronunciations')
            save.clicked.connect(dialog.accept)
            layout.addWidget(save)
            dialog.resize(680, 460)
            while dialog.exec():
                try:
                    pronunciations = {}
                    for number, line in enumerate(readings.toPlainText().splitlines(), 1):
                        if not line.strip():
                            continue
                        name, _, value = (s.strip() for s in line.partition('='))
                        if not name or not value or '=' in value or name in pronunciations:
                            raise ValueError(f'Line {number}: enter a unique spelling = pronunciation.')
                        pronunciations[name] = value
                    overrides = {name: value for name, value in plan.overrides.items() if name not in choices}
                    overrides.update({name: c.currentData() for name, c in choices.items() if c.currentData()})
                    job.update_cast(root, overrides, pronunciations=pronunciations)
                    self.status.setText('Saved for this book. Play a scene to check pronunciation.')
                    break
                except Exception as exc:
                    error_dialog(self, NAME, str(exc), show=True)
                    readings.setFocus()

        self.submit('Finding characters…', lambda: job.direct(root, self.stop, progress), edit, rendering=True)

    def listen(self, path):
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.status.setText(f'Open in your audio player: {path}')

    def preview_label(self):
        self.cast.setVisible(self.directed.isChecked() and not self.technical)
        self.preview.setText('Play block at cursor' if self.technical else
                             'Play scene at cursor' if self.directed.isChecked() else 'Play preview')

    def show_chapter(self, index):
        chapter = self.chapters[index]
        # Keep source line breaks in technical PDFs so dehyphenation cannot shift block offsets.
        self.text.setPlainText(chapter_text(chapter.blocks) if self.technical and chapter.blocks else chapter.text)

    def preview_block(self):
        chapter = self.chapters[self.list.currentRow()]
        blocks = chapter.blocks
        if blocks:
            cursor = self.text.textCursor()
            cursor.setPosition(cursor.selectionStart())
            cursor.setPosition(0, cursor.MoveMode.KeepAnchor)
            offset = len(cursor.selectedText())  # Qt positions count UTF-16 units, not Python characters.
            text = chapter_text(blocks)
            end = 0
            i = None
            for index, block in enumerate(blocks):
                if block.kind == 'scene-break':
                    continue
                label = chapter_text((block,))
                end = text.index(label, end) + len(label)
                if not block.warning and re.fullmatch(r'[.,;:!?\s]+', label):
                    continue
                i = index
                start = end - len(label)
                if offset < end:
                    break
            if i is None:
                self.status.setText('No speakable content in this chapter.')
                return
            target = blocks[i]
            if target.kind == 'equation':
                # Isolate the equation as a scene, retaining adjacent definitions for math speech.
                window = list(blocks[max(0, i-1):i+2])
                for j in range(1, len(window)):
                    window[j] = replace(window[j], separator='\n\n\n')
                chapter = replace(chapter, blocks=tuple(window))
                scene = '1.2' if i else '1.1'
            else:
                if not target.warning and len(target.text) > 400:
                    for part in split_text(target.text, 400):
                        start = text.index(part, start) + len(part)
                        if offset < start:
                            break
                    target = replace(target, text=part)
                chapter = replace(chapter, blocks=(target,))
                scene = None
        else:
            scene = None
        job = BookJob(self.source, self.voice.currentData(), (chapter,))
        self.stop.clear()
        progress = Dispatcher(self.status.setText)
        root = Path(self.temp.name)

        def generate():
            tracks = job.block_takes(root, self.stop, progress, scene=scene)
            if tracks:
                return tracks[0][1][0]

        def finish(take):
            if take:
                self.status.setText(take.reason)
                self.listen(take.path)

        self.submit('Checking preview…', generate, finish, rendering=True)

    def play(self):
        if self.technical:
            self.preview_block()
            return
        if self.directed.isChecked():
            index = self.list.currentRow()
            cursor = self.text.textCursor()
            cursor.setPosition(0, cursor.MoveMode.KeepAnchor)
            scene = cursor.selectedText().count('\u2029\u2029\u2029') + 1
            self.render_direction([index], f'{index+1}.{scene}')
            return
        narrator = self.voice.currentData()
        text = self.text.textCursor().selectedText().replace('\u2029', '\n').strip() or self.text.toPlainText()
        path = Path(self.temp.name) / 'preview.wav'

        self.submit('Generating preview…', lambda: speech(narrator, text[:400], path), lambda _: self.listen(path))

    def render_direction(self, selected, scene=None):
        chapters = self.direction_chapters()
        if len(chapters) != len(self.chapters):
            indices = [i for i in range(len(self.chapters)) if self.list.item(i).checkState() == Qt.CheckState.Checked]
            if scene and selected[0] not in indices:
                self.status.setText('Select a checked chapter to preview it.')
                return
            selected = [indices.index(i) for i in selected]
            if scene:
                scene = f'{selected[0]+1}.{scene.split(".")[1]}'
        job = BookJob(self.source, self.voice.currentData(), chapters)
        self.stop.clear()
        progress = Dispatcher(self.status.setText)
        root = Path(cache_dir()) / 'voicebox'

        def finish(result):
            if not result:
                self.status.setText('Stopped. Start again to resume.')
                return
            output, issues = result
            if scene:
                self.listen(output)
                return
            try:
                job.attach(self.gui.current_db.new_api, output)
            except Exception as exc:
                self.status.setText(f'{exc}\nRecover the audiobook at {output}')
                return
            self.gui.library_view.model().refresh_ids([job.source.book_id])
            if issues:
                self.status.setText(f'M4B attached. Press Enter to play any of {len(issues)} flagged passages. '
                                    + ' '.join(job.timing_issues))
                items = QListWidget()
                items.setAccessibleName('Flagged passages')
                for chapter, text, reason, path in issues:
                    item = QListWidgetItem(f'{chapter} · {reason}\n{text}', items)
                    item.setData(Qt.ItemDataRole.UserRole, str(path))
                items.itemActivated.connect(lambda item: self.listen(item.data(Qt.ItemDataRole.UserRole)))
                self.layout().insertWidget(self.layout().count()-1, items)
                self.start.setEnabled(False)
                self.directed.setEnabled(False)
                self.preview.setEnabled(False)
                self.cast.setEnabled(False)
            else:
                self.completed('M4B attached. No passages flagged. ' + ' '.join(job.timing_issues))

        self.submit('Directing narration…', lambda: job.directed(root, self.cover, self.stop, progress,
                                                               self.voices, selected, scene,
                                                               require_complete=self.auto_start and not scene),
                    finish, rendering=True)

    def save_defaults(self):
        self.prefs['profile'] = self.voice.currentData().profile
        self.prefs['directed'] = self.directed.isChecked()
        self.status.setText('Narrator and direction saved for one-click generation.')

    def selected_chapters(self):
        return tuple(ch for i, ch in enumerate(self.chapters)
                     if self.list.item(i).checkState() == Qt.CheckState.Checked)

    def repair_editions(self):
        selected = self.selected_chapters()
        if not selected:
            self.status.setText('Select at least one chapter.')
            return
        db = self.gui.current_db.new_api
        self.stop.clear()

        def choose(owned):
            if not owned:
                self.status.setText('No unchanged Voicebox files to repair. Start to add missing outputs.')
                return
            dialog = QDialog(self)
            dialog.setWindowTitle('Repair Voicebox editions')
            layout = QVBoxLayout(dialog)
            layout.addWidget(QLabel('Replace only checked files using the selected chapters and narrator. '
                                    'Missing editions will also be generated.'))
            choices = {}
            for name in sorted(owned):
                choices[name] = QCheckBox(f'Replace {name}')
                layout.addWidget(choices[name])
            target = QComboBox()
            target.setAccessibleName('Source passage to correct')
            target.addItem('No correction — rebuild only', None)
            for chapter in selected:
                for block in chapter.blocks:
                    if block.kind != 'scene-break':
                        target.addItem(f'{chapter.title} · {block.location} · {block.kind} · '
                                       f'{block.warning or block.text[:100]}', block)
            layout.addWidget(target)
            editor = QPlainTextEdit()
            editor.setAccessibleName('Corrected source text or equation in TeX without delimiters')
            layout.addWidget(QLabel('Enter corrected source text. For equations use TeX without delimiters.'))
            layout.addWidget(editor)

            def load():
                block = target.currentData()
                editor.setEnabled(bool(block))
                editor.setPlainText((block.tex or block.text) if block else '')

            target.currentIndexChanged.connect(load)
            load()
            confirm = QPushButton('&Repair checked files')
            confirm.clicked.connect(dialog.accept)
            layout.addWidget(confirm)
            if dialog.exec():
                repair = {key for key, box in choices.items() if box.isChecked()}
                block = target.currentData()
                if not repair or (block and ('faithful' not in repair or repair != owned)):
                    self.status.setText('Check files to repair. Corrections require all owned files including faithful.')
                    return
                correction = (block.id, editor.toPlainText().strip()) if block else None
                self.render_editions(selected, repair, correction)

        self.submit('Checking ownership of recordings…', lambda: delivery.repairable(db, self.source),
                    choose, rendering=True)

    def render_editions(self, selected, repair=(), correction=None):
        job = BookJob(self.source, self.voice.currentData(), selected)
        db = self.gui.current_db.new_api
        root = Path(cache_dir()) / 'voicebox'
        progress = Dispatcher(self.status.setText)
        self.stop.clear()

        def finish(message):
            if self.gui.current_db.new_api.library_id == self.source.library:
                self.gui.library_view.model().refresh_ids([self.source.book_id])
            self.status.setText(message or 'Stopped. Start again to resume.')

        self.submit('Rendering technical editions…',
                    lambda: job.editions(db, root, self.cover, self.stop, progress,
                                         repair=repair, correction=correction), finish, rendering=True)

    def render(self):
        selected = self.selected_chapters()
        if not selected:
            self.status.setText('Select at least one chapter.')
            return
        if self.technical:
            self.save_defaults()
            self.render_editions(selected)
            return
        if 'faithful' in delivery.outputs(self.gui.current_db.new_api, self.source.book_id):
            self.status.setText('This book already has an M4B. No existing audiobook was replaced.')
            return
        self.save_defaults()
        if self.directed.isChecked():
            self.render_direction([i for i in range(len(self.chapters))
                                   if self.list.item(i).checkState() == Qt.CheckState.Checked])
            return
        job = BookJob(self.source, self.voice.currentData(), selected)
        self.stop.clear()
        progress = Dispatcher(self.status.setText)
        root = Path(cache_dir()) / 'voicebox'

        def attach(output):
            if output is None:
                self.status.setText('Stopped. Start again with the same settings to resume.')
                return
            try:
                job.attach(self.gui.current_db.new_api, output)
            except Exception as exc:
                self.status.setText(f'{exc}\nRecover the audiobook at {output}')
                return
            self.gui.library_view.model().refresh_ids([job.source.book_id])
            self.completed('M4B attached to the original book. Transcript unchecked. ' + ' '.join(job.timing_issues))

        self.submit('Rendering audiobook…', lambda: job.render(root, self.cover, self.stop, progress),
                    attach, rendering=True)

    def completed(self, message):
        self.accept()
        if self.auto_start:
            self.gui.statusBar().showMessage(message, 10000)
        else:
            info_dialog(self.gui, NAME, message, show=True)

    def reject(self):
        if self.reading or self.rendering:
            self.stop.set()
            self.cancel.setEnabled(False)
            self.status.setText('Stopping…' if self.reading else 'Stopping after the current part…')
        elif not self.busy:
            super().reject()
