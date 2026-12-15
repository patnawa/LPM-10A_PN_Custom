"""build.py --write: the raw image and its -update container together, never over a checksummed release.

Real builds into temporary Firmware File folders that hold copies of every checksum file.
"""
import contextlib
import hashlib
import io
import os
import shutil
import stat
import tempfile
import unittest
from unittest.mock import patch

import build
from lpm10a import release_guard
from profiles import PROFILES

HERE = os.path.dirname(os.path.abspath(__file__))
FW_DIR = os.path.dirname(HERE)
PN131, PN130, PN129, PN121 = (PROFILES[name].output for name in ("pn1.31", "pn1.30", "pn1.29", "pn1.21"))
VERSION_TAG = 0x0800CDE4 - 0x08006800                   # file offset of the version string (test_profiles)
BEFORE = {}


def release_files():
    """{path: (size, mtime_ns, sha256)} of every file in the real top level, experimental/ and archive/."""
    state = {}
    for folder in release_guard.SUMS_FOLDERS:
        for name in sorted(os.listdir(os.path.join(FW_DIR, folder))):
            path = os.path.join(FW_DIR, folder, name)
            if os.path.isfile(path):
                info = os.stat(path)
                with open(path, "rb") as f:
                    state[path] = (info.st_size, info.st_mtime_ns, hashlib.sha256(f.read()).hexdigest())
    return state


def setUpModule():
    BEFORE.update(release_files())


def tearDownModule():
    assert release_files() == BEFORE, "a test changed a file of the real release folders"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class TempFirmware(unittest.TestCase):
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

    def release(self, rel):
        """Copy a real release (raw image or container) into the temporary folder."""
        shutil.copyfile(os.path.join(FW_DIR, rel), self.path(rel))
        return self.path(rel)

    def put(self, rel, data):
        with open(self.path(rel), "wb") as f:
            f.write(data)
        return self.path(rel)

    def state(self, *paths):
        result = []
        for path in paths:
            with open(path, "rb") as f:
                result.append((f.read(), os.stat(path).st_mtime_ns))
        return result

    def files(self):
        return sorted(os.path.relpath(os.path.join(d, f), self.fw).replace(os.sep, "/")
                      for d, _, names in os.walk(self.fw) for f in names
                      if not release_guard.is_sums_file(f))

    def build(self, *args):
        output = io.StringIO()
        with patch("sys.argv", ["build.py", *args]), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(output):
            try:
                code = build.main()
            except SystemExit as exit:
                code = exit.code
        return code, output.getvalue()


class PairIsWrittenTogether(TempFirmware):
    def setUp(self):
        super().setUp()
        self.raw = self.put("bench/rx.bin", b"previous raw")
        self.update = self.put("bench/rx-update.bin", b"previous update")
        self.addCleanup(lambda: [os.chmod(p, stat.S_IWRITE) for p in (self.raw, self.update)])

    def fail_on(self, name, error):
        replace = os.replace

        def fail(source, target):
            if os.path.basename(target) == name:
                raise error
            return replace(source, target)
        return patch.object(release_guard.os, "replace", side_effect=fail)

    def test_a_failure_on_the_container_leaves_both_files(self):
        before = self.state(self.raw, self.update)
        with self.fail_on("rx-update.bin", OSError("injected container failure")):
            code, output = self.build("--profile", "pn1.30", "--out", self.raw, "--write")
        self.assertEqual(code, 2, output)
        self.assertIn("NOT WRITTEN (neither file changed): injected container failure", output)
        self.assertEqual(self.state(self.raw, self.update), before)
        self.assertEqual(self.files(), ["bench/rx-update.bin", "bench/rx.bin"])

    def test_an_interruption_leaves_both_files(self):
        before = self.state(self.raw, self.update)
        with self.fail_on("rx-update.bin", KeyboardInterrupt()), self.assertRaises(KeyboardInterrupt):
            self.build("--profile", "pn1.30", "--out", self.raw, "--write")
        self.assertEqual(self.state(self.raw, self.update), before)
        self.assertEqual(self.files(), ["bench/rx-update.bin", "bench/rx.bin"])

    def test_a_read_only_container_is_refused_before_the_raw_image_changes(self):
        os.chmod(self.update, stat.S_IREAD)
        before = self.state(self.raw, self.update)
        code, output = self.build("--profile", "pn1.30", "--out", self.raw, "--write")
        self.assertEqual(code, 2, output)
        self.assertIn("NOT WRITTEN (neither file changed)", output)
        self.assertIn("read-only", output)
        self.assertEqual(self.state(self.raw, self.update), before)

    def test_both_files_written_when_nothing_fails(self):
        code, output = self.build("--profile", "pn1.30", "--out", self.raw, "--write")
        self.assertEqual(code, 0, output)
        with open(os.path.join(FW_DIR, PN130), "rb") as f:
            raw = f.read()
        self.assertEqual(self.state(self.raw, self.update)[0][0], raw)
        self.assertEqual(self.state(self.raw, self.update)[1][0], build.wrap(raw))
        self.assertIn(f"sha256 {sha(raw)}", output)
        self.assertIn(f"sha256 {sha(build.wrap(raw))}", output)
        self.assertEqual(self.files(), ["bench/rx-update.bin", "bench/rx.bin"])


