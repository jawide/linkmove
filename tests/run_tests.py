#!/usr/bin/env python3
"""End-to-end tests for the linkmove skill.

Run from the repository root:

    python tests/run_tests.py

Every test uses a fresh temporary directory and cleans up after itself,
removing junctions without ever following them.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "skills", "linkmove", "scripts", "linkmove.py")
PY = sys.executable
IS_WINDOWS = os.name == "nt"
REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

TESTS = []


def test(fn):
    TESTS.append(fn)
    return fn


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def is_link_path(path):
    if os.path.islink(path):
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & REPARSE)


def remove_path(path):
    """Delete a path without following junctions or symlinks."""
    if not os.path.lexists(path):
        return
    st = os.lstat(path)
    if os.path.islink(path):
        os.unlink(path)
        return
    if bool(getattr(st, "st_file_attributes", 0) & REPARSE):
        if stat.S_ISDIR(st.st_mode):
            os.rmdir(path)
        else:
            os.unlink(path)
        return
    if stat.S_ISDIR(st.st_mode):
        with os.scandir(path) as iterator:
            for entry in iterator:
                remove_path(entry.path)
        os.rmdir(path)
    else:
        os.unlink(path)


def run(*args):
    return subprocess.run(
        [PY, SCRIPT, *map(str, args)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        input="",
    )


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = "wb" if isinstance(content, bytes) else "w"
    kwargs = {} if isinstance(content, bytes) else {"encoding": "utf-8"}
    with open(path, mode, **kwargs) as handle:
        handle.write(content)


def make_tree(root):
    os.makedirs(os.path.join(root, "sub", "empty dir"), exist_ok=True)
    write(os.path.join(root, "a.txt"), "hello\n")
    write(os.path.join(root, "sub", "b.bin"), b"\x00\x01binary\xff")
    write(os.path.join(root, "中文 名称.txt"), "中文内容")


def make_junction(link, target):
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", link, target],
        capture_output=True,
        text=True,
    )
    check(result.returncode == 0, f"mklink failed: {result.stdout} {result.stderr}")


def json_of(stdout):
    return json.loads(stdout)


@test
def basic_move_creates_working_junction(tmp):
    src = os.path.join(tmp, "源 文件夹")
    dst = os.path.join(tmp, "目标 目录")
    make_tree(src)

    result = run(src, dst, "--yes", "--permanent-delete", "--verify", "hash", "--json")
    check(result.returncode == 0, f"exit {result.returncode}: {result.stderr}")
    payload = json_of(result.stdout)
    check(payload["ok"] is True, payload)
    check(payload["files"] == 3, payload)
    check(payload["linkType"] == ("junction" if IS_WINDOWS else "symlink"), payload)

    check(os.path.isdir(dst), "target missing")
    check(not is_link_path(dst), "target must be a real directory")
    check(
        open(os.path.join(dst, "a.txt"), encoding="utf-8").read() == "hello\n",
        "a.txt content differs",
    )
    check(
        open(os.path.join(dst, "sub", "b.bin"), "rb").read() == b"\x00\x01binary\xff",
        "b.bin content differs",
    )
    check(
        open(os.path.join(dst, "中文 名称.txt"), encoding="utf-8").read()
        == "中文内容",
        "unicode file content differs",
    )
    check(os.path.isdir(os.path.join(dst, "sub", "empty dir")), "empty dir lost")

    check(is_link_path(src), "source is not a link")
    check(
        os.path.normcase(os.path.realpath(src)) == os.path.normcase(os.path.realpath(dst)),
        "link does not resolve to target",
    )
    write(os.path.join(src, "via_link.txt"), "written through link")
    check(
        open(os.path.join(dst, "via_link.txt"), encoding="utf-8").read()
        == "written through link",
        "write through link did not reach target",
    )
    leftovers = [n for n in os.listdir(tmp) if "linkmove-backup" in n]
    check(not leftovers, f"backup left behind: {leftovers}")


@test
def existing_target_requires_overwrite(tmp):
    src = os.path.join(tmp, "src")
    dst = os.path.join(tmp, "dst")
    make_tree(src)
    write(os.path.join(dst, "old.txt"), "old")

    result = run(src, dst, "--yes", "--permanent-delete")
    check(result.returncode == 1, f"expected refusal, got {result.returncode}")
    check(os.path.isfile(os.path.join(src, "a.txt")), "source changed")
    check(
        open(os.path.join(dst, "old.txt"), encoding="utf-8").read() == "old",
        "existing target changed",
    )
    check(not is_link_path(src), "source was turned into a link")


@test
def overwrite_replaces_target(tmp):
    src = os.path.join(tmp, "src")
    dst = os.path.join(tmp, "dst")
    make_tree(src)
    write(os.path.join(dst, "old.txt"), "old")

    result = run(
        src, dst, "--overwrite", "--yes", "--permanent-delete", "--verify", "quick"
    )
    check(result.returncode == 0, f"exit {result.returncode}: {result.stderr}")
    check(os.path.isfile(os.path.join(dst, "a.txt")), "new content missing")
    check(not os.path.exists(os.path.join(dst, "old.txt")), "old content survived")
    check(is_link_path(src), "source is not a link")


@test
def dry_run_changes_nothing(tmp):
    src = os.path.join(tmp, "src")
    dst = os.path.join(tmp, "dst")
    make_tree(src)

    result = run(src, dst, "--dry-run", "--yes", "--json")
    check(result.returncode == 0, result.stderr)
    payload = json_of(result.stdout)
    check(payload["dryRun"] is True, payload)
    check(os.path.isfile(os.path.join(src, "a.txt")), "source changed")
    check(not os.path.exists(dst), "target was created")
    check(not is_link_path(src), "source became a link")


@test
def rejection_cases_are_safe(tmp):
    src = os.path.join(tmp, "src")
    make_tree(src)
    cases = [
        ("same path", src, src),
        ("target inside source", src, os.path.join(src, "nested")),
        ("missing source", os.path.join(tmp, "missing"), os.path.join(tmp, "out")),
    ]
    outer = os.path.join(tmp, "outer")
    os.makedirs(os.path.join(outer, "inner"))
    cases.append(("source inside target", os.path.join(outer, "inner"), outer))

    for label, source, target in cases:
        result = run(source, target, "--yes", "--permanent-delete")
        check(result.returncode == 1, f"{label}: expected exit 1, got {result.returncode}")
        check(not is_link_path(source), f"{label}: source became a link")

    drive = os.path.abspath(os.sep)
    result = run(drive, os.path.join(tmp, "out"), "--yes")
    check(result.returncode == 1, "drive root was not refused")
    check(not os.path.exists(os.path.join(tmp, "out")), "drive root test wrote data")


@test
def refuses_link_as_source(tmp):
    if not IS_WINDOWS:
        return
    real = os.path.join(tmp, "real")
    os.makedirs(real)
    write(os.path.join(real, "f.txt"), "x")
    link = os.path.join(tmp, "link source")
    make_junction(link, real)

    result = run(link, os.path.join(tmp, "out"), "--yes", "--permanent-delete")
    check(result.returncode == 1, f"expected refusal, got {result.returncode}")
    check(is_link_path(link), "link source was altered")
    check(os.path.isfile(os.path.join(real, "f.txt")), "link target was altered")


@test
def non_interactive_requires_yes(tmp):
    src = os.path.join(tmp, "src")
    dst = os.path.join(tmp, "dst")
    make_tree(src)

    result = run(src, dst, "--permanent-delete")
    check(result.returncode == 2, f"expected exit 2, got {result.returncode}")
    check(os.path.isfile(os.path.join(src, "a.txt")), "source changed")
    check(not os.path.exists(dst), "target was created")


@test
def recycle_bin_is_default(tmp):
    if not IS_WINDOWS:
        return
    src = os.path.join(tmp, "src")
    dst = os.path.join(tmp, "dst")
    make_tree(src)

    result = run(src, dst, "--yes", "--json")
    check(result.returncode == 0, f"exit {result.returncode}: {result.stderr}")
    payload = json_of(result.stdout)
    check(payload["ok"] is True, payload)
    check(is_link_path(src), "source is not a link")
    check(os.path.isfile(os.path.join(dst, "a.txt")), "target content missing")


@test
def recycle_handles_source_with_junction(tmp):
    if not IS_WINDOWS:
        return
    src = os.path.join(tmp, "src")
    make_tree(src)
    outside = os.path.join(tmp, "outside")
    write(os.path.join(outside, "keep.txt"), "keep")
    make_junction(os.path.join(src, "junc"), outside)

    dst = os.path.join(tmp, "dst")
    result = run(src, dst, "--yes", "--json")
    check(result.returncode == 0, f"exit {result.returncode}: {result.stderr}")
    payload = json_of(result.stdout)
    check(payload["oldCopyDisposition"] == "recycle bin", payload)
    check(is_link_path(src), "source is not a link")
    check(os.path.isfile(os.path.join(outside, "keep.txt")), "junction target was deleted")
    check(
        open(os.path.join(dst, "junc", "keep.txt"), encoding="utf-8").read() == "keep",
        "nested junction content missing",
    )


@test
def nested_links_are_recreated(tmp):
    if not IS_WINDOWS:
        return
    src = os.path.join(tmp, "src")
    make_tree(src)
    outside = os.path.join(tmp, "outside")
    write(os.path.join(outside, "o.txt"), "outside")
    write(os.path.join(src, "inner", "i.txt"), "inner")
    make_junction(os.path.join(src, "to outside"), outside)
    make_junction(os.path.join(src, "to inner"), os.path.join(src, "inner"))

    dst = os.path.join(tmp, "dst")
    result = run(src, dst, "--yes", "--permanent-delete", "--verify", "hash")
    check(result.returncode == 0, f"exit {result.returncode}: {result.stderr}")

    check(is_link_path(os.path.join(dst, "to outside")), "outside junction missing")
    check(
        open(os.path.join(dst, "to outside", "o.txt"), encoding="utf-8").read()
        == "outside",
        "outside junction broken",
    )
    check(is_link_path(os.path.join(dst, "to inner")), "inner junction missing")
    check(
        os.path.normcase(
            os.path.realpath(os.path.join(dst, "to inner"))
        )
        == os.path.normcase(os.path.realpath(os.path.join(dst, "inner"))),
        "internal junction was not remapped to the new tree",
    )
    check(
        open(os.path.join(dst, "to inner", "i.txt"), encoding="utf-8").read()
        == "inner",
        "internal junction content unreadable",
    )


def main():
    failures = []
    for fn in TESTS:
        workdir = tempfile.mkdtemp(prefix="linkmove-test-")
        try:
            fn(workdir)
            print(f"PASS  {fn.__name__}")
        except Exception:
            failures.append(fn.__name__)
            print(f"FAIL  {fn.__name__}")
            traceback.print_exc()
        finally:
            try:
                remove_path(workdir)
            except OSError:
                pass
    print(f"\n{len(TESTS) - len(failures)}/{len(TESTS)} tests passed")
    if failures:
        print("failed: " + ", ".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
