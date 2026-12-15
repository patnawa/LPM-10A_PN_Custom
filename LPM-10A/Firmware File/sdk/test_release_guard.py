"""lpm10a/release_guard.py: checksum lines, name matching and all-or-nothing writes (temporary folders only)."""
import contextlib
import hashlib
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lpm10a import release_guard as guard

HERE = os.path.dirname(os.path.abspath(__file__))
FW_DIR = os.path.dirname(HERE)
A, B = b"released bytes", b"other bytes"
SHA_A, SHA_B = (hashlib.sha256(data).hexdigest() for data in (A, B))


def release_files(fw_dir=FW_DIR):
    """{path: (size, mtime_ns, sha256)} of every file in the real top level, experimental/ and archive/."""
    state = {}
    for folder in guard.SUMS_FOLDERS:
        directory = os.path.join(fw_dir, folder)
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            if os.path.isfile(path):
                info = os.stat(path)
                with open(path, "rb") as f:
                    state[path] = (info.st_size, info.st_mtime_ns, hashlib.sha256(f.read()).hexdigest())
    return state


BEFORE = {}


def setUpModule():
    BEFORE.update(release_files())


def tearDownModule():
    assert release_files() == BEFORE, "a test changed a file of the real release folders"


class Folder(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.fw = temp.name
        for folder in ("experimental", "archive", "bench"):
            os.mkdir(os.path.join(self.fw, folder))

    def put(self, rel, data):
        path = os.path.join(self.fw, rel)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def files(self, times=False):
        return {p.relative_to(self.fw).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns) if times else p.read_bytes()
                for p in Path(self.fw).rglob("*") if p.is_file()}


class ChecksumFiles(Folder):
    def test_both_sha256sum_forms_crlf_bom_and_blank_lines_are_read(self):
        path = self.put("experimental/TX-SHA256SUMS.txt",
                        f"﻿{SHA_A.upper()}  text-mode.bin\r\n\r\n{SHA_B} *binary mode.bin\n".encode("utf-8"))
        self.assertEqual(guard.read_sums(path), [(1, SHA_A, "text-mode.bin"), (3, SHA_B, "binary mode.bin")])

    def test_a_line_that_is_not_a_checksum_is_an_error_naming_file_and_line(self):
        for line in (f"{SHA_A} text-mode.bin", f"{SHA_A[:-1]}  short.bin", "# comment", f"{SHA_A}\tname.bin"):
            with self.subTest(line=line):
                path = self.put("archive/OLD-SHA256SUMS.txt", f"{SHA_B}  fine.bin\n{line}\n".encode())
                with self.assertRaisesRegex(ValueError, r"OLD-SHA256SUMS\.txt:2"):
                    guard.read_sums(path)
                with self.assertRaisesRegex(ValueError, r"OLD-SHA256SUMS\.txt:2"):
                    guard.check(self.fw, [(os.path.join(self.fw, "x.bin"), A)])

    def test_every_sums_file_of_the_three_folders_and_only_those(self):
        self.put("SHA256SUMS.txt", f"{SHA_A}  top.bin\n".encode())
        self.put("experimental/rx-pn1.30-sha256sums.TXT", f"{SHA_A}  exp.bin\n".encode())
        self.put("archive/PN2.12-SHA256SUMS.txt", f"{SHA_A} *arch.bin\n".encode())
        self.put("bench/BENCH-SHA256SUMS.txt", f"{SHA_A}  bench.bin\n".encode())
        self.put("experimental/SHA256SUMS.md", f"{SHA_A}  notes.bin\n".encode())
        self.assertEqual(sorted(guard.listed(self.fw)), ["arch.bin", "exp.bin", "top.bin"])
        self.assertEqual(guard.listed(self.fw)["arch.bin"], [("archive/PN2.12-SHA256SUMS.txt:1", SHA_A, "arch.bin")])

    def test_the_real_checksum_files_parse(self):
        index = guard.listed(FW_DIR)
        self.assertGreater(sum(map(len, index.values())), 100)
        for key, lines in index.items():
            self.assertEqual(len({digest for _, digest, _ in lines}), 1, f"{key} is listed with two digests")


