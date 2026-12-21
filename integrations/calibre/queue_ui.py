"""One Calibre job at a time. All widget and scheduling operations stay on the GUI thread."""
from collections import Counter
from threading import Event
from time import localtime, strftime

from calibre.gui2 import Dispatcher, error_dialog
from calibre.gui2.threaded_jobs import ThreadedJob
from calibre.utils.config import JSONConfig
from qt.core import (QAbstractItemView, QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
                     QTableWidget, QTableWidgetItem, QTimer, QVBoxLayout)

from .queue_store import Queue


TITLE = 'Audiobook queue'


class Controller:
    def __init__(self, action, root):
        self.action, self.gui, self.root = action, action.gui, root
        self.db = self.store = self.active = self.dialog = None
        self.timer = QTimer(action)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.tick)

    def detach(self):
        self.timer.stop()
        if self.dialog:
            self.dialog.close()
            self.dialog.deleteLater()
            self.dialog = None
        if self.active:
            store, key, stop = self.active
            stop.set()
            if store.runs[key].state == 'running':
                # A crash also leaves 'running' recoverable. Never overwrite an explicit pause/cancel.
                try:
                    store.update(key, state='ready', issues='Interrupted. Checking saved work on return.')
                except (OSError, InterruptedError):
                    pass
        self.db = self.store = None

    def bind(self, db):
        if self.db is db:
            return
        self.detach()
        try:
            self.store = Queue(self.root, db.library_id)
        except Exception as exc:
            error_dialog(self.gui, TITLE, f'Cannot restore this library’s queue: {exc}', show=True)
            return
        self.db = db
        self.tick()

    def show(self, add=False):
        self.bind(self.gui.current_db.new_api)
        if not self.store:
            return
        if add:
            try:
                ids = self.gui.library_view.get_selected_ids()
                if self.gui.current_view() != self.gui.library_view or not ids:
                    raise ValueError('Select one or more books in the library.')
                prefs = JSONConfig('plugins/voicebox')
                self.store.enqueue(self.db, ids, prefs.get('profile'), prefs.get('directed', False))
            except Exception as exc:
                return error_dialog(self.gui, TITLE, str(exc), show=True)
        if not self.dialog:
            self.dialog = QueueDialog(self)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
        self.tick()

    def control(self, key, state):
        try:
            self.store.control(key, state)
            if self.active and self.active[:2] == (self.store, key) and state in ('paused', 'cancelled'):
                self.active[2].set()
            self.tick()
        except Exception as exc:
            error_dialog(self.gui, TITLE, str(exc), show=True)

    def tick(self):
        store, db = self.store, self.db
        if not store or self.gui.current_db.new_api is not db:
            return
        if self.dialog and self.dialog.isVisible():
            self.dialog.refresh()
        if not any(r.state in ('ready', 'running') or r.retry_at for r in store.runs.values()):
            self.timer.stop()
            return
        if not self.timer.isActive():
            self.timer.start()
        review = self.action.review
        if self.active or (review and (review.busy or review.isVisible())):
            return
        try:
            run = store.claim()
            if not run:
                return
            stop = Event()
            self.active = store, run.id, stop

            def work(**kwargs):
                store.work(db, run.id, stop)

            def done(worker):
                self.active = None
                if self.store is store and self.gui.current_db.new_api is db:
                    if store.runs[run.id].state == 'running':
                        try:
                            store.update(run.id, state='paused', issues=str(worker.exception or 'Stopped. Resume to retry.'))
                        except OSError as exc:
                            self.timer.stop()
                            return error_dialog(self.gui, TITLE, f'Cannot save queue progress: {exc}', show=True)
                    self.gui.library_view.model().refresh_ids([run.book_id])
                self.tick()

            worker = ThreadedJob('voicebox', f'{TITLE}: {run.title}', work, [], {}, Dispatcher(done),
                                 max_concurrent_count=1, killable=False)
            self.gui.job_manager.run_threaded_job(worker)
            if self.dialog and self.dialog.isVisible():
                self.dialog.refresh()
        except Exception as exc:
            self.timer.stop()
            if self.active:
                self.active[2].set()
                self.active = None
                try:
                    store.update(run.id, state='paused', issues=str(exc))
                except OSError:
                    pass
            error_dialog(self.gui, TITLE, str(exc), show=True)


class QueueDialog(QDialog):
    def __init__(self, controller):
        super().__init__(controller.gui)
        self.controller = controller
        self.setWindowTitle(TITLE)
        self.resize(780, 430)
        layout = QVBoxLayout(self)
        self.summary = QLabel()
        layout.addWidget(self.summary)
        self.table = QTableWidget(0, 3)
        self.table.setAccessibleName('Queued audiobooks')
        self.table.setHorizontalHeaderLabels(['Book', 'Status', 'Checkpoint'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.setColumnWidth(0, 230)
        self.table.setColumnWidth(1, 160)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setAccessibleName('Selected book settings, issues and remaining work')
        self.details.setMaximumHeight(120)
        layout.addWidget(self.details)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        self.actions = {}
        for label, state in [('&Pause', 'paused'), ('&Resume / retry', 'ready'), ('&Cancel book', 'cancelled')]:
            button = self.actions[state] = QPushButton(label)
            button.setAutoDefault(False)
            button.clicked.connect(lambda checked=False, s=state: controller.control(self.selected().id, s))
            buttons.addWidget(button)
        close = QPushButton('C&lose')
        close.clicked.connect(self.close)
        buttons.addWidget(close)
        self.rows = []
        self.table.currentCellChanged.connect(self.describe)
        self.refresh()

    def selected(self):
        i = self.table.currentRow()
        return self.rows[i] if 0 <= i < len(self.rows) else None

    def refresh(self):
        runs = list(self.controller.store.runs.values())
        if runs and self.rows == runs:
            return
        self.rows = runs
        counts = Counter(r.state for r in runs)
        self.summary.setText(' · '.join(f'{n} {state}' for state, n in counts.items()) or 'No queued books.')
        self.table.setRowCount(len(runs))
        for row, r in enumerate(runs):
            for col, value in enumerate((r.title, r.state.capitalize(), r.checkpoint)):
                self.table.setItem(row, col, QTableWidgetItem(value))
        if runs and not self.selected():
            self.table.setCurrentCell(0, 0)
        self.describe()

    def describe(self):
        r = self.selected()
        active = bool(r and r.state not in ('complete', 'cancelled'))
        self.actions['paused'].setEnabled(active and r.state != 'paused')
        self.actions['ready'].setEnabled(active and r.state not in ('ready', 'running'))
        self.actions['cancelled'].setEnabled(active)
        if not r:
            self.details.clear()
            return
        voice = r.voices.get(r.profile, {})
        revision = voice.get('revision', 'checking revision')
        mode = 'Technical' if 'study' in r.editions else 'Directed' if r.directed else 'Plain'
        lines = [f'{mode} · {r.profile} ({revision}) · {len(r.selected) or "All"} chapters · transcript required']
        if r.receipts:
            lines.append('Attached: ' + ', '.join(r.receipts))
        if r.retry_at:
            lines.append('Next retry: ' + strftime('%H:%M:%S', localtime(r.retry_at)))
        if r.issues:
            lines.append(r.issues)
        lines.append('Close this window to keep working. Leave Calibre open and close Review to run the queue.')
        self.details.setPlainText('\n'.join(lines))
