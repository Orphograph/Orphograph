"""Receipt scans borrow the directory descriptor owned by the verifier."""
import errno
import json
import os
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import engine


class TestReceiptScanOwnership(unittest.TestCase):
    def check_scan(self, lookup, scan_error):
        directory = Path(__file__).resolve().parent
        dir_flags = os.O_RDONLY | os.O_DIRECTORY
        root_fd = os.open(directory, dir_flags)
        receipt_fd = os.open(directory, dir_flags)
        seen = []

        @contextmanager
        def scan(fd):
            self.assertEqual(fd, receipt_fd)
            os.fstat(fd)
            seen.append(fd)
            if scan_error:
                raise OSError(errno.EIO, "fixture scan failure")
            yield iter(())
            os.fstat(fd)

        def dup_unused(_):
            self.fail("receipt scan must borrow its owner's descriptor")

        def metadata(fd, path, *_):
            self.assertEqual((fd, path), (receipt_fd, "receipt.json"))
            return json.dumps({"hash_hex": "a" * 64, "created_at": "2026-01-01T00:00:00Z"}).encode()

        try:
            with patch.multiple(
                engine,
                os=SimpleNamespace(scandir=scan, close=os.close, dup=dup_unused),
                _open_receipt_root=lambda: root_fd,
                _open_contained_dir=lambda fd, rid: receipt_fd,
                _contained_receipt_dir=lambda rid: (root_fd, receipt_fd),
                _read_regular_at=metadata,
                _read_contained_file=metadata,
            ):
                if scan_error:
                    with self.assertRaisesRegex(OSError, "fixture scan failure"):
                        lookup("fd_fixture")
                else:
                    result = lookup("fd_fixture")
                    self.assertIs(result["found"], True)
                    self.assertEqual(result["calendars_ok"], 0)
            self.assertEqual(seen, [receipt_fd])
            for fd in (root_fd, receipt_fd):
                with self.assertRaises(OSError) as err:
                    os.fstat(fd)
                self.assertEqual(err.exception.errno, errno.EBADF)
        finally:
            for fd in (root_fd, receipt_fd):
                try:
                    os.close(fd)
                except OSError as err:
                    if err.errno != errno.EBADF:
                        raise

    def test_verify_success(self):
        self.check_scan(engine.verify_receipt, False)

    def test_verify_scan_error(self):
        self.check_scan(engine.verify_receipt, True)

    def test_bounded_verify_success(self):
        self.check_scan(engine.verify_bounded_public_receipt, False)

    def test_bounded_verify_scan_error(self):
        self.check_scan(engine.verify_bounded_public_receipt, True)