class NameMatching(Folder):
    def setUp(self):
        super().setUp()
        self.put("archive/PN2.19-SHA256SUMS.txt", f"{SHA_A}  LPM-10A-TX_PN2.19-exp-cablediag.bin\n".encode())

    def blocked(self, rel, data=B):
        return guard.check(self.fw, [(os.path.join(self.fw, rel), data)])

    def test_listed_name_with_other_bytes_is_refused_in_any_folder(self):
        for rel in ("experimental/LPM-10A-TX_PN2.19-exp-cablediag.bin", "LPM-10A-TX_PN2.19-exp-cablediag.bin",
                    "bench/LPM-10A-TX_PN2.19-exp-cablediag.bin"):
            with self.subTest(rel=rel):
                [(path, digest, lines)] = self.blocked(rel)
                self.assertEqual((digest, lines), (SHA_B, [("archive/PN2.19-SHA256SUMS.txt:1", SHA_A,
                                                            "LPM-10A-TX_PN2.19-exp-cablediag.bin", False)]))

    def test_identical_bytes_and_unlisted_names_are_allowed(self):
        self.assertEqual(self.blocked("experimental/LPM-10A-TX_PN2.19-exp-cablediag.bin", A), [])
        self.assertEqual(self.blocked("experimental/LPM-10A-TX_PN2.19-exp-cablediag-v2.bin"), [])

    def test_case_dot_segments_and_separators_resolve_to_the_listed_name(self):
        for rel in ("experimental/LPM-10A-TX_PN2.19-EXP-CABLEDIAG.BIN",
                    "bench/../experimental/./LPM-10A-TX_PN2.19-exp-cablediag.bin",
                    "bench\\..\\experimental\\LPM-10A-TX_PN2.19-exp-cablediag.bin",
                    "experimental/LPM-10A-TX_PN2.19-exp-cablediag.bin/../LPM-10A-TX_PN2.19-exp-cablediag.bin"):
            with self.subTest(rel=rel):
                self.assertTrue(self.blocked(rel))

    @unittest.skipUnless(os.name == "nt", "Windows file name rules")
    def test_windows_aliases_of_the_listed_name_are_refused(self):
        self.put("experimental/LPM-10A-TX_PN2.19-exp-cablediag.bin", A)
        for rel in ("experimental/LPM-10A-TX_PN2.19-exp-cablediag.bin.", "experimental/LPM-10A-TX_PN2.19-exp-cablediag.bin  ",
                    "experimental/LPM-10A-TX_PN2.19-exp-cablediag.bin::$DATA"):
            with self.subTest(rel=rel):
                self.assertTrue(self.blocked(rel))

    def test_a_release_rebuilt_under_another_name_is_checked_against_its_own_line(self):
        out = os.path.join(self.fw, "bench", "copy.bin")
        own = os.path.join(self.fw, "experimental", "LPM-10A-TX_PN2.19-exp-cablediag.bin")
        self.assertEqual(guard.check(self.fw, [(out, A, own), (own, A, own)]), [])
        blocked = guard.check(self.fw, [(out, B, own)])
        self.assertIn("(the release this build must reproduce)", guard.refusal(blocked))
        self.assertIn("no longer reproduces its release", guard.refusal(blocked))
        self.assertIn("left as it is", guard.reminder(blocked))
        blocked = guard.check(self.fw, [(own, B, own)])           # the release itself, at its own name
        self.assertIn("(the release this build must reproduce)", guard.refusal(blocked))
        self.assertIn("update archive/PN2.19-SHA256SUMS.txt:1", guard.reminder(blocked))

    def test_refusal_names_the_checksum_line_and_both_digests(self):
        message = guard.refusal(self.blocked("experimental/LPM-10A-TX_PN2.19-exp-cablediag.bin"))
        for text in ("REFUSING TO WRITE", "archive/PN2.19-SHA256SUMS.txt:1", SHA_A, SHA_B, "--replace-release"):
            self.assertIn(text, message)
        self.assertIn(f"update archive/PN2.19-SHA256SUMS.txt:1: LPM-10A-TX_PN2.19-exp-cablediag.bin is now sha256 {SHA_B}",
                      guard.reminder(self.blocked("experimental/LPM-10A-TX_PN2.19-exp-cablediag.bin")))


