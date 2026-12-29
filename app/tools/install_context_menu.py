"""把「随机换一张壁纸」和「换回上一张壁纸」注册到桌面右键菜单里。

用法：

    # 当前用户级（**推荐，不需要管理员**）
    .venv/Scripts/python.exe app/tools/install_context_menu.py --user

    # 机器级（所有用户可见，需要管理员身份）
    .venv/Scripts/python.exe app/tools/install_context_menu.py
    .venv/Scripts/python.exe app/tools/install_context_menu.py --exe D:\\path\\a.exe
    .venv/Scripts/python.exe app/tools/install_context_menu.py --uninstall --user

写的是 `DesktopBackground\\shell` 下的**两个子键**（各带一个 `\\command`），
清单在 `MENU_ENTRIES` 里。只碰这两棵子树，卸载就是全删掉，不留残渣。
`--user` 写 `HKEY_CURRENT_USER\\Software\\Classes\\...`，否则写 `HKEY_CLASSES_ROOT\\...`；
两者同时存在时 **HKCU 优先**，所以 `--user` 也是"临时改一下试试"的干净做法。

**注册了不等于生效**：改完要重启 explorer.exe，菜单才会刷新。
脚本默认不替你重启（那会关掉你所有文件夹窗口），只打印提示；
加 `--restart-explorer` 才会重启。

`Icon` 那行：exe 里嵌的是**单张图标**，所以后面不能跟 `,0`。
写了 `,N`（N>0）时 Windows 会去找资源组里第 N 个图标，找不到就不显示图标。

⚠️ **`--silent` 在两条命令里是相反的取舍**（理由见 `menu_items()` 的 docstring）：
「随机换一张」**不能**带（带了打分窗永不弹），「换回上一张」**要**带。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    if _s is not None and hasattr(_s, "reconfigure"):
        _s.reconfigure(errors="replace")

import winreg  # noqa: E402

# 桌面背景右键菜单的子项都挂在这个键下面，和系统自带的「查看」「排序方式」并列
MENU_PARENT = r"DesktopBackground\shell"
ROOT = Path(__file__).resolve().parents[2]

# 两套写法，区别只在根键：
#   HKCR（默认）—— 机器级，所有用户可见，**必须管理员**。
#   HKCU\Software\Classes（--user）—— 当前用户级，**不需要管理员**。
# 两者同时存在时 HKCU 优先，所以 `--user` 也是"临时改一下试试"的干净做法：
# 不想要了删掉 HKCU 那棵子树，原来 HKCR 里的项会重新生效。
HIVE_CLASSES = winreg.HKEY_CLASSES_ROOT
HIVE_USER = winreg.HKEY_CURRENT_USER
USER_PREFIX = r"Software\Classes"


# 要注册的菜单项：(子键名, 菜单文字)。
#
# **名字和命令行分开**：卸载时不需要 exe，所以名字必须能单独拿到；写在一起的话
# 卸载逻辑就得编一个假 exe 去凑参数（第一版就是这么写的，很难看）。
MENU_ENTRIES: tuple[tuple[str, str], ...] = (
    ("WallhavenRandom", "随机换一张壁纸"),
    ("WallhavenRollback", "换回上一张壁纸"),
)


def menu_items(exe: Path) -> list[tuple[str, str, str]]:
    """要注册的菜单项：[(子键名, 菜单文字, 命令行), ...]。

    两件事各有一条命令，**`--silent` 的取舍完全相反**，所以必须分开写：

    * **「随机换一张壁纸」绝不能带 `--silent`**（2026-09-23 修过）。
      这个菜单是你人坐在电脑前主动点的，要的就是"换一张、然后告诉我怎么样"；
      而 `--silent` 的语义是"别打扰我"——它在 `_maybe_prompt_rating()` 开头直接
      return，**打分窗永远不会弹**。带 `--silent` 时壁纸照换，所以现象是"换了但
      没法打分"，看着像打分功能坏了，其实是命令行参数写死的。
    * **「换回上一张壁纸」必须带 `--silent`**（2026-09-24 加）。这条路径**不产生
      任何新东西**：只是把桌面退回上一张，`run_rollback()` 本来就不弹打分窗，
      `--silent` 在这里只影响"失败时弹不弹错误框"。而这个菜单是"点一下立刻退回去"
      的顺手操作，弹框反而碍事；真出问题去日志里看。
    """
    cmd_random = f'"{exe}" --random'
    cmd_rollback = f'"{exe}" --rollback --silent'
    commands = {
        "WallhavenRandom": cmd_random,
        "WallhavenRollback": cmd_rollback,
    }
    return [(name, text, commands[name]) for name, text in MENU_ENTRIES]


def find_exe(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit)
        if not p.exists():
            raise SystemExit(f"!! 指定的 exe 不存在：{p}")
        return p.resolve()
    cand = ROOT / "dist" / "WallpaperPicker.exe"
    if cand.exists():
        return cand
    raise SystemExit(
        f"!! 找不到 {cand}\n"
        "   先打包（见 CONTRIBUTING.md「本地打包 exe」），或用 --exe 指定 exe 的路径。"
    )


def _key_path(name: str, *, user: bool) -> str:
    """子键的完整路径。`--user` 时前面多一层 `Software\\Classes`。"""
    path = rf"{MENU_PARENT}\{name}"
    return (USER_PREFIX + "\\" + path) if user else path


def install(exe: Path, *, user: bool = False) -> None:
    hive = HIVE_USER if user else HIVE_CLASSES
    # 注意别写成 r"HKEY_CURRENT_USER\" —— 原始字符串不能以反斜杠结尾（SyntaxError）。
    hive_name = "HKEY_CURRENT_USER" if user else "HKEY_CLASSES_ROOT"

    for name, text, cmd in menu_items(exe):
        key_path = _key_path(name, user=user)
        with winreg.CreateKeyEx(hive, key_path, 0, winreg.KEY_WRITE) as k:
            winreg.SetValueEx(k, None, 0, winreg.REG_SZ, text)
            winreg.SetValueEx(k, "Icon", 0, winreg.REG_SZ, str(exe))
        with winreg.CreateKeyEx(hive, key_path + r"\command", 0,
                                winreg.KEY_WRITE) as k:
            winreg.SetValueEx(k, None, 0, winreg.REG_SZ, cmd)

        print(f"已注册：{text}")
        print(f"  exe     {exe}")
        print(f"  命令行  {cmd}")
        # 必须打实际路径而不是写死 HKCR —— `--user` 时写的是 HKCU，
        # 写死的话输出会指向一个**根本没被改过**的键（第一次跑就这样，纯误导）。
        print(f"  注册表  {hive_name}\\{key_path}")
        print()
    # 必须打 `display` 而不是写死 HKCR —— `--user` 时写的是 HKCU，
    # 写死的话输出会指向一个**根本没被改过**的键（第一次跑就这样，纯误导）。
    print(f"  注册表  {hive_name}\\{key_path}")
    print()
    print("要重启一次 explorer.exe 才会出现在菜单里：")
    print("  任务管理器 → 找到「Windows 资源管理器」→ 右键「重新启动」")
    print("  或者重跑本脚本并加 --restart-explorer")


def uninstall(*, user: bool = False) -> None:
    """把注册过的菜单项全部删掉。

    **按 `menu_items()` 里的名字逐个删**，不写死某一个：加了新菜单项之后忘了改
    卸载逻辑，会留下一棵没人管的子树（用户以为卸干净了，右键菜单里还挂着一条
    点了会执行旧 exe 的项）。
    """
    hive = HIVE_USER if user else HIVE_CLASSES
    hive_name = "HKEY_CURRENT_USER" if user else "HKEY_CLASSES_ROOT"

    def del_tree(path: str) -> None:
        with winreg.OpenKey(hive, path, 0,
                            winreg.KEY_READ | winreg.KEY_WRITE) as k:
            while True:
                try:
                    sub = winreg.EnumKey(k, 0)
                except OSError:
                    break
                del_tree(rf"{path}\{sub}")
        winreg.DeleteKey(hive, path)

    removed = 0
    for name, text in MENU_ENTRIES:
        key_path = _key_path(name, user=user)
        try:
            del_tree(key_path)
        except FileNotFoundError:
            continue
        removed += 1
        print(f"已删除 {text}（{hive_name}\\{key_path}）")
    if not removed:
        print("菜单项本来就没注册，无需卸载。")
        return
    print("同样要重启 explorer.exe 才会从菜单里消失。")


def restart_explorer() -> None:
    """重启资源管理器。会关掉所有文件夹窗口，所以只在你明确要求时做。"""
    subprocess.run(["taskkill", "/f", "/im", "explorer.exe"],
                   capture_output=True, check=False)
    # 用 explorer.exe 自己启动（不带参数）来恢复 shell，比 start 稳
    subprocess.Popen(["explorer.exe"])
    print("已重启 explorer.exe。")


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="install_context_menu",
        description="把「随机换一张壁纸」「换回上一张壁纸」加到桌面右键菜单。"
                    "默认写 HKCR（机器级，需要管理员）；加 --user 写 HKCU（免管理员）。",
    )
    ap.add_argument("--exe", default=None, help="指定 WallpaperPicker.exe 的路径")
    ap.add_argument("--uninstall", action="store_true", help="从右键菜单里移除")
    ap.add_argument("--user", action="store_true",
                    help="只对当前用户生效，写 HKEY_CURRENT_USER\\Software\\Classes"
                         "（**不需要管理员权限**）。优先级高于 HKCR")
    ap.add_argument("--restart-explorer", action="store_true",
                    help="改完顺手重启 explorer.exe（会关掉所有文件夹窗口）")
    args = ap.parse_args()

    try:
        if args.uninstall:
            uninstall(user=args.user)
        else:
            install(find_exe(args.exe), user=args.user)
    except PermissionError:
        # 不包一层的话，用户看到的是一屏 traceback，最后一行才是
        # `PermissionError: [WinError 5] 拒绝访问。` —— 看不出是权限问题。
        print("!! 拒绝访问：注册表 HKEY_CLASSES_ROOT 需要管理员权限。")
        print("   两条路选一条：")
        print("     · 用管理员身份重新打开一个终端，再跑一次；")
        print("     · 或者加 --user，只对当前用户生效、免管理员：")
        print("       .venv/Scripts/python.exe app/tools/install_context_menu.py --user")
        return 5

    if args.restart_explorer:
        restart_explorer()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
