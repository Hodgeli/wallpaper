"""打分弹窗：给刚换上的壁纸打分，作为偏好学习的输入。

设计要点（见 docs/preference-learning-design.md §8）：
    · 总分必填，风格/主题选填——不动滑块就继承总分
    · 分辨率适配度只读展示，由几何算出，不需要用户打分
    · 不抢焦点：置顶但不 focus_force，靠任务栏闪烁提示
    · 60 秒无操作自动收，视为"跳过"
    · 全局单例：`--random` 高频触发时不堆叠
    · 「换回上一张」在按钮区最左边，和「保存 / 跳过」隔着整行——它会把刚下载的
      那张图丢进回收站，属于破坏性动作，不该和确认按钮挨着

这个模块的所有对外函数都保证**不抛异常**——打包版是 --noconsole，
弹窗出问题绝不能影响"壁纸已经换好了"这个事实。
"""
from __future__ import annotations

import ctypes
import tkinter as tk
from ctypes import wintypes
from tkinter import ttk
from typing import Any

from ..config import LOW_SCORE_MAX, Config, as_int
from ..logsetup import get_logger
from ..prefs import FAVORITE_SCORE
from .theme import MONO_CANDIDATES, palette
from .tooltip import Tooltip

log = get_logger("ui.rating")

# Win32 禁拖消息（替代方案：禁止跨屏拖动，换屏走「整窗替换」）
# Windows 在混合 DPI 拖动中由模态移动循环重算尺寸与重绘非客户区，Tk 无法可靠
# 跟随；与其反复打补丁，不如干脆不让打分窗被拖动，换屏时销毁旧窗、在新屏新建。
_WM_NCLBUTTONDOWN = 0x00A1
_WM_SYSCOMMAND = 0x0112
_HTCAPTION = 2
_SC_MOVE = 0xF010
_GWLP_WNDPROC = -4
_GA_ROOT = 2
try:
    _WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND,
                                  wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
except AttributeError:                # 非 Windows 上不提供 WINFUNCTYPE
    _WNDPROC = None

# 滑块的取值范围。十分制，但允许 0（"完全不想要"）和 10（"完美"）
SCORE_MIN, SCORE_MAX = 0, 10

# 三档快选的标签与默认分数。**标签固定，分数可配**（设置页的 `pref_quick_scores`）。
QUICK_LABELS = ("不喜欢", "还行", "喜欢")
DEFAULT_QUICK_SCORES: tuple[float, float, float] = (2.0, 5.0, 8.0)

# 打分窗的内容宽度（**96 DPI 逻辑像素**）。**所有说明文字的 wraplength 都从它推**。
# 以前三处各写死 380，而窗口实际宽度由最长的那行（按钮行）决定，约 460——
# 结果是长句在左边提前折行、右边空一大块，看着像没排版。现在用一条 1px 高的
# 占位条把宽度钉住，折行位置就和版面一致了。
DIALOG_WIDTH = 460
OUTER_PAD_X = 18
WRAP = DIALOG_WIDTH - OUTER_PAD_X * 2

# 96 DPI 基准下的字号（**像素**，对应原来的 9pt / 14pt）。
# 关键是 Tk 的字号一律用**负数**（像素）传，绝不再写 pt：
# `tk scaling` 是全局单值（GUI 路径 1.3333，`--random` 路径 1.0），
# pt 字号会被它再乘一次，同一份代码两个入口的字号就差 25%。
# 用负号像素字号 + 显式 `_px()` 后，打分窗完全不依赖全局 `tk scaling`，
# 也不受主窗口缩放影响；跨屏时只按目标屏 DPI 换算一次。
BODY_PX = 12          # 9pt @96dpi
TITLE_PX = 19         # 14pt @96dpi
MONO_PX = 12          # 等宽适配度条


def parse_quick_scores(raw: Any) -> tuple[float, float, float]:
    """把 `pref_quick_scores`（形如 `"2,5,8"`）解析成三档分数。

    任何解析不出来的情况都回默认值——**打分窗绝不能因为这个配置项写坏而弹不出来**，
    它是"壁纸已经换好了"之后才走的一步，这里出问题会连累主流程。
    三个值还要夹到 0~10 并且升序（标签是"不喜欢 / 还行 / 喜欢"，顺序反了就成了
    "越喜欢的按钮分越低"）。
    """
    parts = [p.strip() for p in str(raw or "").split(",") if p.strip()]
    if len(parts) != 3:
        return DEFAULT_QUICK_SCORES
    try:
        low, mid, high = (min(float(SCORE_MAX), max(float(SCORE_MIN), float(p)))
                          for p in parts)
    except (TypeError, ValueError):
        return DEFAULT_QUICK_SCORES
    if not (low <= mid <= high):
        return DEFAULT_QUICK_SCORES
    return (low, mid, high)


# 全局唯一实例。单例保护是硬要求：--random 每 30 分钟触发一次，
# 如果上一次的弹窗还没被处理，新的一次会叠加出一个新窗口。
_current: RatingDialog | None = None


