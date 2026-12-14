---
name: linkmove
description: Move a directory to a new location and leave a working directory link at the old path — an NTFS junction on Windows (no admin rights needed), a symlink on macOS/Linux. Use when the user asks to "link move" a folder, relocate a folder to another drive and keep the old path working, or says 链接移动、移动目录并创建链接、把文件夹搬到别的盘再做个软链接/硬链接. Copies, verifies, recycles the original, and creates the link.
---

# linkmove

Move a folder and leave a link behind, mirroring the `linkmove-rs-nwg` Windows utility: **copy → verify → move the original aside → place the copy → create a directory link → recycle the old copy**.

A true *hard link* cannot point at a directory on NTFS or ext4. On Windows this skill creates an NTFS **junction** (`mklink /J`) — the same thing the original tool calls a "链接" — which needs no administrator rights. On macOS/Linux it creates a symlink.

## Before running

1. Resolve both absolute paths and restate them to the user: which folder moves, where it goes, and that the old path becomes a link.
2. Warn that data is being **moved**, and that any program using the folder must be closed first. A folder held open makes the final rename fail (the script aborts safely).
3. Ask for explicit confirmation. Only after the user says yes, run the script with `--yes`.
4. Run `--dry-run` first for large or unfamiliar folders; it prints the plan and changes nothing.
5. Never chain this with deletions, never target a drive root or a system/profile directory, and never add `--overwrite` or `--permanent-delete` unless the user approved that exact action.

## Run

The script is at `scripts/linkmove.py` next to this file. Use the skill directory the agent loaded, quoted:

```powershell
python "<skill-dir>/scripts/linkmove.py" "<source>" "<target>" --yes
```

```bash
python3 "<skill-dir>/scripts/linkmove.py" "<source>" "<target>" --yes
```

On Windows, `python` usually exists; fall back to `py -3`. Forward slashes (`D:/Games/Foo`) and backslashes both work. Quote every path that contains spaces.

Examples:

```powershell
# Move a game to another drive and leave a junction on C:
python "<skill-dir>/scripts/linkmove.py" "C:\Games\Big Game" "D:\Games\Big Game" --dry-run
python "<skill-dir>/scripts/linkmove.py" "C:\Games\Big Game" "D:\Games\Big Game" --yes
```

```bash
# macOS/Linux: move a cache and leave a symlink
python3 "<skill-dir>/scripts/linkmove.py" "/Users/me/Library/Caches/foo" "/Volumes/Data/foo" --yes
```

### Options

| Option | Meaning |
| --- | --- |
| `--yes`, `-y` | Skip the interactive confirmation. Use only after the user confirmed. |
| `--dry-run` | Validate and print the plan; change nothing. |
| `--overwrite` | Replace an existing target directory (the old target goes to the recycle bin). Requires explicit user approval. |
| `--permanent-delete` | Delete instead of recycle. Only when the user asks; the recycle bin is the safety net. |
| `--link-type {auto,junction,symlink}` | Windows link kind. `auto` = junction on Windows, symlink elsewhere. |
| `--verify {quick,hash,none}` | `quick` = paths + sizes (default), `hash` = also SHA-256 of every file, `none` = skip. |
| `--json` | Print exactly one JSON object, for machine reading. |

## Interpreting the result

- **Exit 0** — success. Report the target path, the source link, file/byte counts, and the disposition of the old copy.
- **Exit 3** — the link works, but cleanup was incomplete (usually the old copy could not be recycled). Report the warning and the leftover `backupLeft` path; the user can delete it after checking the link.
- **Exit 1** — failure. Read the message: before step 3 the source is untouched; after it, the script renames the original back. If a backup path is reported, the original tree is there.
- **Exit 2** — usage or confirmation problem; nothing changed.

With `--json`, parse the object: `ok`, `source`, `target`, `linkType`, `files`, `bytes`, `oldCopyDisposition`, `backupLeft`, `warnings`, or `error` on failure. Do not claim success unless the process exited 0 or 3 with `ok: true`.

## Safety rules

- Do not work around a refusal (drive root, protected system/profile directory, target inside source, source inside target, source already a link). Explain it and pick a safe path with the user.
- A junction/symlink is machine-local. Do not link-move folders on network shares, or on removable drives that will be unplugged.
- Deleting a junction with `rm -rf` or `Remove-Item -Recurse` can delete the **target's contents** on some tools; to undo, remove the link with `cmd /c rmdir "<source>"` (Windows) or `rm "<source>"` (macOS/Linux), then move the target back.
- Permissions/ACLs are not preserved: files inherit permissions from the target's parent. Hard links inside the tree become independent copies. Mention this if it matters.
- Very long paths (>260 characters) may fail unless Windows long-path support is enabled; the script aborts and leaves the source intact.
