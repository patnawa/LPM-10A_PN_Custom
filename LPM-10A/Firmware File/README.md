# Firmware files

New **hardware-pending prereleases**: [TX PN2.35](experimental/LPM-10A-TX_PN2.35-session-guard.bin)
and [RX PN1.31 update](experimental/APP_LPM-10RX_PN1.31-resilient-update.bin).
They fix the September 26 queue, impulse-ranking and feedback-handoff defects; PN2.35 also keeps
Cable Test working through the low-battery countdown and fixes the 10 % battery gauge.
[Validation/checklist](../../docs/RX-TX-RESILIENT-2026-09-26.md),
[TX notes](../../docs/releases/v2.35.md), [RX notes](../../docs/releases/rx-v1.31.md).
The two files at this folder's top level remain the previous **device-tested** rollback pair.

**Previous device-tested pair:**

| Device | File | How |
|---|---|---|
| TX tester | `LPM-10A-TX_PN2.33-cable-safe.bin` | tester off → hold **M + Power** → plug USB-C → copy onto the drive → long-press Power, power on |
| RX probe | `APP_LPM-10RX_PN1.30-clean-strength-update.bin` | probe off → hold **SCAN** → plug USB → copy onto the `BOOTLOADER` drive with Explorer → the drive disappears in ~1 s |

`SHA256SUMS.txt` has both checksums; `TX-PN2.33-README.txt` and `RX-PN1.30-README.txt` say what each build
does and how to roll back. The RX procedure in full (Thai + English): [`../../docs/RX-UPDATE-GUIDE.md`](../../docs/RX-UPDATE-GUIDE.md).

The owner reports **TX PN2.33 passed device testing, 2026-09-24** ("2.33 test pass"). RX is PN1.30 (below);
PN2.33 needs no RX change. Only the Cable Test changes; Length, SPEED, FLASH, PoE, SCAN tone, QC and About
are PN2.27A's.
Wires are drawn in their LAN cable colours (T568B, white dashes on wires 1, 3, 5, 7, G silver); a fault
still wins: red = open with the X, yellow = short.
Keys: OK is ignored while a test runs (about 0.86 s, button "Testing..."), and a test queued before leaving
the screen no longer paints the Cable Test layout over Home or SPEED.
RX unit mode: a wire's value is the median of its non-floating readings, put on the nearest ladder value
with a common gain estimate; two wires on one remote pin, a wire on an open shield or one level on every
wire give "Result error!!" instead of a map.
Switch mode decides and draws exactly as PN2.27A, in the LAN colours (it still cannot tell a crossover, a
reversed pair or a wire crimped into the wrong pair: the switch joins each pair's far ends).
The owner's report is the device confirmation; the emulator results and the open findings are in
[the Cable Test audit](../../docs/TX-CABLE-TEST-AUDIT-2026-09-23.md) and
[release notes v2.33](../../docs/releases/v2.33.md).
If QC requests Init after the update, **disconnect all cables and hold Right**
until Init succeeds. Calibration made before PN2.25 requires this once.

The owner confirms **RX PN1.30 passes on the probe, 2026-09-24** ("1.30 test pass flicker fixed"). PN1.30 is
PN1.29 ("1.29 test pass work perfect", 2026-09-23) plus three fixes found by running PN1.29 in the emulator:
the Digital strength estimate ignores the samples that hold a chip edge (PN1.29 read 23 % of its windows
1.6–6 dB low, so a probe held still near a level boundary flickered between two levels), the gain decides
at every displayed window instead of every 500 ms (a strong touch settles in about 0.8 s instead of 1.5 s,
the rhythm rising step by step with no gap), and a saturated reading is a lower bound that never walks the
display down; an unsaturated drop of 2.5 dB or more moves half way per window.
The probe plays the tone's strength as one of ten absolute levels 3 dB apart (a weaker level's
Digital pulse period is 15 % longer; no comparison with pairs touched before), with no peak memory
and no muting. The knob scales the strength (0 dB at the top, −30 dB at the bottom, PN1.27's law);
Digital and Analog tracing can use the full gain at every knob position.
Knob fully up = **Locate**: find the bundle or cabinet; at the cabinet strong pairs all play the
top level, by design. About a fifth of the knob = **Isolate**: touch each pair about 2 s; the toned
pair plays faster than each neighbour, and every neighbour is at least one level slower (emulator
at 19 % of the knob, with neighbours 3 dB or more weaker; a neighbour within about 2 dB of the toned
pair cannot be separated). Every pair at the slowest level: turn up a little; suspect pair and
neighbours all at the top level: turn down a little. In the emulator Analog separates pairs more
steadily than Digital. NCV keeps the knob's gain; beeps stay about 9.5 dB louder than stock/PN1.24
(speaker duty 1100/500 against 900/700; worked out from the duty, not measured).
The owner's report is a pass on the probe; it did not measure pickup distance, loudness or
selectivity. The figures here are design or emulator values.
[PN1.30 analysis and validation](../../docs/RX-CLEAN-STRENGTH-PN1.30-2026-09-24.md);
[IntelliTone comparison and PN1.29's design](../../docs/RX-INTELLITONE-ANALYSIS-2026-09-23.md).

FNIRSI's own files (`LPM-10A-TX_V2.0.7_260610.bin`, `APP_LPM-10RX_V3.0.0_260416.bin`) are **not** in this
repository; the build tools look for them in a folder next to the repository (see each `build.py`).

## Everything else

| Folder / file | What it is |
|---|---|
| `sdk/` | TX toolkit: patch chain PN 2.9 → 2.35 (`profiles.py`), assembler, verifier, Thai UI, tests (`python build.py --write` = the latest profile, now the hardware-pending PN2.35; `--profile pn2.33` = the tested release) |
| `rx-sdk/` | RX toolkit: patch chain PN 1.0 → 1.31 (`profiles.py`), update container, CPU-model tests (`python build.py --write` = the latest profile, now the hardware-pending PN1.31; `--profile pn1.30` = the tested release) |
| `experimental/` | **build outputs of every PN version**, TX and RX, with their notes and checksums; the test suites rebuild and compare against these byte for byte, so they stay. `README.md` inside lists them. |
| `archive/` | earlier release copies and their per-version notes (including TX PN2.26, TX PN2.27A and RX PN1.23, PN1.24, PN1.27, PN1.29) — history only |
| `FORMULA-AUDIT.md` | every measurement formula with verdicts: TX §1–6, receiver PN formulas §7 |

To publish a new release: first move the release being replaced (its root `.bin` and notes) to
`archive/` and add a per-version checksum file there (`RX-PN1.xx-SHA256SUMS.txt` or
`TX-PN2.xx-SHA256SUMS.txt`), as was done for RX PN1.29 and TX PN2.27A. Then run `publish_current.py` with both
current file names, TX and RX; it copies the named builds from `experimental/` to this folder,
removes the previous release files listed in `SHA256SUMS.txt` that are not named, and rewrites
`SHA256SUMS.txt`. Finally copy the new build's `…-README.txt` from `experimental/` and update the
table above.
