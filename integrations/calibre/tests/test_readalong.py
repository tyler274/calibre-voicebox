"""Isolated CALIBRE_CONFIG_DIRECTORY, QT_QPA_PLATFORM=offscreen, calibre-debug -e."""
import io
import json
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from time import monotonic
from types import ModuleType, SimpleNamespace

from calibre.db.legacy import LibraryDatabase
from calibre.ebooks.metadata.book.base import Metadata
from qt.core import QApplication, QEvent, QEventLoop, QTimer

package = ModuleType('_readalong_test')
package.__path__ = [str(Path(__file__).resolve().parents[1])]
sys.modules[package.__name__] = package
from _readalong_test import audio, delivery, navigation, readalong as ra
from _readalong_test.document import Block
from _readalong_test.job import BlockTake


class ReadAlong(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        db = cls.db = LibraryDatabase(str(cls.root / 'library')).new_api
        cls.addClassCleanup(db.close)
        book = db.create_book_entry(Metadata('Example', ['Author']))
        db.add_format(book, 'TXT', io.BytesIO(b'First. Second. Third. Last.'), run_hooks=False)
        source, _ = ra.identify(db, book)
        cls.source = source
        cls.wav = cls.root / 'silence.wav'
        with wave.open(str(cls.wav), 'wb') as out:
            out.setparams((1, 2, 24000, 0, 'NONE', ''))
            out.writeframes(bytes(24000))
        a, b, c, d = [Block(key, 'paragraph', 'Page', text) for key, text in
                      zip('abcd', ('First.', 'Second.', 'Third.', 'Last.'))]
        first = BlockTake(a, 'First.', cls.wav, '')
        warning = BlockTake(b, 'Check source.', cls.wav, 'Review', ((c, 'Review'),))
        tracks = [('Chapter', [first, first, warning, BlockTake(d, 'Last.', cls.wav, '')])]
        f = navigation.assemble_edition(cls.root, source, tracks)
        s = navigation.assemble_edition(cls.root, source, tracks, study=True, commentary={'a': [cls.wav]})
        ra.save_edition(cls.root, source, 'faithful', tracks, f)
        ra.save_edition(cls.root, source, 'study', tracks, s, {'a': 'Study note.', 'b': 'Stale'})
        cls.files = delivery.attach(db, source, faithful=f.path, study=s.path)
        cls.timelines = ra.load(cls.root, source, cls.files)

    def test_boundaries_and_identity(self):
        s, f = self.timelines['study'], self.timelines['faithful']
        self.assertEqual(s.starts, [0, 1000, 1500, 2000])
        self.assertEqual(f.starts, [0, 1000, 1500])
        self.assertEqual([s.rows[s.index(ms)].kind for ms in [999, 1000, 1499, 1500]],
                         ['Source', 'Commentary', 'Commentary', 'Warning'])
        self.assertIn('Third.', s.rows[2].text)
        self.assertEqual(s.anchors['b'], s.anchors['c'])
        self.assertEqual(s.position(s.mark('study', 1123)), 1123)
        self.assertEqual(f.position(s.mark('study', 1123)), 0)
        self.assertEqual(f.position(s.mark('study', 2130)), 1500)
        self.assertEqual(s.approximate(1), 2000)
        self.assertIsNone(ra.viewer_fraction(self.db, self.source.book_id, 'TXT'))
        wrong = dict(self.files, faithful=self.files['study'])
        self.assertEqual(set(ra.load(self.root, self.source, wrong)), {'study'})
        other = SimpleNamespace(**dict(vars(self.source), uuid='different'))
        with self.assertRaisesRegex(ValueError, 'No matching'):
            ra.load(self.root, other, self.files)

    def test_fiction(self):
        tracks = [('One', [self.wav, self.wav]), ('Two', [self.wav])]
        path = audio.assemble(self.root, self.source, tracks, None, name='fiction.m4b')
        named = [('One', [('A', self.wav), ('B', self.wav)]), ('Two', [('C', self.wav)])]
        timeline = ra.save_fiction(self.root, self.source, path, named)
        self.assertEqual(timeline.starts, [0, 500, 1000])
        named[0][1].pop()
        with self.assertRaisesRegex(ValueError, 'durations'):
            ra.save_fiction(self.root, self.source, path, named)

    def wait(self, predicate, dialog):
        deadline = monotonic() + 5
        while not predicate() and monotonic() < deadline:
            loop = QEventLoop()
            QTimer.singleShot(20, loop.quit)
            loop.exec()
        self.assertTrue(predicate(), dialog.status.text())

    def test_one_time_studio_pairing(self):
        from PyQt6.QtWebSockets import QWebSocket
        from qt.core import QUrl
        dialog = ra.reader_dialog(None, 'Example', self.timelines, self.root / 'paired.json', None, None)
        dialog.studio_book = self.root, self.source
        dialog.output.setMuted(True)
        self.addCleanup(dialog.reject)
        dialog.show()
        self.wait(lambda: dialog.ready, dialog)
        dialog.perform.click()
        self.assertIsNotNone(dialog.studio, dialog.pairing.text())
        session = dialog.studio
        port, secret = session.code.split(':')
        self.assertEqual(session.server.serverAddress().toString(), '127.0.0.1')
        url = QUrl(f'ws://127.0.0.1:{port}/')
        bad = QWebSocket('https://example.org')
        errors = []
        bad.errorOccurred.connect(errors.append)
        bad.open(url)
        self.wait(lambda: errors, dialog)
        self.assertIsNone(session.peer)
        wrong = QWebSocket('https://dabney.moe')
        wrong.connected.connect(lambda: wrong.sendTextMessage('invalid'))
        wrong.disconnected.connect(lambda: errors.append('rejected'))
        wrong.open(url)
        self.wait(lambda: 'rejected' in errors, dialog)
        self.assertIsNone(session.peer)
        peer = QWebSocket('https://dabney.moe')
        messages = []
        peer.textMessageReceived.connect(lambda text: messages.append(json.loads(text)))
        peer.connected.connect(lambda: peer.sendTextMessage(secret))
        peer.open(url)
        self.wait(lambda: len(messages) >= 2, dialog)
        self.assertFalse(session.server.isListening())
        self.assertEqual(messages[0]['digest'], self.timelines['faithful'].digest)
        self.assertFalse(messages[1]['playing'])
        dialog.seek(1250)
        self.wait(lambda: messages[-1].get('ms') == 1250, dialog)
        dialog.editions.setCurrentIndex(1)
        self.wait(lambda: dialog.ready and messages[-1].get('edition') == 'study', dialog)
        self.assertEqual(messages[-1]['digest'], self.timelines['study'].digest)
        dialog.play.click()
        self.wait(lambda: messages[-1].get('playing'), dialog)
        dialog.play.click()
        self.wait(lambda: messages[-1].get('playing') is False, dialog)
        seq = [m['seq'] for m in messages if m['type'] == 'position']
        self.assertEqual(seq, sorted(set(seq)))
        for private in ['First.', 'Chapter', 'Study note.', 'Author', str(self.root), secret]:
            self.assertNotIn(private, json.dumps(messages))
        peer.close()
        self.wait(lambda: dialog.studio is None, dialog)
        self.assertTrue(dialog.ready)
        dialog.perform.click()
        self.assertNotEqual(dialog.studio.code, session.code)
        dialog.studio.expires = 0
        self.wait(lambda: dialog.studio is None, dialog)
        self.doCleanups()
        dialog.deleteLater()
        self.app.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)

    def test_player(self):
        progress = self.root / 'progress.json'
        calls = []

        def dispose(dialog):
            # Unlike Calibre's GUI, this test has no running outer event loop to
            # dispatch deleteLater() before the temporary library is removed.
            if dialog.isVisible():
                dialog.reject()
            dialog.deleteLater()
            self.app.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)

        def create():
            dialog = ra.reader_dialog(None, 'Example', self.timelines, progress, calls.append, lambda: 1,
                                      calls.append)
            dialog.output.setMuted(True)
            self.addCleanup(dispose, dialog)
            dialog.show()
            self.wait(lambda: dialog.ready, dialog)
            return dialog

        d = create()
        d.editions.setCurrentIndex(1)
        self.wait(lambda: d.ready, d)
        d.seek(850)
        d.play.click()
        self.wait(lambda: d.list.currentRow() == 1, d)
        d.play.click()
        self.assertEqual(d.text.toPlainText(), 'Study note.')
        d.viewer()
        self.assertEqual(calls, ['First.'])
        d.list.setCurrentRow(2)
        self.assertEqual(d.player.position(), 1500)
        d.text.selectAll()
        d.lookup.click()
        self.assertIn('Second.', calls[-1])
        d.resume_viewer()
        self.assertEqual(d.player.position(), 2000)
        d.seek(2123)
        d.reject()
        self.assertEqual(json.loads(progress.read_text())['ms'], 2123)
        d = create()
        self.assertEqual(d.name, 'study')
        self.assertEqual(d.player.position(), 2123)
        d.editions.setCurrentIndex(0)
        self.wait(lambda: d.ready, d)
        self.assertEqual(d.player.position(), 1623)
        self.assertEqual(d.text.toPlainText(), 'Last.')
        d.reject()


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ReadAlong)
    if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
        raise SystemExit(1)
