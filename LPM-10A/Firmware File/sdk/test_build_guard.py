"""build.py --write never replaces a checksummed release by accident (real builds, temporary Firmware File folders)."""
import contextlib
import hashlib
import io
import os
import re
import shutil
import stat
import tempfile
import unittest
from unittest.mock import patch

import build
from lpm10a import release_guard
from profiles import PROFILES
from test_profiles import PINNED
from test_release_guard import release_files

HERE = os.path.dirname(os.path.abspath(__file__))
FW_DIR = os.path.dirname(HERE)
DIAG = "experimental/LPM-10A-TX_PN2.19-exp-cablediag.bin"      # experimental/TX-PN2.19-CABLE-README.txt builds it
PN212 = PROFILES["pn2.12"].output                                 # pn2.9-pn2.12 have no parent guard of their own
BEFORE = {}


def setUpModule():
    BEFORE.update(release_files())


def tearDownModule():
    assert release_files() == BEFORE, "a test changed a file of the real release folders"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def drift(img):
    """Stands in for a changed font, table or patch: one byte of the About-screen version string."""
    img.data[img.f(0x08011660)] ^= 0x20


drift.pid, drift.title, drift.risk, drift.default, drift.group, drift.requires = \
    "drift", "simulated drift", "tested", False, "test", ()


