"""Windows 壁纸相关：显示器探测、填充方式、设置/读取当前壁纸。

全部走 ctypes + winreg，不依赖 pywin32，方便 PyInstaller 打包。
"""
from __future__ import annotations

import ctypes
import os
import subprocess
from ctypes import wintypes
from pathlib import Path

from .config import FILL_MODES
from .logsetup import get_logger

log = get_logger("winwall")


def _win_dll(name: str):
    """取一个**带 last-error 支持**的 DLL 对象。

    默认的 `ctypes.windll.user32` 是 `use_last_error=False` 的：ctypes 不会在每个
    调用之后替你保存 `GetLastError()`，于是 `ctypes.get_last_error()` **永远返回 0**
    ——`set_wallpaper` 里拿它拼的错误信息就永远是 `[Errno 0]`，等于白写。
    自己建一个开了开关的实例，同一个函数名再取就是带 last-error 的版本。
    """
    try:
        return ctypes.WinDLL(name, use_last_error=True)
    except Exception:              # pragma: no cover - 非 Windows / 极端环境
        return getattr(ctypes.windll, name)


_user32 = _win_dll("user32")
_kernel32 = _win_dll("kernel32")

# `GetTickCount64` 返回 ULONGLONG。**不声明 restype 的话 ctypes 按 `c_int`
# （32 位有符号）解释返回值**：开机超过 24.8 天后高位为 1，拿到的是个负数。
# `idle_milliseconds` 会把它夹成 0 = "刚操作过"，于是 `--random` 挂在计划任务里
# 该跳过的打分窗又弹出来了——而且只在长时间不关机的机器上复现。
_kernel32.GetTickCount64.argtypes = []
_kernel32.GetTickCount64.restype = ctypes.c_uint64

SM_CXSCREEN, SM_CYSCREEN = 0, 1

SPI_SETDESKWALLPAPER = 20
SPIF_UPDATEINIFILE = 0x01
# ⚠️ 不要用 `SPIF_SENDWININICHANGE`（2026-12-10 实测）。它是**同步广播**
# `WM_SETTINGCHANGE` 给所有顶层窗口并等它们处理完——本机实测这一位让
# `SystemParametersInfoW` 从 **0.3ms 变成 13.2 秒**（三次数值：13225/13293/13113ms）。
# 这 13 秒里壁纸**已经换好了**（`IDesktopWallpaper.GetWallpaper` 与桌面像素都验证过），
# 用户看到的是"图换了，打分窗半天不出来"。
# 只带 `SPIF_UPDATEINIFILE` 时：调用 0.3ms 返回，COM 读到的三块屏壁纸全部更新，
# 用 `PrintWindow` 抓 WorkerW 的像素均值从 (53,35,74) 变成 (124,86,78) —— 确实重绘了。
# 广播那一位只影响"别的程序知不知道设置变了"，跟壁纸本身无关。
SPIF_SENDWININICHANGE = 0x02

_DESKTOP_KEY = r"Control Panel\Desktop"


# --------------------------------------------------------------------- DPI
def enable_dpi_awareness() -> str:
    """开启 Per-Monitor V2 DPI 感知，避免高缩放下界面发糊。返回实际生效的模式。"""
    try:
        # PER_MONITOR_AWARE_V2 = -4
        if _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return "per-monitor-v2"
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return "per-monitor"
    except Exception:
        pass
    try:
        _user32.SetProcessDPIAware()
        return "system"
    except Exception:
        return "none"


def system_dpi() -> int:
    """当前系统 DPI（96 表示 100% 缩放）。"""
    try:
        return int(_user32.GetDpiForSystem())
    except Exception:
        return 96


# --------------------------------------------------------------------- 显示器
class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


_MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
    ctypes.POINTER(_RECT), wintypes.LPARAM,
)


