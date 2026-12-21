"""Call show_fictionary(parent, db.new_api, book_id, selected_text) on the GUI thread.

Returns a modeless dialog. Reuse dialog.lookup(text) for new selections in
that book. No audio, book text or dictionary data is sent to the network.
"""
from qt.core import (
    QCheckBox, QComboBox, QDesktopServices, QDialog, QFileDialog, QFormLayout,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QMessageBox,
    QPlainTextEdit, QPushButton, QThread, Qt, QUrl, QVBoxLayout,
)

from .fictionary import CATALOG, Store


class _Import(QThread):
    error = ''

    def __init__(self, dialog, path, label, shared):
        # Keep the worker alive even if the host reader closes mid-import.
        from qt.core import QApplication
        app = QApplication.instance()
        super().__init__(app)
        app.aboutToQuit.connect(self.wait)
        self.store = dialog.store
        self.args = path, label, shared

    def run(self):
        try:
            self.sid = self.store.import_file(*self.args)
        except Exception as error:
            self.error = str(error) or 'Could not import dictionary.'


class FictionaryDialog(QDialog):
    def __init__(self, parent, store, title):
        super().__init__(parent)
        self.store = store
        self.setWindowTitle('Fictionary — ' + title)
        self.resize(660, 580)
        layout = QVBoxLayout(self)
        note = QLabel('Check “Spoilers for” in the official catalog before enabling one snapshot. '
                      'Version numbers are not book numbers. There is no chapter filtering.')
        note.setWordWrap(True)
        layout.addWidget(note)

        def button(row, text, callback):
            control = QPushButton(text)
            control.setAutoDefault(False)
            control.clicked.connect(callback)
            row.addWidget(control)
            return control

        top = QHBoxLayout()
        layout.addLayout(top)
        button(top, '&Official catalog…', lambda: QDesktopServices.openUrl(QUrl(CATALOG)))
        self.add = button(top, '&Import…', self._import)
        self.share = QCheckBox('Share import with &series: ' + (store.series or 'none').replace('&', '&&'))
        self.share.setEnabled(bool(store.series))
        top.addWidget(self.share)
        form = QFormLayout()
        layout.addLayout(form)
        self.combo = QComboBox()
        form.addRow('S&napshot:', self.combo)
        controls = QHBoxLayout()
        layout.addLayout(controls)
        button(controls, '&Use for this book', self._activate)
        button(controls, '&Disable for this book', self._disable)
        button(controls, '&Remove snapshot…', self._remove)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        search = QHBoxLayout()
        layout.addLayout(search)
        self.query = QLineEdit()
        self.query.setAccessibleName('Dictionary term or prefix')
        self.query.setPlaceholderText('Term or prefix — press Enter to search')
        self.query.returnPressed.connect(self._search)
        search.addWidget(self.query)
        button(search, '&Search', self._search)
        self.list = QListWidget()
        self.list.setAccessibleName('Matching terms')
        self.list.currentRowChanged.connect(self._display)
        layout.addWidget(self.list)
        self.body = QPlainTextEdit()
        self.body.setReadOnly(True)
        self.body.setAccessibleName('Definition')
        layout.addWidget(self.body, 2)
        button(layout, '&Close', self.close)
        self._refresh()

    def _refresh(self, selected=None):
        self.combo.clear()
        self.status.setText('Disabled for this book. Select and enable a snapshot to look up terms.')
        active = None
        for sid, label, series, count, enabled in self.store.versions():
            self.combo.addItem(f'{label} — {series or "this book"} ({count:,} entries) [#{sid}]', sid)
            if enabled:
                active = sid
                self.status.setText(f'Active for this book: {label} [#{sid}]')
        if selected or active:
            self.combo.setCurrentIndex(self.combo.findData(selected or active))
        self._search()

    def _import(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Import one licensed Fictionary', '',
                                              'Dictionaries (*.zip *.ifo *.mobi *.prc *.azw);;All files (*)')
        if not path:
            return
        label, ok = QInputDialog.getText(self, 'Identify snapshot',
            'Enter version and “Spoilers for” coverage from the catalog.\nThe import will not enable it automatically.')
        if not ok or not label.strip():
            return
        self.add.setEnabled(False)
        self.add.setText('Importing…')
        self.worker = _Import(self, path, label, self.share.isChecked())
        self.worker.finished.connect(self._imported)
        self.worker.finished.connect(self.worker.deleteLater)
        self.worker.start()

    def _imported(self):
        self.add.setEnabled(True)
        self.add.setText('&Import…')
        if self.worker.error:
            self._message('Import failed', self.worker.error)
        else:
            self._refresh(self.worker.sid)
            self.combo.setFocus()

    def _message(self, title, text, confirm=False):
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        if confirm:
            box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _activate(self):
        sid = self.combo.currentData()
        if sid and self._message('Confirm spoiler coverage', self.combo.currentText() +
                '\nHave you checked that all covered material is safe for you? This enables the entire snapshot.', True):
            try:
                self.store.activate(sid)
            except ValueError as error:
                self._message('Snapshot unavailable', str(error))
            self._refresh()

    def _disable(self):
        self.store.activate(None)
        self._refresh()

    def _remove(self):
        sid = self.combo.currentData()
        if sid and self._message('Remove local index?', self.combo.currentText() +
                '\nRemove this snapshot for every book using it? The original file is not deleted.', True):
            self.store.remove(sid)
            self._refresh()

    def _search(self):
        self.list.clear()
        self.results = self.store.search(self.query.text())
        self.list.addItems([word for word, _ in self.results])
        self.list.setCurrentRow(0)
        if not self.results:
            self.body.setPlainText('No matches in the active snapshot.' if self.query.text() else '')

    def _display(self, row):
        self.body.setPlainText(self.results[row][1] if row >= 0 else '')

    def lookup(self, text):
        self.query.setText(text)
        self._refresh()
        self.show()
        self.raise_()
        self.query.selectAll()
        self.query.setFocus()


def show_fictionary(parent, db, book_id, term=''):
    dialog = FictionaryDialog(parent, Store.for_book(db, book_id), db.field_for('title', book_id) or 'Book')
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.lookup(term)
    return dialog
