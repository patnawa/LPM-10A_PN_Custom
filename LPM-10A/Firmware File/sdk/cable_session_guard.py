"""PN2.35: PN2.34 Cable envelopes survive every stock discard path; the battery gauge no longer wraps.

PN2.34 carries the session epoch inline in word 1 of an eight-byte GUI item.
Stock code that discards an item without dispatching it treats word 1 as a
heap payload: during the low-battery countdown the GUI task rewrites the id
to 0xFF before the dispatcher hook (0x0800F482), and GUI_MSG_SEND's
drop-oldest frees the popped item (0x0800E55E). Both now forget an envelope
instead: word 1 is cleared and a Start of the current epoch releases its
pending claim. Every other item keeps the stock behaviour (id 0xFF; vPortFree
of its payload). Keeping word 1 = epoch (rather than a word-1-free layout)
keeps all 32 epoch bits and leaves PN2.34's envelope code untouched; a
zero-word-1 layout would still strand the claim at both sites.

The charger recovery of the countdown (0x0800DDA2) posts the current visit's
redraw (selector or armed layout) as an envelope; PN2.34 drops the raw 0x10.
PN2.34's own send drops the oldest item on a full queue like GUI_MSG_SEND.
A Test Retry post from a visit that already ended clears RETRY, as PN2.33's
retry_post did, so Back in the BUSY=0..RETRY=1 window shows Test Start next.
The battery gauge's charging blink takes two segments off pct/10 for any non-zero
count; at 10 % that is 1 - 2, which uxtb turns into 255 segments (a 766-pixel fill
request). The guard becomes `cmp r6, #1` (0x0800E78C): a single segment no longer
blinks, every other level and phase is unchanged.
No electrical decision, threshold, wire colour or Cable Test rule changes.

Emulator-validated prerelease; physical device validation pending.

    python cable_session_guard.py [--write]    (dry unless --write)
"""
import argparse
import contextlib
import hashlib
import io
from pathlib import Path

from lpm10a.image import PatchError
from lpm10a.thumb import assemble
import cable_check as CC

