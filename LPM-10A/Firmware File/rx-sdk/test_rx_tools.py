"""RX tools read what they claim: update containers as their raw image, function bodies that end
where the next function starts, the flash routines under their real names, the bit-band alias in
boot_emu, the ADC grid in verify.py, every level-display profile in steady_probe, and stage labels
that do not claim a hardware validation."""
import collections
import contextlib
import io
import os
from pathlib import Path
import runpy
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from unicorn import Uc, UC_ARCH_ARM, UC_HOOK_MEM_WRITE, UC_MEM_READ, UC_MEM_WRITE, UC_MODE_MCLASS, UC_MODE_THUMB
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_SP

from lpm10rx import symbols as S
from lpm10rx.container import wrap
from lpm10rx.image import Image, STOCK_NAME
import profiles
import steady_probe

HERE = Path(__file__).resolve().parent
FW = HERE.parent
LATEST_RAW = FW / profiles.PROFILES[profiles.LATEST].output
LATEST_UPDATE = LATEST_RAW.with_name(LATEST_RAW.stem + "-update.bin")
PN10 = FW / "archive" / "APP_LPM-10RX_PN1.0.bin"     # verify.py's default image


def tool(*args):
    """Run an rx-sdk command-line tool -> (exit status, stdout, stderr)."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    done = subprocess.run([sys.executable, *map(str, args)], cwd=HERE, env=env,
                          capture_output=True, encoding="utf-8", timeout=600)
    return done.returncode, done.stdout, done.stderr


def check_lines(text):
    return [line for line in text.splitlines() if line.lstrip().startswith("[")]


class ContainerInput(unittest.TestCase):
    def test_disasm_lists_the_raw_image_inside_a_container(self):
        status, raw, _ = tool("disasm.py", "funcs", LATEST_RAW)
        self.assertEqual(status, 0)
        status, wrapped, note = tool("disasm.py", "funcs", LATEST_UPDATE)
        self.assertEqual(status, 0, note)
        self.assertEqual(wrapped, raw)
        self.assertIn("is an update container", note)

    def test_boot_emu_boots_the_raw_image_inside_a_container(self):
        status, raw, _ = tool("boot_emu.py", LATEST_RAW)
        self.assertEqual(status, 0)
        status, wrapped, error = tool("boot_emu.py", LATEST_UPDATE)
        self.assertEqual(status, 0, error)
        self.assertIn("(update container: its", wrapped.splitlines()[0])
        self.assertEqual(wrapped.splitlines()[1:], raw.splitlines()[1:])

    def test_verify_checks_the_raw_image_inside_a_container(self):
        with tempfile.TemporaryDirectory() as temp:
            update = Path(temp) / "APP_LPM-10RX_PN1.0-update.bin"
            update.write_bytes(wrap(PN10.read_bytes()))
            status, raw, _ = tool("verify.py", PN10)
            self.assertEqual(status, 0, raw)
            status, wrapped, error = tool("verify.py", update)
        self.assertEqual(status, 0, wrapped + error)
        self.assertIn("the raw image inside this update container", wrapped)
        self.assertIn("ALL CHECKS PASSED", wrapped)
        self.assertEqual(check_lines(wrapped), check_lines(raw))

    def test_a_damaged_container_is_an_error_not_code(self):
        with tempfile.TemporaryDirectory() as temp:
            damaged = Path(temp) / "APP_LPM-10RX_PN1.0-update.bin"
            damaged.write_bytes(wrap(PN10.read_bytes())[:-1])
            for command in (("disasm.py", "funcs", damaged), ("boot_emu.py", damaged), ("verify.py", damaged)):
                with self.subTest(tool=command[0]):
                    status, _, error = tool(*command)
                    self.assertEqual(status, 1, error)
                    self.assertIn("is a damaged update container", error)
                    self.assertNotIn("Traceback", error)


class DisasmBodies(unittest.TestCase):
    def test_no_instruction_belongs_to_two_functions(self):
        for image in (None, LATEST_RAW):
            with self.subTest(image=image and image.name), \
                    patch.object(sys, "argv", ["disasm.py"] + ([str(image)] if image else [])):
                disasm = runpy.run_path(str(HERE / "disasm.py"), run_name="disasm")
                funcs, _ = disasm["discover"]()
                owners = collections.Counter(i.address for body in funcs.values() for i in body)
                self.assertEqual([hex(address) for address, count in owners.items() if count > 1], [])

    def test_xref_names_a_call_site_once_under_its_own_function(self):
        status, text, _ = tool("disasm.py", "xref", "08007BA8")          # flash_unlock
        self.assertEqual(status, 0)
        self.assertEqual([line.strip() for line in text.splitlines() if "0x0800B936" in line],
                         ["bl   at 0x0800B936 in version_page_write"])


FLASH = 0x40022000                                       # AC +0, KEY +4, STS +0xC, CTRL +0x10
RETURN = 0x08000100                                      # mapped, never executed: the routine returns here


def call_flash(name, *args, sts=0, ac=0, limit=10_000):
    """Run the stock routine named `name` -> (r0, [(FLASH offset, value written)], {register: value})."""
    uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
    uc.mem_map(0x08000000, 0x20000)
    uc.mem_write(S.APP_BASE, Image(FW / STOCK_NAME).original)
    uc.mem_map(0x20000000, 0x10000)
    uc.mem_map(FLASH, 0x1000)
    uc.mem_write(FLASH, struct.pack("<I", ac))
    uc.mem_write(FLASH + 0xC, struct.pack("<I", sts))
    writes = []
    uc.hook_add(UC_HOOK_MEM_WRITE, lambda uc, access, address, size, value, data:
                writes.append((address - FLASH, value)), begin=FLASH, end=FLASH + 0xFFF)
    for register, value in zip((UC_ARM_REG_R0, UC_ARM_REG_R1), args):
        uc.reg_write(register, value)
    uc.reg_write(UC_ARM_REG_SP, 0x20010000)
    uc.reg_write(UC_ARM_REG_LR, RETURN | 1)
    uc.emu_start(S.FUNCS_BY_NAME[name] | 1, RETURN, count=limit)
    if uc.reg_read(UC_ARM_REG_PC) != RETURN:
        raise AssertionError(f"{name} did not return within {limit} instructions")
    registers = {offset: struct.unpack("<I", uc.mem_read(FLASH + offset, 4))[0] for offset in (0, 4, 0xC, 0x10)}
    return uc.reg_read(UC_ARM_REG_R0), writes, registers


class FlashRoutineNames(unittest.TestCase):
    def test_flash_unlock_writes_the_two_key_values(self):
        _, writes, _ = call_flash("flash_unlock")
        self.assertEqual(writes, [(4, 0x45670123), (4, 0xCDEF89AB)])

    def test_flash_clear_flags_writes_ones_to_the_status_flags_and_no_key(self):
        _, writes, registers = call_flash("flash_clear_flags", sts=0x1)
        self.assertEqual(registers[0xC], 0x7D)          # STS |= 0x7C (write-one-to-clear on the chip)
        self.assertEqual([offset for offset, _ in writes], [0xC])

    def test_flash_get_status_returns_at_once(self):
        for sts, status in ((0x01, 1), (0x00, 6), (0x20, 6), (0x04, 3), (0x08, 4), (0x10, 5), (0x40, 7)):
            with self.subTest(sts=hex(sts)):
                self.assertEqual(call_flash("flash_get_status", sts=sts, limit=100)[0], status)

    def test_flash_set_latency_sets_the_latency_field(self):
        _, _, registers = call_flash("flash_set_latency", 2, ac=0x1FF)
        self.assertEqual(registers[0], 0xFA)

    def test_flash_wait_for_last_operation_polls_until_timeout(self):
        self.assertEqual(call_flash("flash_wait_for_last_operation", 5, sts=0x1)[0], 10)
        self.assertEqual(call_flash("flash_wait_for_last_operation", 5, sts=0x0)[0], 6)


class BootEmuBitBand(unittest.TestCase):
    def test_the_alias_reaches_bit_24_of_rcc_ctrl(self):
        with patch.object(sys, "argv", ["boot_emu.py"]), contextlib.redirect_stdout(io.StringIO()):
            emu = runpy.run_path(str(HERE / "boot_emu.py"), run_name="boot_emu")
        uc, on_bitband = emu["uc"], emu["on_bitband"]
        rcc_ctrl, pllen = 0x40021000, 0x42000000 + 0x21000 * 32 + 24 * 4   # 0x42420060, as rcc_enable_pll writes it

        def ctrl():
            return struct.unpack("<I", uc.mem_read(rcc_ctrl, 4))[0]
        booted = ctrl()
        self.assertTrue(booted & (1 << 24) and booted & 1, hex(booted))
        on_bitband(uc, UC_MEM_WRITE, pllen, 4, 0, None)
        self.assertEqual(ctrl(), booted & ~(1 << 24))
        on_bitband(uc, UC_MEM_READ, pllen, 4, 0, None)
        self.assertEqual(struct.unpack("<I", uc.mem_read(pllen, 4))[0], 0)
        on_bitband(uc, UC_MEM_WRITE, pllen, 4, 1, None)
        self.assertEqual(ctrl(), booted)


class VerifyAdcGrid(unittest.TestCase):
    def test_the_grid_is_measured_on_the_image(self):
        image = bytearray(PN10.read_bytes())
        movw = 0x0800779C - S.APP_BASE                   # movw r1, #6600: the battery routine's mV scale
        self.assertEqual(image[movw:movw + 4].hex(), "41f6c811")
        image[movw:movw + 4] = bytes.fromhex("41f6c911")  # movw r1, #6601
        with tempfile.TemporaryDirectory() as temp:
            altered = Path(temp) / "altered.bin"
            altered.write_bytes(image)
            _, good, _ = tool("verify.py", PN10)
            status, bad, _ = tool("verify.py", altered)

        def grid(text):
            return next(line.strip() for line in text.splitlines() if "ADC grid" in line)
        self.assertTrue(grid(good).startswith("[ok  ]"), grid(good))
        self.assertIn("count 2110 -> 3399 mV, state/count 2/1; count 2111 -> 3401 mV, state/count 1/0", grid(good))
        self.assertEqual(status, 1)
        self.assertTrue(grid(bad).startswith("[FAIL]"), grid(bad))
        self.assertIn("count 2110 -> 3400 mV", grid(bad))


class SteadyProbeProfiles(unittest.TestCase):
    def test_every_level_display_profile_is_a_choice(self):
        choices = set(steady_probe.CHOICES)
        self.assertLessEqual({"pn1.29", "pn1.30", "pn1.31", profiles.LATEST}, choices)
        self.assertLessEqual(choices, set(profiles.PROFILES))
        self.assertNotIn("pn1.28", choices)              # PN1.27-based: no level display to read
        self.assertEqual(steady_probe.DEFAULT_BUILDS, ("pn1.29", "pn1.30"))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
            steady_probe.main(["pn1.24"])
        self.assertEqual(stop.exception.code, 2)

    def test_default_builds_are_the_former_builders_images(self):
        import clean_strength
        import level_display
        with contextlib.redirect_stdout(io.StringIO()):
            pn129, pn130 = level_display.build_candidate(), clean_strength.build_candidate()
        self.assertEqual(steady_probe.build("pn1.29"), (bytes(pn129.data), pn129.level_display["curve"]))
        self.assertEqual(steady_probe.build("pn1.30"), (bytes(pn130.data), pn130.clean_strength["curve"]))

    def test_pn131_can_be_probed(self):
        import rx_resilient
        with contextlib.redirect_stdout(io.StringIO()):
            pn131 = rx_resilient.build_candidate()
        self.assertEqual(steady_probe.build("pn1.31"), (bytes(pn131.data), pn131.clean_strength["curve"]))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(steady_probe.main(["pn1.31", "--amp", "1000", "--end", "1500"]), 0)
        line, = output.getvalue().splitlines()
        self.assertTrue(line.startswith("pn1.31 mode 0 knob 4095 amp   1000: gain steps"), line)
        self.assertRegex(line, r"; [1-9]\d* windows after 1000 ms;")


class StageLabels(unittest.TestCase):
    def test_lazy_stages_do_not_claim_a_validation(self):
        stages = [p.module for p in profiles.PROFILES.values() if isinstance(p.module, profiles.ReleaseStage)]
        self.assertGreater(len(stages), 5)
        self.assertEqual({stage.risk for stage in stages}, {"stage"})

    def test_build_listing_labels_the_latest_stages_as_stages(self):
        import build
        with patch.object(sys, "argv", ["build.py", "--profile", profiles.LATEST]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(build.main(), 0)
        text = output.getvalue()
        self.assertNotIn("[validated", text)
        self.assertRegex(text, r"\[stage\s*\] rx-resilient")


if __name__ == "__main__":
    unittest.main()
