"""Safety guards that no other test exercised (python -m unittest test_guards).

A mutation run (each guard replaced by `if False:`) passed the whole suite for every guard here.
Each test pins one guard: an input that breaks only that rule is refused, and where the rule is a
limit, the largest legal value on each side is still accepted (and, for branches, encoded and
decoded by Capstone to the requested target).  Synthetic inputs only: no vendor image is read and
nothing is written outside a temporary folder.
"""
import contextlib
import hashlib
import io
import os
import struct
import tempfile
import unittest
from unittest.mock import patch as mock_patch

from lpm10a import symbols as S
from lpm10a.image import EXTEND_PAGE, Image, PatchError
from lpm10a.thumb import COND, AsmError, assemble, verify

FLAG_PAGE = S.CONSTS["BOOTFLAG_PAGE"]       # bootloader flag page; the settings page follows it
ORG = 0x08067C98                            # stock end of payload, 4-aligned (as in test_thumb)
PC = ORG + 4                                # branch and literal offsets are relative to this


def container(payload_len, file_len, off=S.FILE_PAYLOAD_OFF, end=None):
    """A zero-filled TX container whose header says what the arguments say."""
    data = bytearray(file_len)
    data[:8] = b"fixture\0"
    struct.pack_into("<III", data, 0x20, off, payload_len, off + payload_len - 1 if end is None else end)
    return data


def target(code):
    """Capstone's view of one branch: (mnemonic, target address)."""
    (_, _, text), = verify(code, ORG)
    mnemonic, _, operands = text.partition(" ")
    return mnemonic, int(operands.split("#")[-1], 16)


class ContainerGuards(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "fixture.bin")

    def load(self, data):
        with open(self.path, "wb") as f:
            f.write(data)
        return Image(self.path)

    def test_header_offset_and_end_fields_must_match_the_layout(self):
        self.assertEqual(self.load(container(0x100, 0x3000)).payload_len, 0x100)
        for off, end in ((0x800, 0x8FF), (0x2000, 0x20FF), (0x1000, 0x10FE), (0x1000, 0x1100)):
            with self.subTest(payload_off=hex(off), payload_end=hex(end)), \
                    self.assertRaisesRegex(PatchError, "container layout"):
                self.load(container(0x100, 0x3000, off=off, end=end))

    def test_payload_may_end_at_but_not_overlap_the_bootloader_pages(self):
        room = FLAG_PAGE - S.APP_BASE
        self.assertEqual(self.load(container(room, S.FILE_PAYLOAD_OFF + room)).cave_start, FLAG_PAGE)
        for length in (room + 4, room + S.SECTOR):
            with self.subTest(payload_len=hex(length)), self.assertRaisesRegex(PatchError, "bootloader"):
                self.load(container(length, S.FILE_PAYLOAD_OFF + length))

    def test_a_non_zero_byte_in_the_cave_is_refused(self):
        # payload 0x100 bytes: the cave is the rest of its 2 KB sector, file offsets 0x1100..0x17FF
        data = container(0x100, 0x1800)
        data[0x10FF] = 0xA5                                    # last payload byte, not cave
        img = self.load(data)
        self.assertEqual((img.cave_start, img.cave_end), (S.APP_BASE + 0x100, S.APP_BASE + S.SECTOR))
        for offset in (0x1100, 0x1400, 0x17FF):                # first, a middle and the last cave byte
            broken = bytearray(data)
            broken[offset] = 0x01
            with self.subTest(offset=hex(offset)), self.assertRaisesRegex(PatchError, "cave is not empty"):
                self.load(broken)

    def test_extend_may_fill_up_to_but_never_into_the_bootloader_pages(self):
        file_end = FLAG_PAGE - EXTEND_PAGE                     # room for exactly one more page
        payload = file_end - S.APP_BASE - 0x700                # its cave reaches the end of the file
        img = self.load(container(payload, S.FILE_PAYLOAD_OFF + file_end - S.APP_BASE))
        self.assertEqual(img.cave_end, img.file_end)
        self.assertEqual(img.extend(), FLAG_PAGE)
        size = len(img.data)
        with self.assertRaisesRegex(PatchError, "bootloader"):
            img.extend()
        self.assertEqual((len(img.data), img.cave_end, img.extended), (size, FLAG_PAGE, EXTEND_PAGE))