class ReleasedNames(TempFirmware):
    def test_another_profile_is_refused_under_a_release_pair(self):
        raw, update = self.release(PN131), self.release(build.update_path(PN131))     # the published RX pair
        before = self.state(raw, update)
        code, output = self.build("--profile", "pn1.30", "--out", raw, "--write")
        self.assertEqual(code, 2, output)
        for line in ("experimental/RX-PN1.31-SHA256SUMS.txt:1 lists APP_LPM-10RX_PN1.31-resilient.bin "
                     "(the name being written)",
                     "experimental/RX-PN1.31-SHA256SUMS.txt:2 lists APP_LPM-10RX_PN1.31-resilient-update.bin "
                     "(the name being written)",
                     "SHA256SUMS.txt:2 lists APP_LPM-10RX_PN1.31-resilient-update.bin (the name being written)"):
            self.assertIn(line, output)
        self.assertEqual(self.state(raw, update), before)

    def test_replace_release_writes_both_and_names_every_line_to_update(self):
        raw, update = self.release(PN131), self.release(build.update_path(PN131))
        code, output = self.build("--profile", "pn1.30", "--out", raw, "--write", "--replace-release")
        self.assertEqual(code, 0, output)
        with open(os.path.join(FW_DIR, PN130), "rb") as f:
            new = f.read()
        self.assertEqual([data for data, _ in self.state(raw, update)], [new, build.wrap(new)])
        for line in (f"update experimental/RX-PN1.31-SHA256SUMS.txt:1: APP_LPM-10RX_PN1.31-resilient.bin is now "
                     f"sha256 {sha(new)}",
                     f"update SHA256SUMS.txt:2: APP_LPM-10RX_PN1.31-resilient-update.bin is now "
                     f"sha256 {sha(build.wrap(new))}"):
            self.assertIn(line, output)

    def test_identical_rebuild_of_a_release_pair_is_written(self):
        raw, update = self.release(PN130), self.release(build.update_path(PN130))
        before = self.state(raw, update)
        code, output = self.build("--profile", "pn1.30", "--write")
        self.assertEqual(code, 0, output)
        self.assertEqual([data for data, _ in self.state(raw, update)], [data for data, _ in before])

    def test_historical_pn121_profile_still_writes_its_own_names(self):
        code, output = self.build("--profile", "pn1.21", "--write")
        self.assertEqual(code, 0, output)
        index = release_guard.listed(self.fw)
        for rel in (PN121, build.update_path(PN121)):
            with self.subTest(rel=rel), open(self.path(rel), "rb") as f:
                self.assertEqual({digest for _, digest, _ in index[release_guard.name_key(rel)]}, {sha(f.read())})
        self.assertEqual(self.files(), sorted([PN121, build.update_path(PN121)]))

    def test_drifted_profile_is_refused_wherever_it_writes(self):
        real = build.apply_profile

        def drifted(img, prof, log=None):
            real(img, prof, log)
            img.data[VERSION_TAG] ^= 0x20
        raw = self.release(PN130)
        before = self.state(raw)
        for args in ((), ("--out", self.path("bench/drift.bin"))):
            with self.subTest(args=args), patch.object(build, "apply_profile", drifted):
                code, output = self.build("--profile", "pn1.30", *args, "--write")
                self.assertEqual(code, 2, output)
                self.assertIn("lists APP_LPM-10RX_PN1.30-clean-strength.bin (the release this build must reproduce)", output)
                self.assertIn("lists APP_LPM-10RX_PN1.30-clean-strength-update.bin (the release this build must reproduce)",
                              output)
                self.assertEqual(self.state(raw), before)
                self.assertEqual(self.files(), [PN130])

    def test_every_profile_raw_image_is_pinned_by_a_checksum_line(self):
        index = release_guard.listed(FW_DIR)
        for prof in PROFILES.values():
            with self.subTest(profile=prof.name), open(os.path.join(FW_DIR, prof.output), "rb") as f:
                lines = index.get(release_guard.name_key(prof.output), [])
                self.assertTrue(lines, f"{prof.output} is in no *SHA256SUMS*.txt file")
                self.assertEqual({digest for _, digest, _ in lines}, {sha(f.read())})


