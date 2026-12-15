"""PN2.35 candidate on real firmware code: Cable envelopes across every stock discard path.

Each defect test also runs the exact PN2.34 parent through the same fixture and asserts its
wrong behaviour (negative control). Executed for real: the GUI task loop from the instruction
after xQueueReceive (0x0800F474) to after the stock cleanup (0x0800F72A), battery_shutdown_active,
the battery UI update, battery_tick, GUI_MSG_SEND, Action_key_Process, the measurement routines
and, where named, heap_4's pvPortMalloc / vPortFree. Fixtures: queue storage, RTOS delay, LCD
transport, the battery millivolt / charger readings and the far end.
Only code hooks and unmapped-access fault hooks are installed (no load/store hooks), and the new
routines contain no IT block, so Unicorn's IT-block memory-hook hazard cannot arise.
"""
import contextlib
import hashlib
import io
import struct
import types
import unittest
from functools import lru_cache
from unittest import mock

from capstone import Cs, CS_ARCH_ARM, CS_MODE_THUMB, CS_MODE_MCLASS
from unicorn import (UcError, UC_HOOK_CODE, UC_HOOK_MEM_READ_UNMAPPED, UC_HOOK_MEM_WRITE_UNMAPPED,
                     UC_HOOK_MEM_FETCH_UNMAPPED)
from unicorn.arm_const import (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_R4,
                               UC_ARM_REG_R5, UC_ARM_REG_R6, UC_ARM_REG_R7, UC_ARM_REG_R8, UC_ARM_REG_R9,
                               UC_ARM_REG_R10, UC_ARM_REG_R11, UC_ARM_REG_R12, UC_ARM_REG_SP, UC_ARM_REG_LR,
                               UC_ARM_REG_PC, UC_ARM_REG_PRIMASK)

import cable_check as CC
import test_cable_session as T
from test_cable_check import SWITCH, RX, switch_end, rx_end
from thai.engine import MAGIC, GUI_MSG_SEND

GUI_AFTER_RECV, GUI_LOOP_BACK, GUI_SP = 0x0800F474, 0x0800F72A, 0x2000E000 - 0x18
KEY_SP, SVC_SP, COUNT_SP, ABI_SP = 0x2000C000, 0x2000C800, 0x2000D000, 0x2000B800
SHUTDOWN_ACTIVE, TEST_IN_PROGRESS, CHARGER_STATE = 0x0800E40C, 0x080130A8, 0x08010918
BATT_CTR, BATT_TICK = 0x2000003D, 0x0800DD34
VPORTFREE, PVPORTMALLOC, XQUEUE_SEND, XQUEUE_RECV = 0x0801C6F8, 0x0801C388, 0x0801CAA0, 0x0801CBB8
HEAP = (0x20001028, 0x2000D028)                             # heap_4 ucHeap
HEAP_FREE_BYTES, HEAP_FREES = 0x20000200, 0x2000020C        # xFreeBytesRemaining / successful frees
KEY_OK, KEY_BACK, KEY_LEFT = 4, 0, 1
CAPACITY = 20                                               # xQueueGenericCreate(0x14, 8)
BATTERY_ICON = (179, 7, 209, 17)                            # the only pixels a charger changes on these screens
LABELS = ('Test Start', 'Test Retry')
CALLEE = (UC_ARM_REG_R4, UC_ARM_REG_R5, UC_ARM_REG_R6, UC_ARM_REG_R7, UC_ARM_REG_R8, UC_ARM_REG_R9,
          UC_ARM_REG_R10, UC_ARM_REG_R11)
SENTINEL = {reg: 0xA4000000 + 0x111111 * n for n, reg in enumerate(CALLEE)}
NAMES = {SWITCH: 'Switch', RX: 'RX unit'}
_md = Cs(CS_ARCH_ARM, CS_MODE_THUMB | CS_MODE_MCLASS)


@lru_cache(maxsize=1)
def images():
    """The candidate Image (never modified), its PN2.34 parent and the owner-tested PN2.33."""
    import cable_safe
    import cable_session
    import cable_session_guard
    with contextlib.redirect_stdout(io.StringIO()):
        img = cable_session.build_candidate()
        parent, parent_ram, parent_cave = bytes(img.data), list(img.ram_allocs), img.cave_ptr
        cable_session_guard.apply(img).finalize()
        pn233 = bytes(cable_safe.build_candidate().data)
    return types.SimpleNamespace(img=img, data=bytes(img.data), parent=parent, parent_ram=parent_ram,
                                 parent_cave=parent_cave, pn233=pn233)


def env(inner, mode, epoch, b3=0):
    return bytes([0x42, inner, mode, b3]) + struct.pack('<I', epoch)


def raw(mid, word1=0, b1=0):
    return bytes([mid, b1, 0, 0]) + struct.pack('<I', word1)


def norm(packet):
    """GUI_MSG_SEND never writes bytes 2..3 of its item (stack garbage); envelopes define all 8."""
    return packet if packet[0] == 0x42 else packet[:2] + bytes(2) + packet[4:]


def outside_icon(fb):
    x0, y0, x1, y1 = BATTERY_ICON
    return [[v for x, v in enumerate(row) if not (x0 <= x <= x1 and y0 <= y <= y1)] for y, row in enumerate(fb)]


