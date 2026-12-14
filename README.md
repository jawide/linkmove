# linkmove

**Move a folder to another location and leave a working link at the old path.**

An agent skill for Claude Code, Cursor, Codex, Copilot and other agents that
support the [Agent Skills](https://skills.sh) format. Inspired by the Windows
GUI tool [`linkmove-rs-nwg`](https://github.com/jawide/linkmove-rs-nwg) and
faithful to its three steps: **copy → delete → create a directory link**.

On Windows the link is an NTFS **junction** (`mklink /J`), which needs no
administrator rights; NTFS has no true directory hard links. On macOS/Linux the
skill creates a symlink.

## Install

```bash
npx skills add jawide/linkmove
```

Or install manually by copying `skills/linkmove/` into your agent's skills
directory (for Claude Code: `~/.claude/skills/linkmove/` or
`.claude/skills/linkmove/`).

## Usage

```powershell
python "<skill-dir>/scripts/linkmove.py" "C:\Games\Big Game" "D:\Games\Big Game" --dry-run
python "<skill-dir>/scripts/linkmove.py" "C:\Games\Big Game" "D:\Games\Big Game" --yes
```

```bash
python3 "<skill-dir>/scripts/linkmove.py" "/Users/me/Library/Caches/foo" "/Volumes/Data/foo" --yes
```

After the run:

```
C:\Games\Big Game            -> junction to D:\Games\Big Game
D:\Games\Big Game            -> the real folder with all data
```

| Option | Meaning |
| --- | --- |
| `--yes`, `-y` | Skip the interactive confirmation. |
| `--dry-run` | Validate and print the plan; change nothing. |
| `--overwrite` | Replace an existing target; the old target goes to the recycle bin. |
| `--permanent-delete` | Delete instead of recycle. |
| `--link-type {auto,junction,symlink}` | Windows link kind (`auto` = junction). |
| `--verify {quick,hash,none}` | `quick` paths+sizes (default), `hash` adds SHA-256. |
| `--json` | One JSON object on stdout. |

## How it works

1. Copy the source tree to a hidden staging folder next to the target.
2. Verify every relative path and file size (optionally SHA-256).
3. Rename the original source aside as a backup.
4. Recycle an existing target when `--overwrite` is given, then rename the
   verified staging copy into place.
5. Recreate any links that were inside the tree, remapping internal targets to
   the new tree.
6. Create the junction/symlink at the original source path and verify that it
   resolves to the target.
7. Recycle the backup copy of the original. If that fails, the link still
   works and the script reports where the backup is (exit code 3).

Moves are staged and rollback-aware: a failure before the link is created
restores the source; the recycle bin is the last resort for the old copy.
Junctions are never followed when copying or cleaning up, so link targets
outside the tree stay untouched.

## Safety

- Refuses drive roots, protected system/profile directories, a target inside
  the source, a source inside the target, and a source that is already a link.
- Requires `--yes` in non-interactive sessions (agents always pass it only
  after user confirmation).
- Sends the old copy to the recycle bin by default (`SHFileOperationW` on
  Windows), not to oblivion.
- Verifies the copy before touching the original.
- Network locations have no recycle bin; the script refuses unless
  `--permanent-delete` is explicit.

### Caveats

- **Permissions/ACLs** are not preserved; files inherit permissions from the
  target's parent.
- **Hard links** inside the tree become independent files.
- **Long paths** (>260 chars) may fail unless Windows long-path support is on.
- Close programs that use the folder: open files block the final rename (the
  script aborts safely and restores the source).
- To undo, remove the link itself (`cmd /c rmdir "<source>"`), then move the
  target folder back. Do not recursively delete a junction with tools that
  follow it.

## Development

```bash
python tests/run_tests.py
```

The suite covers copy fidelity (binary, unicode, spaces, empty directories),
junction creation and resolution, writes through the link, overwrite and
dry-run behaviour, all rejection paths, non-interactive confirmation, recycle
bin handling including trees that contain junctions, and nested link
recreation.

Requires Python 3.9+ (3.11 tested). No third-party dependencies.

## License

MIT — see [LICENSE](LICENSE).