class RatingDialog(tk.Toplevel):
    """一张壁纸的打分窗。非模态，会自己超时关闭。

    ⚠️ 本窗**不支持拖动**（Win32 钩子拦掉标题栏拖动与系统移动命令）。
    混合 DPI 双屏下，Windows 在模态移动循环里自行重算窗口尺寸并擦背景，
    Tk 无法可靠跟随——笔记本 100% 屏上拖动仍会闪黑边、尺寸跳动。
    换屏改用标题栏的「换到另一块屏」按钮：销毁旧窗，在目标屏新建全新实例。
    """

    def __init__(self, master: tk.Misc, record: dict[str, Any], cfg: Config,
                 *, on_submit: Any = None, on_close: Any = None,
                 timeout_seconds: int = 60,
                 fit: float | None = None,
                 can_use_previous: bool = False,
                 mode: str = "rate",
                 initial_total: float | None = None,
                 initial_dpi: int | None = None,
                 placement_area: tuple[int, int, int, int] | None = None,
                 carry: dict[str, Any] | None = None) -> None:
        super().__init__(master)
        self.record = dict(record or {})
        self.cfg = cfg
        self._on_submit = on_submit
        self._on_close_cb = on_close
        self._timeout_seconds = timeout_seconds
        self._result: dict[str, Any] | None = None
        self._closed = False
        self._timer: str | None = None
        # 夹到和设置页「打分窗超时」同一个区间（5~600）。`as_int` 只挡类型不挡
        # 量级，手改一个 99999 会让倒计时显示成一天多。
        self._remaining = min(600, max(5, int(timeout_seconds)))
        self._fit = fit
        self._can_use_previous = bool(can_use_previous)
        # "rerate" = 从历史页重新打分：不自动超时、没有「换回上一张」/低分提示，
        # 取消不记 skipped。默认 "rate" 是原来的打分窗，行为完全不变。
        self._rerate = str(mode) == "rerate"
        self._initial_total = initial_total
        self._quick_scores = parse_quick_scores(cfg.get("pref_quick_scores"))
        # 建立自己的物理像素坐标系：_px() 管几何，_font() 管像素字号，
        # 都不依赖全局 `tk scaling`（GUI 路径 1.3333，--random 路径 1.0）。
        # 窗口禁止拖动 → 所在屏固定 → 只按创建时那块屏的 DPI 换算一次。
        if initial_dpi is not None and placement_area is not None:
            self._dpi = int(initial_dpi)
            self._area: tuple[int, int, int, int] | None = placement_area
        else:
            try:
                from ..winwall import cursor_monitor_info
                dpi, area = cursor_monitor_info()
            except Exception:      # noqa: BLE001 - 非 Windows / API 缺失按 96
                dpi, area = 96, None
            self._dpi = int(initial_dpi) if initial_dpi is not None else int(dpi)
            self._area = area
        self._dpi_scale = self._scale_for_dpi(self._dpi)
        self._expected_size: tuple[int, int] | None = None
        self._top_hwnd: int | None = None
        self._wndproc_cb: Any = None
        self._old_wndproc: Any = None

        self.title("重新打分" if self._rerate else "给这张壁纸打分")
        self.resizable(False, False)
        # ⚠️ 只置顶，**不** focus_force()、**不** grab_set()。
        # 你正在全屏应用里工作时被一个打分窗抢走焦点是极其恼人的。
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", self._on_skip)
        # 顶层 HWND 销毁前必须恢复原 WndProc，否则消息会打进已释放的 Python 回调
        self.bind("<Destroy>", self._on_destroy_hook, add="+")

        self._build()
        if carry:
            self._restore_state(carry)
        self._center()
        self._install_no_drag_hook()
        # 初次布局 + 展开「微调」都可能让窗口变高。`_center` 是按**初始**
        # 高度算的位置，变高后底部（也就是按钮行）会被屏幕边缘或任务栏吃掉——
        # 所以每次几何稳定后都夹一次工作区。
        self.after_idle(self._clamp_to_workarea)
        if not self._rerate:
            self._tick()

    # ------------------------------------------------------------ Win32 禁拖
    def _install_no_drag_hook(self) -> None:
        """子类化 TkTopLevel 的 WndProc，拦掉标题栏拖动与系统移动命令。

        ⚠️ 必须挂在 `GetAncestor(winfo_id(), GA_ROOT)` 上：`winfo_id()` 是
        `TkChild`（客户区），`WM_NCLBUTTONDOWN` / `WM_SYSCOMMAND` 只发给
        `TkTopLevel`。装钩前先声明全部 argtypes/restype，否则 64 位下
        `LRESULT`/`HWND` 会被截成 32 位，窗口过程直接崩。
        """
        if self._old_wndproc is not None or _WNDPROC is None:
            return
        try:
            from ..winwall import _user32 as u
            u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            u.GetAncestor.restype = wintypes.HWND
            set_wndproc = getattr(u, "SetWindowLongPtrW", None) or u.SetWindowLongW
            set_wndproc.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
            set_wndproc.restype = ctypes.c_void_p
            u.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND,
                                          wintypes.UINT, wintypes.WPARAM,
                                          wintypes.LPARAM]
            u.CallWindowProcW.restype = ctypes.c_ssize_t
            hwnd = u.GetAncestor(wintypes.HWND(int(self.winfo_id())), _GA_ROOT)
            if not hwnd:
                return
            self._top_hwnd = int(hwnd)
            holder: dict[str, Any] = {"old": None}

            def _wndproc(h, msg, wparam, lparam, _holder=holder):  # noqa: ANN001
                # 标题栏按下准备拖动：直接吞掉，不进入 Windows 模态移动循环
                if msg == _WM_NCLBUTTONDOWN and wparam == _HTCAPTION:
                    return 0
                # Alt+Space→移动 / Win+方向键 / 系统菜单移动
                if msg == _WM_SYSCOMMAND and (wparam & 0xFFF0) == _SC_MOVE:
                    return 0
                return u.CallWindowProcW(_holder["old"], h, msg, wparam, lparam)

            cb = _WNDPROC(_wndproc)
            old = set_wndproc(wintypes.HWND(self._top_hwnd), _GWLP_WNDPROC,
                              ctypes.cast(cb, ctypes.c_void_p))
            if not old:
                return
            holder["old"] = old
            self._wndproc_cb = cb
            self._old_wndproc = old
        except Exception as exc:      # noqa: BLE001 - 钩子失败不影响弹窗本身
            log.debug("打分窗禁拖钩子安装失败：%s", exc)

    def _uninstall_no_drag_hook(self) -> None:
        """销毁前恢复原 WndProc；顺序必须是「先恢复、再释放 Python 回调」。"""
        old, hwnd = self._old_wndproc, self._top_hwnd
        self._old_wndproc = None
        if old is None or not hwnd:
            return
        try:
            from ..winwall import _user32 as u
            set_wndproc = getattr(u, "SetWindowLongPtrW", None) or u.SetWindowLongW
            set_wndproc.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
            set_wndproc.restype = ctypes.c_void_p
            set_wndproc(wintypes.HWND(hwnd), _GWLP_WNDPROC, ctypes.c_void_p(old))
        except Exception as exc:      # noqa: BLE001
            log.debug("恢复打分窗 WndProc 失败：%s", exc)
        finally:
            self._wndproc_cb = None

    def _on_destroy_hook(self, event: tk.Event) -> None:
        if event.widget is self:
            self._uninstall_no_drag_hook()

    # ------------------------------------------------------------ DPI 缩放
    @staticmethod
    def _scale_for_dpi(dpi: int) -> float:
        return max(0.5, min(4.0, float(dpi) / 96.0))

    def _px(self, value: float) -> int:
        """96 DPI 逻辑像素 → 当前窗口所在屏的物理像素。"""
        return max(1, int(round(value * self._dpi_scale)))

    def _font(self, logical_px: int, *, bold: bool = False,
              mono: bool = False) -> tuple[str, int] | tuple[str, int, str]:
        """按目标屏 DPI 生成**像素字号**字体，彻底绕开全局 `tk scaling`。

        Tk 里字号为负表示像素（正数表示 pt，会被全局 `tk scaling` 再乘一次）。
        这样无论从 GUI 主窗口弹（`tk scaling=1.3333`）还是 `--random` 隐藏根窗口
        弹（`tk scaling=1.0`），字体像素都只由当前屏 DPI 决定，结果完全一致。
        """
        family = MONO_CANDIDATES[0] if mono else "Microsoft YaHei UI"
        size = -self._px(logical_px)
        return (family, size, "bold") if bold else (family, size)

    def _target_monitor(self) -> tuple[int, tuple[int, int, int, int] | None]:
        """窗口所在屏的 `(dpi, 工作区)`：禁拖后所在屏固定，直接用创建时的值。"""
        if self._area is None:
            try:
                from ..winwall import window_monitor_info
                return window_monitor_info(self.winfo_id())
            except Exception:      # noqa: BLE001
                pass
        return self._dpi, self._area

    def _other_monitor(self) -> tuple[int, tuple[int, int, int, int]] | None:
        """另一块屏的 `(dpi, 工作区)`；只有一块屏时返回 None。"""
        try:
            from ..winwall import other_monitor_info
            return other_monitor_info(area=self._area)
        except Exception:          # noqa: BLE001
            return None

    def _snapshot_state(self) -> dict[str, Any]:
        """换屏时带到新窗的界面状态（分数、展开、倒计时）。"""
        try:
            total = int(self.var_total.get())
        except (tk.TclError, ValueError):
            total = 5
        return {
            "total": total,
            "style": str(self.var_style.get()),
            "theme": str(self.var_theme.get()),
            "adv": bool(self.var_adv.get()),
            "remaining": self._remaining,
        }

    def _restore_state(self, state: dict[str, Any]) -> None:
        """把换屏前的状态还原到新窗（总分 / 风格 / 主题 / 展开 / 倒计时）。"""
        try:
            self.var_total.set(max(SCORE_MIN, min(SCORE_MAX, int(state.get("total", 5)))))
            self._on_total_move(None)
            for key, var in (("style", self.var_style), ("theme", self.var_theme)):
                val = state.get(key)
                if val not in (None, ""):
                    var.set(str(val))
            if state.get("adv"):
                self.var_adv.set(True)
                self._toggle_adv()
            if not self._rerate and state.get("remaining") is not None:
                self._remaining = min(600, max(5, int(state["remaining"])))
        except (tk.TclError, TypeError, ValueError) as exc:
            log.debug("换屏后恢复状态失败：%s", exc)

    # ------------------------------------------------------------ 换到另一块屏
    def _on_switch_screen(self) -> RatingDialog | None:
        """销毁旧窗，在另一块屏新建全新打分窗（整窗替换，不拖动）。

        换屏**不是一次打分结束**：旧窗只销毁，绝不触发 `on_submit` 或 `on_close`
        （`--random` 靠 `on_close` 退出主循环，误触发会让窗口直接消失）。
        """
        target = self._other_monitor()
        if target is None:
            return None
        dpi, area = target
        state = self._snapshot_state()
        kwargs: dict[str, Any] = dict(
            on_submit=self._on_submit, on_close=self._on_close_cb,
            timeout_seconds=self._timeout_seconds, fit=self._fit,
            can_use_previous=self._can_use_previous,
            mode="rerate" if self._rerate else "rate",
            initial_total=self._initial_total,
            initial_dpi=dpi, placement_area=area, carry=state,
        )
        master = self.master
        global _current
        self._closed = True
        self._cancel_timer()
        # 先恢复原 WndProc 再 destroy，别等 <Destroy> 事件（顺序更确定）
        self._uninstall_no_drag_hook()
        if _current is self:
            _current = None
        try:
            self.destroy()
        except tk.TclError:
            pass
        try:
            new_dlg = RatingDialog(master, self.record, self.cfg, **kwargs)
            _current = new_dlg
            new_dlg.update_idletasks()
            new_dlg.lift()
            return new_dlg
        except Exception as exc:      # noqa: BLE001
            log.error("换到另一块屏失败：%s", exc)
            return None

    def _px(self, value: float) -> int:
        """96 DPI 逻辑像素 → 当前窗口所在屏的物理像素。"""
        return max(1, int(round(value * self._dpi_scale)))

    def _font(self, logical_px: int, *, bold: bool = False,
              mono: bool = False) -> tuple[str, int] | tuple[str, int, str]:
        """按目标屏 DPI 生成**像素字号**字体，彻底绕开全局 `tk scaling`。

        Tk 里字号为负表示像素（正数表示 pt，会被全局 `tk scaling` 再乘一次）。
        这样无论从 GUI 主窗口弹（`tk scaling=1.3333`）还是 `--random` 隐藏根窗口
        弹（`tk scaling=1.0`），字体像素都只由当前屏 DPI 决定，结果完全一致。
        """
        family = MONO_CANDIDATES[0] if mono else "Microsoft YaHei UI"
        size = -self._px(logical_px)
        return (family, size, "bold") if bold else (family, size)

    def _target_monitor(self) -> tuple[int, tuple[int, int, int, int] | None]:
        """返回窗口当前所在显示器的 `(dpi, 工作区)`，**同源一次查询**。

        用 `MonitorFromWindow` 按窗口与显示器的重叠面积判（不看会随窗口尺寸
        变化而漂移的中心点/光标），DPI 与工作区都取自同一个 `hmon`。重排后
        必须把窗口夹回这同一块屏的工作区，否则尺寸一变下一轮判定可能换到
        另一块屏，形成缩放倍率来回翻转、窗口一直变形的死循环。
        """
        try:
            from ..winwall import window_monitor_info
            return window_monitor_info(self.winfo_id())
        except Exception:      # noqa: BLE001
            return self._dpi, None

    # ------------------------------------------------------------ 构建
    def _setup_styles(self, pal: dict[str, str]) -> None:
        """按当前 DPI 缩放倍率配置打分窗专用样式（不动主窗口的全局样式）。"""
        style = ttk.Style(self)
        px, font = self._px, self._font
        body, title = font(BODY_PX), font(TITLE_PX, bold=True)
        style.configure("Rating.TLabel", background=pal["bg"], foreground=pal["fg"],
                        font=body)
        style.configure("RatingTitle.TLabel", background=pal["bg"], foreground=pal["fg"],
                        font=title)
        style.configure("RatingMuted.TLabel", background=pal["bg"],
                        foreground=pal["muted"], font=body)
        style.configure("RatingPanelMuted.TLabel", background=pal["panel"],
                        foreground=pal["muted"], font=body)
        style.configure("RatingHint.TLabel", background=pal["bg"],
                        foreground=pal["muted"], font=body)
        style.configure("Rating.TButton", background=pal["panel_alt"],
                        foreground=pal["fg"], bordercolor=pal["border"],
                        focuscolor=pal["accent"],
                        padding=(px(10), px(5)), relief="flat",
                        font=body)
        style.map("Rating.TButton",
                  background=[("active", pal["accent_soft"]),
                              ("disabled", pal["panel_alt"])],
                  foreground=[("disabled", pal["muted"])])
        style.configure("RatingAccent.TButton", background=pal["accent"],
                        foreground=pal["accent_fg"],
                        padding=(px(12), px(6)), relief="flat",
                        font=body)
        style.map("RatingAccent.TButton",
                  background=[("active", pal["accent"]),
                              ("disabled", pal["border"])],
                  foreground=[("disabled", pal["muted"])])
        style.configure("Rating.TCheckbutton", background=pal["bg"],
                        foreground=pal["fg"], focuscolor=pal["accent"],
                        font=body)
        style.map("Rating.TCheckbutton", background=[("active", pal["bg"])])
        self._install_rating_check_indicator(style, pal)

    def _install_rating_check_indicator(self, style: ttk.Style,
                                        pal: dict[str, str]) -> None:
        """给「微调」复选框装按当前 DPI 缩放的对勾指示器。

        主窗口的 `TCheckbutton` 指示器是固定 20x16 图片，在 200% 屏上视觉只有
        10x8，会显得比周围文字小一号。用按 `_dpi` 命名的独立元素，不污染主窗口
        的样式，也避免不同倍率互相覆盖。
        """
        try:
            from . import theme
            name = f"Rating.Checkbutton.indicator.{self._dpi}"
            if name not in style.element_names():
                imgs = theme._check_indicator_images(self, pal,
                                                     scale=self._dpi_scale)
                style.element_create(
                    name, "image", imgs["off"],
                    ("disabled", "selected", imgs["on_dis"]),
                    ("selected", imgs["on"]),
                    ("disabled", imgs["off_dis"]),
                )
                theme._INDICATOR_IMAGES[name] = tuple(imgs.values())
            style.layout("Rating.TCheckbutton", [
                ("Checkbutton.padding", {"sticky": "nswe", "children": [
                    (name, {"side": "left", "sticky": ""}),
                    ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
                        ("Checkbutton.label", {"sticky": "nswe"}),
                    ]}),
                ]}),
            ])
        except Exception as exc:      # noqa: BLE001 - 纯装饰，失败退回默认指示器
            log.debug("打分窗复选框指示器缩放失败：%s", exc)

    def _content_width(self) -> int:
        """逻辑 DIALOG_WIDTH 换算到当前屏，并按所在屏工作区夹上限。

        小分辨率 / 高 DPI 屏上（例如 1366x768 @125%）不让窗口撑破工作区；
        下限 px(280) 保证三档按钮和标题仍有可读空间。
        """
        want = self._px(DIALOG_WIDTH)
        _, area = self._target_monitor()
        if area is not None:
            cap = max(1, area[2] - 2 * self._px(24))
            want = min(want, cap)
        return max(self._px(280), want)

    def _build(self) -> None:
        pal = palette(self.cfg.get("theme"))
        self._pal = pal
        self._setup_styles(pal)
        px = self._px
        content_w = self._content_width()
        wrap = max(px(160), content_w - 2 * px(OUTER_PAD_X))
        self._wrap = wrap
        outer = ttk.Frame(self,
                          padding=(px(OUTER_PAD_X), px(16), px(OUTER_PAD_X), px(14)))
        outer.pack(fill="both", expand=True)
        # 一条 1px 高的空条，把内容宽度钉在缩放后的 `DIALOG_WIDTH`。没有它，窗口宽度由
        # 最长的那一行（按钮行）决定，而 hint 的 wraplength 是常量——两边对不上。
        ttk.Frame(outer, width=wrap, height=1).pack(anchor="w")

        # ---- 标题区：显示文件名，让你知道在给哪张打分
        head = ttk.Frame(outer)
        head.pack(fill="x")
        ttk.Label(head, text="这张壁纸怎么样？", style="RatingTitle.TLabel").pack(side="left")
        # 倒计时放**标题旁边**（2026-09-24，N18）。以前它在按钮行里，很多人
        # 根本没注意到"这个窗会自己关"——等发现时这次评分已经作废了。
        self.lbl_countdown = ttk.Label(head, text="", style="RatingMuted.TLabel")
        self.lbl_countdown.pack(side="left", padx=(px(10), 0))
        # 禁止拖动后的换屏入口：在目标屏新建全新窗口，整窗替换，避开跨 DPI 拖动重绘。
        # 放在标题行右侧，不动底部按钮区的三个按钮及其间距。
        self.btn_switch_screen = ttk.Button(
            head, text="换到另一块屏", style="Rating.TButton",
            command=self._on_switch_screen)
        self.btn_switch_screen.pack(side="right")
        if self._other_monitor() is None:
            self.btn_switch_screen.configure(state="disabled")
        else:
            self._tip_switch = Tooltip(
                self.btn_switch_screen,
                lambda _e: "在另一块屏重新打开打分窗（当前分数会保留）",
                palette=pal, font=self._font(BODY_PX), wraplength=px(220))

        # 文件名 / 分辨率 / 关键词合成一行放在标题下面。以前文件名右对齐在标题那行，
        # 名字一长就把标题和倒计时挤变形；单独一行还能安全折行（wraplength=wrap）。
        meta_bits = [str(x) for x in (
            self.record.get("filename") or self.record.get("id") or "",
            self.record.get("resolution") or "",
            self.record.get("keyword") or "",
        ) if x]
        if self._rerate and self._initial_total is not None:
            try:
                meta_bits.insert(0, f"当前评分 {float(self._initial_total):g} 分")
            except (TypeError, ValueError):
                pass
        if meta_bits:
            ttk.Label(outer, text=" · ".join(meta_bits), style="RatingMuted.TLabel",
                      wraplength=wrap, justify="left").pack(
                anchor="w", fill="x", pady=(px(6), 0))

        # ---- 说明区：为什么给你看这张图
        notes: list[tuple[str, bool]] = []
        if self.record.get("_explore"):
            pair = [str(x) for x in (self.record.get("_explore_pair") or ()) if x]
            who = " × ".join(pair) if pair else "跨界组合"
            notes.append((
                f"★ 反差探索　{who}\n"
                "你喜欢的主题 × 你较少尝试的风格，试试看。", False))
        if self.record.get("_library_reuse"):
            try:
                shown = f"{float(self.record.get('_library_score')):g}"
            except (TypeError, ValueError):
                shown = "?"
            notes.append((
                f"♻ 来自本地图库　你给它打过 {shown} 分\n"
                "这次没有下载新图，下面的打分将覆盖它之前的分数。", False))
        reason = str(self.record.get("_fallback_reason") or "")
        if reason:
            notes.append((
                f"⚠ 没能下载新壁纸（{reason}）\n"
                "桌面换成了本地图库里的这张，这一分同样计入偏好学习。", True))
        if notes:
            panel = ttk.Frame(outer, style="Panel.TFrame",
                              padding=(px(12), px(9)))
            panel.pack(fill="x", pady=(px(10), 0))
            for i, (text, warn) in enumerate(notes):
                lbl = ttk.Label(panel, text=text, style="RatingPanelMuted.TLabel",
                                wraplength=max(px(120), wrap - px(24)),
                                justify="left")
                if warn:
                    lbl.configure(foreground=pal["warn"])
                lbl.pack(anchor="w", fill="x",
                         pady=(0 if i == 0 else px(7), 0))

        # ---- 三档快选：**点一下就完事**
        quick = ttk.Frame(outer)
        quick.pack(fill="x", pady=(px(14), px(8)))
        for i, (label, score) in enumerate(
                zip(QUICK_LABELS, self._quick_scores, strict=True)):
            ttk.Button(
                quick, text=f"{label}　{score:g}", style="Rating.TButton",
                command=lambda s=score: self._on_quick(s),
            ).pack(side="left", expand=True, fill="x", ipady=px(5),
                    padx=(0 if i == 0 else px(8), 0))
        # 星标：固定 10 分、不配文案，点一下直接提交（和上面三档一样立即生效）。
        self.btn_fav = ttk.Button(quick, text="★", width=3, style="Rating.TButton",
                                  command=self._on_favorite)
        self.btn_fav.pack(side="left", ipady=px(5), padx=(px(8), 0))
        self._tip_fav = Tooltip(self.btn_fav, lambda _e: "特别喜欢（10 分）",
                                palette=pal, font=self._font(BODY_PX),
                                wraplength=px(200))

        # 打低分的后果要**先说清楚**
        if self._can_use_previous:
            ttk.Label(
                outer,
                text=f"⚠ 打 {LOW_SCORE_MAX:g} 分及以下会自动换回上一张，"
                     "并把这张移入回收站。",
                style="RatingHint.TLabel", foreground=pal["warn"],
                wraplength=wrap, justify="left",
            ).pack(anchor="w", fill="x", pady=(0, px(8)))

        # ---- 微调（默认收起）：总分 + 风格 / 主题
        self.var_adv = tk.BooleanVar(value=False)
        self.chk_adv = ttk.Checkbutton(
            outer, text="微调（可选，不动滑块就跟随总分）", variable=self.var_adv,
            style="Rating.TCheckbutton", command=self._toggle_adv)
        self.chk_adv.pack(anchor="w", pady=(px(2), 0))

        self.adv = ttk.Frame(outer)

        self.var_total = tk.IntVar(value=5)
        total_box = ttk.Frame(self.adv)
        total_box.pack(fill="x", pady=(px(6), px(10)))
        ttk.Label(total_box, text="总分", width=6, style="Rating.TLabel").pack(side="left")
        self._scale = ttk.Scale(
            total_box, from_=SCORE_MIN, to=SCORE_MAX, orient="horizontal",
            variable=self.var_total, command=self._on_total_move,
        )
        self._scale.pack(side="left", fill="x", expand=True, padx=(0, px(10)))
        self.lbl_total = ttk.Label(total_box, text="5", width=3,
                                   style="RatingTitle.TLabel")
        self.lbl_total.pack(side="left")

        ttk.Label(self.adv, text="分别调整（不拖动 = 跟随总分）",
                  style="RatingHint.TLabel").pack(anchor="w", pady=(px(4), px(6)))

        self.var_style, self.scl_style, self.lbl_style = self._slider_row(
            self.adv, "风格", "画法、笔触、视觉手法（如 minimalism / watercolor）")
        self.var_theme, self.scl_theme, self.lbl_theme = self._slider_row(
            self.adv, "主题", "画面内容、题材（如 forest / city）")

        # ---- 分辨率适配度（只读）
        self.fit_box: ttk.Frame | None = None
        if self._fit is not None:
            self.fit_box = ttk.Frame(outer)
            self.fit_box.pack(fill="x", pady=(px(10), 0))
            ttk.Label(self.fit_box, text="适配度", width=6,
                      style="Rating.TLabel").pack(side="left")
            pct = max(0, min(100, int(round(self._fit * 100))))
            filled = pct // 10
            bar = "█" * filled + "░" * (10 - filled)
            ttk.Label(self.fit_box,
                      text=f"{bar}  {pct}%（按当前填充方式算，不需要打分）",
                      font=self._font(MONO_PX, mono=True),
                      style="RatingMuted.TLabel").pack(side="left")

        # ---- 按钮
        btns = ttk.Frame(outer)
        btns.pack(fill="x", pady=(px(14), 0))
        self._btns = btns
        self.btn_prev = ttk.Button(btns, text="换回上一张", style="Rating.TButton",
                                   command=self._on_use_previous)
        if not self._rerate:
            self.btn_prev.pack(side="left")
            if not self._can_use_previous:
                self.btn_prev.configure(state="disabled")
        ttk.Button(btns, text="保存", style="RatingAccent.TButton",
                   command=self._on_save).pack(side="right")
        if self._rerate:
            ttk.Button(btns, text="取消", style="Rating.TButton",
                       command=self._on_cancel).pack(
                side="right", padx=(0, px(8)))
        else:
            ttk.Button(btns, text="跳过", style="Rating.TButton",
                       command=self._on_skip).pack(
                side="right", padx=(0, px(8)))

        # 重新打分：只预填总分，风格 / 主题仍按原规则继承新总分
        if self._initial_total is not None:
            try:
                initial = int(round(float(self._initial_total)))
            except (TypeError, ValueError):
                initial = None
            if initial is not None:
                self.var_total.set(max(SCORE_MIN, min(SCORE_MAX, initial)))
                self._on_total_move(None)

        self._bind_keys()

        try:
            self.configure(background=pal["bg"])
        except tk.TclError:
            pass

    def _bind_keys(self) -> None:
        """键盘操作（2026-09-24 加）。

        `1`–`9` 给总分、`0` 给 0 分、`Enter` 保存、`Esc` 跳过、`Ctrl+Z` 换回上一张。

        ⚠️ 这些键绑在**本窗口自己**上，而主窗口有 `bind_all` 的全局快捷键。
        Tk 的绑定顺序是「控件 → 类 → toplevel → all」，所以这里的处理函数返回
        `"break"` 就能**拦住**主窗口那一份——`Ctrl+Z` 否则会同时触发主窗口的
        「换回上一张」，变成回退两次。

        ⚠️ 打分窗刻意**不抢焦点**（不 `focus_force`），所以刚弹出来时按键是发到
        你原来那个窗口的。**先在这个窗口里点一下**，键盘才生效——这是"不打断你
        正在全屏干的事"的代价，是有意的。
        """
        for n in range(10):
            self.bind(str(n), lambda _e, v=n: self._hotkey_digit(v))
        self.bind("<KP_Enter>", lambda _e: self._hotkey_save())
        self.bind("<Return>", lambda _e: self._hotkey_save())
        self.bind("<Escape>", lambda _e: self._hotkey_skip())
        self.bind("<Control-z>", lambda _e: self._hotkey_prev())

    def _hotkey_digit(self, value: int) -> str:
        """数字键：给总分并展开微调（让你看见改成了多少）。不直接提交。"""
        try:
            self.var_total.set(value)
            self._on_total_move(None)
        except tk.TclError:
            return "break"
        if not self.var_adv.get():
            self.var_adv.set(True)
            self._toggle_adv()
        return "break"

    def _hotkey_save(self) -> str:
        self._on_save()
        return "break"

    def _hotkey_skip(self) -> str:
        if self._rerate:
            self._on_cancel()
        else:
            self._on_skip()
        return "break"

    def _hotkey_prev(self) -> str:
        if self._can_use_previous:
            self._on_use_previous()
        return "break"

    def _toggle_adv(self) -> None:
        """展开 / 收起「微调」。

        重新 `pack` 时**必须指定 `before=`**：`pack()` 默认追加到最后，
        那样一展开就会跑到按钮行下面去（第一版就是这样）。
        """
        anchor = self.fit_box if self.fit_box is not None else self._btns
        try:
            if self.var_adv.get():
                self.adv.pack(fill="x", before=anchor, pady=(self._px(8), 0))
            else:
                self.adv.pack_forget()
            # 展开 / 收起都会改变高度。`after_idle` 让 Tk 先算完新尺寸，
            # 再决定要不要把窗口往上挪——不挪的话按钮会掉到屏幕外。
            self.after_idle(self._fit_size_and_clamp)
        except tk.TclError:
            pass

    def _fit_size_and_clamp(self, area: tuple[int, int, int, int] | None = None) -> None:
        """按当前内容请求尺寸设置窗口大小（显式带尺寸），再夹进工作区。

        必须显式写 `宽x高`：Tk 只给 `+x+y` 会退回自动尺寸，窗口在 200% 屏上
        每次移动/重排都会比请求尺寸少几像素，越移越小。
        """
        try:
            self.update_idletasks()
            w = max(1, self.winfo_reqwidth())
            h = max(1, self.winfo_reqheight())
            self._expected_size = (w, h)
            x, y = self.winfo_x(), self.winfo_y()
            self.geometry(f"{w}x{h}+{x}+{y}")
            # ⚠️ 夹取必须用**刚请求的 (w, h)**，绝不能读 `winfo_width/height`：
            # geometry() 异步生效，重建/未映射时 winfo_width 还是旧尺寸，
            # 用它回写会把新尺寸整条覆盖掉（实测 expected=(920,413) 被写回 460x227）。
            self._clamp_position(area, (w, h))
        except tk.TclError:
            pass

    def _clamp_to_workarea(self, area: tuple[int, int, int, int] | None = None) -> None:
        """把窗口拉回所在屏的工作区里（兼容入口，尺寸始终取请求尺寸）。"""
        try:
            self.update_idletasks()
            size = self._expected_size or (max(1, self.winfo_reqwidth()),
                                           max(1, self.winfo_reqheight()))
            self._clamp_position(area, size)
        except tk.TclError:
            pass

    def _clamp_position(self, area: tuple[int, int, int, int] | None = None,
                        size: tuple[int, int] | None = None) -> None:
        """只修位置、不缩尺寸；取不到工作区就什么都不做。

        打分窗默认贴在右下角；展开「微调」后高度涨两百多像素，如果不动位置，
        底部按钮就会掉到屏幕外或任务栏后面——用户只会觉得"展开后按钮不见了"。
        """
        try:
            if area is None:
                area = self._area
            if area is None:
                return
            if size is None:
                size = self._expected_size or (max(1, self.winfo_reqwidth()),
                                               max(1, self.winfo_reqheight()))
            w, h = size
            left, top, width, height = area
            x, y = self.winfo_x(), self.winfo_y()
            # 只在越界时挪，且优先保证"整窗可见"（贴边也不要露出去）
            nx = min(max(x, left), max(left, left + width - w))
            ny = min(max(y, top), max(top, top + height - h))
            if (nx, ny) != (x, y):
                self.geometry(f"{w}x{h}+{nx}+{ny}")
        except tk.TclError:
            pass

    def _slider_row(self, parent: ttk.Frame, label: str, hint: str):
        """一行滑块：`标签 [滑块] 数值`，说明文字对齐在滑块下面。

        以前说明是用「全角空格缩进」+ 单独一行实现的，字号一变就错位；
        改成 grid 之后说明跟着滑块那一列走，窗口宽度变了也不会歪。
        """
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=(0, self._px(8)))
        row.columnconfigure(1, weight=1)
        ttk.Label(row, text=label, width=6,
                  style="Rating.TLabel").grid(row=0, column=0, sticky="w")
        var = tk.StringVar(value="")          # 空串 = 未设置 = 继承总分
        scale = ttk.Scale(row, from_=SCORE_MIN, to=SCORE_MAX,
                          orient="horizontal", variable=var)
        scale.grid(row=0, column=1, sticky="ew", padx=(0, self._px(10)))
        lbl = ttk.Label(row, text="跟随", width=5, style="RatingMuted.TLabel")
        lbl.grid(row=0, column=2, sticky="e")

        def _moved(*_a: Any) -> None:
            try:
                lbl.configure(text=str(int(round(float(var.get())))),
                              style="Rating.TLabel")
            except (tk.TclError, ValueError):
                pass

        var.trace_add("write", _moved)
        # 标记"用户动过这个滑块"。ttk.Scale 没有"已修改"事件，
        # 用第一次产生有效数值来判定——初始值设为不存在的状态，
        # 只有真正拖动才会写入。
        var.set("")
        ttk.Label(row, text=hint, style="RatingHint.TLabel",
                  wraplength=max(self._px(120), self._wrap - self._px(80)),
                  justify="left").grid(
            row=1, column=1, columnspan=2, sticky="w", pady=(self._px(3), 0))
        return var, scale, lbl

    def _on_total_move(self, _value: Any) -> None:
        try:
            self.lbl_total.configure(text=str(int(round(float(self.var_total.get())))))
        except (tk.TclError, ValueError):
            pass

    # ------------------------------------------------------------ 位置
    def _center(self) -> None:
        """放在目标屏的右下角，不遮住正在看的壁纸中心区域。

        2026-09-24 改（N19）：以前按主屏算，双屏时用户在副屏工作、弹窗却跑到主屏
        右下角——而打分窗是"刚看到一张图"的即时反馈，跑错屏很难被注意到。

        目标屏工作区在 `__init__` 里与 DPI 同源取一次（`cursor_monitor_info`），
        换屏时由新窗的 `placement_area` 指定。取不到就回落到主屏算法：
        **定位失败不该让弹窗不显示**。
        """
        try:
            self.update_idletasks()
            w = max(1, self.winfo_reqwidth())
            h = max(1, self.winfo_reqheight())
            self._expected_size = (w, h)
            area = self._area
            if area is not None:
                left, top, width, height = area
                # 工作区不含任务栏，所以贴右下角不会被任务栏压住
                self.geometry(f"{w}x{h}+{max(left, left + width - w - self._px(48))}"
                              f"+{max(top, top + height - h - self._px(80))}")
                return
            sw = self.winfo_screenwidth()
            sh = self.winfo_screenheight()
            self.geometry(f"{w}x{h}+{max(0, sw - w - self._px(48))}"
                          f"+{max(0, sh - h - self._px(120))}")
        except tk.TclError:
            pass

    # ------------------------------------------------------------ 超时
    def _tick(self) -> None:
        if self._closed:
            return
        if self._remaining <= 0:
            log.info("打分窗超时，视为跳过")
            self._finish(skipped=True)
            return
        try:
            # 最后 10 秒换成警示色 + 换措辞（2026-09-24，N18）。
            # 倒计时以前是按钮行里一行不起眼的小字，很多人根本没注意到
            # "这个窗会自己关"，等发现时评分已经作废了。
            urgent = self._remaining <= 10
            self.lbl_countdown.configure(
                text=(f"还有 {self._remaining} 秒就自动跳过" if urgent
                      else f"{self._remaining} 秒后自动跳过"),
                foreground=(self._pal["warn"] if urgent else self._pal["muted"]),
            )
            self._timer = self.after(1000, self._tick)
        except tk.TclError:
            pass
        self._remaining -= 1

    # ------------------------------------------------------------ 提交
    def _read_score(self, var: tk.StringVar) -> float | None:
        """读一个可选滑块。空串/读不出来 → None（表示继承总分）。"""
        raw = ""
        try:
            raw = str(var.get())
        except tk.TclError:
            return None
        if not raw.strip():
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    def _on_save(self) -> None:
        try:
            total = float(self.var_total.get())
        except (tk.TclError, ValueError):
            total = 5.0
        style = self._read_score(self.var_style)
        theme = self._read_score(self.var_theme)
        self._result = {
            "total": total,
            "style": style,
            "theme": theme,
            "style_inherited": style is None,
            "theme_inherited": theme is None,
            "skipped": False,
        }
        self._finish(skipped=False)

    def _on_quick(self, score: float) -> None:
        """点三档按钮：**按这个分数直接提交**，风格 / 主题继承总分。

        这是打分窗的主力入口（点一下就完事，不用碰滑块）。想细调的人先展开
        「微调」再点「保存」——那条路走 `_on_save()`。
        """
        try:
            self.var_total.set(int(score))
        except tk.TclError:
            pass
        self._result = {
            "total": float(score),
            "style": None,
            "theme": None,
            "style_inherited": True,
            "theme_inherited": True,
            "skipped": False,
        }
        self._finish(skipped=False)

    def _on_favorite(self) -> None:
        """星标：固定 10 分，点一下直接提交（不走滑块，也不需要文字）。"""
        self._on_quick(FAVORITE_SCORE)

    def _on_skip(self) -> None:
        self._result = {"skipped": True}
        self._finish(skipped=True)

    def _on_cancel(self) -> None:
        """重新打分时点「取消」：只关窗，不记 skipped、不改任何统计。"""
        self._result = {"skipped": True, "cancelled": True}
        self._finish(skipped=True)

    def _on_use_previous(self) -> None:
        """换回上一张，并且把刚换上的这张丢掉。

        `result` 里多一个 `use_previous`，调用方（`ui/app.py` 与 `main.py`）看到它
        就走 `service.discard_wallpaper()` 那条路：换回桌面 + 把刚下的那张丢进
        回收站 + 撤掉记录，而不是当成一次普通的"跳过"。

        `skipped=True` 在这里只是个**信号**——调用方靠它区分"点了跳过"和"点了换回
        上一张"，**不是**偏好层的记法。真正的记账在 `discard_wallpaper()` 里：记一次
        **`rejected`**（弱负反馈，`REJECT_SCORE`=3.0，学习率减半），和弹窗超时 / 主动
        点「跳过」的 `skipped`（无信息）明确分开（2026-09-24，D5 拆的）。

        也**不是**打 0 分：真打 0 分会连坐它身上那些其实无辜的标签（比如 `nature`），
        把整个主题的权重压下去。
        """
        self._result = {"skipped": True, "use_previous": True}
        self._finish(skipped=True)

    def _finish(self, *, skipped: bool) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel_timer()
        # 先恢复原 WndProc 再 destroy，避免销毁后消息打进已释放的 Python 回调
        self._uninstall_no_drag_hook()
        # 顺手把模块级单例清掉。不清的话它会一直指着一个马上要被 destroy 的窗口，
        # 靠 `should_prompt()` 里的 `winfo_exists()` 兜着——能跑，但那个对象会
        # 白白挂到下次弹窗（见 docs/fixed-defects.md D17）。
        global _current
        if _current is self:
            _current = None
        if self._on_submit:
            try:
                self._on_submit(self._result or {"skipped": skipped})
            except Exception as exc:      # noqa: BLE001 - 回调炸了也不能崩
                log.error("打分回调失败：%s", exc)
        # 主动通知外部"已经结束了"。`--random` 路径靠这个信号退出自己的
        # 主循环——只依赖 destroy() 的副作用不可靠（销毁失败就永久挂住，
        # 计划任务里会堆僵尸进程）。
        if self._on_close_cb:
            try:
                self._on_close_cb()
            except Exception as exc:      # noqa: BLE001
                log.error("关闭回调失败：%s", exc)
        try:
            self.destroy()
        except tk.TclError:
            pass

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            try:
                self.after_cancel(self._timer)
            except (tk.TclError, ValueError):
                pass
            self._timer = None


