"""Which bytes of the A/B Analog-dropout diagnostics the firmware actually uses in Analog.

Build A (impulse estimator only) differs from PN1.30 in code that only the Digital analyser
calls, so in Analog it must execute and read exactly what PN1.30 does.  Build B (publication
commit only) changes the publisher, which Analog does run.  A field result for A therefore says
nothing about the estimator: it compares PN1.30 with itself plus the larger update container.
"""
import contextlib
import hashlib
import io
import unittest

from unicorn import UC_HOOK_BLOCK, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE

import analog_drop_ablation as ab
import auto_range
import clean_strength as cs
from lpm10rx import symbols
from test_rx_followup import ANALYZERS, REQUEST
from test_rx_isolate import FieldCPU, PWM, Streams, T1_CYCLES, T5_CYCLES, TIM1
from test_scan_acquisition_timing import TIMER_COUNTER
from verify_control import MODE, SP
from verify_digital import ACTIVE


class AnalogReachability(Streams):
    """In Analog the main loop never calls the Digital analyser, so A's only code change is dead.

    Actual ARM code; ADC values, the link and interrupt arrival are modeled. This is a statement
    about which bytes the firmware uses in Analog, not a hardware result.
    """
    FIRMWARE_RAM = (0x20000000, 0x220)      # every firmware variable, below the heap and stack
    END_MS = 1500

    @classmethod
    def setUpClass(cls):
        with contextlib.redirect_stdout(io.StringIO()):
            cls.parent = bytes(cs.build_candidate().data)
            cls.images = {kind: bytes(ab.build_candidate(kind).data) for kind in ('A', 'B')}

    def changed(self, kind):
        data = self.images[kind]
        return {symbols.APP_BASE + i for i in range(len(data))
                if i >= len(self.parent) or data[i] != self.parent[i]}

    def trace(self, data, *, mode, amplitude, knob_changes=(), mode_changes=()):
        """Run the stream; return executed bytes, bytes read as data, RAM per ms and speaker edges."""
        c = FieldCPU(data, mode=mode, knob=4095)
        c.amplitude = lambda tick: amplitude(tick * T5_CYCLES / 64000)
        knob_changes, mode_changes = dict(knob_changes), dict(mode_changes)
        blocks, reads, edges, sound = set(), set(), [], [False]

        def pwm(uc, access, address, size, value, user):
            if (value != 800) != sound[0]:
                sound[0] = not sound[0]
                edges.append((c.read(TIMER_COUNTER, 4), sound[0]))

        flash = dict(begin=symbols.APP_BASE, end=symbols.APP_BASE + len(data) - 1)
        c.uc.hook_add(UC_HOOK_BLOCK, lambda uc, address, size, user: blocks.add((address, size)), **flash)
        c.uc.hook_add(UC_HOOK_MEM_READ, lambda uc, access, address, size, value, user: reads.add((address, size)),
                      **flash)
        c.uc.hook_add(UC_HOOK_MEM_WRITE, pwm, begin=PWM, end=PWM + 1)
        self.boundary(c)
        ram, steps = [], 0
        for ms in range(1, self.END_MS + 1):
            self.timers(c, ms * T1_CYCLES // T5_CYCLES - c.read(TIMER_COUNTER, 4))
            if ms in knob_changes:
                c.knob_raw = knob_changes[ms]
            if ms in mode_changes:
                c.w8(REQUEST, mode_changes[ms] + 1)
            gain = c.read(auto_range.STATE)
            self.execute(c, TIM1, stack=SP - 0x500, budget=10000)
            self.boundary(c)
            if not c.read(ACTIVE):
                self.execute(c, ANALYZERS[c.read(MODE)], budget=150000)
            steps += c.read(auto_range.STATE) != gain
            ram.append(hashlib.sha256(bytes(c.uc.mem_read(*self.FIRMWARE_RAM))).digest())
        spans = lambda items: {address + i for address, size in items for i in range(size)}
        return {'executed': spans(blocks), 'read': spans(reads), 'ram': ram, 'edges': edges,
                'gain_steps': steps, 'mode': c.read(MODE)}

    # Strong approach (the gain steps down), a knob turn, then a retreat: the owner's "moving" case.
    MOVING = dict(mode=1, amplitude=lambda ms: 30000 if ms < 700 else 400,
                  knob_changes={300: 2048, 500: 4095})

    def test_a_executes_and_reads_no_changed_byte_in_analog_and_keeps_pn130_state(self):
        old, new = self.trace(self.parent, **self.MOVING), self.trace(self.images['A'], **self.MOVING)
        self.assertGreater(old['gain_steps'], 2, 'the stream must exercise the automatic gain')
        self.assertTrue(any(on for _, on in old['edges']), 'the stream must sound')
        changed = self.changed('A')
        self.assertEqual(len(changed), 204)
        self.assertFalse(changed & new['executed'])
        self.assertFalse(changed & new['read'])
        self.assertEqual(new['ram'], old['ram'])
        self.assertEqual(new['edges'], old['edges'])

    def test_a_changes_run_only_in_digital_and_leave_no_trace_after_switching_to_analog(self):
        stream = dict(mode=0, amplitude=lambda ms: 2500, mode_changes={600: 1})
        old, new = self.trace(self.parent, **stream), self.trace(self.images['A'], **stream)
        self.assertEqual((old['mode'], new['mode']), (1, 1))
        # Not vacuous: the same hooks do see the new estimator while Digital runs.
        self.assertGreater(len(self.changed('A') & new['executed']), 150)
        self.assertEqual(new['ram'][700:], old['ram'][700:])
        self.assertEqual(new['edges'], old['edges'])

    def test_b_publication_change_is_reachable_in_analog(self):
        new = self.trace(self.images['B'], **self.MOVING)
        self.assertTrue(self.changed('B') & new['executed'], 'B, unlike A, does alter executed Analog code')


if __name__ == '__main__':
    unittest.main()
