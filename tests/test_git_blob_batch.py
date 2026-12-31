"""Pinned Git blob batches must not accept ambiguous or displaced bytes."""

import unittest
from unittest.mock import Mock, call

from project_controller.git_blob_batch import (
    SourceUnavailable,
    confirm_blob_batch,
    read_blob_batch,
)

A, B, C = ("a" * 40, "b" * 40, "c" * 40)


def header(oid, kind="blob", size=3):
    return f"{oid} {kind} {size}\n".encode()


class GitBlobBatchTests(unittest.TestCase):
    def test_sizes_are_checked_before_read_and_missing_does_not_shift_results(self):
        sizes = header(A) + f"{B} missing\n".encode() + header(C, size=6)
        read = Mock(side_effect=[sizes, header(A) + b"x\ny\n"])
        self.assertEqual(read_blob_batch((A, B, C, A), 5, read), {A: b"x\ny", B: None, C: None})
        self.assertEqual([x.args[0] for x in read.call_args_list], [("--batch-check",), ("--batch",)])
        self.assertEqual(read.call_args_list[1].args[2], f"{A}\n".encode())
        self.assertLess(read.call_args_list[1].args[1], 120)

    def test_blob_disappearing_after_metadata_keeps_other_slots(self):
        metadata = header(A) + header(B) + header(C)
        data = header(A) + b"one\n" + f"{B} missing\n".encode() + header(C) + b"\x00\n\xff\n"
        self.assertEqual(read_blob_batch((A, B, C), 3, Mock(side_effect=[metadata, data])),
                         {A: b"one", B: None, C: b"\x00\n\xff"})

    def test_changed_type_wrong_oid_bad_size_and_partial_output_are_not_accepted(self):
        metadata = header(A) + header(B)
        good = header(A) + b"aaa\n" + header(B) + b"bbb\n"
        wrong = [
            (header(B) + header(A), good),
            (header(A, size="-1") + header(B), good),
            (metadata, header(B) + b"aaa\n" + header(A) + b"bbb\n"),
            (metadata, header(A, kind="tree") + b"aaa\n" + header(B) + b"bbb\n"),
            (metadata, header(A, size=2) + b"aa\n" + header(B) + b"bbb\n"),
            (metadata, good[:-1]),
            (metadata, good + b"extra\n"),
        ]
        for sizes, data in wrong:
            with self.subTest(sizes=sizes, data=data), self.assertRaises(ValueError):
                read_blob_batch((A, B), 9, Mock(side_effect=[sizes, data]))

    def test_invalid_queries_and_byte_cap_are_rejected_without_git(self):
        for oids, cap in ((("HEAD",), 5), (("0" * 40,), 5), ((A,) * 49, 5), ((A,), 65537), ((A,), True)):
            with self.subTest(oids=len(oids), cap=cap):
                read = Mock()
                with self.assertRaises(ValueError):
                    read_blob_batch(oids, cap, read)
                self.assertEqual(read.mock_calls, [])

    def test_nonblob_and_over_cap_batch_stops_after_metadata(self):
        read = Mock(return_value=header(A, kind="tree") + header(B, size=8))
        self.assertEqual(read_blob_batch((A, B), 3, read), {A: None, B: None})
        self.assertEqual(read.call_args_list, [call(("--batch-check",), 192, f"{A}\n{B}\n".encode())])


    def test_confirm_cached_objects_only_reads_metadata_and_retains_presence_guards(self):
        read = Mock(return_value=header(A) + header(B, size=131073))
        confirm_blob_batch((A, B, A), 512*1024, read)
        self.assertEqual(read.call_args_list, [call(("--batch-check",), 192, f"{A}\n{B}\n".encode())])
        for raw, expected in ((header(A)+f"{B} missing\n".encode(), SourceUnavailable),
                              (header(A)+header(B, kind="tree"), ValueError),
                              (header(A)+header(B, size=524289), ValueError),
                              (header(B)+header(A), ValueError),
                              (header(A)+header(B)+b"extra\n", ValueError)):
            with self.subTest(raw=raw):
                read = Mock(return_value=raw)
                with self.assertRaises(expected):
                    confirm_blob_batch((A, B), 512*1024, read)
                self.assertEqual(read.call_count, 1)
        for oids in (("HEAD",), ("0"*40,), (A,)*49):
            read = Mock()
            with self.assertRaises(ValueError):
                confirm_blob_batch(oids, 512*1024, read)
            read.assert_not_called()
