"""Publish selected PN releases from experimental/ and rewrite SHA256SUMS.txt.

    python publish_current.py LPM-10A-TX_PN2.33-cable-safe.bin APP_LPM-10RX_PN1.30-clean-strength-update.bin

Each source must be the file that its line in an experimental/*SHA256SUMS*.txt
file describes. Only obsolete PN releases of the device being published (TX or
RX) listed in the previous manifest are removed; the other device's release and
its manifest line stay. Stock firmware and other local files are preserved.
Sources and destinations are checked, staged and backed up before replacing any
published file, and a name that a checksum file lists with other bytes is not
replaced without --replace-release (sdk/lpm10a/release_guard.py).
"""
import argparse
import hashlib
import os
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
if os.fspath(HERE / "sdk") not in sys.path:
    sys.path.append(os.fspath(HERE / "sdk"))       # appended: never shadows the caller's own modules
from lpm10a import release_guard                   # noqa: E402
DEFAULT_NAMES = (
    "LPM-10A-TX_PN2.33-cable-safe.bin",
    "APP_LPM-10RX_PN1.30-clean-strength-update.bin",
)
MANIFEST = "SHA256SUMS.txt"
RELEASE_NAME = re.compile(
    r"(?:LPM-10A-TX_PN[0-9]+\.[0-9]+[A-Z]?(?:-[A-Za-z0-9_-]+)?|"
    r"APP_LPM-10RX_PN[0-9]+\.[0-9]+[A-Z]?(?:-[A-Za-z0-9_-]+)?-update)\.bin"
)


def _release_name(name):
    if not isinstance(name, str) or not RELEASE_NAME.fullmatch(name):
        raise ValueError(f"not a TX PN release or RX PN update filename: {name!r}")
    return name


def _device(name):
    """TX or RX: each device has its own current release."""
    return "TX" if name.startswith("LPM-10A-TX_") else "RX"


def _previous_releases(path):
    """A manifest grants cleanup authority only for named PN release files.

    Returns their (filename, digest) lines in manifest order; both sha256sum
    line forms, `<hash>  <name>` and `<hash> *<name>`, are read.
    """
    if not path.exists():
        return []
    try:
        entries = release_guard.read_sums(path)
    except ValueError as error:
        raise ValueError(f"invalid SHA256SUMS.txt ({error}); refusing to change published files") from None
    releases = []
    for _, digest, name in entries:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.bin", name):
            raise ValueError("invalid SHA256SUMS.txt; refusing to change published files")
        if name.casefold() in {n.casefold() for n, _ in releases}:
            raise ValueError("duplicate release filename in SHA256SUMS.txt")
        if RELEASE_NAME.fullmatch(name):
            releases.append((name, digest))
    return releases


def _check_source(listed, name, data):
    """A source is published only as the bytes that its experimental/ checksum lines list."""
    digest = hashlib.sha256(data).hexdigest()
    lines = listed.get(release_guard.name_key(name))
    if not lines:
        raise release_guard.Refused(f"experimental/{name} is not listed in any experimental/*SHA256SUMS*.txt "
                                    "file; refusing to publish a file without a checksum")
    for where, pinned, _ in lines:
        if pinned != digest:
            raise release_guard.Refused(f"experimental/{name} is sha256 {digest}, but {where} lists it as "
                                        f"sha256 {pinned}; refusing to publish a file that differs from its checksum")


def publish(names=DEFAULT_NAMES, directory=HERE, replace_release=False):
    """Return (filename, digest) pairs after an all-preflighted publication.

    File replacements are atomic individually; any exception, an interruption
    included, rolls back the set (release_guard.replace_files). This is not a
    transaction against power loss or concurrent publishers, so run one
    publisher at a time.
    """
    root = Path(directory).resolve()
    names = [_release_name(name) for name in names]
    if not names or len({name.casefold() for name in names}) != len(names):
        raise ValueError("provide at least one release, with no duplicate filenames")
    manifest = root / MANIFEST
    if manifest.is_symlink() or (manifest.exists() and not manifest.is_file()):
        raise ValueError("SHA256SUMS.txt must be a regular file")
    previous = _previous_releases(manifest)
    devices = {_device(name) for name in names}
    # a release of the other device is not obsolete: its file and its manifest line stay
    kept = [(name, digest) for name, digest in previous if _device(name) not in devices]
    stale = list(dict.fromkeys(name for name, _ in previous
                               if _device(name) in devices and name.casefold() not in {n.casefold() for n in names}))
    affected = list(dict.fromkeys([*names, *stale, MANIFEST]))
    for name in affected:
        path = root / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"destination must be a regular file: {path}")

    sources = {}
    experimental = root / "experimental"
    listed = release_guard.listed(root, ("experimental",))
    for name in names:
        path = experimental / name
        if path.is_symlink() or path.resolve().parent != experimental.resolve() or not path.is_file():
            raise ValueError(f"release source is not a regular file: {path}")
        data = path.read_bytes()
        if not data:
            raise ValueError(f"release source is empty: {path}")
        _check_source(listed, name, data)
        sources[name] = data
    digests = [(name, hashlib.sha256(sources[name]).hexdigest()) for name in names]
    blocked = release_guard.check(root, [(root / name, data) for name, data in sources.items()])
    if blocked and not replace_release:
        raise release_guard.Refused(release_guard.refusal(blocked))
    lines = [*(line for line in kept if _device(line[0]) == "TX"), *digests,
             *(line for line in kept if _device(line[0]) == "RX")]
    sources[MANIFEST] = "".join(f"{digest}  {name}\n" for name, digest in lines).encode("ascii")

    release_guard.replace_files([*((root / name, data) for name, data in sources.items()),
                                 *((root / name, None) for name in stale)], prefix=".publish-")
    # the manifest was just rewritten; other checksum files that still list the old bytes remain
    left = [(path, digest, [line for line in differing if not line[0].startswith(f"{MANIFEST}:")])
            for path, digest, differing in blocked]
    if any(differing for _, _, differing in left):
        print(release_guard.reminder([entry for entry in left if entry[2]]), file=sys.stderr)
    return digests


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("names", nargs="*", help="PN release filenames in experimental/")
    parser.add_argument("--replace-release", action="store_true",
                        help="publish although a checksum file lists a published name with other bytes")
    args = parser.parse_args(argv)
    try:
        digests = publish(args.names or DEFAULT_NAMES, replace_release=args.replace_release)
    except release_guard.Refused as error:
        parser.exit(2, f"publication refused: {error}\n")
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"publication failed: {error}\n")
    for name, digest in digests:
        print(digest, name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