VERSION = 'PN2.35'
OUTPUT = Path(__file__).resolve().parent.parent / 'experimental' / 'LPM-10A-TX_PN2.35-session-guard.bin'
PARENT_SHA256 = '92ebb4cd60e7b652f32ca65cfa21401c1657fa63ee1b945864fed3c74a422227'   # PN2.34
ENVELOPE, START = 0x42, 0x11
VPORTFREE, XQUEUE_SEND, XQUEUE_RECV, GUI_MSG_SEND = 0x0801C6F8, 0x0801CAA0, 0x0801CBB8, 0x0800E428
# PN2.34 layout, fixed by the parent digest (cross-checked against img.cable_session when present)
PARENT = dict(state=0x2000F378, send=0x0806AF74, notify_active=0x0806B088, end=0x0806B254)
DROP_SITE = 0x0800F482          # GUI task, countdown, id != 4: movs r0,#0xff ; strb.w r0,[sp,#8]
POP_SITE = 0x0800E55E           # GUI_MSG_SEND, queue full: bl vPortFree(word 1 of the popped item)
RECOVERY_SITE = 0x0800DDA2      # battery_tick, charger ends the countdown in sysState 4: bl GUI_MSG_SEND(0x10)
RETRY_SITES = CC.RETRY_POSTS    # both measurement tails: bl notify_active(0x12)
QUEUE_SITE = PARENT['send'] + 0x20   # PN2.34 send: bl xQueueGenericSend
VERSION_SITES = (0x08011660, 0x08012E6C)
GAUGE_SITE = 0x0800E78C          # battery_ui_update: cmp r6,#0 before the charging blink subtraction
# Every poked site with its exact parent bytes, and the unchanged code the new routines rely on.
EXPECTED = {
    DROP_SITE: 'ff208df80800',          # movs r0,#0xff ; strb.w r0,[sp,#8]
    POP_SITE: '0ef0cbf8',               # bl vPortFree
    RECOVERY_SITE: '00f041fb',          # bl GUI_MSG_SEND
    RETRY_SITES[0]: '5ef0abfa',         # bl notify_active
    RETRY_SITES[1]: '5ef0fcf8',         # bl notify_active
    QUEUE_SITE: 'b1f784fd',             # bl xQueueGenericSend
    GAUGE_SITE: '002e',                 # cmp r6, #0
}
CONTEXT = {
    0x0800F474: 'fef7caff30b19df80800042802d0',   # bl shutdown_active ; cbz ; ldrb.w [sp,#8] ; cmp #4 ; beq
    0x0800F488: '9df808005bf068be',               # ldrb.w r0,[sp,#8] ; b.w PN2.34 gui
    0x0800F71E: '00bf039810b103980cf0e7ff',       # stock cleanup: vPortFree(word 1) of the item at [sp+8]
    0x0800E548: '002202a9284800680ef032fb01280ed1039810b10398',   # xQueueReceive(gui, sp+8, 0) ; word 1 at [sp+12]
    0x0800E562: '00231a4604a9',                   # retry the new item at [sp+16]
    0x0800DD9C: '002211461020',                   # r2 = r1 = 0, r0 = 0x10
    0x0800DDA6: '23e0',                           # b epilogue (r0 unused)
    RETRY_SITES[0] - 6: '002211461220', RETRY_SITES[1] - 6: '002211461220',   # r0 = 0x12 at both tails
    0x0800CB1C: '00201049087001200f490870',       # RX tail: BUSY = 0 ; RETRY = 1
    0x0800CE7A: '002006490870012011490870',       # Switch tail: BUSY = 0 ; RETRY = 1
    PARENT['send']: '10b582b0019142230002184312041043009005480068002804d0694600220023',
    QUEUE_SITE + 4: '02b010bd',                   # send: add sp,#8 ; pop {r4, pc}
}


