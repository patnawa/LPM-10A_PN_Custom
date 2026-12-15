"""verify_release.py: an update file must be an update container, and every profile's default
lookup either verifies one or says how to verify the profile's raw image."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lpm10rx.container import wrap
from lpm10rx.image import PatchError
from profiles import LATEST, PROFILES
import verify_release

REAL_FW = verify_release.FW


def run(argv):
    """verify_release.main(argv) -> (exit status, everything it printed)."""
    output = io.StringIO()
    with redirect_stdout(output), redirect_stderr(output):
        try:
            status = verify_release.main(argv)
        except SystemExit as stop:
            status = stop.code
    return status, output.getvalue()


def update_name(output):
    """build.py's update container name for a raw image path."""
    output = Path(output)
    return output.parent / (output.stem + "-update.bin")


class UpdateNames(unittest.TestCase):
    """Synthetic rebuild, as in test_release_integrity.ReleaseVerifier."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.profile = SimpleNamespace(name="pn1.test")
        self.expected = b"expected raw"
        stock = b"synthetic stock"
        self.addCleanup(patch.stopall)
        patch.object(verify_release, "Image", return_value=SimpleNamespace(original=stock, data=self.expected)).start()
        patch.object(verify_release.S, "STOCK_SHA256", hashlib.sha256(stock).hexdigest()).start()
        patch.object(verify_release, "apply_profile").start()

    def test_a_raw_image_under_an_update_name_fails(self):
        path = self.folder / "APP_LPM-10RX_PN1.99-fixture-update.bin"
        path.write_bytes(self.expected)
        with self.assertRaisesRegex(PatchError, "not an update container"):
            verify_release.verify_release(path, self.profile)
        path.write_bytes(wrap(self.expected))
        self.assertEqual(verify_release.verify_release(path, self.profile)[0], "update container")

    def test_a_required_container_rejects_a_raw_image_under_any_name(self):
        path = self.folder / "release.bin"
        path.write_bytes(self.expected)
        with self.assertRaisesRegex(PatchError, "not an update container"):
            verify_release.verify_release(path, self.profile, require_container=True)
        self.assertEqual(verify_release.verify_release(path, self.profile)[0], "raw image")

    def test_pn121_raw_image_name_is_not_an_update_name(self):
        raw = Path(PROFILES["pn1.21"].output).name
        self.assertTrue(raw.endswith("-update.bin"), raw)
        self.assertFalse(verify_release.is_update_name(raw))
        self.assertTrue(verify_release.is_update_name(update_name(raw)))
        path = self.folder / raw
        path.write_bytes(self.expected)
        self.assertEqual(verify_release.verify_release(path, self.profile)[0], "raw image")


class ReleaseFolder(unittest.TestCase):
    """Real rebuilds against copies of the repository's release files in a temporary folder."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "experimental").mkdir()
        lookup = patch.object(verify_release, "FW", self.root)
        lookup.start()
        self.addCleanup(lookup.stop)

    def place(self, source, target):
        path = self.root / target
        shutil.copyfile(REAL_FW / source, path)
        return path

    def test_a_raw_image_under_the_latest_update_name_fails(self):
        raw = PROFILES[LATEST].output
        update = self.place(raw, update_name(raw))
        for argv in ([], [str(update)]):
            with self.subTest(argv=argv):
                status, text = run(argv + ["--profile", LATEST])
                self.assertEqual(status, 1, text)
                self.assertIn("not an update container", text)
        self.place(update_name(raw), update_name(raw))
        status, text = run([])
        self.assertEqual(status, 0, text)
        self.assertIn(f"{update} (update container)", text)

    def test_a_profile_without_update_container_fails_clearly(self):
        profile = PROFILES["pn1.9"]
        raw = self.place(profile.output, profile.output)
        status, text = run(["--profile", "pn1.9"])
        self.assertEqual(status, 1, text)
        self.assertIn("no update container for pn1.9", text)
        name = update_name(profile.output).name
        for folder in (self.root, self.root / "experimental", self.root / "archive"):
            self.assertIn(str(folder / name), text)
        self.assertIn(f'python verify_release.py "{raw}" --profile pn1.9', text)
        status, text = run([str(raw), "--profile", "pn1.9"])
        self.assertEqual(status, 0, text)
        self.assertIn("(raw image)", text)

    def test_pn121_raw_image_and_its_container(self):
        output = PROFILES["pn1.21"].output
        raw = self.place(output, output)
        update = self.place(update_name(output), update_name(output))
        status, text = run(["--profile", "pn1.21"])
        self.assertEqual(status, 0, text)
        self.assertIn(f"{update} (update container)", text)
        status, text = run([str(raw), "--profile", "pn1.21"])
        self.assertEqual(status, 0, text)
        self.assertIn(f"{raw} (raw image)", text)


class EveryProfile(unittest.TestCase):
    def test_default_lookup_verifies_a_container_or_names_the_raw_image(self):
        for name, profile in PROFILES.items():
            with self.subTest(profile=name):
                status, text = run(["--profile", name])
                if status == 0:
                    self.assertIn("(update container)", text)
                    continue
                self.assertIn(f"no update container for {name}", text)
                raw = REAL_FW / profile.output
                self.assertIn(f'python verify_release.py "{raw}" --profile {name}', text)
                status, text = run([str(raw), "--profile", name])
                self.assertEqual(status, 0, text)
                self.assertIn("(raw image)", text)


if __name__ == "__main__":
    unittest.main()
