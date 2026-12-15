"""Safety guards that no other test exercised (python -m unittest test_guards).

A mutation run (each guard replaced by `if False:`) passed the whole suite for every guard here.
Each test pins one guard: an input that breaks only that rule is refused, and where the rule is a
limit, the largest legal value is still accepted.  Synthetic inputs only: no vendor image is read
and nothing is written outside a temporary folder.
"""
import contextlib
import hashlib
import io
import os
import struct
import tempfile
import unittest
from unittest.mock import patch as mock_patch

from lpm10rx import container
from lpm10rx import symbols as S
from lpm10rx.image import Image, PatchError

RAW = (bytes(range(256)) * 103)[:S.APP_SIZE]       # stock-sized; its last word is non-zero
PAYLOAD_END = container.HEADER_SIZE + len(RAW)      # file offset just past the payload


class UnwrapGuards(unittest.TestCase):
    def setUp(self):
        self.valid = container.wrap(RAW)
        self.assertEqual(container.unwrap(self.valid), (container.DEFAULT_NAME, RAW))
        self.assertLess(PAYLOAD_END, len(self.valid))    # there is zero padding after the payload

    def broken(self, offset):
        data = bytearray(self.valid)
        data[offset] = 0x01
        return bytes(data)

    def test_header_padding_must_be_zero(self):
        for offset in (0x2C, 0x800, container.HEADER_SIZE - 1):      # first, a middle and the last byte
            with self.subTest(offset=hex(offset)), self.assertRaisesRegex(ValueError, "header padding"):
                container.unwrap(self.broken(offset))

    def test_nothing_but_zeros_may_follow_the_declared_payload(self):
        for offset in (PAYLOAD_END, len(self.valid) - 1):            # first and last padding byte
            with self.subTest(offset=hex(offset)), self.assertRaisesRegex(ValueError, "length disagrees"):
                container.unwrap(self.broken(offset))
        # a payload_len one word short (end field consistent) would silently drop the image's last word
        short = bytearray(self.valid)
        struct.pack_into("<II", short, 0x24, len(RAW) - 4, PAYLOAD_END - 5)
        with self.assertRaisesRegex(ValueError, "length disagrees"):
            container.unwrap(bytes(short))


class ExtendGuard(unittest.TestCase):
    def test_extend_may_reach_but_not_pass_extend_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "fixture.bin")
            with open(path, "wb") as f:
                f.write(bytes(S.APP_SIZE))
            with mock_patch("lpm10rx.image.require_stock", return_value=path):
                img = Image(path)
        start = S.APP_BASE + S.APP_SIZE
        room = S.EXTEND_LIMIT - start
        with self.assertRaisesRegex(PatchError, "EXTEND_LIMIT"):
            img.extend(room + 4)
        self.assertEqual((len(img.data), img.log), (S.APP_SIZE, []))  # refused before anything was appended
        self.assertEqual(img.extend(room), start)
        self.assertEqual(S.APP_BASE + len(img.data), S.EXTEND_LIMIT)
        with self.assertRaisesRegex(PatchError, "EXTEND_LIMIT"):
            img.extend(4)


class StockDigestGuard(unittest.TestCase):
    """build.py refuses a stock image whose SHA-256 is not the pinned V3.0.0 digest, before any patch
    or release stage runs.  A dry run of the default (latest) profile loads a synthetic stock file
    through the real loader; registered patches and release stages are replaced by recorders.  No
    vendor image is read and, as a dry run, nothing is written."""
    stock = bytes(S.APP_SIZE)                          # stock-sized, but not V3.0.0

    def run_build(self, pinned=None):
        import build
        import profiles
        applied, registry = [], []
        for original in build.patches.REGISTRY:
            def record(img, pid=original.pid):
                applied.append(pid)
            for field in ("pid", "title", "risk", "default", "group"):
                setattr(record, field, getattr(original, field))
            registry.append(record)

        def stage(stage_self, img):
            applied.append(stage_self.pid)
        with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
            path = os.path.join(folder, "stock.bin")       # not the vendor file name: loaded as given
            with open(path, "wb") as f:
                f.write(self.stock)
            stack.enter_context(mock_patch.dict(os.environ))
            os.environ.pop("LPM10RX_STOCK", None)
            stack.enter_context(mock_patch("sys.argv", ["build.py"]))
            stack.enter_context(mock_patch.object(build, "STOCK", path))
            stack.enter_context(mock_patch.object(build.patches, "REGISTRY", registry))
            stack.enter_context(mock_patch.object(profiles.ReleaseStage, "__call__", stage))
            if pinned:
                stack.enter_context(mock_patch.object(build.S, "STOCK_SHA256", pinned))
            text = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            code = build.main()
        return code, applied, text.getvalue()

    def test_wrong_stock_digest_is_refused_before_any_patch(self):
        code, applied, text = self.run_build()
        self.assertEqual(code, 2)
        self.assertRegex(text, "(?i)refus")
        self.assertEqual(applied, [])

    def test_the_same_build_runs_once_the_digest_matches(self):
        from profiles import LATEST, PROFILES, profile_patches
        code, applied, _ = self.run_build(hashlib.sha256(self.stock).hexdigest())
        self.assertEqual(code, 0)
        self.assertEqual(applied, [p.pid for p in profile_patches(PROFILES[LATEST])])


if __name__ == "__main__":
    unittest.main()
