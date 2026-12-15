#!/usr/bin/env python3
"""Verify an RX release against an exact rebuild of its named profile.

    python verify_release.py                      # the latest profile's update container
    python verify_release.py --profile pn1.30     # that profile's update container
    python verify_release.py image.bin --profile pn1.22

The receiver bootloader programs only an update container (lpm10rx/container.py),
so the file the default lookup finds, and any file named *-update.bin, must be
one: a raw image there fails.  A raw image is verified as such only when its
file is named explicitly (PN1.21's raw image keeps its own name,
...-fast-update.bin).  PN1.4-PN1.11 and PN1.13 never had an update file: name
their raw image.

This checks artifact integrity and reproducibility, not runtime behaviour or
hardware acceptance.  Legacy battery/digital emulation checks remain in
verify.py and unit tests.
"""
import argparse
from contextlib import redirect_stdout
import hashlib
import io
from pathlib import Path

from lpm10rx.container import unwrap, wrap
from lpm10rx.image import Image, PatchError, STOCK_NAME
from lpm10rx import symbols as S
from profiles import PROFILES, LATEST, apply_profile

FW = Path(__file__).resolve().parent.parent
STOCK = FW / STOCK_NAME            # the vendor image does not move with the release folder
UPDATE_SUFFIX = "-update.bin"      # build.py's name for the container next to a raw image
# Registered raw images; PN1.21's (...-fast-update.bin) ends like a container name.
RAW_NAMES = {Path(profile.output).name.lower() for profile in PROFILES.values()}


def is_update_name(path):
    """True when the file name promises an update container."""
    name = Path(path).name.lower()
    return name.endswith(UPDATE_SUFFIX) and name not in RAW_NAMES


def verify_release(path, profile, stock_path=None, require_container=False):
    """Return (format, payload SHA-256) or raise on any integrity mismatch.

    A file named *-update.bin, or any file when require_container is set, must
    be an update container; another file may also be a raw image.
    """
    data = Path(path).read_bytes()
    try:
        _, payload = unwrap(data)
        kind = "update container"
    except ValueError as error:
        if require_container or is_update_name(path):
            raise PatchError(f"{path} is not an update container ({error}); "
                             "the receiver bootloader ignores any other file") from error
        # The exact raw image comparison below also rejects a malformed
        # container under a raw name: it cannot pass as a raw image.
        payload = data
        kind = "raw image"
    img = Image(stock_path if stock_path is not None else STOCK)
    if hashlib.sha256(img.original).hexdigest() != S.STOCK_SHA256:
        raise PatchError("stock receiver image does not match the pinned V3.0.0 SHA-256")
    apply_profile(img, profile)
    expected = bytes(img.data)
    if payload != expected:
        raise PatchError(
            f"{path} does not match {profile.name}: expected {len(expected)} payload bytes "
            f"with SHA-256 {hashlib.sha256(expected).hexdigest()}, got {len(payload)} bytes "
            f"with SHA-256 {hashlib.sha256(payload).hexdigest()}"
        )
    if kind == "update container" and data != wrap(expected):
        raise PatchError(f"{path} does not match the canonical update container for {profile.name}")
    return kind, hashlib.sha256(payload).hexdigest()


def update_candidates(profile):
    """Where a profile's update container may be: published, its own folder, archived."""
    output = Path(profile.output)
    name = output.stem + UPDATE_SUFFIX
    return FW / name, FW / output.parent / name, FW / 'archive' / name


def default_image(profile):
    """Find a named profile's update container in the current, candidate, or archived location.

    Prefer a current copy and verify it even if corrupt: never silently fall
    back from a present but mismatched release to another artifact.  When there
    is none, the first location is returned and main() reports every one searched.
    """
    candidates = update_candidates(profile)
    return next((path for path in candidates if path.is_file()), candidates[0])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("image", nargs="?", type=Path,
                        help="release file to check (default: the profile's update container)")
    parser.add_argument("--profile", choices=PROFILES, default=LATEST)
    args = parser.parse_args(argv)
    profile = PROFILES[args.profile]
    path = args.image if args.image is not None else default_image(profile)
    if args.image is None and not path.is_file():
        searched = ", ".join(str(candidate) for candidate in update_candidates(profile))
        raw = FW / profile.output
        hint = (f"; its raw image is verified only when named: "
                f"python verify_release.py \"{raw}\" --profile {profile.name}") if raw.is_file() else ""
        parser.exit(1, f"verification failed: no update container for {profile.name} "
                       f"(looked for {searched}){hint}\n")
    try:
        with redirect_stdout(io.StringIO()):
            kind, digest = verify_release(path, profile, require_container=args.image is None)
    except (OSError, ValueError, PatchError) as error:
        parser.exit(1, f"verification failed: {error}\n")
    print(f"verified {profile.name}: {path} ({kind})")
    print(f"payload sha256 {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