class TempFirmware(unittest.TestCase):
    """A Firmware File folder with copies of every checksum file and only the releases a test copies in."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.fw = temp.name
        for folder in release_guard.SUMS_FOLDERS:
            os.makedirs(os.path.join(self.fw, folder), exist_ok=True)
            for name in os.listdir(os.path.join(FW_DIR, folder)):
                if release_guard.is_sums_file(name):
                    shutil.copyfile(os.path.join(FW_DIR, folder, name), os.path.join(self.fw, folder, name))
        os.mkdir(os.path.join(self.fw, "bench"))
        for name, value in (("FW_DIR", self.fw), ("OUT", os.path.join(self.fw, "experimental", os.path.basename(build.OUT)))):
            patcher = patch.object(build, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def path(self, rel):
        return os.path.join(self.fw, *rel.split("/"))

    def release(self, rel, as_rel=None):
        """Copy a real release into the temporary folder; returns its path."""
        target = self.path(as_rel or rel)
        shutil.copyfile(os.path.join(FW_DIR, rel), target)
        return target

    def state(self, path):
        info = os.stat(path)
        with open(path, "rb") as f:
            return f.read(), info.st_mtime_ns

    def build(self, *args):
        output = io.StringIO()
        with patch("sys.argv", ["build.py", *args]), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(output):
            try:
                code = build.main()
            except SystemExit as exit:
                code = exit.code
        return code, output.getvalue()

    def files(self):
        return sorted(os.path.relpath(os.path.join(d, f), self.fw).replace(os.sep, "/")
                      for d, _, names in os.walk(self.fw) for f in names
                      if not release_guard.is_sums_file(f))


class ReleasedNames(TempFirmware):
    def test_documented_diagnostic_command_no_longer_replaces_its_release(self):
        target = self.release(DIAG)
        before = self.state(target)
        code, output = self.build("--with", "cable-diag", "--out", target, "--write")
        self.assertEqual(code, 2, output)
        self.assertEqual(self.state(target), before)
        new = re.search(r"new bytes are sha256 ([0-9a-f]{64})", output)[1]
        self.assertNotEqual(new, sha(before[0]))
        self.assertIn(f"experimental/TX-PN2.19-SHA256SUMS.txt:2 lists LPM-10A-TX_PN2.19-exp-cablediag.bin "
                      f"(the name being written) as sha256 {sha(before[0])}", output)
        self.assertNotIn("wrote", output)
        self.assertEqual(self.files(), [DIAG])

    def test_replace_release_writes_on_purpose_and_names_the_line_to_update(self):
        target = self.release(DIAG)
        code, output = self.build("--with", "cable-diag", "--out", target, "--write", "--replace-release")
        self.assertEqual(code, 0, output)
        with open(target, "rb") as f:
            new = sha(f.read())
        self.assertIn(f"sha256 {new}", output)
        self.assertIn(f"update experimental/TX-PN2.19-SHA256SUMS.txt:2: LPM-10A-TX_PN2.19-exp-cablediag.bin is now sha256 {new}",
                      output)
        self.assertEqual(self.files(), [DIAG])

    def test_another_build_is_refused_under_a_release_name_however_it_is_spelled(self):
        root = self.release("LPM-10A-TX_PN2.35-session-guard.bin")                     # the published TX release
        before = self.state(root)
        for out in (root, self.path("bench/../lpm-10a-tx_pn2.35-SESSION-GUARD.BIN"),
                    self.path("bench").replace(os.sep, "/") + "/LPM-10A-TX_PN2.35-session-guard.bin"):
            with self.subTest(out=out):
                code, output = self.build("--profile", "pn2.12", "--out", out, "--write")
                self.assertEqual(code, 2, output)
                self.assertIn(f"SHA256SUMS.txt:1 lists LPM-10A-TX_PN2.35-session-guard.bin (the name being written) "
                              f"as sha256 {PINNED['pn2.35'][0]}", output)
                self.assertIn(f"new bytes are sha256 {PINNED['pn2.12'][0]}", output)
                self.assertEqual(self.state(root), before)
                self.assertEqual(self.files(), ["LPM-10A-TX_PN2.35-session-guard.bin"])

    def test_identical_rebuild_and_unlisted_names_are_written(self):
        target = self.release(PN212)
        code, output = self.build("--profile", "pn2.12", "--write")
        self.assertEqual(code, 0, output)
        code, output = self.build("--profile", "pn2.12", "--with", "batt-grace", "--out", self.path("bench/grace.bin"), "--write")
        self.assertEqual(code, 0, output)
        with open(target, "rb") as f:
            self.assertEqual(sha(f.read()), PINNED["pn2.12"][0])
        self.assertEqual(self.files(), ["bench/grace.bin", PN212])

    def test_dry_runs_never_consult_the_checksum_files(self):
        target = self.release(DIAG)
        before = self.state(target)
        with patch.object(build.release_guard, "check", side_effect=AssertionError("consulted")), \
                patch.object(build.release_guard, "replace_files", side_effect=AssertionError("written")):
            for args in (("--with", "cable-diag", "--out", target), ("--with", "cable-diag", "--out", target, "--replace-release"),
                         ("--profile", "pn2.12")):
                with self.subTest(args=args):
                    code, output = self.build(*args)
                    self.assertEqual(code, 0, output)
                    self.assertIn("(dry run -- pass --write to emit", output)
        self.assertEqual(self.state(target), before)


class ProfileDrift(TempFirmware):
    def drifted(self, *args):
        real = build.profile_patches
        with patch.object(build, "profile_patches", lambda prof, extra=(): [*real(prof, extra), drift]):
            return self.build(*args)

    def test_profile_that_no_longer_rebuilds_its_release_is_refused_wherever_it_writes(self):
        target = self.release(PN212)
        before = self.state(target)
        for args in (("--profile", "pn2.12"), ("--portflash-status", "--out", self.path("bench/pn2.12.bin")),
                     ("--profile", "pn2.12", "--out", self.path("bench/elsewhere.bin"))):
            with self.subTest(args=args):
                code, output = self.drifted(*args, "--write")
                self.assertEqual(code, 2, output)
                self.assertIn(f"lists LPM-10A-TX_PN2.12-portflash-status.bin (the release this build must reproduce) "
                              f"as sha256 {PINNED['pn2.12'][0]}", output)
                self.assertEqual(self.state(target), before)
                self.assertEqual(self.files(), [PN212])

    def test_drifted_baseline_is_refused_too(self):
        real = build.baseline_ids
        drifted = lambda: [*real(), "drift"]                         # noqa: E731
        with patch.object(build, "baseline_ids", drifted), \
                patch.object(build.patches, "REGISTRY", [*build.patches.REGISTRY, drift]):
            code, output = self.build("--default", "--write")
        self.assertEqual(code, 2, output)
        self.assertIn(f"lists LPM-10A-TX_PN2.9.bin (the release this build must reproduce) as sha256 "
                      f"{PINNED['baseline'][0]}", output)
        self.assertEqual(self.files(), [])

    def test_replace_release_writes_a_drifted_build_elsewhere_and_leaves_the_release(self):
        target = self.release(PN212)
        before = self.state(target)
        code, output = self.drifted("--profile", "pn2.12", "--out", self.path("bench/drift.bin"), "--write", "--replace-release")
        self.assertEqual(code, 0, output)
        self.assertIn("is not LPM-10A-TX_PN2.12-portflash-status.bin", output)
        self.assertIn("(left as it is)", output)
        self.assertEqual(self.state(target), before)
        self.assertEqual(self.files(), ["bench/drift.bin", PN212])

    def test_every_profile_and_the_baseline_is_pinned_by_its_checksum_lines(self):
        """The bytes build.py compares a profile with are the digests test_profiles pins."""
        index = release_guard.listed(FW_DIR)
        for name, (digest, _) in PINNED.items():
            output = os.path.basename(build.OUT) if name == "baseline" else PROFILES[name].output
            with self.subTest(profile=name):
                lines = index.get(release_guard.name_key(output), [])
                self.assertTrue(lines, f"{output} is in no *SHA256SUMS*.txt file")
                self.assertEqual({pinned for _, pinned, _ in lines}, {digest})


class Options(TempFirmware):
    def test_abbreviated_options_are_rejected_before_the_stock_image_is_loaded(self):
        for args in (("--w",), ("--wri",), ("--profile", "pn2.12", "--writ"), ("--prof", "pn2.12"),
                     ("--write", "--replace"), ("--write", "--repl")):
            with self.subTest(args=args), patch.object(build, "Image") as loader:
                code, output = self.build(*args)
                self.assertEqual(code, 2, output)
                self.assertIn("unrecognized arguments", output)
                loader.assert_not_called()
        self.assertEqual(self.files(), [])

    def test_write_errors_and_unreadable_checksums_exit_2_with_a_message(self):
        plain = self.path("bench/plain.bin")
        with open(plain, "wb") as f:
            f.write(b"keep")
        os.chmod(plain, stat.S_IREAD)
        self.addCleanup(os.chmod, plain, stat.S_IWRITE)
        for out, text in ((self.path("missing/x.bin"), "NOT WRITTEN"), (plain, "NOT WRITTEN")):
            with self.subTest(out=out):
                code, output = self.build("--profile", "pn2.12", "--out", out, "--write")
                self.assertEqual(code, 2, output)
                self.assertIn(text, output)
                self.assertNotIn("Traceback", output)
        with open(self.path("experimental/BROKEN-SHA256SUMS.txt"), "w") as f:
            f.write("not a checksum line\n")
        code, output = self.build("--profile", "pn2.12", "--out", self.path("bench/x.bin"), "--write")
        self.assertEqual(code, 2, output)
        self.assertIn("REFUSING TO WRITE: the checksum files cannot be read", output)
        self.assertIn("BROKEN-SHA256SUMS.txt:1", output)
        with open(plain, "rb") as f:
            self.assertEqual(f.read(), b"keep")
        self.assertEqual(self.files(), ["bench/plain.bin"])


if __name__ == "__main__":
    unittest.main()