# --------------------------------------------------------------------- 对外接口
def should_prompt(cfg: Config) -> bool:
    """要不要弹打分窗。三重条件：功能开着、没有别的弹窗、你人在电脑前。"""
    if not cfg.get("pref_enabled", True):
        return False
    if _current is not None and _current.winfo_exists():
        return False                     # 单例：已经有一个在等你了
    if cfg.get("pref_ask_only_if_active", True):
        try:
            from ..winwall import user_is_away
            if user_is_away(as_int(cfg.get("pref_skip_idle_ms"), 300000)):
                log.info("用户不在电脑前，跳过打分弹窗")
                return False
        except Exception as exc:          # noqa: BLE001 - 检测失败就当作在
            log.warning("空闲检测失败，仍弹窗：%s", exc)
    return True


def prompt_rating(master: tk.Misc, record: dict[str, Any], cfg: Config,
                  *, on_submit: Any = None,
                  on_close: Any = None) -> RatingDialog | None:
    """弹出打分窗。不适合弹（或构建失败）时返回 None。

    **绝不抛异常**——调用点在"壁纸已经换好了"之后，这里出问题不该让
    整个换壁纸流程看起来是失败的。

    on_close 会在弹窗结束（保存/跳过/超时）时被调一次，`--random` 路径
    用它在自己的主循环里退出。

    点了「换回上一张」时，提交的 `result` 里会带 `use_previous=True`，调用方
    据此走 `service.discard_wallpaper()`。**这里只负责产出这个标记**，回退和
    丢文件都不在这个模块里做——`--random` 没有主窗口，那条路同样要用。
    """
    global _current
    try:
        if not should_prompt(cfg):
            return None
        fit = None
        try:
            from ..prefs import fit_score_cached
            fit = fit_score_cached(record.get("dimension_x"),
                                   record.get("dimension_y"),
                                   str(cfg.get("fill_mode") or "fill"))
        except Exception:      # noqa: BLE001 - 适配度算不出来就不显示
            fit = None
        dlg = RatingDialog(
            master, record, cfg, on_submit=on_submit, on_close=on_close, fit=fit,
            timeout_seconds=as_int(cfg.get("pref_ask_timeout"), 60),
            can_use_previous=_can_use_previous(record),
        )
        _current = dlg
        # 让窗口**当场**画出来。调用方（搜索页）紧接着还要更新历史表格、
        # 给格子打「已下载」角标、改状态栏——那些都不该排在"你刚看到一张图"
        # 的反馈前面。`update_idletasks()` 只处理几何/重绘，不会重入事件循环，
        # 比 `update()` 安全。
        try:
            dlg.update_idletasks()
            dlg.lift()
        except tk.TclError:
            pass
        return dlg
    except Exception as exc:      # noqa: BLE001
        log.error("打分弹窗创建失败，跳过本次打分：%s", exc)
        return None