class BranchRanges(unittest.TestCase):
    """Both ends of every branch range assemble exactly; one step further is an AsmError, never a wrap."""

    def assert_range(self, source, legal, illegal, mnemonic=None):
        for delta, encoding in legal.items():
            with self.subTest(source=source, delta=delta):
                code = assemble(ORG, source.format(PC + delta))
                self.assertEqual(code, encoding)
                found, address = target(code)
                self.assertEqual(address, PC + delta)
                if mnemonic:
                    self.assertEqual(found, mnemonic)
        for delta in illegal:
            with self.subTest(source=source, delta=delta), self.assertRaisesRegex(AsmError, "out of range"):
                assemble(ORG, source.format(PC + delta))

    def test_b_reaches_minus_2048_and_plus_2046(self):
        self.assert_range("b {:#x}", {2046: struct.pack("<H", 0xE3FF), -2048: struct.pack("<H", 0xE400)},
                          (2048, -2050), "b")

    def test_bw_and_bl_reach_minus_16_mib_and_plus_16_mib_minus_2(self):
        for mnemonic, low in (("b.w", 0x9000), ("bl", 0xD000)):
            self.assert_range(mnemonic + " {:#x}",
                              {(1 << 24) - 2: struct.pack("<HH", 0xF3FF, low | 0x07FF),
                               -(1 << 24): struct.pack("<HH", 0xF400, low)},
                              (1 << 24, -(1 << 24) - 2), mnemonic)

    def test_conditional_branches_reach_minus_256_and_plus_254(self):
        for condition, field in COND.items():
            self.assert_range(f"b{condition} {{:#x}}",
                              {254: struct.pack("<H", 0xD000 | field << 8 | 0x7F),
                               -256: struct.pack("<H", 0xD000 | field << 8 | 0x80)},
                              (256, -258))

    def test_cbz_and_cbnz_reach_0_to_126_forward_only(self):
        for mnemonic, base in (("cbz", 0xB100), ("cbnz", 0xB900)):
            self.assert_range(mnemonic + " r3, {:#x}",
                              {0: struct.pack("<H", base | 3), 126: struct.pack("<H", base | 0x200 | 0x1F << 3 | 3)},
                              (128, -2), mnemonic)

    def test_ldr_literal_reaches_1020_bytes_and_no_further(self):
        # ldr at ORG (4-aligned) loads from ORG + 4 + offset; the pool follows the filler, 4-aligned
        code = assemble(ORG, "ldr r5, =0x12345678\n.space 1022")
        self.assertEqual(code[:2], struct.pack("<H", 0x4800 | 5 << 8 | 1020 // 4))
        self.assertEqual(verify(code[:2], ORG)[0][2], "ldr r5, [pc, #0x3fc]")
        self.assertEqual(code[PC + 1020 - ORG:], struct.pack("<I", 0x12345678))
        with self.assertRaisesRegex(AsmError, "out of LDR range"):
            assemble(ORG, "ldr r5, =0x12345678\n.space 1026")


class StockDigestGuard(unittest.TestCase):
    """build.py refuses a stock image whose SHA-256 is not the pinned V2.0.7 digest, before any patch
    runs.  A dry run of the default (latest) profile loads a synthetic stock file through the real
    loader; the registered patches are replaced by recorders.  No vendor image is read and, as a dry
    run, nothing is written."""
    stock = bytes(container(0x100, 0x1800))            # a well-formed container, but not V2.0.7

    def run_build(self, pinned=None):
        import build
        applied, registry = [], []
        for original in build.patches.REGISTRY:
            def record(img, pid=original.pid):
                applied.append(pid)
            for field in ("pid", "title", "risk", "default", "group", "requires"):
                setattr(record, field, getattr(original, field))
            registry.append(record)
        with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
            path = os.path.join(folder, "stock.bin")
            with open(path, "wb") as f:
                f.write(self.stock)
            stack.enter_context(mock_patch.dict(os.environ))
            os.environ.pop("LPM10A_STOCK", None)
            stack.enter_context(mock_patch("sys.argv", ["build.py"]))
            stack.enter_context(mock_patch.object(build, "STOCK", path))
            stack.enter_context(mock_patch.object(build.patches, "REGISTRY", registry))
            if pinned:
                stack.enter_context(mock_patch.object(build, "STOCK_SHA", pinned))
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