class Options(TempFirmware):
    def test_out_ending_in_update_is_refused_before_building_when_writing(self):
        for out in ("bench/rx-update.bin", "bench/RX-UPDATE.BIN", "bench/rx-update", "bench/../bench/rx-Update.bin"):
            with self.subTest(out=out), patch.object(build, "Image") as loader:
                code, output = self.build("--profile", "pn1.30", "--out", self.path(out), "--write")
                self.assertEqual(code, 2, output)
                self.assertIn("choose a name that does not end in -update", output)
                loader.assert_not_called()
        code, output = self.build("--profile", "pn1.30", "--out", self.path("bench/rx-update.bin"))     # dry run
        self.assertEqual(code, 0, output)
        self.assertEqual(self.files(), [])

    def test_abbreviated_options_are_rejected_before_the_stock_image_is_loaded(self):
        for args in (("--w",), ("--writ",), ("--prof", "pn1.30"), ("--write", "--replace"), ("--write", "--repl")):
            with self.subTest(args=args), patch.object(build, "Image") as loader:
                code, output = self.build(*args)
                self.assertEqual(code, 2, output)
                self.assertIn("unrecognized arguments", output)
                loader.assert_not_called()
        self.assertEqual(self.files(), [])

    def test_dry_runs_never_consult_the_checksum_files(self):
        with patch.object(build.release_guard, "check", side_effect=AssertionError("consulted")), \
                patch.object(build.release_guard, "replace_files", side_effect=AssertionError("written")):
            for args in (("--profile", "pn1.29", "--out", self.path(PN130)), ("--replace-release",), ("--default",)):
                with self.subTest(args=args):
                    code, output = self.build(*args)
                    self.assertEqual(code, 0, output)
                    self.assertIn("(dry run -- pass --write to emit the file)", output)
        self.assertEqual(self.files(), [])

    def test_write_errors_and_unreadable_checksums_exit_2_with_a_message(self):
        code, output = self.build("--profile", "pn1.30", "--out", self.path("missing/rx.bin"), "--write")
        self.assertEqual(code, 2, output)
        self.assertIn("NOT WRITTEN (neither file changed)", output)
        with open(self.path("archive/BROKEN-SHA256SUMS.txt"), "w") as f:
            f.write("0" * 64 + "\n")
        code, output = self.build("--profile", "pn1.30", "--out", self.path("bench/rx.bin"), "--write")
        self.assertEqual(code, 2, output)
        self.assertIn("REFUSING TO WRITE: the checksum files cannot be read", output)
        self.assertIn("BROKEN-SHA256SUMS.txt:1", output)
        self.assertNotIn("Traceback", output)
        self.assertEqual(self.files(), [])


if __name__ == "__main__":
    unittest.main()
