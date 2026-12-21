"""Run with an isolated CALIBRE_CONFIG_DIRECTORY and calibre-debug -e."""
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from calibre.db.legacy import LibraryDatabase
from calibre.ebooks.metadata.book.base import Metadata

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import delivery


class Delivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = db = LibraryDatabase(str(self.root / 'library')).new_api
        self.addCleanup(db.close)
        self.book = b = db.create_book_entry(Metadata('Paper', ['Author']))
        db.add_format(b, 'TXT', io.BytesIO(b'source'), run_hooks=False)
        self.source = SimpleNamespace(library=db.library_id, book_id=b, uuid=db.field_for('uuid', b),
                                      format='TXT', fingerprint=hashlib.sha256(b'source').hexdigest())
        self.faithful, self.study = self.root / 'first.m4b', self.root / 'second.m4b'
        self.faithful.write_bytes(b'faithful')
        self.study.write_bytes(b'study')
        self.html = '<p>π ≤ α</p>'

    def attach(self, **kwargs):
        return delivery.attach(self.db, self.source, **kwargs)

    def test_input_is_mandatory_and_rechecked_between_attachments(self):
        self.source.format = ''
        with self.assertRaises(delivery.NeedsReview):
            self.attach(faithful=self.faithful)
        self.source.format = 'TXT'
        original = self.db.add_format

        def replace_input(*args, **kwargs):
            result = original(*args, **kwargs)
            original(self.book, 'TXT', io.BytesIO(b'edited'), run_hooks=False)
            return result

        with patch.object(self.db, 'add_format', side_effect=replace_input), self.assertRaises(delivery.NeedsReview):
            self.attach(faithful=self.faithful, study=self.study, companion=self.html)
        self.assertEqual(self.db.format(self.book, 'TXT'), b'edited')
        self.assertEqual(set(delivery.outputs(self.db, self.book)), {'faithful'})
        self.assertEqual(self.db.format(self.book, 'M4B'), b'faithful')

    def test_partial_copy_is_never_registered_or_clobbered(self):
        path = self.attach(faithful=self.faithful)['faithful']
        self.faithful.write_bytes(b'new audio')

        def partial_copy(*args, **kwargs):
            path.write_bytes(b'new')
            raise OSError('disk full')

        with patch.object(self.db, 'add_format', side_effect=partial_copy), self.assertRaises(OSError):
            self.attach(faithful=self.faithful, repair={'faithful'})
        self.assertNotIn('faithful', delivery.repairable(self.db, self.source))
        with self.assertRaises(delivery.NeedsReview):
            self.attach(faithful=self.faithful, repair={'faithful'})
        self.assertEqual(path.read_bytes(), b'new')

    def test_loose_m4b_does_not_replace_missing_registered_file(self):
        path = self.attach(faithful=self.faithful)['faithful']
        loose = path.rename(path.with_name('My copy.m4b'))
        with self.assertRaises(delivery.NeedsReview):
            self.attach(faithful=self.study, repair={'faithful'})
        self.assertFalse(path.exists())
        self.assertEqual(loose.read_bytes(), b'faithful')

    def test_independent_outputs_and_no_duplicate_writes(self):
        db = self.db
        with patch.object(db, 'add_format', wraps=db.add_format) as add, \
                patch.object(db, 'add_extra_files', wraps=db.add_extra_files) as extra:
            self.assertEqual(set(self.attach(faithful=self.faithful)), {'faithful'})
            for _ in range(2):
                paths = self.attach(faithful=self.faithful, study=self.study, companion=self.html)
            self.assertEqual(add.call_count, 1)
            self.assertFalse(add.call_args.kwargs['replace'])
            self.assertEqual(extra.call_count, 2)
            self.assertTrue(all(not c.kwargs['replace'] for c in extra.call_args_list))
        self.assertEqual(paths['study'].name, 'study.m4b')
        self.assertEqual(paths['study'].read_bytes(), b'study')
        self.assertEqual(paths['companion'].read_bytes(), self.html.encode())
        self.assertEqual(db.format(self.book, 'M4B'), b'faithful')
        self.assertEqual(db.format(self.book, 'TXT'), b'source')
        db.set_field('title', {self.book: 'Changed'})
        self.assertEqual(delivery.outputs(db, self.book)['study'].read_bytes(), b'study')

    def test_unrelated_and_changed_files_are_not_owned(self):
        self.db.add_format(self.book, 'M4B', str(self.faithful), run_hooks=False)
        self.attach(faithful=self.faithful)  # matching bytes do not grant repair rights
        paths = self.attach(study=self.study, companion=self.html)
        paths['study'].write_bytes(b'other')
        for key in ('faithful', 'study'):
            with self.assertRaises(ValueError):
                self.attach(**{key: self.study if key == 'faithful' else self.faithful}, repair={key})
        self.assertEqual(paths['faithful'].read_bytes(), b'faithful')
        self.assertEqual(paths['study'].read_bytes(), b'other')
        self.assertEqual(paths['companion'].read_text('utf-8'), self.html)

    def test_identity_and_explicit_repair(self):
        paths = self.attach(faithful=self.faithful, study=self.study, companion=self.html)
        self.faithful.write_bytes(b'fixed')
        with self.assertRaises(ValueError):
            self.attach(faithful=self.faithful)
        self.source.fingerprint = 'other'
        with self.assertRaises(ValueError):
            self.attach(faithful=self.faithful, repair={'faithful'})
        self.source.fingerprint = hashlib.sha256(b'source').hexdigest()
        self.attach(faithful=self.faithful, companion='new', repair={'faithful', 'companion'})
        self.assertEqual(self.db.format(self.book, 'M4B'), b'fixed')
        self.assertEqual(paths['study'].read_bytes(), b'study')
        self.assertEqual(paths['companion'].read_bytes(), b'new')
        self.source.uuid = 'other'
        with self.assertRaises(ValueError):
            self.attach(study=self.faithful, repair={'study'})

    def test_interrupted_after_copy_before_receipt(self):
        db = self.db
        real = db.rename_extra_files

        def interrupted(*args, **kwargs):
            real(*args, **kwargs)
            raise OSError('interrupted')

        with patch.object(db, 'rename_extra_files', side_effect=interrupted), self.assertRaises(OSError):
            self.attach(faithful=self.faithful, study=self.study, companion=self.html)
        with patch.object(db, 'add_format', side_effect=AssertionError('duplicate')):
            paths = self.attach(faithful=self.faithful, study=self.study, companion=self.html)
        self.attach(study=self.faithful, repair={'study'})
        self.assertEqual(paths['study'].read_bytes(), b'faithful')

    def test_collision_and_cancelled_extra_copy(self):
        db = self.db
        db.add_extra_files(self.book, {delivery.EXTRAS['study']: io.BytesIO(b'other')}, replace=False)
        with self.assertRaises(ValueError):
            self.attach(study=self.study, repair={'study'})
        paths = self.attach(companion=self.html)
        self.assertEqual(delivery.repairable(db, self.source), {'companion'})
        with patch.object(db, 'rename_extra_files', return_value=set()), self.assertRaises(ValueError):
            self.attach(companion='new', repair={'companion'})
        self.assertEqual(paths['companion'].read_bytes(), self.html.encode())
        self.assertEqual(paths['study'].read_bytes(), b'other')
        self.assertEqual(len(db.list_extra_files(self.book)), 2)

    def test_interrupted_faithful_repair(self):
        self.attach(faithful=self.faithful)
        self.faithful.write_bytes(b'fixed')
        with patch.object(self.db, 'add_format', side_effect=OSError('interrupted')), self.assertRaises(OSError):
            self.attach(faithful=self.faithful, repair={'faithful'})
        self.attach(faithful=self.faithful, repair={'faithful'})
        self.assertEqual(self.db.format(self.book, 'M4B'), b'fixed')


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Delivery)
    if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
        raise SystemExit(1)