class Rig:
    """test_cable_session.SessionHarness with complete GUI-task iterations and the real GUI_MSG_SEND."""

    def __init__(self, data, *, mode=SWITCH, armed=True, real_heap=False, capacity=None, lang=1):
        far = switch_end() if mode == SWITCH else rx_end()
        self.h = h = T.SessionHarness(data, mode=mode, armed=armed, reading=far, lang=lang)
        self.s = s = h.s
        self.uc = uc = s.uc
        s.at.pop(GUI_MSG_SEND, None)                  # real GUI_MSG_SEND: raw 8-byte items into the queue model
        s.recording = False
        s.at[SHUTDOWN_ACTIVE] = s.at[TEST_IN_PROGRESS] = lambda uc_: True      # their real instructions run
        self.real_heap = real_heap
        self.frees, self.popped, self.fault = [], [], None
        s.at[VPORTFREE] = self._free
        uc.hook_add(UC_HOOK_MEM_READ_UNMAPPED | UC_HOOK_MEM_WRITE_UNMAPPED | UC_HOOK_MEM_FETCH_UNMAPPED,
                    self._unmapped)
        if real_heap:
            s.at[PVPORTMALLOC] = lambda uc_: True
            self.nested(VPORTFREE, self.nested(PVPORTMALLOC, 8))              # heap_4 initialised
            self.frees.clear()
        if capacity:
            self._capacity(capacity)

    def _free(self, uc):
        self.frees.append(uc.reg_read(UC_ARM_REG_R0))
        return self.real_heap                         # True: heap_4's vPortFree runs; False: the scene stub returns

    def _unmapped(self, uc, access, address, size, value, user_data):
        self.fault = (address, uc.reg_read(UC_ARM_REG_PC))
        return False

    def _capacity(self, capacity):
        s, h = self.s, self.h
        plain = s.at[XQUEUE_SEND]

        def send(uc):
            if s.arg(0) == T.GUI_HANDLE and len(h.gui) >= capacity:
                s.ret(0)                              # errQUEUE_FULL: every GUI sender uses a zero timeout
                return True
            return plain(uc)

        def receive(uc):
            if s.arg(0) == T.GUI_HANDLE and h.gui:
                packet = h.gui.pop(0)[1]
                uc.mem_write(s.arg(1), packet)
                self.popped.append(norm(packet))
                s.ret(1)
                return True
            return False
        s.at[XQUEUE_SEND], s.at[XQUEUE_RECV] = send, receive

    # -- state -----------------------------------------------------------------------------------
    def life(self):
        return struct.unpack('<4I', self.uc.mem_read(images().img.cable_session['state'], 16))

    def set_life(self, epoch, pending, accepted, enabled=1):
        self.uc.mem_write(images().img.cable_session['state'], struct.pack('<4I', epoch, pending, accepted, enabled))

    def b(self, addr):
        return self.uc.mem_read(addr, 1)[0]

    def heap(self):
        return struct.unpack('<I', self.uc.mem_read(HEAP_FREE_BYTES, 4))[0], \
            struct.unpack('<I', self.uc.mem_read(HEAP_FREES, 4))[0]

    def queued(self):
        return [norm(packet) for kind, packet in self.h.gui]

    def texts(self, since=0):
        return [t for k, t, x, y, fg, ex in self.s.log[since:] if t.strip()]

    def labels(self, since=0):
        return [t for t in self.texts(since) if t in LABELS]

    # -- other tasks -------------------------------------------------------------------------------
    def nested(self, fn, *args, sp=SVC_SP):
        uc = self.uc
        context = uc.context_save()
        uc.reg_write(UC_ARM_REG_SP, sp)
        uc.reg_write(UC_ARM_REG_LR, MAGIC | 1)
        for reg, value in zip((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3), args):
            uc.reg_write(reg, value)
        try:
            uc.emu_start(fn | 1, MAGIC, count=80_000_000)
            assert uc.reg_read(UC_ARM_REG_PC) == MAGIC
            assert uc.reg_read(UC_ARM_REG_SP) == sp
            assert uc.reg_read(UC_ARM_REG_PRIMASK) == 0
            return uc.reg_read(UC_ARM_REG_R0)
        finally:
            uc.context_restore(context)

    def key(self, key):
        """A real click event through Action_key_Process on the event task's stack (PN2.33: and its COUNT task)."""
        self.s.w8(0x20003240, key, 3)
        self.nested(T.ACTION, 0x20003240, sp=KEY_SP)
        self.count()

    def count(self):
        while self.h.count:
            self.uc.mem_write(0x20003210, self.h.count.pop(0))
            self.nested(T.COUNT_HANDLER, 0x20003210, sp=COUNT_SP)

    def post(self, mid, payload=0, length=0):
        """What another task does: the real GUI_MSG_SEND(mid, payload, length)."""
        self.nested(GUI_MSG_SEND, mid, payload, length)

    def charger_connected(self):
        s = self.s
        s.at[CHARGER_STATE] = lambda uc: (s.ret(1), True)[1]

    # -- the GUI task -------------------------------------------------------------------------------
    def gui_one(self, packet=None):
        """One complete GUI-task iteration for the oldest queued item (or the given one)."""
        if packet is None:
            kind, packet = self.h.gui.pop(0)
            assert kind == 'raw'
        uc = self.uc
        uc.mem_write(GUI_SP + 8, packet)
        uc.reg_write(UC_ARM_REG_SP, GUI_SP)
        uc.reg_write(UC_ARM_REG_LR, MAGIC | 1)
        keep = {reg: 0xC0DE0000 + n for n, reg in enumerate(CALLEE)}
        for reg, value in keep.items():
            uc.reg_write(reg, value)
        self.fault = None
        try:
            uc.emu_start(GUI_AFTER_RECV | 1, GUI_LOOP_BACK, count=80_000_000)
        except UcError as error:
            uc.reg_write(UC_ARM_REG_PRIMASK, 0)
            return dict(fault=(str(error), self.fault), item=bytes(uc.mem_read(GUI_SP + 8, 8)))
        assert uc.reg_read(UC_ARM_REG_PC) == GUI_LOOP_BACK
        assert uc.reg_read(UC_ARM_REG_SP) == GUI_SP
        assert uc.reg_read(UC_ARM_REG_PRIMASK) == 0
        assert all(uc.reg_read(reg) == value for reg, value in keep.items()), 'r4-r11 changed'
        self.count()
        return dict(fault=None, item=bytes(uc.mem_read(GUI_SP + 8, 8)))

    def gui_all(self):
        for _ in range(64):
            if not self.h.gui:
                return
            result = self.gui_one()
            assert result['fault'] is None, result
        raise AssertionError('GUI queue did not drain')

    def low_battery_countdown(self):
        """Three low 1 Hz battery readings; the third arms the 30 s shutdown countdown and its warning."""
        self.s.vals['mv'] = 3000
        for _ in range(3):
            self.post(4)
            self.gui_all()
        assert self.b(BATT_CTR) == 30


class Candidate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = images()
        cls.img, cls.parent, cls.data, cls.pn233 = cls.build.img, cls.build.parent, cls.build.data, cls.build.pn233
        cls.info = cls.img.cable_session_guard
        cls.state = cls.img.cable_session['state']


