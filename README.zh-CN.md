# linkmove

**把一个文件夹移动到新位置，并在原路径留下可用的目录链接。**

[English](README.md) | 简体中文

适用于 Claude Code、Cursor、Codex、Copilot 等支持 [Agent Skills](https://skills.sh) 格式的智能体技能。核心三步：**复制 → 删除 → 创建目录链接**。

Windows 下链接是 NTFS **junction**（`mklink /J`），无需管理员权限；NTFS 本身不支持目录硬链接。macOS/Linux 下创建 symlink。

## 安装

```bash
npx skills add jawide/linkmove
```

也可以手动安装：把 `skills/linkmove/` 复制到智能体的技能目录（Claude Code 为 `~/.claude/skills/linkmove/` 或 `.claude/skills/linkmove/`）。

## 用法

```powershell
python "<skill-dir>/scripts/linkmove.py" "C:\Games\Big Game" "D:\Games\Big Game" --dry-run
python "<skill-dir>/scripts/linkmove.py" "C:\Games\Big Game" "D:\Games\Big Game" --yes
```

```bash
python3 "<skill-dir>/scripts/linkmove.py" "/Users/me/Library/Caches/foo" "/Volumes/Data/foo" --yes
```

运行后：

```
C:\Games\Big Game            -> 指向 D:\Games\Big Game 的 junction
D:\Games\Big Game            -> 存放全部数据的真实目录
```

| 参数 | 说明 |
| --- | --- |
| `--yes`, `-y` | 跳过交互式确认。 |
| `--dry-run` | 只校验并打印计划，不做任何修改。 |
| `--overwrite` | 替换已存在的目标，旧目标送入回收站。 |
| `--permanent-delete` | 永久删除，而不是送入回收站。 |
| `--link-type {auto,junction,symlink}` | Windows 链接类型（`auto` = junction）。 |
| `--verify {quick,hash,none}` | `quick` 校验路径和大小（默认），`hash` 额外校验 SHA-256。 |
| `--json` | 在标准输出打印单个 JSON 对象。 |

## 工作原理

1. 将源目录复制到目标旁边的隐藏暂存目录。
2. 校验每个相对路径与文件大小（可选 SHA-256）。
3. 把源目录改名备份。
4. 指定 `--overwrite` 时，先把已有目标移入回收站，再把校验过的暂存副本改名到位。
5. 重建目录树内部的链接，并把指向树内的目标重映射到新目录。
6. 在原源路径创建 junction/symlink，并验证它解析到目标。
7. 把原目录备份移入回收站。若失败，链接仍然可用，脚本会报告备份位置（退出码 3）。

移动采用暂存与回滚：创建链接之前失败会恢复源目录；回收站是旧副本的最后保障。复制和清理时从不跟随 junction，因此树外的链接目标不会被误删。

## 安全

- 拒绝磁盘根目录、受保护的系统/用户配置目录、目标位于源内、源位于目标内，以及源本身已经是链接的情况。
- 非交互环境必须传 `--yes`（智能体只在用户确认后才传入）。
- 默认把旧副本送入回收站（Windows 使用 `SHFileOperationW`），而不是永久删除。
- 动原目录之前先校验副本。
- 网络位置没有回收站；除非显式指定 `--permanent-delete`，否则拒绝执行。

### 注意事项

- **不保留权限/ACL**，文件继承目标父目录的权限。
- 目录树内部的**硬链接**会变成独立文件。
- Windows **长路径**（超过 260 字符）可能失败，除非已启用长路径支持。
- 请关闭正在使用该文件夹的程序：被占用的文件会阻止最后的改名（脚本会安全中止并恢复源目录）。
- 撤销时先删除链接本身（`cmd /c rmdir "<源路径>"`），再把目标文件夹移回。不要用会跟随 junction 的工具递归删除它。
- 这里的“硬链接”针对目录：Windows 使用 junction，macOS/Linux 使用 symlink；真正的硬链接只能指向文件。

## 开发

```bash
python tests/run_tests.py
```

测试覆盖复制完整性（二进制、中文、空格、空目录）、junction 创建与解析、通过链接写入、覆盖与 dry-run、所有拒绝场景、非交互确认、回收站处理（包括包含 junction 的目录树）以及嵌套链接重建。

需要 Python 3.9+（已在 3.11 测试），无第三方依赖。

## 许可证

MIT，见 [LICENSE](LICENSE)。
