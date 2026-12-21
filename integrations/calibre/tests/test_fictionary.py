"""QT_QPA_PLATFORM=offscreen CALIBRE_CONFIG_DIRECTORY=$(mktemp -d) calibre-debug -e tests/test_fictionary.py"""
import gzip
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import ModuleType

package = ModuleType('_fictionary_test')
package.__path__ = [str(Path(__file__).resolve().parents[1])]
sys.modules[package.__name__] = package
from _fictionary_test.fictionary import InvalidDictionary, Store


def star(folder, packed=True, wide=False, text='Keeper of the <i>gate</i>'):
    words = [('Ali', '<p>Exact</p>'), ('Ali O’Rin', f'<script>bad()</script><p>{text}</p><img src="https://invalid/">'),
             ('Ali-Straße', 'Other'), ('Café', 'A place')]
    idx = data = b''
    for word, desc in words:
        raw = desc.encode() if packed else b'h' + desc.encode() + b'\0'
        idx += word.encode() + b'\0' + struct.pack('>QI' if wide else '>II', len(data), len(raw))
        data += raw
    info = ("StarDict's dict ifo file\nversion=3.0.0\nbookname=Test\nwordcount=4\nsynwordcount=1\n"
            f'idxfilesize={len(idx)}\nidxoffsetbits={64 if wide else 32}\n')
    if packed:
        info += 'sametypesequence=h\n'
    files = {'demo.ifo': info.encode(), 'demo.syn': b'The Gate-Keeper\0' + struct.pack('>I', 1),
             'demo.idx.gz' if packed else 'demo.idx': gzip.compress(idx) if packed else idx,
             'demo.dict.dz' if packed else 'demo.dict': gzip.compress(data) if packed else data}
    if packed:
        with zipfile.ZipFile(folder / 'demo.zip', 'w') as archive:
            for name, value in files.items():
                archive.writestr('nested/' + name, value)
            archive.writestr('../../escape', b'ignored')
        return folder / 'demo.zip'
    for name, value in files.items():
        (folder / name).write_bytes(value)
    return folder / 'demo.ifo'


def mobi(folder, encrypted=False, indexed=True):
    # A Palm database with real Calibre-built INDX/TAGX records and PalmDOC text.
    from calibre.ebooks.mobi.writer8.index import EndTagTable, Index
    from calibre.ebooks.compression.palmdoc import compress_doc
    page = '<html>é'.encode()
    body = b'<p>First <b>definition</b></p>'
    text = page + body + b'<p>Second</p>'
    tag = type(EndTagTable)

    class OrthIndex(Index):
        tag_types = (tag('offset', 1, 1, 1, 0), tag('size', 2, 1, 2, 0), EndTagTable)

    index = OrthIndex()
    index.entries = [('Aster', {'offset': len(page), 'size': len(body)}),
                     ('Aster', {'offset': len(page) + len(body), 'size': 13}),
                     ('Nick', {'offset': len(page), 'size': len(body)}),
                     ('Two', {'offset': len(page) + len(body), 'size': 13})]
    header = bytearray(300)
    struct.pack_into('>HHIHHHH', header, 0, 2, 0, len(text), 1, 4096, int(encrypted), 0)
    struct.pack_into('>4sIIIIII', header, 16, b'MOBI', 232, 2, 65001, 42, 6, 2 if indexed else 0xffffffff)
    struct.pack_into('>I', header, 104, 6)
    records = [header, compress_doc(text), *index()]
    palm = bytearray(78 + 8 * len(records) + 2)
    palm[60:68] = b'BOOKMOBI'
    struct.pack_into('>H', palm, 76, len(records))
    for i, record in enumerate(records):
        struct.pack_into('>II', palm, 78 + 8 * i, len(palm), i)
        palm.extend(record)
    path = folder / 'test.mobi'
    path.write_bytes(palm)
    return path