def list_monitors() -> list[dict]:
    """返回每台显示器的设备名、位置、尺寸和是否主屏。"""
    _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFOEXW)]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    _user32.EnumDisplayMonitors.argtypes = [
        wintypes.HDC, ctypes.POINTER(_RECT), _MONITORENUMPROC, wintypes.LPARAM,
    ]

    found: list[dict] = []

    def _cb(hmon, hdc, lprc, data):  # noqa: ANN001
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            r = info.rcMonitor
            found.append({
                "device": info.szDevice,
                "x": r.left,
                "y": r.top,
                "width": r.right - r.left,
                "height": r.bottom - r.top,
                "primary": bool(info.dwFlags & 1),
            })
        return True

    try:
        _user32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(_cb), 0)
    except Exception as exc:  # pragma: no cover - 极端情况兜底
        log.warning("枚举显示器失败：%s", exc)

    if not found:
        found.append({
            "device": "primary",
            "x": 0, "y": 0,
            "width": _user32.GetSystemMetrics(SM_CXSCREEN),
            "height": _user32.GetSystemMetrics(SM_CYSCREEN),
            "primary": True,
        })
    return found


def max_resolution() -> tuple[int, int]:
    """所有显示器中最大的宽 × 高——用作 atleast 的默认值。"""
    monitors = list_monitors()
    if not monitors:
        return (_user32.GetSystemMetrics(SM_CXSCREEN),
                _user32.GetSystemMetrics(SM_CYSCREEN))
    return (max(m["width"] for m in monitors), max(m["height"] for m in monitors))


def auto_resolution_text() -> str:
    w, h = max_resolution()
    return f"{w}x{h}"


def describe_displays() -> str:
    """给界面用的一行人话描述。"""
    monitors = list_monitors()
    parts = []
    for m in monitors:
        tag = "主屏" if m["primary"] else "副屏"
        parts.append(f"{tag} {m['width']}x{m['height']}")
    w, h = max_resolution()
    return "；".join(parts) + f"　→ 自适应取值 {w}x{h}"


# --------------------------------------------------------------------- 光标在哪块屏
class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


MONITOR_DEFAULTTONEAREST = 2


def cursor_monitor_workarea() -> tuple[int, int, int, int] | None:
    """光标所在显示器的**工作区**：`(x, y, width, height)`；取不到返回 None。

    给打分窗定位用（N19）：它原来按**主屏**算右下角，双屏时如果用户在副屏工作，
    窗口会跑到主屏去——而打分窗是"你刚看到一张图"的即时反馈，跑错屏很难注意到。

    两个细节：
    * 取 `rcWork`（工作区）而不是 `rcMonitor`——工作区**不含任务栏**，
      贴右下角时才不会被任务栏压住；
    * `MonitorFromPoint(..., DEFAULTTONEAREST)` 拿的是"离光标最近的那块屏"，
      光标正好在两屏缝隙上时也有确定结果（返回 None 的话调用方会回落到主屏）。
    """
    try:
        _user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        _user32.GetCursorPos.restype = wintypes.BOOL
        _user32.MonitorFromPoint.argtypes = [_POINT, wintypes.DWORD]
        _user32.MonitorFromPoint.restype = wintypes.HMONITOR
        _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR,
                                            ctypes.POINTER(_MONITORINFOEXW)]
        _user32.GetMonitorInfoW.restype = wintypes.BOOL

        pt = _POINT()
        if not _user32.GetCursorPos(ctypes.byref(pt)):
            return None
        # 注意 `MonitorFromPoint` 的 POINT 是**按值传**的（不是指针）
        hmon = _user32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return None
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if not _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return None
        r = info.rcWork
        return (r.left, r.top, r.right - r.left, r.bottom - r.top)
    except Exception as exc:      # noqa: BLE001 - 非 Windows / API 缺失都当取不到
        log.debug("取光标所在显示器失败（回落到主屏）：%s", exc)
        return None


# --------------------------------------------------------------------- 壁纸
def get_current_wallpaper() -> str:
    """读取当前桌面壁纸路径（可能为空字符串）。"""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _DESKTOP_KEY) as key:
            value, _ = winreg.QueryValueEx(key, "WallPaper")
            return str(value or "")
    except (OSError, ImportError, FileNotFoundError):
        return ""


def _write_style(fill_mode: str) -> None:
    style, tile = FILL_MODES.get(fill_mode, FILL_MODES["fill"])
    import winreg

    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _DESKTOP_KEY, 0,
                            winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "WallpaperStyle", 0, winreg.REG_SZ, style)
        winreg.SetValueEx(key, "TileWallpaper", 0, winreg.REG_SZ, tile)


