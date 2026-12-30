"""鼠标悬停提示（tooltip）。

Tk 8.6 **没有**内置 tooltip：`tkinter.tix` 的 Balloon 需要额外装 Tcl 的 tix 包，
而且 tix 从 Python 3.13 起已从标准库移除。所以自己用 `Toplevel` 做一个。

几个必须做对的地方（都不是"顺手一写"能对的）：

* `overrideredirect(True)` —— 去掉标题栏和边框，才能贴着鼠标显示。
* **不抢焦点**：只 `deiconify`，绝不 `focus_force`。悬停是纯浏览动作，
  抢焦点会把用户正在输入的地方打断。
* **延迟显示**（默认 400ms）：`<Motion>` 在鼠标移动时疯狂触发，立刻弹窗会变成
  一片闪烁，而且每划过一行就闪一次。
* **贴边翻转**：靠右/靠下的行要把提示往左/往上放，否则提示框一半在屏幕外，
  用户只看到半句话——比没有提示更让人困惑。
* 一条提示**只创建一个 Toplevel 并复用**。反复 create/destroy 在 Windows 上会闪。
* 提示是**纯装饰**：`text_fn` 抛异常一律当成"没有提示"，绝不能把界面带崩。

用法：

    tip = Tooltip(tree, my_text_fn, palette=self.pal)
    ...
    tip.destroy()
"""
from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from typing import Any

DEFAULT_DELAY = 400          # 毫秒。太短会闪，太长会让人觉得"没反应"
PAD_X, PAD_Y = 8, 4          # 文字四周留白
OFFSET_X, OFFSET_Y = 16, 22  # 相对鼠标的位置，别压住光标本身
EDGE_MARGIN = 6              # 离屏幕边缘至少留这么多，免得贴边看不见

TextFn = Callable[[tk.Event], str]


class Tooltip:
    """挂在某个控件上的悬停提示。

    `text_fn(event)` 返回要显示的文字；**返回空串表示这一处不需要提示**
    （鼠标在这一列的其它位置、压在分组行上、这条记录没有内容……）。
    每次鼠标移动都会调它，所以它必须便宜：只读内存里的字典，别发请求。
    """

    def __init__(self, widget: tk.Misc, text_fn: TextFn, *,
                 palette: dict[str, str] | None = None,
                 delay: int = DEFAULT_DELAY,
                 wraplength: int = 460,
                 font: tuple | None = None) -> None:
        self.widget = widget
        self.text_fn = text_fn
        self.palette = palette or {}
        self.delay = delay
        self.wraplength = wraplength
        self.font = font

        self._win: tk.Toplevel | None = None
        self._label: tk.Label | None = None
        self._job: str | None = None
        self._text = ""                      # 当前"应该显示"的文字
        self._pending: tuple[int, int] = (0, 0)

        self._bind()

    # ================================================================= 绑定
    def _bind(self) -> None:
        self.widget.bind("<Motion>", self._on_motion, add="+")
        self.widget.bind("<Leave>", self._on_leave, add="+")
        # 按下鼠标（点选、开始拖列宽）时立刻收掉提示，不然它会飘在拖动的列上
        self.widget.bind("<ButtonPress>", self._on_leave, add="+")
        self.widget.bind("<Destroy>", self._on_destroy, add="+")

    def _on_destroy(self, event: tk.Event) -> None:
        # <Destroy> 会从子控件冒泡上来，只认自己那一层
        if event.widget is self.widget:
            self.destroy()

    # ================================================================= 事件
    def _on_motion(self, event: tk.Event) -> None:
        text = self._ask(event)
        if not text:
            self._cancel()
            self.hide()
            return
        if text == self._text:
            # 同一格（或内容相同的另一格）里继续移动：已经显示的就别动，
            # 没显示的就让它继续等——**别把已经弹出的提示晃没**。
            return
        self._text = text
        self._pending = (int(event.x_root), int(event.y_root))
        if self._win is not None:
            # 已经显示着：直接换文字，不用再等一次延迟
            self._render()
            return
        self._cancel()
        try:
            self._job = self.widget.after(self.delay, self._on_timeout)
        except tk.TclError:
            self._job = None

    def _on_timeout(self) -> None:
        self._job = None
        if not self._text:
            return
        self._render()

    def _on_leave(self, _event: tk.Event) -> None:
        self._cancel()
        self.hide()

    def _ask(self, event: tk.Event) -> str:
        try:
            return str(self.text_fn(event) or "").strip()
        except Exception:      # noqa: BLE001 - 提示只是装饰，炸了也不能影响界面
            return ""

    # ================================================================= 显示
    def _render(self) -> None:
        try:
            win = self._ensure_window()
            if self._label is None:
                return
            self._label.configure(text=self._text)
            # 先算尺寸再摆位置：`winfo_reqwidth` 要等布局算完才准
            win.update_idletasks()
            win.geometry(self._place(*self._pending))
            win.deiconify()
            win.lift()
        except tk.TclError:
            self.hide()

    def _ensure_window(self) -> tk.Toplevel:
        if self._win is not None:
            return self._win
        win = tk.Toplevel(self.widget)
        win.withdraw()
        win.overrideredirect(True)
        # 不设 topmost 的话，无边框窗口会被主窗口盖住
        win.attributes("-topmost", True)
        self._label = tk.Label(
            win, text="", justify="left", anchor="w",
            wraplength=self.wraplength, padx=PAD_X, pady=PAD_Y,
            font=self.font,
            background=self.palette.get("panel_alt") or "#2b2f34",
            foreground=self.palette.get("fg") or "#e7e9ec",
            relief="solid", borderwidth=1,
            highlightthickness=0,
        )
        self._label.pack()
        self._win = win
        return win

    def _place(self, x_root: int, y_root: int) -> str:
        """算出一个不会跑出屏幕的位置（贴边就往反方向翻）。"""
        win = self._win
        if win is None:
            return "+0+0"
        width = max(win.winfo_reqwidth(), 1)
        height = max(win.winfo_reqheight(), 1)
        screen_w = win.winfo_screenwidth()
        screen_h = win.winfo_screenheight()

        x = x_root + OFFSET_X
        if x + width > screen_w - EDGE_MARGIN:
            x = x_root - width - OFFSET_X      # 翻到光标左边
        x = max(EDGE_MARGIN, min(x, max(EDGE_MARGIN, screen_w - width - EDGE_MARGIN)))

        y = y_root + OFFSET_Y
        if y + height > screen_h - EDGE_MARGIN:
            y = y_root - height - OFFSET_Y     # 翻到光标上方
        y = max(EDGE_MARGIN, min(y, max(EDGE_MARGIN, screen_h - height - EDGE_MARGIN)))
        return f"+{int(x)}+{int(y)}"

    def hide(self) -> None:
        """收起来（不销毁，下次还要复用）。"""
        self._text = ""
        if self._win is None:
            return
        try:
            self._win.withdraw()
        except tk.TclError:
            self._win = None

    def _cancel(self) -> None:
        if self._job is None:
            return
        try:
            self.widget.after_cancel(self._job)
        except (tk.TclError, ValueError):
            pass
        self._job = None

    def destroy(self) -> None:
        self._cancel()
        self._text = ""
        if self._win is not None:
            try:
                self._win.destroy()
            except tk.TclError:
                pass
        self._win = None
        self._label = None


def is_visible(tip: Tooltip) -> bool:
    """给测试用：提示框现在是不是真的显示着。"""
    win: Any = tip._win
    if win is None:
        return False
    try:
        return bool(win.winfo_ismapped())
    except tk.TclError:
        return False