def _check(img):
    """Everything the patch relies on, verified before the image is touched."""
    img.finalize()
    if hashlib.sha256(bytes(img.data)).hexdigest() != PARENT_SHA256:
        raise PatchError('cable-session-guard requires the exact finalized PN2.34 parent')
    info = getattr(img, 'cable_session', None)
    if info is not None and any(info[k] != v for k, v in PARENT.items() if k != 'end'):
        raise PatchError('cable-session-guard: PN2.34 metadata does not match its pinned layout')
    if img.cave_ptr != PARENT['end']:
        raise PatchError('cable-session-guard requires intact PN2.34 allocation metadata')
    for site, old in {**CONTEXT, **EXPECTED}.items():
        if img.read(site, len(old) // 2).hex() != old:
            raise PatchError(f'cable-session-guard: unexpected code at {site:#x}')
    documented = {DROP_SITE: assemble(DROP_SITE, 'movs r0, #0xff') + bytes.fromhex('8df80800'),
                  POP_SITE: assemble(POP_SITE, f'bl {VPORTFREE}'),
                  RECOVERY_SITE: assemble(RECOVERY_SITE, f'bl {GUI_MSG_SEND}'),
                  QUEUE_SITE: assemble(QUEUE_SITE, f'bl {XQUEUE_SEND}'),
                  **{site: assemble(site, f"bl {PARENT['notify_active']}") for site in RETRY_SITES}}
    for site, code in documented.items():
        if code.hex() != EXPECTED[site]:
            raise PatchError(f'cable-session-guard: pinned bytes at {site:#x} disagree with the parent')
    names = {VPORTFREE: 'vPortFree', XQUEUE_SEND: 'xQueueGenericSend', XQUEUE_RECV: 'xQueueReceive',
             GUI_MSG_SEND: 'GUI_MSG_SEND'}
    if any(img.syms.get(name + '_addr') != addr for addr, name in names.items()):
        raise PatchError('cable-session-guard: RTOS / GUI entry points disagree with the symbol table')
    for site in VERSION_SITES:
        if img.read(site, 8) != b'PN2.34\0\0':
            raise PatchError(f'cable-session-guard: version slot {site:#x} is not PN2.34')


def apply(img):
    before = bytes(img.data), img.payload_len
    try:
        _check(img)
    except PatchError:
        img.data[:] = before[0]         # finalize() may have completed an unfinalized header: undo it
        img.payload_len = before[1]
        raise
    # branch targets are even addresses (no Thumb bit); data symbols for ldr =
    syms = dict(LIFE=PARENT['state'], SYS=CC.SYSSTATE, MODE=CC.MODE, RETRY=CC.RETRY)
    send, notify_active = PARENT['send'], PARENT['notify_active']
    parent_end = img.cave_ptr

    forget = img.emit_code(f'''
        ldrb r1, [r0]                   ; r0 = an 8-byte GUI item that will never be dispatched
        cmp r1, #{ENVELOPE}
        bne done                        ; not a Cable envelope: nothing to forget
        ldr r2, [r0, #4]                ; its session epoch
        movs r1, #0
        str r1, [r0, #4]                ; word 1 is no heap payload: stock cleanup must free nothing
        ldrb r1, [r0, #1]
        cmp r1, #{START}
        bne done                        ; only a Start owns the pending claim
        mrs r0, primask
        cpsid i
        ldr r3, =LIFE
        ldr r1, [r3]
        cmp r1, r2
        bne unmask                      ; an older visit's Start: a newer claim is not its to release
        movs r1, #0
        str r1, [r3, #4]                ; this Start will never run: release its claim
    unmask:
        msr primask, r0
    done:
        bx lr
    ''', extra_syms=syms, why='Cable Test: a discarded envelope frees no epoch and releases its Start claim')

    dispose = img.emit_code(f'''
        ldrb r1, [r0]                   ; r0 = an item popped off a full GUI queue
        cmp r1, #{ENVELOPE}
        bne payload
        b.w {forget}
    payload:
        ldr r0, [r0, #4]                ; stock items: word 1 is their heap payload or 0
        cmp r0, #0
        beq none
        b.w {VPORTFREE}
    none:
        bx lr
    ''', extra_syms=syms, why='GUI queue drop-oldest: free payloads, forget Cable envelopes')

    popped = img.emit_code(f'''
        mov r0, sp                      ; GUI_MSG_SEND: the oldest item was popped to [sp+8]
        adds r0, #8
        b.w {dispose}
    ''', extra_syms=syms, why='GUI_MSG_SEND drop-oldest: no vPortFree of an inline epoch')

    battery = img.emit_code(f'''
        push {{r4, lr}}
        mov r4, sp
        adds r4, #16                    ; the received item: the GUI task's sp + 8
        mov r0, r4
        bl {forget}
        movs r0, #0xff
        strb r0, [r4]                   ; as stock: the dispatcher sees 0xFF and only cleans up
        pop {{r4, pc}}
    ''', extra_syms=syms, why='low-battery countdown: dropped envelopes keep no epoch and no Start claim')

    recovery = img.emit_code(f'''
        push {{r4, lr}}
        mrs r4, primask
        cpsid i
        ldr r3, =LIFE
        ldr r0, [r3, #12]
        cmp r0, #0
        beq drop                        ; no Cable visit is open
        ldr r0, =SYS
        ldrb r0, [r0]
        cmp r0, #4
        bne drop
        ldr r1, [r3]                    ; the current visit's epoch ...
        ldr r2, =MODE
        ldrb r2, [r2]                   ; ... and mode, read together
        movs r0, #0x0F                  ; selector
        cmp r2, #0x10
        blo post
        movs r0, #0x10                  ; armed: layout, header and Start / Retry button
    post:
        msr primask, r4
        bl {send}
        pop {{r4, pc}}
    drop:
        msr primask, r4
        movs r0, #0
        pop {{r4, pc}}
    ''', extra_syms=syms, why='charger ends the countdown: redraw the current Cable visit as an envelope')

    retry = img.emit_code(f'''
        mrs r3, primask                 ; r0 = 0x12, just after the tail set RETRY = 1
        cpsid i
        ldr r2, =LIFE
        ldr r1, [r2, #12]
        cmp r1, #0
        beq stale
        ldr r1, =SYS
        ldrb r1, [r1]
        cmp r1, #4
        bne stale
        ldr r1, [r2]
        ldr r2, [r2, #8]
        cmp r1, r2
        beq current                     ; the GUI still owns the visit that ran this test
    stale:
        movs r1, #0
        ldr r2, =RETRY
        strb r1, [r2]                   ; Back / exit after BUSY = 0: the next visit says Test Start
    current:
        msr primask, r3
        b.w {notify_active}             ; posts 0x12 only for the current visit
    ''', extra_syms=syms, why='Cable Test: no stray Test Retry after Back in the BUSY=0..RETRY=1 window')

    put = img.emit_code(f'''
        push {{r4, r5, r6, lr}}
        sub sp, #8
        mov r4, r0                      ; GUI queue
        mov r5, r1                      ; the envelope on send's stack
        movs r2, #0
        movs r3, #0
        bl {XQUEUE_SEND}                ; non-blocking, to the back
        cmp r0, #1
        beq done
        mov r0, r4
        mov r1, sp
        movs r2, #0
        bl {XQUEUE_RECV}                ; full: drop the oldest item, as GUI_MSG_SEND does
        cmp r0, #1
        bne again
        mov r0, sp
        bl {dispose}
    again:
        mov r0, r4
        mov r1, r5
        movs r2, #0
        movs r3, #0
        bl {XQUEUE_SEND}
    done:
        add sp, #8
        pop {{r4, r5, r6, pc}}
    ''', extra_syms=syms, why='Cable Test envelopes: the GUI queue drop-oldest policy of GUI_MSG_SEND')

    targets = {DROP_SITE: assemble(DROP_SITE, f'bl {battery}\nnop'),
               POP_SITE: assemble(POP_SITE, f'bl {popped}'),
               RECOVERY_SITE: assemble(RECOVERY_SITE, f'bl {recovery}'),
               QUEUE_SITE: assemble(QUEUE_SITE, f'bl {put}'),
               **{site: assemble(site, f'bl {retry}') for site in RETRY_SITES}}
    for site, code in targets.items():
        img.poke(site, EXPECTED[site], code, 'Cable Test envelope discard / recovery guard')
    img.poke(GAUGE_SITE, EXPECTED[GAUGE_SITE], assemble(GAUGE_SITE, 'cmp r6, #1'),
             'battery gauge: a single segment does not blink (1 - 2 wrapped to 255 segments)')
    for site in VERSION_SITES:
        img.set_string(site, VERSION)
    img.cable_session_guard = dict(forget=forget, dispose=dispose, popped=popped, battery=battery,
                                   recovery=recovery, retry=retry, put=put, parent_end=parent_end,
                                   expected=dict(EXPECTED), context=dict(CONTEXT))
    return img


def build_candidate():
    import cable_session
    return apply(cable_session.build_candidate()).finalize()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--write', action='store_true', help=f'write experimental/{OUTPUT.name} and its SHA256SUMS')
    args = parser.parse_args()
    with contextlib.redirect_stdout(io.StringIO()):
        img = build_candidate()
    data = bytes(img.data)
    digest = hashlib.sha256(data).hexdigest()
    print(f'{VERSION}: {len(data)} bytes; SHA256 {digest}')
    if args.write:
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_bytes(data)
        OUTPUT.with_name('TX-PN2.35-SHA256SUMS.txt').write_text(f'{digest}  {OUTPUT.name}\n', encoding='ascii')
        print(f'Wrote {OUTPUT}')


if __name__ == '__main__':
    main()