def prompt_rerate(master: tk.Misc, record: dict[str, Any], cfg: Config,
                  *, initial_total: float | None = None,
                  on_submit: Any = None,
                  on_close: Any = None) -> RatingDialog | None:
    """从历史页给已下载壁纸重新打分。

    与 `prompt_rating` 的区别：不走 `should_prompt` 的空闲/自动弹窗判断
    （这是用户主动点的），不自动超时，不提供「换回上一张」，取消不记 skipped。
    仍然受 `pref_enabled` 和全局单例约束；已有打分窗开着时返回 None。
    """
    global _current
    try:
        if not cfg.get("pref_enabled", True):
            return None
        if _current is not None and _current.winfo_exists():
            return None
        fit = None
        try:
            from ..prefs import fit_score_cached
            fit = fit_score_cached(record.get("dimension_x"),
                                   record.get("dimension_y"),
                                   str(cfg.get("fill_mode") or "fill"))
        except Exception:      # noqa: BLE001 - 适配度算不出来就不显示
            fit = None
        dlg = RatingDialog(
            master, record, cfg, on_submit=on_submit, on_close=on_close, fit=fit,
            timeout_seconds=0, can_use_previous=False,
            mode="rerate", initial_total=initial_total,
        )
        _current = dlg
        try:
            dlg.update_idletasks()
            dlg.lift()
        except tk.TclError:
            pass
        return dlg
    except Exception as exc:      # noqa: BLE001
        log.error("重新打分弹窗创建失败：%s", exc)
        return None