class ReplaceFiles(Folder):
    def setUp(self):
        super().setUp()
        self.raw = self.put("experimental/x.bin", b"old raw")
        self.update = self.put("experimental/x-update.bin", b"old update")
        self.addCleanup(lambda: [os.chmod(p, stat.S_IWRITE) for p in (self.raw, self.update) if os.path.exists(p)])

    def stages(self):
        return [p.name for p in Path(self.fw).rglob(".release-*")]

    def test_writes_bytes_writers_and_deletions_then_removes_the_staging_folder(self):
        gone = self.put("old.bin", b"stale")
        guard.replace_files([(self.raw, lambda path: Path(path).write_bytes(b"new raw")),
                             (self.update, b"new update"), (os.path.join(self.fw, "new.bin"), b"created"),
                             (gone, None), (os.path.join(self.fw, "never-there.bin"), None)])
        self.assertEqual(self.files(), {"experimental/x.bin": b"new raw", "experimental/x-update.bin": b"new update",
                                        "new.bin": b"created"})

    def test_any_failure_or_interruption_restores_every_file(self):
        before = self.files(times=True)
        replace = os.replace
        for error in (OSError("injected"), KeyboardInterrupt()):
            for victim in ("x-update.bin", "new.bin"):
                def fail(source, target, victim=victim, error=error):
                    if os.path.basename(target) == victim:
                        raise error
                    return replace(source, target)
                with self.subTest(error=type(error).__name__, victim=victim), \
                        patch.object(guard.os, "replace", side_effect=fail), \
                        self.assertRaises(type(error)):
                    guard.replace_files([(self.raw, b"new raw"), (self.update, b"new update"),
                                         (os.path.join(self.fw, "experimental", "new.bin"), b"new")])
                self.assertEqual(self.files(times=True), before)
                self.assertEqual(self.stages(), [])

    def test_a_failing_writer_changes_nothing(self):
        before = self.files()

        def broken(path):
            Path(path).write_bytes(b"half")
            raise RuntimeError("writer failed")
        with self.assertRaisesRegex(RuntimeError, "writer failed"):
            guard.replace_files([(self.update, b"new update"), (self.raw, broken)])
        self.assertEqual(self.files(), before)
        self.assertEqual(self.stages(), [])

    def test_read_only_target_missing_folder_or_duplicate_is_refused_before_anything(self):
        before = self.files()
        os.chmod(self.update, stat.S_IREAD)
        cases = [([(self.raw, b"new"), (self.update, b"new")], PermissionError),
                 ([(self.raw, b"new"), (os.path.join(self.fw, "missing", "y.bin"), b"new")], FileNotFoundError),
                 ([(self.raw, b"new"), (self.raw.upper(), b"new")] if os.name == "nt" else
                  [(self.raw, b"new"), (self.raw, b"new")], ValueError),
                 ([(os.path.join(self.fw, "experimental"), b"new")], OSError)]
        for changes, error in cases:
            with self.subTest(error=error.__name__), self.assertRaises(error):
                guard.replace_files(changes)
            self.assertEqual(self.files(), before)
            self.assertEqual(self.stages(), [])

    @unittest.skipUnless(os.name == "nt", "only Windows refuses to replace a read-only file")
    def test_backups_are_plain_copies_so_a_read_only_target_leaves_no_staging_folder(self):
        os.chmod(self.update, stat.S_IREAD)           # past the preflight: its backup must still be removable
        before = self.files()
        with patch.object(guard.os, "access", return_value=True), self.assertRaises(PermissionError):
            guard.replace_files([(self.raw, b"new raw"), (self.update, b"new update")])
        self.assertEqual(self.files(), before)
        self.assertEqual(self.stages(), [])

    def test_staging_folder_that_cannot_be_removed_is_only_a_warning(self):
        stderr = io.StringIO()
        with patch.object(guard.shutil, "rmtree", side_effect=OSError("locked")), contextlib.redirect_stderr(stderr):
            guard.replace_files([(self.raw, b"new raw")])
        self.assertEqual(Path(self.raw).read_bytes(), b"new raw")
        self.assertIn("warning: could not remove the staging folder", stderr.getvalue())
        self.assertEqual(len(self.stages()), 1)

    def test_failed_restore_keeps_the_copies_and_names_them(self):
        replace = os.replace

        def fail(source, target):
            if os.path.basename(target) == "x-update.bin" or os.path.basename(os.path.dirname(source)) == "old":
                raise OSError("injected")
            return replace(source, target)
        with patch.object(guard.os, "replace", side_effect=fail), \
                self.assertRaisesRegex(RuntimeError, "could not be restored.*kept in") as caught:
            guard.replace_files([(self.raw, b"new raw"), (self.update, b"new update")])
        [stage] = self.stages()
        self.assertIn(stage, str(caught.exception))
        self.assertEqual(Path(self.fw, "experimental", stage, "old", "0").read_bytes(), b"old raw")


if __name__ == "__main__":
    unittest.main()
