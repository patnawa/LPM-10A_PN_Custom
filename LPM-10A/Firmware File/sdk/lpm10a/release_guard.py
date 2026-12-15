"""Checksummed releases: build.py (both SDKs) and publish_current.py never replace one by accident.

Every `*SHA256SUMS*.txt` file in the Firmware File folder, in experimental/ and in archive/
lists released files the way `sha256sum` writes them: `<hash>  <name>`, or `<hash> *<name>` in
binary mode (Git Bash on Windows).  A listed name stands for exactly those bytes wherever a copy
is written (archive/ checksum files also name files that now live in experimental/), so

    check(fw_dir, outputs)          the outputs whose bytes a checksum line contradicts: one for
                                    their own name, or for the release a profile build rebuilds
    refusal(blocked)                why such a write is refused (exit code 2 in the tools)
    reminder(blocked)               what to update after --replace-release wrote it anyway
    replace_files(changes)          write or delete a set of files: every change, or none

Writing the listed bytes again is always allowed: a rebuild reproduces its release.  Names are
compared as the file system resolves them: `..`, either separator, letter case and, on Windows,
trailing dots and spaces or `::$DATA`.  Standard library only, so the RX SDK and
publish_current.py can import it without the TX tool chain.
"""
import errno
import hashlib
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

SUMS_FOLDERS = ("", "experimental", "archive")          # relative to the Firmware File folder
SUMS_LINE = re.compile(r"([0-9A-Fa-f]{64}) [ *](.+)")    # "<hash>  <name>" or "<hash> *<name>"


class Refused(ValueError):
    """A write or publication that the checksum files do not allow."""


def is_sums_file(name):
    """`*SHA256SUMS*.txt`, in any letter case."""
    name = name.casefold()
    return name.endswith(".txt") and "sha256sums" in name[:-4]


def read_sums(path):
    """[(line number, sha256, listed name)] of one checksum file; blank lines are skipped.

    Any other line is a ValueError: a checksum file that cannot be read vouches for nothing.
    """
    with open(path, "rb") as source:
        raw = source.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError(f"{path}: not a UTF-8 checksum file") from None
    entries = []
    for number, line in enumerate(text.split("\n"), 1):
        line = line.removesuffix("\r")
        if not line.strip():
            continue
        match = SUMS_LINE.fullmatch(line)
        if match is None:
            raise ValueError(f"{path}:{number}: not a '<sha256>  <name>' line: {line!r}")
        entries.append((number, match[1].lower(), match[2]))
    return entries


def name_key(name):
    """How file names are compared: the last path component, without letter case and, on
    Windows, without the trailing dots and spaces or the `::$DATA` that name the same file."""
    name = re.split(r"[\\/]", name)[-1]
    if os.name == "nt":
        name = re.sub(r"::\$data$", "", name, flags=re.IGNORECASE).rstrip(" .")
    return name.casefold()


def _keys(path):
    """The name(s) a write to `path` lands on: as given, and as the file system resolves it
    (`..`, a link, an 8.3 short name or the letter case of an existing file)."""
    path = os.fspath(path)
    keys = {name_key(os.path.basename(os.path.abspath(path)))}
    try:
        keys.add(name_key(os.path.basename(os.path.realpath(path))))
    except (OSError, ValueError):
        pass
    return keys


def listed(fw_dir, folders=SUMS_FOLDERS):
    """{name_key: [(where, sha256, listed name)]} for every checksum line in `folders`.

    `where` is the checksum file relative to fw_dir, with `/`, plus the line number.
    """
    index = {}
    for folder in folders:
        directory = os.path.join(fw_dir, folder)
        if not os.path.isdir(directory):
            continue
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            if not is_sums_file(name) or not os.path.isfile(path):
                continue
            where = f"{folder}/{name}" if folder else name
            for number, digest, entry in read_sums(path):
                index.setdefault(name_key(entry), []).append((f"{where}:{number}", digest, entry))
    return index


def check(fw_dir, outputs):
    """The writes in `outputs` that a checksum file under fw_dir contradicts; [] allows them all.

    `outputs` is [(path, data)] or [(path, data, release)]: the file to write, its new bytes
    and, for a profile build, the path of the release it rebuilds, whose listed bytes it must
    reproduce wherever --out puts it (None: no such release).  Returns
    [(path, sha256 of data, [(where, listed sha256, listed name, rebuilds)])], `rebuilds` marking
    a line about the release rather than the name written.  Reading the checksum files can raise
    OSError or ValueError.
    """
    index = listed(fw_dir)
    blocked = []
    for path, data, *release in outputs:
        digest = hashlib.sha256(data).hexdigest()
        own = _keys(release[0]) if release and release[0] is not None else set()
        lines = {}
        for key in sorted(_keys(path) | own):
            for line in index.get(key, ()):
                lines[line] = lines.get(line, False) or key in own
        differing = [(*line, rebuilds) for line, rebuilds in lines.items() if line[1] != digest]
        if differing:
            blocked.append((os.fspath(path), digest, differing))
    return blocked


