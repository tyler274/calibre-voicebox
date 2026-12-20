from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from calibre.constants import cache_dir
from calibre.gui2 import Dispatcher, error_dialog, info_dialog
from calibre.gui2.actions import InterfaceAction
from calibre.gui2.threaded_jobs import ThreadedJob
from calibre.utils.config import JSONConfig
from qt.core import (
    QComboBox, QDesktopServices, QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPlainTextEdit, QPushButton, QSplitter, Qt, QUrl, QVBoxLayout,
)

from .audio import profiles, speech
from .book import page_numbers, prepare
from .job import BookJob, Narrator


NAME = 'Send to Voicebox'


class SendToVoicebox(InterfaceAction):
    name = NAME
    action_spec = (NAME, None, 'Create a chaptered M4B audiobook', None)
    action_type = 'current'

    def genesis(self):
        icon = get_icons('aha.png', plugin_name=NAME)
        self.qaction.setIcon(icon)
        self.menuless_qaction.setIcon(icon)
        self.qaction.triggered.connect(self.open_review)
        self.review = None

    def open_review(self):
        if self.review and self.review.isVisible():
            self.review.raise_()
            self.review.activateWindow()
            return
        ids = self.gui.library_view.get_selected_ids()
        if len(ids) != 1 or self.gui.current_view() != self.gui.library_view:
            error_dialog(self.gui, NAME, 'Select one book in the library.', show=True)
            return
        self.review = Review(self.gui, ids[0])
        self.review.show()


class Review(QDialog):
    def __init__(self, gui, book_id):
        super().__init__(gui)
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
        layout.addWidget(QLabel('Uncheck sections to skip them. Select text to preview a passage.'))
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
        for button in (self.preview, self.start, self.cancel):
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
        self.submit('Reading book…', lambda: (prepare(db, book_id, progress, self.stop, self.notices), profiles()),
                    self.populate)

    def submit(self, label, work, done, rendering=False):
        self.busy = True
        self.rendering = rendering
        self.status.setText(label)
        self.cancel.setText('Stop reading' if self.reading else 'Stop after current part' if rendering else 'Close')
        self.cancel.setEnabled(rendering or self.reading)
        for widget in (self.voice, self.list, self.preview, self.start):
            widget.setEnabled(False)

        def finished(job):
            self.busy = self.rendering = self.reading = False
            self.cancel.setText('Close')
            self.cancel.setEnabled(True)
            for widget in (self.voice, self.list, self.preview, self.start):
                widget.setEnabled(self.voice.count() > 0)
            self.status.clear()
            if job.failed:
                self.status.setText(str(job.exception))
            else:
                done(job.result)

        job = ThreadedJob('voicebox', f'{NAME}: {label}', lambda **kwargs: work(), [], {},
                          Dispatcher(finished), killable=False)
        self.gui.job_manager.run_threaded_job(job)

    def populate(self, result):
        (self.source, self.chapters, missing, self.cover), voices = result
        self.setWindowTitle(f'{NAME} — {self.source.title}')
        if missing:
            self.notices.append(f'No readable text on pages {page_numbers(missing)}. These pages will be skipped.')
        self.warning.setText('\n'.join(self.notices))
        for chapter in self.chapters:
            item = QListWidgetItem(chapter.title, self.list)
            item.setCheckState(Qt.CheckState.Checked)
        self.list.currentRowChanged.connect(lambda i: self.text.setPlainText(self.chapters[i].text))
        self.list.setCurrentRow(0)
        self.list.setEnabled(True)
        for profile in voices:
            engine = profile.get('default_engine') or profile.get('preset_engine') or 'tts-1'
            size = profile.get('default_model_size') or ''
            narrator = Narrator(profile['id'], engine, profile['updated_at'], size)
            self.voice.addItem(f"{profile['name']} · {engine} {size}".strip(), narrator)
            if narrator.profile == self.prefs.get('profile'):
                self.voice.setCurrentIndex(self.voice.count() - 1)
        if self.voice.count():
            for widget in (self.voice, self.preview, self.start):
                widget.setEnabled(True)
        else:
            self.status.setText('Create a narrator profile in Voicebox, then reopen this book.')

    def play(self):
        narrator = self.voice.currentData()
        text = self.text.textCursor().selectedText().replace('\u2029', '\n').strip() or self.text.toPlainText()
        path = Path(self.temp.name) / 'preview.wav'

        def listen(_):
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                self.status.setText(f'Open preview in your audio player: {path}')

        self.submit('Generating preview…', lambda: speech(narrator, text[:400], path), listen)

    def render(self):
        selected = tuple(ch for i, ch in enumerate(self.chapters)
                         if self.list.item(i).checkState() == Qt.CheckState.Checked)
        if not selected:
            self.status.setText('Select at least one chapter.')
            return
        job = BookJob(self.source, self.voice.currentData(), selected)
        self.prefs['profile'] = job.narrator.profile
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
            self.accept()
            info_dialog(self.gui, NAME, 'M4B attached to the original book.', show=True)

        self.submit('Rendering audiobook…', lambda: job.render(root, self.cover, self.stop, progress),
                    attach, rendering=True)

    def reject(self):
        if self.reading or self.rendering:
            self.stop.set()
            self.cancel.setEnabled(False)
            self.status.setText('Stopping…' if self.reading else 'Stopping after the current part…')
        elif not self.busy:
            super().reject()