class Build(Candidate):
    def test_exact_parent_and_only_listed_sites_versions_header_and_appended_code_change(self):
        import cable_session_guard as G
        from lpm10a import symbols
        from lpm10a.thumb import assemble
        self.assertEqual(hashlib.sha256(self.parent).hexdigest(), G.PARENT_SHA256)
        f = self.img.f
        allowed = set(range(0x24, 0x2C))
        for site, old in self.info['expected'].items():
            allowed.update(range(f(site), f(site) + len(old) // 2))
        for site in G.VERSION_SITES:
            allowed.update(range(f(site), f(site) + 8))
        end = f(self.info['parent_end'])
        self.assertEqual(self.info['parent_end'], self.build.parent_cave)
        self.assertEqual({i for i in range(end) if self.parent[i] != self.data[i]} - allowed, set())
        self.assertEqual(self.data[f(self.img.cave_ptr):], self.parent[f(self.img.cave_ptr):])
        self.assertEqual(len(self.data), len(self.parent))
        self.assertEqual(self.data[:32], self.parent[:32], 'bootloader-facing name unchanged')
        self.assertEqual(self.img.ram_allocs, self.build.parent_ram, 'no RAM beyond PN2.34 session state')
        self.assertLess(self.img.cave_ptr, symbols.CONSTS['BOOTFLAG_PAGE'])
        new = {G.DROP_SITE: f"bl {self.info['battery']}\nnop", G.POP_SITE: f"bl {self.info['popped']}",
               G.RECOVERY_SITE: f"bl {self.info['recovery']}", G.QUEUE_SITE: f"bl {self.info['put']}",
               **{site: f"bl {self.info['retry']}" for site in G.RETRY_SITES}}
        for site, source in new.items():
            code = assemble(site, source)
            self.assertEqual(self.img.read(site, len(code)), code)
        for site in G.VERSION_SITES:
            self.assertEqual(self.img.read(site, 8), b'PN2.35\0\0')
        session = self.img.cable_session
        self.assertEqual(G.QUEUE_SITE, session['send'] + 0x20)
        self.assertEqual((G.PARENT['notify_active'], G.PARENT['state']), (session['notify_active'], session['state']))

    def test_wrong_parent_double_apply_and_changed_guarded_bytes_fail_before_any_change(self):
        import cable_safe
        import cable_session
        import cable_session_guard as G
        from lpm10a.image import PatchError

        def snapshot(image):
            return bytes(image.data), image.cave_ptr, image.payload_len, len(image.log), list(image.ram_allocs), \
                getattr(image, 'cable_session_guard', None)

        with contextlib.redirect_stdout(io.StringIO()):
            pn233 = cable_safe.build_candidate()
            twice = G.apply(cable_session.build_candidate()).finalize()
            img = cable_session.build_candidate()
        for wrong in (pn233, twice):
            before = snapshot(wrong)
            with self.assertRaises(PatchError):
                G.apply(wrong)
            self.assertEqual(snapshot(wrong), before)
        for site, old in {**G.CONTEXT, **G.EXPECTED}.items():
            for byte in range(len(old) // 2):
                with self.subTest(site=hex(site), byte=byte):
                    o = img.f(site) + byte
                    img.data[o] ^= 0xFF
                    before = snapshot(img)
                    with mock.patch.object(G, 'PARENT_SHA256', hashlib.sha256(bytes(img.data)).hexdigest()):
                        with self.assertRaisesRegex(PatchError, 'unexpected code'):
                            G.apply(img)
                    self.assertEqual(snapshot(img), before)
                    img.data[o] ^= 0xFF
        img.cave_ptr += 4                               # unfinalized allocation: finalize() would touch the header
        before = snapshot(img)
        with self.assertRaises(PatchError):
            G.apply(img)
        self.assertEqual(snapshot(img), before)
        img.cave_ptr -= 4
        img.cable_session['send'] += 4
        before = snapshot(img)
        with self.assertRaisesRegex(PatchError, 'pinned layout'):
            G.apply(img)
        self.assertEqual(snapshot(img), before)
        img.cable_session['send'] -= 4
        self.assertEqual(bytes(G.apply(img).finalize().data), self.data, 'rejected attempts left the image usable')

    def test_new_routines_are_plain_thumb(self):
        """No IT block; even branch targets inside the routine or at a reviewed entry point; sp only in
        push / pop / add|sub sp,#imm / mov rN,sp; pc only as a literal base or pop target."""
        session = self.img.cable_session
        external = {self.info['forget'], self.info['dispose'], VPORTFREE, XQUEUE_SEND, XQUEUE_RECV,
                    session['send'], session['notify_active']}
        conditions = ('eq', 'ne', 'lo', 'hs', 'hi', 'ls', 'lt', 'ge', 'gt', 'le', 'mi', 'pl', 'vs', 'vc')
        for name, start, end, insns in routines(self.img):
            with self.subTest(routine=name):
                self.assertEqual(start % 4, 0)
                self.assertTrue(insns)
                for insn in insns:
                    text = f'{insn.address:#x}: {insn.mnemonic} {insn.op_str}'
                    self.assertFalse(insn.mnemonic.startswith('it'), text)
                    if insn.mnemonic in ('b', 'bl', 'b.w') or (insn.mnemonic[:1] == 'b'
                                                              and insn.mnemonic[1:] in conditions):
                        target = int(insn.op_str.lstrip('#'), 16)
                        self.assertEqual(target % 2, 0, text)
                        self.assertTrue(start <= target < end or target in external, text)
                    if 'sp' in insn.op_str:
                        self.assertTrue(insn.mnemonic in ('push', 'pop')
                                        or insn.op_str.startswith('sp, #') and insn.mnemonic in ('add', 'sub')
                                        or insn.mnemonic == 'mov' and insn.op_str.endswith(', sp'), text)
                    if 'pc' in insn.op_str:
                        self.assertTrue(insn.mnemonic == 'ldr' and '[pc, #' in insn.op_str
                                        or insn.mnemonic == 'pop', text)


def routines(img):
    """(name, start, end, instructions before the literal pool) of every routine the candidate added."""
    info = img.cable_session_guard
    names = sorted((info[k], k) for k in ('forget', 'dispose', 'popped', 'battery', 'recovery', 'retry', 'put'))
    bounds = [a for a, _ in names] + [img.cave_ptr]
    out = []
    for (start, name), end in zip(names, bounds[1:]):
        insns = list(_md.disasm(img.read(start, end - start), start))
        pool = [((i.address + 4) & ~3) + int(i.op_str.split('#')[1].rstrip(']'), 16)
                for i in insns if i.mnemonic == 'ldr' and '[pc, #' in i.op_str]
        code_end = min(pool) if pool else end
        insns = [i for i in insns if i.address < code_end]
        while insns and insns[-1].bytes == b'\0\0':
            insns.pop()
        out.append((name, start, end, insns))
    return out


class CountdownDiscard(Candidate):
    """F1: stock rewrites every non-battery item to 0xFF before PN2.34's dispatcher hook."""

    def drop(self, data, packet, *, real_heap=False, life=None):
        r = Rig(data, mode=SWITCH, armed=True, real_heap=real_heap)
        if life:
            r.set_life(*life)
        r.uc.mem_write(BATT_CTR, bytes([30]))           # the low-battery countdown is running
        before = [row[:] for row in r.s.fb]
        return r, r.gui_one(packet), before

    def test_dropped_envelopes_free_nothing_and_keep_the_screen(self):
        for epoch in (1, 123456):
            for inner in (0x0F, 0x10, 0x11, 0x12, 0x37):
                packet = env(inner, 0x10, epoch)
                for data, fixed in ((self.parent, False), (self.data, True)):
                    with self.subTest(epoch=epoch, inner=hex(inner), candidate=fixed):
                        r, result, before = self.drop(data, packet, life=(epoch, 0, epoch))
                        self.assertIsNone(result['fault'])
                        self.assertTrue(r.s.fb == before)
                        self.assertEqual(r.life(), (epoch, 0, epoch, 1))
                        if fixed:
                            self.assertEqual(r.frees, [])
                            self.assertEqual(result['item'], bytes([0xFF]) + packet[1:4] + bytes(4))
                        else:
                            self.assertEqual(r.frees, [epoch], 'negative control: PN2.34 frees the epoch')
                            self.assertEqual(result['item'], bytes([0xFF]) + packet[1:])

    def test_real_vportfree_is_never_called_with_an_epoch(self):
        for epoch in (1, 123456):
            for inner in (0x0F, 0x10, 0x11, 0x12, 0x37):
                packet = env(inner, 0x10, epoch)
                with self.subTest(epoch=epoch, inner=hex(inner)):
                    r, result, _ = self.drop(self.data, packet, real_heap=True, life=(epoch, 0, epoch))
                    self.assertIsNone(result['fault'])
                    self.assertEqual(r.frees, [])
                    r, result, _ = self.drop(self.parent, packet, real_heap=True, life=(epoch, 0, epoch))
                    self.assertEqual(r.frees, [epoch])
                    self.assertIsNotNone(result['fault'], 'negative control: heap_4 faults on the epoch')
                    self.assertIsNotNone(result['fault'][1], 'the fault is an unmapped access')

    def test_start_claim_released_only_for_the_current_visits_start(self):
        epoch = 7
        cases = [(env(0x11, 0x10, epoch), 0), (env(0x11, 0x01, epoch), 0), (env(0x11, 0x10, epoch - 1), 1),
                 (env(0x11, 0x10, epoch + 1), 1), (env(0x0F, 0x10, epoch), 1), (env(0x10, 0x10, epoch), 1),
                 (env(0x12, 0x10, epoch), 1), (env(0x37, 0x10, epoch), 1), (raw(0x11), 1)]
        for packet, pending in cases:
            with self.subTest(packet=packet.hex()):
                r, result, _ = self.drop(self.data, packet, life=(epoch, 1, epoch))
                self.assertEqual((r.life(), r.frees), ((epoch, pending, epoch, 1), []))
                r, result, _ = self.drop(self.parent, packet, life=(epoch, 1, epoch))
                self.assertEqual(r.life()[1], 1, 'negative control: PN2.34 never releases it')

    def test_battery_message_runs_and_other_messages_drop_exactly_as_the_parent(self):
        payload = b'Length 12.3 m\0\0\0'
        for packet in (raw(4), raw(0x36), raw(0x0F), raw(0x10), raw(0x11), raw(0x12), raw(0x37), 'payload'):
            outcomes = []
            for data in (self.parent, self.data):
                r = Rig(data, mode=SWITCH, armed=True, real_heap=True)
                r.uc.mem_write(BATT_CTR, bytes([30]))
                item, p = packet, None
                if packet == 'payload':
                    p = r.nested(PVPORTMALLOC, len(payload))
                    r.uc.mem_write(p, payload)
                    item = raw(0x40, p, len(payload))
                heap = r.heap()
                result = r.gui_one(item)
                ram = bytes(r.uc.mem_read(0x20000000, 0x10000))
                ram = ram[:GUI_SP - 0x400 - 0x20000000] + ram[GUI_SP - 0x20000000:]
                outcomes.append((result, r.frees, r.heap(), r.s.fb, ram, r.texts(), r.queued()))
                with self.subTest(packet=item.hex(), candidate=data is self.data):
                    self.assertIsNone(result['fault'])
                    self.assertEqual(result['item'][0], 4 if item[0] == 4 else 0xFF)
                    self.assertEqual(r.frees, [p] if p else [])
                    self.assertEqual(r.heap()[1], heap[1] + (1 if p else 0), 'heap_4 frees the payload once')
            self.assertTrue(outcomes[0] == outcomes[1], f'{item.hex()}: candidate differs from PN2.34')

    def test_ok_starts_a_test_after_charger_recovery_without_back(self):
        for mode in (SWITCH, RX):
            for data, fixed in ((self.parent, False), (self.data, True)):
                with self.subTest(mode=NAMES[mode], candidate=fixed):
                    r = Rig(data, mode=mode, armed=True)
                    r.key(KEY_OK)
                    r.gui_all()
                    self.assertEqual(r.h.routines, [NAMES[mode]])
                    r.s.vals['mv'] = 3000
                    for _ in range(2):
                        r.post(4)
                        r.gui_all()
                    self.assertEqual(r.b(BATT_CTR), 0xFF)
                    r.post(4)                         # the third low reading is queued ...
                    r.key(KEY_OK)                     # ... and OK lands before the GUI task handles it
                    epoch = r.life()[0]
                    self.assertEqual(r.queued(), [raw(4), env(0x11, mode | 0x10, epoch)])
                    self.assertIsNone(r.gui_one()['fault'])
                    self.assertEqual(r.b(BATT_CTR), 30)
                    self.assertIsNone(r.gui_one()['fault'])
                    self.assertEqual(r.frees, [] if fixed else [epoch])
                    self.assertEqual(r.life()[1], 0 if fixed else 1)
                    r.key(KEY_OK)
                    self.assertEqual(r.h.gui, [], 'keys are ignored during the countdown')
                    r.charger_connected()
                    r.nested(BATT_TICK)
                    r.gui_all()
                    self.assertEqual(r.b(BATT_CTR), 0xFF)
                    r.h.routines.clear()
                    r.key(KEY_OK)
                    r.gui_all()
                    self.assertEqual(r.h.routines, [NAMES[mode]] if fixed else [],
                                     'PN2.34 negative control: OK does nothing until Back')


class RecoveryRedraw(Candidate):
    """F2: charger connected during the countdown; stock battery_tick posts a raw 0x10."""

    def recover(self, data, mode, armed, tested):
        r = Rig(data, mode=mode, armed=armed)
        if tested:
            r.key(KEY_OK)
            r.gui_all()
        before = [row[:] for row in r.s.fb]
        r.low_battery_countdown()
        warning = [row[:] for row in r.s.fb]
        r.charger_connected()
        mark = len(r.s.log)
        r.nested(BATT_TICK)
        queued = r.queued()
        r.gui_all()
        return r, before, warning, queued, r.texts(mark)

    def test_recovery_redraws_selector_or_armed_screen_in_both_modes(self):
        for mode in (SWITCH, RX):
            for armed, tested in ((False, False), (True, False), (True, True)):
                with self.subTest(mode=NAMES[mode], armed=armed, tested=tested):
                    r, before, warning, queued, texts = self.recover(self.data, mode, armed, tested)
                    current = mode | (0x10 if armed else 0)
                    self.assertEqual(r.b(CC.MODE), current)
                    self.assertFalse(outside_icon(warning) == outside_icon(before), 'the warning was shown')
                    self.assertEqual(queued, [raw(0x36), env(0x10 if armed else 0x0F, current, r.life()[0])])
                    self.assertEqual(texts, ['Cable Test', 'Cable Test', LABELS[tested]] if armed
                                     else ['Cable Test', 'Switch', 'RX unit'])
                    if tested:
                        old = self.recover(self.pn233, mode, armed, tested)[0]
                        self.assertTrue(r.s.fb == old.s.fb, 'same redraw as the owner-tested PN2.33')
                    else:
                        self.assertTrue(outside_icon(r.s.fb) == outside_icon(before), 'screen fully restored')
                    self.assertEqual(r.life()[2], r.life()[0], 'the GUI accepted the current visit')
                    p, before, _, queued, texts = self.recover(self.parent, mode, armed, tested)
                    self.assertEqual(queued, [raw(0x36), raw(0x10)])
                    self.assertEqual(texts, ['Cable Test'], 'negative control: PN2.34 draws the frame only')
                    self.assertFalse(outside_icon(p.s.fb) == outside_icon(before))

    def test_recovery_posts_nothing_outside_an_open_cable_visit(self):
        r = Rig(self.data, mode=SWITCH, armed=True)
        epoch = r.life()[0]
        r.set_life(epoch, 0, epoch, enabled=0)
        r.low_battery_countdown()
        r.charger_connected()
        r.nested(BATT_TICK)
        self.assertEqual(r.queued(), [raw(0x36)])


class QueueFull(Candidate):
    """F3: GUI_MSG_SEND drops the oldest item of a full queue; PN2.34's send had no drop-oldest."""

    def fill(self, r, count, mid=4):
        for _ in range(count):
            r.post(mid)

    def test_popped_start_envelope_frees_nothing_and_releases_its_claim(self):
        for real_heap in (False, True):
            for data, fixed in ((self.parent, False), (self.data, True)):
                with self.subTest(real_heap=real_heap, candidate=fixed):
                    r = Rig(data, mode=SWITCH, armed=True, capacity=CAPACITY, real_heap=real_heap)
                    r.key(KEY_OK)
                    epoch = r.life()[0]
                    self.assertEqual(r.life()[1], 1)
                    self.fill(r, CAPACITY - 1)
                    self.assertEqual(len(r.h.gui), CAPACITY)
                    if real_heap and not fixed:
                        with self.assertRaises(UcError):
                            r.post(4)                 # negative control: heap_4 faults on the epoch
                        self.assertEqual(r.frees, [epoch])
                        continue
                    r.post(4)                         # the 21st message: stock drops the oldest
                    self.assertEqual(r.popped, [env(0x11, 0x10, epoch)])
                    self.assertEqual(r.frees, [] if fixed else [epoch])
                    self.assertEqual(r.life()[1], 0 if fixed else 1)
                    r.gui_all()
                    self.assertEqual(r.h.routines, [])
                    r.key(KEY_OK)
                    r.gui_all()
                    self.assertEqual(r.h.routines, ['Switch'] if fixed else [], 'pending claim released')

    def test_popped_older_start_and_redraw_envelopes_never_release_a_newer_claim(self):
        for packet in (env(0x11, 0x10, 6), env(0x10, 0x10, 7), env(0x12, 0x10, 7), env(0x37, 0x10, 7)):
            with self.subTest(packet=packet.hex()):
                r = Rig(self.data, mode=SWITCH, armed=True, capacity=CAPACITY)
                r.set_life(7, 1, 7)
                r.h.gui.append(('raw', packet))
                self.fill(r, CAPACITY - 1)
                r.post(4)
                self.assertEqual((r.popped, r.frees, r.life()), ([packet], [], (7, 1, 7, 1)))

    def test_popped_heap_payload_is_freed_exactly_once_by_heap_4(self):
        payload = bytes(range(16))
        for data in (self.parent, self.data):
            with self.subTest(candidate=data is self.data):
                r = Rig(data, mode=SWITCH, armed=True, capacity=CAPACITY, real_heap=True)
                start = r.heap()
                r.uc.mem_write(0x2000E900, payload)
                r.post(0x38, 0x2000E900, len(payload))  # GUI_MSG_SEND copies the payload into the heap
                p = struct.unpack_from('<I', r.h.gui[0][1], 4)[0]
                self.assertTrue(HEAP[0] <= p < HEAP[1])
                self.assertEqual(bytes(r.uc.mem_read(p, 16)), payload)
                self.assertLess(r.heap()[0], start[0])
                self.fill(r, CAPACITY - 1)
                r.post(4)
                self.assertEqual(r.frees, [p])
                self.assertEqual(r.heap(), (start[0], start[1] + 1), 'all heap bytes back, one free')

    def test_full_queue_keeps_the_selector_redraw_and_test_retry(self):
        for data, fixed in ((self.parent, False), (self.data, True)):
            with self.subTest(candidate=fixed, case='selector toggle'):
                r = Rig(data, mode=SWITCH, armed=False, capacity=CAPACITY)
                self.fill(r, CAPACITY)
                r.key(KEY_LEFT)
                self.assertEqual(r.b(CC.MODE), 1)
                queued = r.queued()
                self.assertEqual(env(0x0F, 1, r.life()[0]) in queued, fixed)
                self.assertEqual(len(queued), CAPACITY)
                mark = len(r.s.log)
                r.gui_all()
                self.assertEqual(r.texts(mark), ['Switch', 'RX unit'] if fixed else [])
            with self.subTest(candidate=fixed, case='Test Retry'):
                r = Rig(data, mode=RX, armed=True, capacity=CAPACITY)
                r.key(KEY_OK)

                def fill(fixture):
                    fixture.on_delay = None
                    self.fill(r, CAPACITY - len(r.h.gui))
                r.h.on_delay = fill
                self.assertIsNone(r.gui_one()['fault'])
                self.assertEqual((r.b(CC.RETRY), len(r.h.gui)), (1, CAPACITY))
                self.assertEqual(env(0x12, 0x11, r.life()[0]) in r.queued(), fixed)
                mark = len(r.s.log)
                r.gui_all()
                self.assertEqual(r.labels(mark), ['Test Retry'] if fixed else [])

    def test_send_drop_oldest_frees_a_payload_once_and_forgets_an_envelope(self):
        payload = bytes(range(16))
        for oldest in ('payload', 'start'):
            for data, fixed in ((self.parent, False), (self.data, True)):
                with self.subTest(oldest=oldest, candidate=fixed):
                    r = Rig(data, mode=SWITCH, armed=False, capacity=CAPACITY, real_heap=True)
                    start = r.heap()
                    if oldest == 'payload':
                        # id 0x3E has no GUI handler: dispatched (PN2.34 keeps it) it is only cleaned up,
                        # i.e. its heap payload is freed; a real text box would need a well-formed payload
                        r.uc.mem_write(0x2000E900, payload)
                        r.post(0x3E, 0x2000E900, len(payload))
                        head = r.queued()[0]
                    else:
                        r.key(KEY_OK)                   # selector Start (arms); toggling below cancels it
                        head = env(0x11, 0x00, r.life()[0])
                        self.assertEqual(r.queued(), [head])
                    self.fill(r, CAPACITY - 1)
                    r.key(KEY_LEFT)                     # toggle: PN2.34 send with a full queue
                    epoch = r.life()[0]
                    self.assertEqual(r.b(CC.MODE), 1)
                    self.assertEqual(env(0x0F, 1, epoch) in r.queued(), fixed)
                    self.assertEqual(r.popped, [head] if fixed else [])
                    p = struct.unpack_from('<I', head, 4)[0] if oldest == 'payload' else None
                    self.assertEqual(r.frees, [p] if p and fixed else [])
                    self.assertEqual(r.life()[1], 0)
                    r.gui_all()
                    self.assertEqual((r.b(CC.MODE), r.h.routines), (1, []))
                    if p:                               # popped by put or dispatched: freed exactly once
                        self.assertTrue(HEAP[0] <= p < HEAP[1])
                        self.assertEqual((r.frees, r.heap()), ([p], (start[0], start[1] + 1)))


class RetryWindow(Candidate):
    """Back between BUSY = 0 and RETRY = 1 at the end of a measurement."""

    TAILS = {SWITCH: (0x0800CE7A, 0x0800CE90), RX: (0x0800CB1C, 0x0800CB32)}

    def back_at(self, data, mode, address):
        r = Rig(data, mode=mode, armed=True)
        r.key(KEY_OK)
        fired = []

        def hook(uc, addr, size, user_data):
            if not fired:
                fired.append(r.b(CC.BUSY))
                r.key(KEY_BACK)
        handle = r.uc.hook_add(UC_HOOK_CODE, hook, begin=address, end=address)
        try:
            self.assertIsNone(r.gui_one()['fault'])
        finally:
            r.uc.hook_del(handle)
        self.assertEqual(len(fired), 1)
        r.gui_all()
        state = (r.b(CC.MODE), r.b(CC.RETRY), fired[0])
        mark = len(r.s.log)
        r.key(KEY_OK)                                   # arm (or test) again: the button tells which test is next
        r.gui_all()
        return state, r.labels(mark)

    def test_back_in_the_window_leaves_test_start_for_the_next_visit(self):
        for mode in (SWITCH, RX):
            first, last = self.TAILS[mode]
            addresses = [i.address for i in _md.disasm(self.img.read(first, last - first), first)]
            window = addresses[3:6]                     # after strb BUSY=0, up to and including strb RETRY=1
            self.assertEqual((len(addresses), self.img.read(window[0], 2)), (10, b'\x01\x20'))
            for address in addresses:
                for data, fixed in ((self.parent, False), (self.data, True)):
                    with self.subTest(mode=NAMES[mode], address=hex(address), candidate=fixed):
                        (mode_after, retry, busy), labels = self.back_at(data, mode, address)
                        if busy:                        # Back during the test is ignored; OK tests again
                            self.assertEqual((mode_after, retry, labels[-1:]), (mode | 0x10, 1, ['Test Retry']))
                        elif fixed or address not in window:
                            self.assertEqual((mode_after, retry, labels), (0, 0, ['Test Start']))
                        else:
                            self.assertEqual((mode_after, retry, labels), (0, 1, ['Test Retry']),
                                             'negative control: PN2.34 leaks Test Retry')


class RoutineABI(Candidate):
    """Every new routine entered as its site enters it, across all branch outcomes."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.rig = Rig(cls.data, mode=SWITCH, armed=False)
        cls.uc, cls.s = cls.rig.uc, cls.rig.s
        cls.executed, cls.edges, cls.last = set(), set(), [None]
        cls.code = routines(cls.img)

        def trace(uc, address, size, user_data):
            if cls.last[0] is not None:
                cls.edges.add((cls.last[0], address))
            cls.executed.add(address)
            cls.last[0] = address
        cls.uc.hook_add(UC_HOOK_CODE, trace, begin=cls.info['parent_end'], end=cls.img.cave_ptr - 1)

    def setUp(self):
        self.calls = []
        self.plan = dict(send=[], receive=[])

    def recorder(self, name):
        uc = self.uc

        def fn(uc_):
            call = dict(name=name, sp=uc.reg_read(UC_ARM_REG_SP), lr=uc.reg_read(UC_ARM_REG_LR),
                        args=[uc.reg_read(r) for r in (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)],
                        primask=uc.reg_read(UC_ARM_REG_PRIMASK), regs={reg: uc.reg_read(reg) for reg in CALLEE})
            value = 0
            if name == 'send':
                call['item'] = bytes(uc.mem_read(call['args'][1], 8))
                value = self.plan['send'].pop(0)
            elif name == 'receive':
                value, item = self.plan['receive'].pop(0)
                if value:
                    uc.mem_write(call['args'][1], item)
            self.calls.append(call)
            self.s.ret(value)
            return True
        return fn

    def run_routine(self, fn, *, regs=(), primask=0, frame=b''):
        uc, s = self.uc, self.s
        area = bytearray(b'\x5A' * 0x40)
        area[:len(frame)] = frame
        uc.mem_write(ABI_SP, bytes(area))
        uc.mem_write(ABI_SP - 0x100, b'\xEE' * 0x100)
        for reg, value in SENTINEL.items():
            uc.reg_write(reg, value)
        for n, reg in enumerate((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)):
            uc.reg_write(reg, regs[n] if n < len(regs) else 0xDEAD0000 + n)
        uc.reg_write(UC_ARM_REG_R12, 0xDEAD000C)
        uc.reg_write(UC_ARM_REG_SP, ABI_SP)
        uc.reg_write(UC_ARM_REG_LR, MAGIC | 1)
        uc.reg_write(UC_ARM_REG_PRIMASK, primask)
        stubs = {VPORTFREE: self.recorder('vPortFree'), XQUEUE_SEND: self.recorder('send'),
                 XQUEUE_RECV: self.recorder('receive'),
                 self.img.cable_session['notify_active']: self.recorder('notify_active')}
        saved = {a: s.at.get(a) for a in stubs}
        s.at.update(stubs)
        ram = bytes(uc.mem_read(0x20000000, 0x10000))
        self.last[0] = None
        try:
            uc.emu_start(fn | 1, MAGIC, count=1_000_000)
        finally:
            for a, f in saved.items():
                if f is None:
                    s.at.pop(a, None)
                else:
                    s.at[a] = f
        self.assertEqual(uc.reg_read(UC_ARM_REG_PC), MAGIC)
        self.assertEqual(uc.reg_read(UC_ARM_REG_SP), ABI_SP)
        self.assertEqual({reg: uc.reg_read(reg) for reg in CALLEE}, SENTINEL, 'r4-r11')
        self.assertEqual(uc.reg_read(UC_ARM_REG_PRIMASK), primask, 'PRIMASK at return')
        for call in self.calls:
            if call['name'] in ('send', 'receive'):
                self.assertEqual(call['primask'], 0, 'queue call with interrupts masked')
        uc.reg_write(UC_ARM_REG_PRIMASK, 0)
        after = bytes(uc.mem_read(0x20000000, 0x10000))
        changed = {0x20000000 + i for i in range(0x10000) if ram[i] != after[i]}
        changed = {a for a in changed if not ABI_SP - 0x100 <= a < ABI_SP}       # the routine's own stack
        return uc.reg_read(UC_ARM_REG_R0), changed, after

    def tail_ok(self, call, primask):
        """A tail call enters its target exactly as the caller entered the routine."""
        self.assertEqual((call['sp'], call['lr'], call['primask'], call['regs']),
                         (ABI_SP, MAGIC | 1, primask, SENTINEL), call['name'])

    def expect_ram(self, changed, after, writes):
        """writes: {address: bytes} the routine must have stored; nothing else may differ."""
        wanted = set()
        for address, value in writes.items():
            self.assertEqual(after[address - 0x20000000:address - 0x20000000 + len(value)], value, hex(address))
            wanted.update(range(address, address + len(value)))
        self.assertEqual(sorted(hex(a) for a in changed - wanted), [])

    def test_forget_dispose_popped_and_battery(self):
        for epoch in (5, 0xFFFFFFFF):
            older = epoch - 1
            items = [raw(4), raw(0x36), raw(0x11), raw(0x40, 0x2000E900, 16), raw(0x12, 0x2000E910),
                     env(0x0F, 0, epoch), env(0x10, 0x10, epoch), env(0x11, 0x10, epoch), env(0x12, 0x11, epoch),
                     env(0x37, 0x10, epoch), env(0x11, 0x01, older), env(0x10, 0x10, older), env(0x11, 0x10, 1, 0xA5)]
            for pending in (0, 1):
                for item in items:
                    envelope = item[0] == 0x42
                    word1 = 0 if envelope else struct.unpack_from('<I', item, 4)[0]
                    release = envelope and item[1] == 0x11 and item[4:] == struct.pack('<I', epoch)
                    for primask in (0, 1):
                        for name in ('forget', 'dispose', 'popped', 'battery'):
                            with self.subTest(routine=name, item=item.hex(), pending=pending, primask=primask):
                                self.calls.clear()
                                self.uc.mem_write(self.state, struct.pack('<4I', epoch, pending, epoch, 1))
                                regs = (ABI_SP + 8,) if name in ('forget', 'dispose') else \
                                    (struct.unpack_from('<I', item, 4)[0],) if name == 'popped' else (item[0],)
                                _, changed, after = self.run_routine(self.info[name], regs=regs, primask=primask,
                                                                     frame=bytes(8) + item)
                                new_item = (b'\xff' if name == 'battery' else item[:1]) + item[1:4] + \
                                    struct.pack('<I', word1)
                                self.expect_ram(changed, after, {
                                    ABI_SP + 8: new_item,
                                    self.state: struct.pack('<4I', epoch, 0 if release else pending, epoch, 1)})
                                frees = [c for c in self.calls if c['name'] == 'vPortFree']
                                if name in ('dispose', 'popped') and not envelope and word1:
                                    self.assertEqual([c['args'][0] for c in frees], [word1])
                                    self.tail_ok(frees[0], primask)
                                else:
                                    self.assertEqual(frees, [])
                                self.assertEqual([c['name'] for c in self.calls if c['name'] != 'vPortFree'], [])

    def test_recovery(self):
        for enabled in (0, 1):
            for sysstate in (2, 4):
                for mode in (0x00, 0x01, 0x10, 0x11):
                    for queue in ('ok', 'full', 'stuck'):
                        live = enabled and sysstate == 4
                        for primask in ((0,) if live else (0, 1)):
                            with self.subTest(enabled=enabled, sys=sysstate, mode=mode, queue=queue, primask=primask):
                                self.calls.clear()
                                self.uc.mem_write(self.state, struct.pack('<4I', 9, 1, 8, enabled))
                                self.uc.mem_write(CC.SYSSTATE, bytes([sysstate]))
                                self.uc.mem_write(CC.MODE, bytes([mode]))
                                self.plan = dict(send={'ok': [1], 'full': [0, 1], 'stuck': [0, 0]}[queue],
                                                 receive={'ok': [], 'full': [(1, raw(4))], 'stuck': [(0, b'')]}[queue])
                                if not live:
                                    self.plan = dict(send=[], receive=[])
                                r0, changed, after = self.run_routine(self.info['recovery'], regs=(0x10, 0, 0),
                                                                      primask=primask)
                                self.expect_ram(changed, after, {})
                                if not live:
                                    self.assertEqual((r0, self.calls), (0, []))
                                    continue
                                sends = [c for c in self.calls if c['name'] == 'send']
                                item = env(0x0F if mode < 0x10 else 0x10, mode, 9)
                                self.assertEqual([(c['args'][0], c['item']) for c in sends],
                                                 [(T.GUI_HANDLE, item)] * (1 if queue == 'ok' else 2))
                                self.assertEqual(r0, 0 if queue == 'stuck' else 1)
                                self.assertEqual(self.plan, dict(send=[], receive=[]))

    def test_retry(self):
        for enabled in (0, 1):
            for sysstate in (2, 4):
                for accepted in (9, 8):
                    for retry in (0, 1):
                        for primask in (0, 1):
                            with self.subTest(enabled=enabled, sys=sysstate, accepted=accepted, retry=retry,
                                              primask=primask):
                                self.calls.clear()
                                self.uc.mem_write(self.state, struct.pack('<4I', 9, 0, accepted, enabled))
                                self.uc.mem_write(CC.SYSSTATE, bytes([sysstate]))
                                self.uc.mem_write(CC.RETRY, bytes([retry]))
                                stale = not (enabled and sysstate == 4 and accepted == 9)
                                _, changed, after = self.run_routine(self.info['retry'], regs=(0x12, 0, 0),
                                                                     primask=primask)
                                self.expect_ram(changed, after, {CC.RETRY: bytes([0 if stale else retry])})
                                self.assertEqual([c['name'] for c in self.calls], ['notify_active'])
                                self.assertEqual(self.calls[0]['args'][0], 0x12)
                                self.tail_ok(self.calls[0], primask)

    def test_put(self):
        epoch, item = 9, env(0x10, 0x10, 9)
        oldest = [raw(4), raw(0x38, 0x2000E900, 16), env(0x11, 0x10, epoch), env(0x11, 0x10, epoch - 1),
                  env(0x12, 0x10, epoch)]
        plans = [([1], [])] + [([0, second], [(1, o)]) for o in oldest for second in (1, 0)] + \
                [([0, second], [(0, b'')]) for second in (1, 0)]
        for sends, receives in plans:
            with self.subTest(sends=sends, receives=[(v, o.hex()) for v, o in receives]):
                self.calls.clear()
                self.uc.mem_write(self.state, struct.pack('<4I', epoch, 1, epoch, 1))
                self.plan = dict(send=list(sends), receive=list(receives))
                r0, changed, after = self.run_routine(self.info['put'], regs=(T.GUI_HANDLE, ABI_SP, 0, 0), frame=item)
                popped = receives[0][1] if receives and receives[0][0] else None
                release = popped is not None and popped[:2] == b'\x42\x11' and popped[4:] == struct.pack('<I', epoch)
                self.expect_ram(changed, after, {self.state: struct.pack('<4I', epoch, 0 if release else 1, epoch, 1)})
                free = popped is not None and popped[0] != 0x42 and popped[4:] != bytes(4)
                expected = ['send'] if sends == [1] else ['send', 'receive'] + (['vPortFree'] if free else []) + ['send']
                self.assertEqual([c['name'] for c in self.calls], expected)
                for call in self.calls:
                    if call['name'] == 'send':
                        self.assertEqual((call['args'], call['item']), ([T.GUI_HANDLE, ABI_SP, 0, 0], item))
                    elif call['name'] == 'receive':
                        self.assertEqual((call['args'][0], call['args'][2]), (T.GUI_HANDLE, 0))
                        self.assertTrue(ABI_SP - 0x100 <= call['args'][1] < ABI_SP)
                    elif call['name'] == 'vPortFree':
                        self.assertEqual(call['args'][0], 0x2000E900)
                self.assertEqual(r0, 1 if 1 in sends else 0)
                self.assertEqual(self.plan, dict(send=[], receive=[]))

    def test_z_every_instruction_and_both_outcomes_of_every_branch_ran(self):
        """Runs last (name order) over the trace of this class's other tests; alone it runs them first."""
        if not self.executed:
            for name in ('test_forget_dispose_popped_and_battery', 'test_put', 'test_recovery', 'test_retry'):
                getattr(self, name)()
        missing, one_sided = [], []
        for name, start, end, insns in self.code:
            for insn in insns:
                if insn.address not in self.executed:
                    missing.append(f'{name}:{insn.address:#x}')
                if insn.mnemonic[:1] == 'b' and insn.mnemonic not in ('b', 'bl', 'bx', 'b.w'):
                    target = int(insn.op_str.lstrip('#'), 16)
                    outcomes = {b for a, b in self.edges if a == insn.address}
                    if not {target, insn.address + insn.size} <= outcomes:
                        one_sided.append(f'{name}:{insn.address:#x}')
        self.assertEqual((missing, one_sided), ([], []))


class CandidateSession(T.CableSession):
    """PN2.34's own session contracts rerun on the candidate; PN2.33 stays the electrical reference."""

    @classmethod
    def setUpClass(cls):
        build = images()
        cls.img, cls.data, cls.parent = build.img, build.data, build.pn233

    test_build_changes_only_reviewed_hooks_versions_header_and_appended_code = None   # PN2.34's own layout
    test_negative_control_pn233_reproduces_both_original_symptoms = None              # PN2.33 only


class BatteryGauge(Candidate):
    """battery_ui_update's segment block (0x0800E780..0x0800E7B2) for every level and blink phase."""
    def segments(self, data, pct, blink):
        from unicorn import Uc, UC_ARCH_ARM, UC_MODE_THUMB
        f = self.img.f
        pct_addr, blink_addr = (struct.unpack_from('<I', data, f(a))[0] for a in (0x0800E79C, 0x0800E7A0))
        uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB)
        uc.mem_map(0x08000000, 0x80000)
        uc.mem_write(0x0800A000, data[f(0x0800A000):f(0x0800A000) + 0x76000])
        uc.mem_map(0x20000000, 0x10000)
        uc.mem_write(pct_addr, bytes([pct]))
        uc.mem_write(blink_addr, bytes([blink]))
        uc.reg_write(UC_ARM_REG_SP, 0x2000F000)
        uc.emu_start(0x0800E780 | 1, 0x0800E7B2)
        return uc.reg_read(UC_ARM_REG_R6) & 0xFF

    def test_ten_percent_while_charging_no_longer_requests_255_segments(self):
        for pct in range(0, 101, 10):
            for blink in (0, 1):
                with self.subTest(pct=pct, blink=blink):
                    parent = self.segments(self.parent, pct, blink)
                    expected = 1 if (pct, blink) == (10, 1) else parent
                    self.assertEqual(self.segments(self.data, pct, blink), expected)
                    if (pct, blink) == (10, 1):
                        self.assertEqual(parent, 255, 'negative control: PN2.34 wraps')
                    else:
                        self.assertLessEqual(parent, 10)


if __name__ == '__main__':
    unittest.main()