def _can_use_previous(record: dict[str, Any]) -> bool:
    """这张的「换回上一张」该不该可点。

    两个条件缺一不可：
        · 这次**真的动过桌面**（`record["applied"]`）。「仅下载」从来没调用
          `apply_wallpaper`，桌面压根没变——这时候让用户点"换回上一张"，
          他会以为撤销的是刚才那次下载，实际却把桌面弹回到更早的某一张，
          完全不是他要的。
        · 回退栈里**确实有东西可退**（`peek()` 会顺手跳过已失效的路径，
          所以判的是"真能退回去"，不是"栈非空"）。

    读栈失败按"没得退"处理——宁可少给一个按钮，也不能给一个点了没反应的。
    """
    if not record.get("applied"):
        return False
    try:
        from ..wallpaper_history import get_history
        return bool(get_history().peek())
    except Exception as exc:      # noqa: BLE001
        log.warning("读取回退栈失败，本次不给「换回上一张」：%s", exc)
        return False


def has_open_dialog() -> bool:
    return _current is not None and _current.winfo_exists()


def close_dialog() -> None:
    """程序退出时收掉弹窗，避免留下孤儿窗口。"""
    global _current
    if _current is not None:
        try:
            _current._cancel_timer()
            _current.destroy()
        except Exception:      # noqa: BLE001
            pass
        _current = None