def set_wallpaper(path: str | os.PathLike, fill_mode: str = "fill") -> None:
    """把指定图片设为桌面壁纸。失败抛 OSError。"""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"壁纸文件不存在：{p}")

    _write_style(fill_mode)

    ok = _user32.SystemParametersInfoW(
        SPI_SETDESKWALLPAPER, 0, ctypes.c_wchar_p(str(p)),
        # 只写用户配置、不广播。见文件顶部 `SPIF_SENDWININICHANGE` 那段的实测数据：
        # 带上广播这一位，这一步会同步卡 13 秒，而壁纸其实早就换好了。
        SPIF_UPDATEINIFILE,
    )
    if not ok:
        # 这个 errno 现在是真的了（见 `_win_dll`）。API 失败时不总是设置 last error，
        # 所以 0 也正常，别把 0 当成"没有错误信息"就丢掉——把填充方式和路径带上，
        # 出问题时光看这一行就够定位。
        raise OSError(ctypes.get_last_error() or 0,
                      f"设置壁纸失败：SystemParametersInfoW 返回 0"
                      f"（填充方式={fill_mode}，文件={p}）")
    log.info("壁纸已设置：%s（填充方式=%s）", p, fill_mode)


def open_in_explorer(path: str | os.PathLike, select_file: bool = False) -> None:
    """打开文件夹；select_file=True 时定位并选中该文件。"""
    target = Path(path)
    if select_file and target.is_file():
        # 不要用 os.system 拼命令串：路径里出现一个引号就能把命令切断，
        # 而且 os.system 会闪一个 cmd 窗口。用列表参数直接交给 CreateProcess。
        #
        # 注意 `/select,` 必须和路径**分成两个参数**。写成 f"/select,{target}" 的话，
        # 路径含空格时 subprocess 会把整个 `/select,C:\...` 括起来变成
        # `"/select,C:\...\nature 3840x2160 abc.jpg"`，explorer 解析不出开关，
        # 实测会退化成打开「文档」目录。分开传才是 `explorer /select, "<路径>"`。
        subprocess.Popen(["explorer", "/select,", str(target)])
    else:
        folder = target if target.is_dir() else target.parent
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(str(folder))  # noqa: S606 - Windows 专用


# --------------------------------------------------------------------- 回收站
FO_DELETE = 0x0003
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400