class Fictionary(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root, 'library', 'book', 'series')

    def test_zip_lookup_and_aliases(self):
        sid = self.store.import_file(star(self.root), 'through book 1')
        self.assertFalse(self.store.lookup('Ali'))
        self.store.activate(sid)
        self.assertEqual(self.store.lookup('Ali')[0], ('Ali', 'Exact'))
        self.assertEqual(len(self.store.lookup('Ali')), 3)
        for term in ("“ALI O'RIN!”", 'the gate—keeper', 'Keeper', 'OʼRin'):
            self.assertEqual(self.store.lookup(term), [('Ali O’Rin', 'Keeper of the gate')])
        self.assertEqual(self.store.lookup('Cafe\u0301'), [('Café', 'A place')])
        self.assertEqual(self.store.lookup('ALI strasse'), [('Ali-Straße', 'Other')])
        self.assertFalse(self.store.lookup('Al'))
        self.assertEqual(len(self.store.search('al')), 3)
        self.assertFalse(self.store.search('%'))

    def test_assignments_and_persistence(self):
        one = self.store.import_file(star(self.root, False, True), 'first')
        self.store.activate(one)
        two = self.store.import_file(star(self.root, text='SPOILER'), 'second', series=True)
        other = Store(self.root, 'library', 'other', 'series')
        self.assertFalse(other.lookup('keeper'))
        with self.assertRaises(ValueError):
            other.activate(one)
        other.activate(two)
        self.assertEqual(other.lookup('keeper')[0][1], 'SPOILER')
        self.assertFalse(Store(self.root, 'different', 'book', 'series').versions())
        self.assertFalse(Store(self.root, 'library', 'other', 'elsewhere').lookup('keeper'))
        again = Store(self.root, 'library', 'book', 'series')
        self.assertEqual(again.lookup('keeper')[0][1], 'Keeper of the gate')
        again.activate(None)
        self.assertFalse(self.store.lookup('keeper'))
        self.store.remove(two)
        self.assertFalse(other.lookup('keeper'))

    def test_real_calibre_compressed_mobi(self):
        self.store.activate(self.store.import_file(mobi(self.root), 'test'))
        self.assertEqual(self.store.lookup('Nick'), [('Aster', 'First definition')])
        self.assertEqual(self.store.lookup('Two'), [('Aster', 'Second')])
        self.assertEqual(len(self.store.lookup('Aster')), 2)
        with self.assertRaisesRegex(InvalidDictionary, 'Encrypted'):
            self.store.import_file(mobi(self.root, True), 'protected')
        with self.assertRaisesRegex(InvalidDictionary, 'index'):
            self.store.import_file(mobi(self.root, indexed=False), 'ebook')
        self.assertEqual(len(self.store.versions()), 1)

    def test_bad_formats_and_atomic_rollback(self):
        path = star(self.root, False)
        (self.root / 'demo.dict').write_bytes((self.root / 'demo.dict').read_bytes()[:-2] + b'\xff\0')
        for invalid in (path, 'book.epub', 'bad.zip'):
            with self.assertRaises(InvalidDictionary):
                self.store.import_file(invalid, 'bad')
        self.assertFalse(self.store.versions())

    def test_background_import(self):
        from qt.core import QApplication
        from _fictionary_test.fictionary_ui import FictionaryDialog, _Import
        app = QApplication.instance() or QApplication([])
        dialog = FictionaryDialog(None, self.store, 'Test')
        dialog.worker = _Import(dialog, star(self.root), 'safe', False)
        dialog.worker.finished.connect(dialog._imported)
        dialog.worker.start()
        self.assertTrue(dialog.worker.wait(5000))
        self.assertFalse(dialog.worker.error)
        app.processEvents()
        self.assertEqual(dialog.combo.count(), 1)
        self.assertFalse(self.store.lookup('Ali'))
        dialog.close()

    def test_modeless_plain_text(self):
        from qt.core import QApplication
        from _fictionary_test.fictionary_ui import FictionaryDialog
        app = QApplication.instance() or QApplication([])
        self.store.activate(self.store.import_file(star(self.root, text='&lt;b&gt;literal&lt;/b&gt;'), 'snapshot'))
        dialog = FictionaryDialog(None, self.store, 'Test')
        dialog.lookup('Gate')
        app.processEvents()
        self.assertEqual(dialog.body.toPlainText(), '<b>literal</b>')
        dialog._disable()
        self.assertFalse(dialog.results)
        dialog.close()


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Fictionary)
    if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
        raise SystemExit(1)