def refusal(blocked):
    """The message for writes that check() refuses: every checksum line and both digests."""
    lines = []
    for path, digest, differing in blocked:
        lines += ["", f"REFUSING TO WRITE {path}", f"  new bytes are sha256 {digest}"]
        for where, pinned, name, rebuilds in differing:
            role = "the release this build must reproduce" if rebuilds else "the name being written"
            lines.append(f"  {where} lists {name} ({role}) as sha256 {pinned}")
    lines.append("Nothing was written: a name listed in a *SHA256SUMS*.txt file keeps its bytes.")
    roles = {rebuilds for _, _, differing in blocked for *_, rebuilds in differing}
    if False in roles:
        lines.append("Write to another name, or replace the release on purpose with --replace-release.")
    if True in roles:
        lines.append("The build no longer reproduces its release: find what changed, or write it anyway "
                     "with --replace-release.")
    return "\n".join(lines)


def reminder(blocked):
    """What is left to do after --replace-release wrote despite check()."""
    lines = ["", "--replace-release: written although a checksum file lists other bytes."]
    for path, digest, differing in blocked:
        for where, pinned, name, _ in differing:
            if name_key(name) in _keys(path):
                lines.append(f"  update {where}: {name} is now sha256 {digest}")
            else:
                lines.append(f"  {path} is not {name}, which {where} lists as sha256 {pinned} (left as it is)")
    return "\n".join(lines)


def replace_files(changes, prefix=".release-"):
    """Write or delete a set of files together: afterwards every change is in place, or none is.

    `changes` is [(path, content)]: the new bytes, a function that writes the new file to the
    path it is given (Image.save), or None to delete the file.  New files are first written into
    a staging folder beside their target, with a copy of every file about to be replaced or
    deleted (its bytes and modification time only, so no read-only attribute can block the
    clean-up); only then are the targets replaced (os.replace, atomic for each file) or deleted.  Any exception
    there, an interruption included, restores the targets already changed and is raised again;
    if one cannot be restored, a RuntimeError names the staging folder that keeps the copies.
    The staging folders are removed at the end, and failing to remove one only prints a warning:
    the outcome is settled by then.  A missing folder, a target that is not a regular file, or a
    read-only target is refused before anything is created.  This is not protection against
    power loss or a concurrent writer.
    """
    plan, seen = [], set()
    for path, content in changes:
        path = os.path.abspath(path)
        if os.path.normcase(path) in seen:
            raise ValueError(f"{path} is named twice")
        seen.add(os.path.normcase(path))
        folder = os.path.dirname(path)
        if not os.path.isdir(folder):
            raise FileNotFoundError(errno.ENOENT, "the folder does not exist", folder)
        if os.path.lexists(path):
            if os.path.islink(path) or not os.path.isfile(path):
                raise OSError(errno.EEXIST, "exists and is not a regular file", path)
            if not os.access(path, os.W_OK):
                raise PermissionError(errno.EACCES, "the file is read-only", path)
        elif content is None:
            continue                                    # nothing to delete
        plan.append((path, content))

    stages, keep = {}, False
    try:
        staged = []
        for index, (path, content) in enumerate(plan):
            folder, name = os.path.split(path)
            if folder not in stages:
                stages[folder] = tempfile.mkdtemp(prefix=prefix, dir=folder)
                os.mkdir(os.path.join(stages[folder], "new"))
                os.mkdir(os.path.join(stages[folder], "old"))
            new = None if content is None else os.path.join(stages[folder], "new", name)
            if callable(content):
                content(new)
            elif content is not None:
                with open(new, "wb") as output:
                    output.write(content)
            old = None
            if os.path.lexists(path):
                old = os.path.join(stages[folder], "old", str(index))
                with open(path, "rb") as source, open(old, "wb") as copy:
                    shutil.copyfileobj(source, copy)
                info = os.stat(path)
                os.utime(old, ns=(info.st_atime_ns, info.st_mtime_ns))      # a restored file keeps its time
            staged.append((path, new, old))
        done = []
        try:
            for path, new, old in staged:
                if new is None:
                    Path(path).unlink()
                else:
                    os.replace(new, path)
                done.append((path, old))
        except BaseException:
            try:
                for path, old in reversed(done):
                    if old is None:
                        Path(path).unlink()
                    else:
                        os.replace(old, path)
            except BaseException as error:
                keep = True
                raise RuntimeError("a file was changed and could not be restored; the previous "
                                   f"contents are kept in {', '.join(stages.values())}") from error
            raise
    finally:
        if not keep:
            for stage in stages.values():
                try:
                    shutil.rmtree(stage)
                except OSError as error:
                    print(f"warning: could not remove the staging folder {stage}: {error}", file=sys.stderr)