class _SHFILEOPSTRUCTW(ctypes.Structure):
    """`SHFileOperationW` 的参数结构。

    ⚠️ `fFlags` 必须是 **WORD（16 位）**，不是 DWORD。官方文档里它的 C 类型写作
    `FILEOP_FLAGS`，而 `FILEOP_FLAGS` 的定义就是 WORD。写成 DWORD 的话，
    **它后面每个字段的偏移都多 2 字节**：`fAnyOperationsAborted` 读到的是 `pTo`
    的高位、`lpszProgressTitle` 读到一个野指针——这个 API 会当场把进程读崩，
    而且崩得毫无线索。这是它最经典的坑。
    """
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", ctypes.c_uint16),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def move_to_recycle_bin(path: str | os.PathLike) -> bool:
    """把文件丢进**回收站**（不是直接抹掉）。成功 True，失败 False。

    「换回上一张」要丢掉刚下载的那张图，但"点错一下"不该是不可逆的损失，
    所以走回收站——误丢了还能自己捞回来。历史页的「删除」是 `unlink()` 永久删除
    并会二次确认，那是另一条语义（用户明确知道自己在删东西），别混用。

    用 `SHFileOperationW` 而不是 `SHFileOperation`：后者是 ANSI 版，中文路径会乱码。
    四个标志各有分工：
        ALLOWUNDO       —— **有它才进回收站**，没有就是永久删除
        NOCONFIRMATION  —— 不弹"确定要删除吗"（我们自己已经确认过了）
        NOERRORUI       —— 不弹错误框。这个 API 是**模态**的，弹出来会卡住调用方
        SILENT          —— 不出进度动画

    **不抛异常**，失败返回 False。另外 `ALLOWUNDO` 只对本地固定磁盘有效：
    网络盘、部分 U 盘上没有回收站，这时它等同于永久删除——所以调用方必须先确认
    路径确实在保存目录里，别把用户别处的文件丢进来。
    """
    p = str(path or "").strip()
    if not p or not Path(p).is_file():
        return False
    try:
        op = _SHFILEOPSTRUCTW()
        op.hwnd = None
        op.wFunc = FO_DELETE
        # pFrom 是**双 NUL 结尾**的多字符串（这 API 本来就能一次删一批）。
        # ctypes 给 Python str 自动补一个 NUL，所以这里自己再加一个凑够两个。
        # 结尾的 "\\0" 别删——少一个 NUL，函数会把后面的内存当成第二个路径。
        op.pFrom = os.path.abspath(p) + "\0"
        op.pTo = None
        op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT

        shell32 = ctypes.windll.shell32
        shell32.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
        shell32.SHFileOperationW.restype = ctypes.c_int
        code = int(shell32.SHFileOperationW(ctypes.byref(op)))

        # ⚠️ **判据是"文件还在不在"，不是返回码**（2026-09-24 实测）。
        #
        # 本机上走 `FOF_ALLOWUNDO` 这条路径**恒定返回 2**（ERROR_FILE_NOT_FOUND），
        # 而文件其实已经进了回收站——用 `SHQueryRecycleBinW` 数过：条目数 +1、
        # 体积 +4096 字节。对照实验：把 `ALLOWUNDO` 去掉（永久删除）返回 0，
        # 所以不是路径写错、也不是 `%TEMP%` 的问题。
        #
        # 只信返回码的后果很具体：每次删除都报"失败"，而调用方
        # （`delete_wallpaper` / `discard_wallpaper`）对失败的处理是"**留着记录**"
        # ——于是文件没了、历史记录还在，那一行显示成「已丢失」，
        # 用户以为删失败了又去点一次。
        #
        # 返回码只用来记日志（`--noconsole` 下看不到，但日志文件里有）。
        if Path(p).is_file():
            log.warning("移入回收站失败：%s（SHFileOperationW 返回 %d，文件仍在原位置）",
                        p, code)
            return False
        if code != 0 or op.fAnyOperationsAborted:
            log.info("已移入回收站：%s（SHFileOperationW 返回 %d，文件已不在原位置）",
                     p, code)
        else:
            log.info("已移入回收站：%s", p)
        return True
    except Exception as exc:      # noqa: BLE001 - 非 Windows / API 缺失都按失败处理
        log.warning("移入回收站失败：%s（%s）", p, exc)
        return False


# --------------------------------------------------------------------- 空闲检测
class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


def idle_milliseconds() -> int:
    """距上次键鼠输入过了多少毫秒。

    用途：`--random` 挂在计划任务里、你人不在电脑前时，不该弹出打分窗。
    纯 ctypes，零依赖（与 pywin32 无关，打包不受影响）。

    取不到（非 Windows / API 失败）时返回 0，意思是"当作你正在电脑前"——
    宁可多弹一次也别把功能整个关掉。
    """
    try:
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not _user32.GetLastInputInfo(ctypes.byref(info)):
            return 0
        try:
            now = int(_kernel32.GetTickCount64())
        except Exception:
            now = int(_user32.GetTickCount())
        # `dwTime` 只有 **32 位**（`GetLastInputInfo` 用的是 `GetTickCount` 语义），
        # 机器连续开机超过 49.7 天它就回绕一次。先按 32 位取模再相减，回绕自动抵消
        # ——只要"空闲时长 < 49.7 天"（对我们永远成立）结果就是对的。
        now32 = now & 0xFFFFFFFF
        delta = (now32 - int(info.dwTime)) & 0xFFFFFFFF
        # 时钟倒退/计数异常时差值会绕成接近 2^32 的大数，那当成"刚操作过"，
        # 宁可多弹一次打分窗也别把功能整个关掉。
        if delta > 0x7FFFFFFF:
            return 0
        return delta
    except Exception:      # pragma: no cover - 极端兜底
        return 0


def user_is_away(threshold_ms: int = 300000) -> bool:
    """判断"人不在电脑前"。threshold_ms 默认 5 分钟。"""
    return idle_milliseconds() >= max(1000, int(threshold_ms))
