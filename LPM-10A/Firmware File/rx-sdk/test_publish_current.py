"""Publication regressions run only against disposable synthetic releases."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "publish_current.py"
spec = importlib.util.spec_from_file_location("publish_current", SCRIPT)
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "experimental").mkdir()
        self.tx, self.rx = publisher.DEFAULT_NAMES
        self.old = "LPM-10A-TX_PN2.22-length-progress.bin"
        self.old_rx = "APP_LPM-10RX_PN1.23-mains-tone-update.bin"
        (self.root / self.old).write_bytes(b"old release")
        (self.root / self.old_rx).write_bytes(b"old rx release")
        (self.root / "experimental" / self.old_rx).write_bytes(b"archived rx release")
        (self.root / "vendor-stock.bin").write_bytes(b"stock")
        (self.root / "local-backup.bin").write_bytes(b"backup")
        (self.root / publisher.MANIFEST).write_text(
            f"{'0' * 64}  {self.old}\n{'0' * 64}  {self.old_rx}\n", encoding="ascii")
        for name in (self.tx, self.rx):
            (self.root / "experimental" / name).write_bytes(name.encode())
        self.sums = self.root / "experimental" / "CURRENT-SHA256SUMS.txt"
        self.sums.write_text("".join(f"{hashlib.sha256(n.encode()).hexdigest()}  {n}\n" for n in (self.tx, self.rx)),
                             encoding="ascii")

    def snapshot(self):
        return {p.relative_to(self.root).as_posix(): p.read_bytes()
                for p in self.root.rglob("*") if p.is_file()}

    def test_defaults_select_confirmed_tx_and_rx_update_releases(self):
        self.assertEqual(publisher.DEFAULT_NAMES, (
            "LPM-10A-TX_PN2.33-cable-safe.bin",
            "APP_LPM-10RX_PN1.30-clean-strength-update.bin",
        ))

    def test_single_uppercase_version_suffix_accepts_tx_and_rx_updates(self):
        for name in ("LPM-10A-TX_PN2.27A-analog-alignment.bin",
                     "LPM-10A-TX_PN2.27A.bin",
                     "APP_LPM-10RX_PN1.24A-gain-precision-update.bin",
                     "APP_LPM-10RX_PN1.24A-update.bin"):
            with self.subTest(name=name):
                self.assertEqual(publisher._release_name(name), name)

    def test_malformed_version_suffixes_and_paths_change_nothing(self):
        for name in ("LPM-10A-TX_PN2.27AB-analog-alignment.bin",
                     "LPM-10A-TX_PN2.27a-analog-alignment.bin",
                     "LPM-10A-TX_PN2.27A1-analog-alignment.bin",
                     "LPM-10A-TX_PN2.27_A-analog-alignment.bin",
                     "APP_LPM-10RX_PN1.24AA-gain-precision-update.bin",
                     "APP_LPM-10RX_PN1.24a-gain-precision-update.bin",
                     "APP_LPM-10RX_PN1.24A-gain-precision.bin",
                     "../LPM-10A-TX_PN2.27A-analog-alignment.bin",
                     "..\\LPM-10A-TX_PN2.27A-analog-alignment.bin",
                     "C:\\LPM-10A-TX_PN2.27A-analog-alignment.bin",
                     "LPM-10A-TX_PN2.27A-analog-alignment.bin\n"):
            with self.subTest(name=name):
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    publisher.publish([name], self.root)
                self.assertEqual(self.snapshot(), before)

    def test_cleanup_recognizes_manifest_letter_releases_and_preserves_archives(self):
        old_letters = ("LPM-10A-TX_PN2.23R-qc-classic.bin",
                       "APP_LPM-10RX_PN1.23G-digital-gain-update.bin")
        keep = ("LPM-10A-TX_PN2.23RR-qc-classic.bin",
                "APP_LPM-10RX_PN1.22g-digital-gain-update.bin")
        manifest = (self.root / publisher.MANIFEST).read_text(encoding="ascii")
        for name in (*old_letters, *keep):
            (self.root / name).write_bytes(name.encode())
            (self.root / "experimental" / name).write_bytes(name.encode())
            manifest += f"{'0' * 64}  {name}\n"
        unlisted = "LPM-10A-TX_PN2.23Q-unlisted.bin"
        (self.root / unlisted).write_bytes(b"local unlisted release")
        (self.root / publisher.MANIFEST).write_text(manifest, encoding="ascii")
        publisher.publish(directory=self.root)
        for name in old_letters:
            self.assertFalse((self.root / name).exists())
        for name in (*old_letters, *keep):
            self.assertEqual((self.root / "experimental" / name).read_bytes(), name.encode())
        for name in keep:
            self.assertEqual((self.root / name).read_bytes(), name.encode())
        self.assertEqual((self.root / unlisted).read_bytes(), b"local unlisted release")

    def test_import_has_no_filesystem_side_effects(self):
        with patch("os.remove") as remove, patch("builtins.open") as file_open, \
                patch("shutil.copyfile") as copy, patch.object(publisher, "publish"):
            fresh = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(fresh)
        remove.assert_not_called()
        file_open.assert_not_called()
        copy.assert_not_called()

    def test_publishes_exact_hashes_and_preserves_unrelated_files(self):
        result = publisher.publish(directory=self.root)
        self.assertEqual(result, [(n, hashlib.sha256(n.encode()).hexdigest()) for n in (self.tx, self.rx)])
        for name, _ in result:
            self.assertEqual((self.root / name).read_bytes(), name.encode())
        self.assertEqual((self.root / publisher.MANIFEST).read_bytes(),
                         "".join(f"{digest}  {name}\n" for name, digest in result).encode())
        self.assertFalse((self.root / self.old).exists())
        self.assertFalse((self.root / self.old_rx).exists())
        self.assertEqual((self.root / "experimental" / self.old_rx).read_bytes(),
                         b"archived rx release")
        self.assertEqual((self.root / "vendor-stock.bin").read_bytes(), b"stock")
        self.assertEqual((self.root / "local-backup.bin").read_bytes(), b"backup")
        self.assertFalse(list(self.root.glob(".publish-*")))

    def test_missing_second_source_changes_nothing(self):
        (self.root / "experimental" / self.rx).unlink()
        before = self.snapshot()
        with self.assertRaises(ValueError):
            publisher.publish(directory=self.root)
        self.assertEqual(self.snapshot(), before)

    def test_invalid_names_and_empty_sources_change_nothing(self):
        for names in ([], [self.tx, self.tx], ["../" + self.tx], ["C:\\" + self.tx],
                      ["APP_LPM-10RX_PN1.23-mains-tone.bin"], ["vendor-stock.bin"]):
            with self.subTest(names=names):
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    publisher.publish(names, self.root)
                self.assertEqual(self.snapshot(), before)
        (self.root / "experimental" / self.rx).write_bytes(b"")
        before = self.snapshot()
        with self.assertRaises(ValueError):
            publisher.publish(directory=self.root)
        self.assertEqual(self.snapshot(), before)

    def test_invalid_manifest_changes_nothing(self):
        (self.root / publisher.MANIFEST).write_text(f"{'0' * 64}  ../outside.bin\n")
        before = self.snapshot()
        with self.assertRaises(ValueError):
            publisher.publish(directory=self.root)
        self.assertEqual(self.snapshot(), before)

    def test_nonrelease_manifest_entry_does_not_authorize_deletion(self):
        (self.root / publisher.MANIFEST).write_text(f"{'0' * 64}  vendor-stock.bin\n")
        publisher.publish(directory=self.root)
        self.assertEqual((self.root / "vendor-stock.bin").read_bytes(), b"stock")

    def test_replace_failure_rolls_back_created_and_replaced_files(self):
        for prior in (None, b"previous tx"):
            with self.subTest(prior=prior):
                if prior is not None:
                    (self.root / self.tx).write_bytes(prior)
                before = self.snapshot()
                replace = publisher.os.replace

                def fail_second(source, target):
                    if Path(source).name == self.rx:
                        raise OSError("injected second-file failure")
                    return replace(source, target)

                with patch.object(publisher.os, "replace", side_effect=fail_second):
                    with self.assertRaisesRegex(OSError, "second-file"):
                        publisher.publish(directory=self.root)
                self.assertEqual(self.snapshot(), before)
                self.assertFalse(list(self.root.glob(".publish-*")))

    def test_cleanup_failure_restores_manifest_and_releases(self):
        before = self.snapshot()
        unlink = Path.unlink

        def fail_cleanup(path, *args, **kwargs):
            if path == self.root / self.old:
                raise OSError("injected cleanup failure")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_cleanup):
            with self.assertRaisesRegex(OSError, "cleanup failure"):
                publisher.publish(directory=self.root)
        self.assertEqual(self.snapshot(), before)

    def digest(self, name):
        return hashlib.sha256(name.encode()).hexdigest()

    def test_sources_must_match_their_experimental_checksum_lines(self):
        listed = f"{self.digest(self.tx)}  {self.tx}\n"
        cases = (("", self.rx.encode(), "is not listed in any experimental"),
                 (f"{listed}{'1' * 64}  {self.rx}\n", self.rx.encode(),
                  f"but experimental/CURRENT-SHA256SUMS.txt:2 lists it as sha256 {'1' * 64}"),
                 (f"{listed}{self.digest(self.rx)}  {self.rx}\n", b"tampered",
                  f"is sha256 {hashlib.sha256(b'tampered').hexdigest()}, but experimental/CURRENT-SHA256SUMS.txt:2 "
                  f"lists it as sha256 {self.digest(self.rx)}"))
        for sums, source, message in cases:
            with self.subTest(message=message):
                self.sums.write_text(sums, encoding="ascii")
                (self.root / "experimental" / self.rx).write_bytes(source)
                before = self.snapshot()
                with self.assertRaisesRegex(publisher.release_guard.Refused, message):
                    publisher.publish(directory=self.root)
                self.assertEqual(self.snapshot(), before)
                self.assertFalse(list(self.root.glob(".publish-*")))
        (self.root / "experimental" / self.rx).write_bytes(self.rx.encode())
        self.sums.write_bytes(f"{self.digest(self.tx)} *{self.tx}\r\n{self.digest(self.rx)} *{self.rx}\r\n".encode())
        self.assertEqual(publisher.publish(directory=self.root), [(n, self.digest(n)) for n in (self.tx, self.rx)])

    def test_publishing_one_device_keeps_the_other_devices_release(self):
        publisher.publish([self.tx], self.root)
        self.assertFalse((self.root / self.old).exists())
        self.assertEqual((self.root / self.old_rx).read_bytes(), b"old rx release")
        self.assertEqual((self.root / publisher.MANIFEST).read_text(encoding="ascii"),
                         f"{self.digest(self.tx)}  {self.tx}\n{'0' * 64}  {self.old_rx}\n")
        publisher.publish([self.rx], self.root)
        self.assertFalse((self.root / self.old_rx).exists())
        self.assertEqual((self.root / self.tx).read_bytes(), self.tx.encode())
        self.assertEqual((self.root / publisher.MANIFEST).read_text(encoding="ascii"),
                         f"{self.digest(self.tx)}  {self.tx}\n{self.digest(self.rx)}  {self.rx}\n")

    def test_binary_mode_and_crlf_manifest_lines_are_read(self):
        (self.root / publisher.MANIFEST).write_bytes(f"{'0' * 64} *{self.old}\r\n{'0' * 64} *{self.old_rx}\r\n".encode())
        publisher.publish(directory=self.root)
        self.assertFalse((self.root / self.old).exists())
        self.assertFalse((self.root / self.old_rx).exists())

    def test_interruption_rolls_back_every_file(self):
        before = self.snapshot()
        replace = publisher.os.replace

        def interrupt(source, target):
            if Path(target).name == publisher.MANIFEST:
                raise KeyboardInterrupt
            return replace(source, target)

        with patch.object(publisher.os, "replace", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            publisher.publish(directory=self.root)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(list(self.root.glob(".publish-*")))

    def test_read_only_release_or_manifest_is_refused_before_anything_changes(self):
        for name in (self.old, publisher.MANIFEST):
            with self.subTest(name=name):
                target = self.root / name
                os.chmod(target, stat.S_IREAD)
                try:
                    before = self.snapshot()
                    with self.assertRaisesRegex(PermissionError, "read-only"):
                        publisher.publish(directory=self.root)
                    self.assertEqual(self.snapshot(), before)
                    self.assertFalse(list(self.root.glob(".publish-*")))
                finally:
                    os.chmod(target, stat.S_IWRITE)

    def test_staging_folder_that_cannot_be_removed_is_only_a_warning(self):
        stderr = io.StringIO()
        with patch.object(publisher.release_guard.shutil, "rmtree", side_effect=OSError("locked")), \
                redirect_stderr(stderr):
            result = publisher.publish(directory=self.root)
        self.assertEqual(result, [(n, self.digest(n)) for n in (self.tx, self.rx)])
        for name, _ in result:
            self.assertEqual((self.root / name).read_bytes(), name.encode())
        self.assertIn("warning: could not remove the staging folder", stderr.getvalue())

    def test_published_name_listed_with_other_bytes_needs_replace_release(self):
        (self.root / "archive").mkdir()
        (self.root / "archive" / "OLD-SHA256SUMS.txt").write_text(f"{'1' * 64} *{self.tx}\n", encoding="ascii")
        (self.root / publisher.MANIFEST).write_text(f"{'2' * 64}  {self.rx}\n", encoding="ascii")
        before = self.snapshot()
        with self.assertRaises(publisher.release_guard.Refused) as caught:
            publisher.publish(directory=self.root)
        for text in ("archive/OLD-SHA256SUMS.txt:1", "1" * 64, self.digest(self.tx),
                     "SHA256SUMS.txt:1 lists " + self.rx, "2" * 64, self.digest(self.rx)):
            self.assertIn(text, str(caught.exception))
        self.assertEqual(self.snapshot(), before)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            publisher.publish(directory=self.root, replace_release=True)
        self.assertEqual((self.root / self.tx).read_bytes(), self.tx.encode())
        self.assertIn(f"update archive/OLD-SHA256SUMS.txt:1: {self.tx} is now sha256 {self.digest(self.tx)}",
                      stderr.getvalue())
        self.assertNotIn("update SHA256SUMS.txt", stderr.getvalue())       # publishing rewrote the manifest

    def test_main_exit_codes_and_full_option_names(self):
        real = publisher.publish
        cases = ((["--replace"], 2, "unrecognized arguments"),
                 ([self.tx, "APP_LPM-10RX_PN1.99-missing-update.bin"], 1, "publication failed"),
                 ([self.tx, self.rx], 0, ""))
        with patch.object(publisher, "publish", lambda names, replace_release=False: real(names, self.root, replace_release)):
            self.sums.write_text("", encoding="ascii")
            stderr = io.StringIO()
            with redirect_stderr(stderr), self.assertRaises(SystemExit) as caught:
                publisher.main([])
            self.assertEqual(caught.exception.code, 2)
            self.assertIn("publication refused", stderr.getvalue())
            self.sums.write_text("".join(f"{self.digest(n)}  {n}\n" for n in (self.tx, self.rx)), encoding="ascii")
            for argv, code, message in cases:
                with self.subTest(argv=argv), redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()):
                    try:
                        result = publisher.main(argv)
                    except SystemExit as exit:
                        result = exit.code
                    self.assertEqual(result, code)
                    self.assertIn(message, stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
