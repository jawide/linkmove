#!/usr/bin/env python3
"""linkmove - move a directory and leave a directory link behind.

Mirrors the linkmove-rs-nwg Windows utility:

    copy -> verify -> move the original aside -> place the copy
         -> create a directory link -> recycle the old copy

On Windows the link is an NTFS directory junction (``mklink /J``), because
NTFS has no true directory hard links and junctions do not require admin
rights.  On macOS/Linux it is a symbolic link.

Exit codes:
    0  success
    1  failure (nothing was lost; see the message)
    2  usage problem or confirmation declined, nothing changed
    3  link created, but cleanup was incomplete (warning carries the path)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import uuid

IS_WINDOWS = os.name == "nt"
REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
CHUNK = 4 * 1024 * 1024
STAGING_MARK = "linkmove-staging"
BACKUP_MARK = "linkmove-backup"


class LinkMoveError(Exception):
    """A recoverable failure; the message is shown to the user."""


class ConfirmationDeclined(Exception):
    """The user (or a non-interactive session) declined to proceed."""


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------


def _reconfigure_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def human_size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TiB"


def norm_abs(path: str) -> str:
    path = os.path.expandvars(os.path.expanduser(path))
    return os.path.abspath(path)


def is_reparse(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & REPARSE_POINT)


def same_path(a: str, b: str) -> bool:
    try:
        ra, rb = os.path.realpath(a), os.path.realpath(b)
    except OSError:
        ra, rb = os.path.abspath(a), os.path.abspath(b)
    return os.path.normcase(ra) == os.path.normcase(rb)


def is_within(child: str, parent: str) -> bool:
    """True when *child* is *parent* or lies inside it (symlinks resolved)."""
    try:
        c = os.path.normcase(os.path.realpath(child))
        p = os.path.normcase(os.path.realpath(parent))
    except OSError:
        c = os.path.normcase(os.path.abspath(child))
        p = os.path.normcase(os.path.abspath(parent))
    if c == p:
        return True
    if not p.endswith(os.sep):
        p += os.sep
    return c.startswith(p)


def is_within_lexical(child: str, parent: str) -> bool:
    """Containment without resolving links (for not-yet-existing paths)."""
    c = os.path.normcase(os.path.abspath(child))
    p = os.path.normcase(os.path.abspath(parent))
    if c == p:
        return True
    if not p.endswith(os.sep):
        p += os.sep
    return c.startswith(p)


def is_fs_root(path: str) -> bool:
    path = os.path.abspath(path)
    if IS_WINDOWS:
        _drive, tail = os.path.splitdrive(path)
        return tail in ("", os.sep)
    return path == os.sep


def protected_paths() -> list[str]:
    """Roots that must never be link-moved themselves."""
    candidates: list[str | None] = []
    if IS_WINDOWS:
        for env in (
            "SystemRoot",
            "ProgramFiles",
            "ProgramFiles(x86)",
            "ProgramW6432",
            "ProgramData",
        ):
            candidates.append(os.environ.get(env))
        candidates.append(os.environ.get("USERPROFILE"))
    else:
        candidates.extend(
            [
                "/etc",
                "/usr",
                "/bin",
                "/sbin",
                "/lib",
                "/lib64",
                "/boot",
                "/dev",
                "/proc",
                "/sys",
                "/System",
                "/Library",
                "/Applications",
                "/private",
            ]
        )
    candidates.append(os.path.expanduser("~"))
    return [p for p in candidates if p]


def clean_link_target(raw: str) -> str:
    if raw.startswith("\\\\?\\"):
        raw = raw[4:]
    elif raw.startswith("\\??\\"):
        raw = raw[4:]
    return raw


def link_destination(path: str, raw: str) -> str:
    """Absolute destination a link raw target points at."""
    raw = clean_link_target(raw)
    if not os.path.isabs(raw):
        raw = os.path.join(os.path.dirname(path), raw)
    return os.path.normpath(raw)


def mapped_link_destination(src_root: str, dst_root: str, original_dest: str) -> str:
    """Map a link destination inside the source tree onto the target tree."""
    if is_within_lexical(original_dest, src_root):
        rel = os.path.relpath(os.path.abspath(original_dest), os.path.abspath(src_root))
        return os.path.normpath(os.path.join(dst_root, rel))
    return original_dest


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(CHUNK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def find_existing_ancestor(path: str) -> str:
    current = path
    while not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return current


class Progress:
    """Throttled byte progress on one terminal line."""

    def __init__(self, total_bytes: int, enabled: bool):
        self.total = total_bytes
        self.done = 0
        self.enabled = enabled
        self.last = time.monotonic()

    def tick(self, count: int) -> None:
        self.done += count
        if not self.enabled:
            return
        now = time.monotonic()
        if now - self.last >= 1.0:
            self.last = now
            sys.stdout.write(
                f"\r  copying {human_size(self.done)} / {human_size(self.total)}"
            )
            sys.stdout.flush()

    def finish(self) -> None:
        if self.enabled:
            sys.stdout.write("\r" + " " * 60 + "\r")
            sys.stdout.flush()


# --------------------------------------------------------------------------
# validation
# --------------------------------------------------------------------------


def validate(src: str, dst: str, overwrite: bool) -> None:
    if not os.path.lexists(src):
        raise LinkMoveError(f"source does not exist: {src}")
    if not os.path.isdir(src):
        raise LinkMoveError(f"source is not a directory: {src}")
    if is_fs_root(src):
        raise LinkMoveError("refusing to link-move a whole drive")
    if is_fs_root(dst):
        raise LinkMoveError("target cannot be a drive root")

    for protected in protected_paths():
        if same_path(src, protected):
            raise LinkMoveError(f"refusing to link-move a protected directory: {protected}")
        if same_path(dst, protected):
            raise LinkMoveError(f"target cannot be a protected directory: {protected}")

    src_st = os.lstat(src)
    if os.path.islink(src) or is_reparse(src_st):
        raise LinkMoveError(f"source is already a link or junction: {src}")

    if same_path(src, dst):
        raise LinkMoveError("source and target are the same directory")
    if is_within(dst, src):
        raise LinkMoveError("target must not be inside the source directory")
    if is_within(src, dst):
        raise LinkMoveError("target must not contain the source directory")

    if os.path.lexists(dst):
        dst_st = os.lstat(dst)
        if not os.path.isdir(dst) or os.path.islink(dst) or is_reparse(dst_st):
            raise LinkMoveError(f"target exists and is not a normal directory: {dst}")
        if not overwrite:
            raise LinkMoveError(
                f"target already exists: {dst}\n"
                "Pass --overwrite (and confirm with the user) to replace it, "
                "or choose another target."
            )


# --------------------------------------------------------------------------
# scanning, copying, verifying
# --------------------------------------------------------------------------


def scan_tree(
    root: str, hashes: bool = False, progress: Progress | None = None
) -> tuple[dict[str, tuple], int, int]:
    """Return (entries, total_bytes, file_count) for a directory tree.

    Entries map a relative POSIX-style path to a tuple:
      ("dir",)
      ("file", size, sha256-or-None)
      ("link", absolute destination)
    Reparse points and symlinks are recorded as links and never descended.
    """
    entries: dict[str, tuple] = {}
    total_bytes = 0
    file_count = 0

    def walk(base: str, rel: str) -> None:
        nonlocal total_bytes, file_count
        with os.scandir(base) as iterator:
            for entry in iterator:
                st = entry.stat(follow_symlinks=False)
                rel_path = rel + entry.name
                if entry.is_symlink() or is_reparse(st):
                    try:
                        raw = os.readlink(entry.path)
                    except OSError:
                        raw = None
                    if raw is not None:
                        entries[rel_path] = (
                            "link",
                            link_destination(entry.path, raw),
                        )
                        continue
                if entry.is_dir(follow_symlinks=False):
                    entries[rel_path] = ("dir",)
                    walk(entry.path, rel_path + "/")
                else:
                    digest = sha256_file(entry.path) if hashes else None
                    entries[rel_path] = ("file", st.st_size, digest)
                    total_bytes += st.st_size
                    file_count += 1
                    if progress is not None:
                        progress.tick(st.st_size)

    walk(root, "")
    return entries, total_bytes, file_count


def verify_copy(
    src: str,
    copy_root: str,
    expected_target: str,
    mode: str,
    ignore_links: bool = False,
) -> None:
    if mode == "none":
        return
    hashes = mode == "hash"
    src_entries, _, _ = scan_tree(src, hashes=hashes)
    dst_entries, _, _ = scan_tree(copy_root, hashes=hashes)
    if ignore_links:
        src_entries = {
            rel: value for rel, value in src_entries.items() if value[0] != "link"
        }

    problems: list[str] = []
    missing = sorted(set(src_entries) - set(dst_entries))
    extra = sorted(set(dst_entries) - set(src_entries))
    for rel in missing[:20]:
        problems.append(f"missing in copy: {rel}")
    for rel in extra[:20]:
        problems.append(f"unexpected in copy: {rel}")

    for rel in sorted(set(src_entries) & set(dst_entries)):
        original = src_entries[rel]
        copied = dst_entries[rel]
        if original[0] != copied[0]:
            problems.append(f"type differs: {rel}")
            continue
        if original[0] == "file":
            if original[1] != copied[1]:
                problems.append(f"size differs: {rel}")
            elif hashes and original[2] != copied[2]:
                problems.append(f"hash differs: {rel}")
        elif original[0] == "link":
            expected = os.path.normcase(
                os.path.abspath(
                    mapped_link_destination(src, expected_target, original[1])
                )
            )
            actual = os.path.normcase(os.path.abspath(copied[1]))
            if expected != actual:
                problems.append(f"link target differs: {rel}")

    if problems:
        shown = "\n  ".join(problems[:20])
        if len(problems) > 20:
            shown += f"\n  ... and {len(problems) - 20} more"
        raise LinkMoveError(f"copy verification failed ({len(problems)} problem(s)):\n  {shown}")


def copy_tree(
    src_root: str,
    src_path: str,
    dst_path: str,
    links: list[tuple[str, str, str, bool]],
    stats: dict,
) -> None:
    """Copy files and directories; collect links for creation at the target.

    Links are created only after the copy reaches its final path, so that
    absolute link targets are correct and Windows junctions can resolve.
    """
    os.makedirs(dst_path, exist_ok=False)
    with os.scandir(src_path) as iterator:
        for entry in iterator:
            st = entry.stat(follow_symlinks=False)
            source = entry.path
            destination = os.path.join(dst_path, entry.name)
            if entry.is_symlink() or is_reparse(st):
                try:
                    raw = os.readlink(source)
                except OSError:
                    raw = None
                if raw is not None:
                    rel = os.path.relpath(source, src_root)
                    original_dest = link_destination(source, raw)
                    links.append(
                        (rel, raw, original_dest, entry.is_dir(follow_symlinks=True))
                    )
                    continue
                if entry.is_dir(follow_symlinks=True):
                    raise LinkMoveError(
                        f"cannot safely copy reparse-point directory: {source}"
                    )
            if entry.is_dir(follow_symlinks=False):
                copy_tree(src_root, source, destination, links, stats)
            else:
                shutil.copy2(source, destination, follow_symlinks=False)
                stats["files"] += 1
                stats["bytes"] += st.st_size
                stats["progress"].tick(st.st_size)


def create_tree_links(
    src_root: str, dst_root: str, links: list[tuple[str, str, str, bool]]
) -> None:
    for rel, _raw, original_dest, is_dir in links:
        link_path = os.path.join(dst_root, rel)
        target = mapped_link_destination(src_root, dst_root, original_dest)
        os.makedirs(os.path.dirname(link_path), exist_ok=True)
        if IS_WINDOWS:
            if is_dir:
                run_mklink("/J", link_path, target)
            else:
                try:
                    os.symlink(target, link_path)
                except OSError as exc:
                    raise LinkMoveError(
                        f"cannot recreate file symlink {rel}: {exc}"
                    ) from exc
        else:
            os.symlink(target, link_path)


def verify_tree_links(
    src_root: str, dst_root: str, links: list[tuple[str, str, str, bool]]
) -> None:
    problems: list[str] = []
    for rel, _raw, original_dest, _is_dir in links:
        expected = mapped_link_destination(src_root, dst_root, original_dest)
        link_path = os.path.join(dst_root, rel)
        try:
            actual_raw = os.readlink(link_path)
        except OSError as exc:
            problems.append(f"missing link {rel}: {exc}")
            continue
        actual = link_destination(link_path, actual_raw)
        if os.path.normcase(os.path.abspath(actual)) != os.path.normcase(
            os.path.abspath(expected)
        ):
            problems.append(f"link target differs: {rel}")
    if problems:
        shown = "\n  ".join(problems[:20])
        raise LinkMoveError(
            f"link verification failed ({len(problems)} problem(s)):\n  {shown}"
        )


def run_mklink(flag: str, link_path: str, target: str) -> None:
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", flag, link_path, target],
        capture_output=True,
        text=True,
        errors="replace",
    )
    if result.returncode != 0:
        detail = ((result.stdout or "") + (result.stderr or "")).strip()
        raise LinkMoveError(
            f"mklink failed for {link_path} -> {target}"
            + (f": {detail}" if detail else "")
        )


# --------------------------------------------------------------------------
# deletion and link creation
# --------------------------------------------------------------------------


def remove_path(path: str) -> None:
    """Delete a path without ever following a junction/symlink."""
    if not os.path.lexists(path):
        return
    st = os.lstat(path)
    if os.path.islink(path):
        os.unlink(path)
        return
    if is_reparse(st):
        if stat.S_ISDIR(st.st_mode):
            os.rmdir(path)  # removes the junction, not its target
        else:
            os.unlink(path)
        return
    if stat.S_ISDIR(st.st_mode):
        with os.scandir(path) as iterator:
            for entry in iterator:
                remove_path(entry.path)
        try:
            os.rmdir(path)
        except PermissionError:
            os.chmod(path, stat.S_IWRITE)
            os.rmdir(path)
    else:
        try:
            os.unlink(path)
        except PermissionError:
            os.chmod(path, stat.S_IWRITE)
            os.unlink(path)


def _is_network_path(path: str) -> bool:
    if not IS_WINDOWS:
        return False
    try:
        import ctypes

        drive, _tail = os.path.splitdrive(os.path.abspath(path))
        if drive.startswith("\\\\"):
            return True
        # DRIVE_REMOTE == 4
        return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 4
    except Exception:
        return False


def _trash_windows_native(path: str) -> bool:
    """Recycle a directory through SHFileOperationW (handles reparse points)."""
    try:
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND),
                ("wFunc", wintypes.UINT),
                ("pFrom", ctypes.c_void_p),
                ("pTo", ctypes.c_void_p),
                ("fFlags", wintypes.WORD),
                ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", wintypes.LPCWSTR),
            ]

        FO_DELETE = 3
        FOF_ALLOWUNDO = 0x0040
        FOF_NOCONFIRMATION = 0x0010
        FOF_SILENT = 0x0004
        FOF_NOERRORUI = 0x0400

        ctypes.windll.ole32.CoInitialize(None)
        source = ctypes.create_unicode_buffer(path + "\0")
        operation = SHFILEOPSTRUCTW()
        operation.wFunc = FO_DELETE
        operation.pFrom = ctypes.cast(source, ctypes.c_void_p)
        operation.fFlags = (
            FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
        )
        result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
        return (
            result == 0
            and not operation.fAnyOperationsAborted
            and not os.path.lexists(path)
        )
    except Exception:
        return False


def move_to_trash(path: str) -> str:
    """Send a directory to the recycle bin / trash. Returns a description."""
    if IS_WINDOWS:
        if _is_network_path(path):
            raise LinkMoveError(
                f"network locations have no recycle bin: {path}\n"
                "Pass --permanent-delete if the user accepts permanent deletion."
            )
        if _trash_windows_native(path):
            return "recycle bin"

        # Fallback for environments where SHFileOperation is unavailable.
        script = (
            "Add-Type -AssemblyName Microsoft.VisualBasic; "
            "$p = $env:LINKMOVE_TRASH_PATH; "
            "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory("
            "$p, [Microsoft.VisualBasic.FileIO.UIOption]::OnlyErrorDialogs, "
            "[Microsoft.VisualBasic.FileIO.RecycleOption]::SendToRecycleBin)"
        )
        env = dict(os.environ)
        env["LINKMOVE_TRASH_PATH"] = path
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            env=env,
            capture_output=True,
            text=True,
            errors="replace",
        )
        if result.returncode != 0 or os.path.lexists(path):
            detail = ((result.stdout or "") + (result.stderr or "")).strip()
            raise LinkMoveError(
                f"could not move to the recycle bin: {path}"
                + (f"\n  {detail}" if detail else "")
            )
        return "recycle bin"

    for candidate in (["gio", "trash", "--", path], ["trash-put", path]):
        if shutil.which(candidate[0]) is None:
            continue
        result = subprocess.run(candidate, capture_output=True, text=True, errors="replace")
        if result.returncode == 0 and not os.path.lexists(path):
            return "trash"
    raise LinkMoveError(
        "no trash utility found (install gio or trash-cli, "
        "or pass --permanent-delete if the user accepts permanent deletion)"
    )


def create_link(link_path: str, target: str, link_type: str) -> None:
    if IS_WINDOWS:
        flag = "/D" if link_type == "symlink" else "/J"
        run_mklink(flag, link_path, target)
    else:
        if link_type == "junction":
            raise LinkMoveError("--link-type junction is Windows-only")
        os.symlink(target, link_path, target_is_directory=True)


def verify_link(link_path: str, target: str) -> None:
    if not os.path.lexists(link_path) or not os.path.isdir(link_path):
        raise LinkMoveError("the directory link was not created")
    resolved = os.path.realpath(link_path)
    expected = os.path.realpath(target)
    if os.path.normcase(resolved) != os.path.normcase(expected):
        raise LinkMoveError(
            f"link verification failed: {link_path} resolves to {resolved}, "
            f"expected {expected}"
        )


# --------------------------------------------------------------------------
# confirmation and output
# --------------------------------------------------------------------------


def confirm_plan(src: str, dst: str, total_bytes: int, files: int, overwrite: bool) -> None:
    print(f"Source: {src}")
    print(f"Target: {dst}")
    print(f"Data:   {human_size(total_bytes)} in {files} file(s)")
    if overwrite and os.path.lexists(dst):
        print("The existing target directory will be sent to the recycle bin.")
    print(
        "The source will be copied, verified, then replaced by a directory link.\n"
        "Close any program that is using the folder first."
    )
    if not sys.stdin.isatty():
        raise ConfirmationDeclined(
            "refusing to run without --yes in a non-interactive session"
        )
    answer = input("Proceed? [y/N] ").strip().lower()
    if answer not in ("y", "yes"):
        raise ConfirmationDeclined("aborted; nothing was changed")


def make_temp_sibling(path: str, marker: str) -> str:
    parent = os.path.dirname(path)
    name = os.path.basename(path.rstrip("\\/"))
    token = uuid.uuid4().hex[:8]
    return os.path.join(parent, f".{name}.{marker}-{token}")


# --------------------------------------------------------------------------
# main operation
# --------------------------------------------------------------------------


def run(args: argparse.Namespace) -> int:
    json_mode = args.json

    def say(message: str = "") -> None:
        if not json_mode:
            print(message, flush=True)

    src = norm_abs(args.source)
    dst = norm_abs(args.target)
    link_type = args.link_type
    if link_type == "auto":
        link_type = "junction" if IS_WINDOWS else "symlink"
    if link_type == "junction" and not IS_WINDOWS:
        raise LinkMoveError("--link-type junction is Windows-only")

    validate(src, dst, args.overwrite)

    scan_progress = Progress(0, enabled=False)
    _entries, total_bytes, file_count = scan_tree(src, progress=scan_progress)

    stage_path = make_temp_sibling(dst, STAGING_MARK)
    backup_path = make_temp_sibling(src, BACKUP_MARK)

    anchor = find_existing_ancestor(os.path.dirname(stage_path))
    try:
        free = shutil.disk_usage(anchor).free
    except OSError:
        free = None
    if free is not None and total_bytes > free:
        raise LinkMoveError(
            f"not enough free space at {anchor}: "
            f"need {human_size(total_bytes)}, have {human_size(free)}"
        )

    say(f"linkmove: {src}")
    say(f"      -> {dst}")
    say(
        f"  {human_size(total_bytes)} in {file_count} file(s); "
        f"link type: {link_type}"
    )

    if args.dry_run:
        say("")
        say(f"Would stage the copy at: {stage_path}")
        say(f"Would move the original to: {backup_path}")
        if os.path.lexists(dst):
            say("Would replace the existing target (sent to the recycle bin).")
        say("Dry run: nothing was changed.")
        if json_mode:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dryRun": True,
                        "source": src,
                        "target": dst,
                        "linkType": link_type,
                        "files": file_count,
                        "bytes": total_bytes,
                        "targetExists": os.path.lexists(dst),
                    }
                )
            )
        return 0

    if not args.yes:
        confirm_plan(src, dst, total_bytes, file_count, args.overwrite)

    created_stage = False
    backup_path_active = False
    target_replaced = False
    warnings: list[str] = []
    trash_description = None

    try:
        say("")
        say("[1/6] Copying to a staging area next to the target ...")
        stats = {
            "files": 0,
            "bytes": 0,
            "progress": Progress(total_bytes, enabled=not json_mode),
        }
        links: list[tuple[str, str, str, bool]] = []
        try:
            copy_tree(src, src, stage_path, links, stats)
        finally:
            stats["progress"].finish()
        created_stage = True
        say(f"      copied {stats['files']} file(s), {human_size(stats['bytes'])}")

        if args.verify == "none":
            say("[2/6] Verifying the copy ... skipped (--verify none)")
        else:
            say(f"[2/6] Verifying the copy ({args.verify}) ...")
            verify_copy(src, stage_path, dst, args.verify, ignore_links=True)
            say("      copy verified")

        say("[3/6] Moving the original aside ...")
        os.rename(src, backup_path)
        backup_path_active = True
        say(f"      original is now: {backup_path}")

        say("[4/6] Placing the copy at the target ...")
        if os.path.lexists(dst):
            say("      sending the existing target to the recycle bin ...")
            move_to_trash(dst)
            target_replaced = True
        os.rename(stage_path, dst)
        created_stage = False
        say(f"      target ready: {dst}")

        if links:
            say(f"      recreating {len(links)} link(s) inside the copy ...")
            create_tree_links(src, dst, links)
            verify_tree_links(src, dst, links)

        say(f"[5/6] Creating a {link_type} at the source path ...")
        create_link(src, dst, link_type)
        try:
            verify_link(src, dst)
        except LinkMoveError:
            remove_path(src)
            raise
        say("      link verified")

        say("[6/6] Removing the old copy ...")
        try:
            if args.permanent_delete:
                remove_path(backup_path)
                trash_description = "permanently deleted"
            else:
                trash_description = move_to_trash(backup_path)
        except (LinkMoveError, OSError) as exc:
            warnings.append(
                f"link created, but the old copy could not be removed: {exc}\n"
                f"Delete it manually once you have checked the link: {backup_path}"
            )
        else:
            backup_path_active = False
        say(f"      old copy {trash_description}")

        say("")
        if warnings:
            say("Done with warnings:")
            for warning in warnings:
                say(f"  - {warning}")
        else:
            say(f"Done. {src}")
            say(f"      now links to {dst}")

        if json_mode:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "source": src,
                        "target": dst,
                        "linkType": link_type,
                        "files": stats["files"],
                        "bytes": stats["bytes"],
                        "verify": args.verify,
                        "oldCopyDisposition": trash_description,
                        "backupLeft": backup_path if backup_path_active else None,
                        "warnings": warnings,
                    }
                )
            )
        return 3 if warnings else 0

    except BaseException as exc:
        # Roll back what can be rolled back, never touching link targets.
        if backup_path_active and os.path.isdir(backup_path):
            try:
                if not os.path.lexists(src):
                    os.rename(backup_path, src)
                    backup_path_active = False
            except OSError:
                pass
        if created_stage and os.path.lexists(stage_path):
            try:
                remove_path(stage_path)
            except OSError:
                pass
        if isinstance(exc, LinkMoveError):
            extra = ""
            if backup_path_active and os.path.isdir(backup_path):
                extra = f"\nThe original directory is safe at: {backup_path}"
            if target_replaced:
                extra += (
                    f"\nThe previous target was sent to the recycle bin and can be restored from there."
                )
            raise LinkMoveError(f"{exc}{extra}") from exc
        raise


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="linkmove",
        description=(
            "Move a directory to a new location and leave a directory link "
            "(junction on Windows, symlink elsewhere) at the old path."
        ),
    )
    parser.add_argument("source", help="directory to move")
    parser.add_argument("target", help="destination path for the directory")
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="skip the interactive confirmation (use only after the user confirmed)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace an existing target directory (sent to the recycle bin)",
    )
    parser.add_argument(
        "--permanent-delete",
        action="store_true",
        help="permanently delete instead of using the recycle bin/trash",
    )
    parser.add_argument(
        "--link-type",
        choices=("auto", "junction", "symlink"),
        default="auto",
        help="Windows link kind; auto = junction on Windows, symlink elsewhere",
    )
    parser.add_argument(
        "--verify",
        choices=("quick", "hash", "none"),
        default="quick",
        help="verify paths+sizes (quick), also SHA-256 (hash), or skip (none)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and show the plan without changing anything",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print one JSON object instead of human-readable output",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _reconfigure_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return run(args)
    except ConfirmationDeclined as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc), "changed": False}))
        else:
            print(f"linkmove: {exc}", file=sys.stderr)
        return 2
    except LinkMoveError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"linkmove: error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        message = f"file operation failed: {exc}"
        if args.json:
            print(json.dumps({"ok": False, "error": message}))
        else:
            print(f"linkmove: error: {message}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("linkmove: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
