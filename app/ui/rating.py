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

import tkinter as tk
from tkinter import ttk
from typing import Any

from ..config import LOW_SCORE_MAX, Config, as_int
from ..logsetup import get_logger
from ..prefs import FAVORITE_SCORE
from .theme import mono_font, palette
from .tooltip import Tooltip

log = get_logger("ui.rating")

# 滑块的取值范围。十分制，但允许 0（"完全不想要"）和 10（"完美"）
SCORE_MIN, SCORE_MAX = 0, 10

# 三档快选的标签与默认分数。**标签固定，分数可配**（设置页的 `pref_quick_scores`）。
QUICK_LABELS = ("不喜欢", "还行", "喜欢")
DEFAULT_QUICK_SCORES: tuple[float, float, float] = (2.0, 5.0, 8.0)

# 打分窗的内容宽度（像素）。**所有说明文字的 wraplength 都从它推**。
# 以前三处各写死 380，而窗口实际宽度由最长的那行（按钮行）决定，约 460——
# 结果是长句在左边提前折行、右边空一大块，看着像没排版。现在用一条 1px 高的
# 占位条把宽度钉住，折行位置就和版面一致了。
DIALOG_WIDTH = 460
OUTER_PAD_X = 18
WRAP = DIALOG_WIDTH - OUTER_PAD_X * 2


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
    """一张壁纸的打分窗。非模态，会自己超时关闭。"""

    def __init__(self, master: tk.Misc, record: dict[str, Any], cfg: Config,
                 *, on_submit: Any = None, on_close: Any = None,
                 timeout_seconds: int = 60,
                 fit: float | None = None,
                 can_use_previous: bool = False,
                 mode: str = "rate",
                 initial_total: float | None = None) -> None:
        super().__init__(master)
        self.record = dict(record or {})
        self.cfg = cfg
        self._on_submit = on_submit
        self._on_close_cb = on_close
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

        self.title("重新打分" if self._rerate else "给这张壁纸打分")
        self.resizable(False, False)
        # ⚠️ 只置顶，**不** focus_force()、**不** grab_set()。
        # 你正在全屏应用里工作时被一个打分窗抢走焦点是极其恼人的。
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        self.protocol("WM_DELETE_WINDOW", self._on_skip)

        self._build()
        self._center()
        # 初次布局 + 之后每次展开「微调」，窗口都可能变高。`_center` 是按**初始**
        # 高度算的位置，变高后底部（也就是按钮行）会被屏幕边缘或任务栏吃掉——
        # 所以每次几何稳定后都夹一次工作区。
        self.after_idle(self._clamp_to_workarea)
        if not self._rerate:
            self._tick()

    # ------------------------------------------------------------ 构建
    def _build(self) -> None:
        pal = palette(self.cfg.get("theme"))
        self._pal = pal
        outer = ttk.Frame(self, padding=(OUTER_PAD_X, 16, OUTER_PAD_X, 14))
        outer.pack(fill="both", expand=True)
        # 一条 1px 高的空条，把内容宽度钉在 `DIALOG_WIDTH`。没有它，窗口宽度由
        # 最长的那一行（按钮行）决定，而 hint 的 wraplength 是常量——两边对不上。
        ttk.Frame(outer, width=WRAP, height=1).pack(anchor="w")

        # ---- 标题区：显示文件名，让你知道在给哪张打分
        head = ttk.Frame(outer)
        head.pack(fill="x")
        ttk.Label(head, text="这张壁纸怎么样？", style="Title.TLabel").pack(side="left")
        # 倒计时放**标题旁边**（2026-09-24，N18）。以前它在按钮行里，很多人
        # 根本没注意到"这个窗会自己关"——等发现时这次评分已经作废了。
        self.lbl_countdown = ttk.Label(head, text="", style="Muted.TLabel")
        self.lbl_countdown.pack(side="left", padx=(10, 0))

        # 文件名 / 分辨率 / 关键词合成一行放在标题下面。以前文件名右对齐在标题那行，
        # 名字一长就把标题和倒计时挤变形；单独一行还能安全折行（wraplength=WRAP）。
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
            ttk.Label(outer, text=" · ".join(meta_bits), style="Muted.TLabel",
                      wraplength=WRAP, justify="left").pack(
                anchor="w", fill="x", pady=(6, 0))

        # ---- 说明区：为什么给你看这张图
        #
        # 三种"非普通下载"的情况各写一句，但**合成一个浅色面板**，而不是三行
        # 一模一样的小字堆在一起——堆着的时候用户会整段跳过，而这几句话恰恰是
        # "这一分该不该认真打"的依据。每条都拆成"结论 + 补充"两行，比一整句
        # 折成两三行好读。
        notes: list[tuple[str, bool]] = []

        # 「反差探索」推的图要说清为什么给你看这张（见 fixed-defects.md 的 N10）。
        if self.record.get("_explore"):
            pair = [str(x) for x in (self.record.get("_explore_pair") or ()) if x]
            who = " × ".join(pair) if pair else "跨界组合"
            notes.append((
                f"★ 反差探索　{who}\n"
                "你喜欢的主题 × 你较少尝试的风格，试试看。", False))

        # 复用本地图库时要说清"为什么没有新图"，并提醒这一分会**覆盖**旧分
        # （2026-12-14）。不说的话用户会以为下载失败；不知道会覆盖，改分时会犹豫。
        if self.record.get("_library_reuse"):
            try:
                shown = f"{float(self.record.get('_library_score')):g}"
            except (TypeError, ValueError):
                shown = "?"
            notes.append((
                f"♻ 来自本地图库　你给它打过 {shown} 分\n"
                "这次没有下载新图，下面的打分将覆盖它之前的分数。", False))

        # 上游挂了、从本地图库换了一张时，**必须说明原因**（2026-12-10 加）。
        # 不说的话用户会以为"随机换一张"坏了：明明点了换新的，出来的却是以前见过的图，
        # 于是这一分打的是情绪，不是这张图——那还不如不问。
        reason = str(self.record.get("_fallback_reason") or "")
        if reason:
            notes.append((
                f"⚠ 没能下载新壁纸（{reason}）\n"
                "桌面换成了本地图库里的这张，这一分同样计入偏好学习。", True))

        if notes:
            panel = ttk.Frame(outer, style="Panel.TFrame", padding=(12, 9))
            panel.pack(fill="x", pady=(10, 0))
            for i, (text, warn) in enumerate(notes):
                lbl = ttk.Label(panel, text=text, style="PanelMuted.TLabel",
                                wraplength=WRAP - 24, justify="left")
                if warn:
                    lbl.configure(foreground=pal["warn"])
                lbl.pack(anchor="w", fill="x", pady=(0 if i == 0 else 7, 0))

        # ---- 三档快选：**点一下就完事**（2026-09-24 加，见 fixed-defects.md N6）
        #
        # 这是全程序最高频的交互，而"用鼠标精确拖 Tk 滑块"在 Windows 上手感很差。
        # 分数可以在设置页改（`pref_quick_scores`），标签不变。
        quick = ttk.Frame(outer)
        quick.pack(fill="x", pady=(14, 8))
        # `strict=True`：两个序列都必须是 3 个。长度对不上说明解析出了问题，
        # 这时候宁可当场报出来，也不要静默少画一个按钮。
        for i, (label, score) in enumerate(
                zip(QUICK_LABELS, self._quick_scores, strict=True)):
            ttk.Button(
                quick, text=f"{label}　{score:g}",
                command=lambda s=score: self._on_quick(s),
            ).pack(side="left", expand=True, fill="x", ipady=5,
                    padx=(0 if i == 0 else 8, 0))
        # 星标：固定 10 分、不配文案，点一下直接提交（和上面三档一样立即生效）。
        self.btn_fav = ttk.Button(quick, text="★", width=3,
                                  command=self._on_favorite)
        self.btn_fav.pack(side="left", ipady=5, padx=(8, 0))
        self._tip_fav = Tooltip(self.btn_fav, lambda _e: "特别喜欢（10 分）",
                                palette=pal)

        # 打低分的后果要**先说清楚**（2026-12-10 加）。它会回退桌面 + 删文件，
        # 属于破坏性动作；不说一声就"点一下东西没了"，比多做一步确认更糟。
        # 只在真能回退时提示——回退栈空的时候低分只会记进偏好，不会删任何东西。
        if self._can_use_previous:
            ttk.Label(
                outer,
                text=f"⚠ 打 {LOW_SCORE_MAX:g} 分及以下会自动换回上一张，"
                     "并把这张移入回收站。",
                style="Hint.TLabel", foreground=pal["warn"],
                wraplength=WRAP, justify="left",
            ).pack(anchor="w", fill="x", pady=(0, 8))

        # ---- 微调（默认收起）：总分 + 风格 / 主题
        #
        # 默认收起是因为"点一下三档"已经覆盖了绝大多数场景；想细调的人再展开。
        # 键盘 `1`–`9` / `0` 会自动把它展开，让改的值看得见。
        self.var_adv = tk.BooleanVar(value=False)
        self.chk_adv = ttk.Checkbutton(
            outer, text="微调（可选，不动滑块就跟随总分）", variable=self.var_adv,
            command=self._toggle_adv)
        self.chk_adv.pack(anchor="w", pady=(2, 0))

        self.adv = ttk.Frame(outer)

        self.var_total = tk.IntVar(value=5)
        total_box = ttk.Frame(self.adv)
        total_box.pack(fill="x", pady=(6, 10))
        ttk.Label(total_box, text="总分", width=6).pack(side="left")
        self._scale = ttk.Scale(
            total_box, from_=SCORE_MIN, to=SCORE_MAX, orient="horizontal",
            variable=self.var_total, command=self._on_total_move,
        )
        self._scale.pack(side="left", fill="x", expand=True, padx=(0, 10))
        self.lbl_total = ttk.Label(total_box, text="5", width=3,
                                   style="Title.TLabel")
        self.lbl_total.pack(side="left")

        ttk.Label(self.adv, text="分别调整（不拖动 = 跟随总分）",
                  style="Hint.TLabel").pack(anchor="w", pady=(4, 6))

        self.var_style, self.scl_style, self.lbl_style = self._slider_row(
            self.adv, "风格", "画法、笔触、视觉手法（如 minimalism / watercolor）")
        self.var_theme, self.scl_theme, self.lbl_theme = self._slider_row(
            self.adv, "主题", "画面内容、题材（如 forest / city）")

        # ---- 分辨率适配度（只读）
        self.fit_box: ttk.Frame | None = None
        if self._fit is not None:
            self.fit_box = ttk.Frame(outer)
            self.fit_box.pack(fill="x", pady=(10, 0))
            ttk.Label(self.fit_box, text="适配度", width=6).pack(side="left")
            # `_fit` 是几何算出来的比值，理论上限 1.0，但别信死——真跑出 1.2 时
            # `pct // 10` 会变成 12，条子比别的行长两格，右括号对不齐。
            pct = max(0, min(100, int(round(self._fit * 100))))
            filled = pct // 10
            bar = "█" * filled + "░" * (10 - filled)
            # **必须指定等宽字体**：在「微软雅黑 UI」9 号下 `█` 是 9px、`░` 是 12px，
            # 同一个字体里两个方块不等宽，画出来是锯齿状的灰块，看不出填了多少。
            # 换成 Consolas 后两者都是 7px，条子才齐（实测数据，见 theme.mono_font）。
            ttk.Label(self.fit_box,
                      text=f"{bar}  {pct}%（按当前填充方式算，不需要打分）",
                      font=mono_font(9), style="Muted.TLabel").pack(side="left")

        # ---- 按钮
        btns = ttk.Frame(outer)
        btns.pack(fill="x", pady=(14, 0))
        self._btns = btns
        # 「换回上一张」单独放最左边，和右边的「保存 / 跳过」隔着整整一行。
        # 它是个**破坏性**动作（会把刚下的那张图丢进回收站），不能和"确认"按钮
        # 挨在一起——手滑点错的代价完全不对等。
        self.btn_prev = ttk.Button(btns, text="换回上一张",
                                   command=self._on_use_previous)
        # 重新打分不涉及"刚换上的这张"，这个破坏性按钮直接不摆出来
        if not self._rerate:
            self.btn_prev.pack(side="left")
            if not self._can_use_previous:
                # 没有可回退的（栈是空的）或者这次根本没动过桌面（「仅下载」），
                # 就置灰。置灰而不是藏起来：让用户知道有这么一个功能，
                # 只是现在用不上。
                self.btn_prev.configure(state="disabled")
        # 主按钮放**最右**（Windows 上"确认在右、取消在左"的肌肉记忆），
        # 跳过/取消在它左边。`pack(side="right")` 是先放的靠右，所以顺序要反着写。
        ttk.Button(btns, text="保存", style="Accent.TButton",
                   command=self._on_save).pack(side="right")
        if self._rerate:
            ttk.Button(btns, text="取消", command=self._on_cancel).pack(
                side="right", padx=(0, 8))
        else:
            ttk.Button(btns, text="跳过", command=self._on_skip).pack(
                side="right", padx=(0, 8))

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
                self.adv.pack(fill="x", before=anchor, pady=(8, 0))
            else:
                self.adv.pack_forget()
            # 展开 / 收起都会改变高度。`after_idle` 让 Tk 先算完新尺寸，
            # 再决定要不要把窗口往上挪——不挪的话按钮会掉到屏幕外。
            self.after_idle(self._clamp_to_workarea)
        except tk.TclError:
            pass

    def _clamp_to_workarea(self) -> None:
        """把窗口拉回光标所在屏的工作区里。

        打分窗默认贴在右下角；展开「微调」后高度涨两百多像素，如果不动位置，
        底部按钮就会掉到屏幕外或任务栏后面——用户只会觉得"展开后按钮不见了"。
        取不到工作区（非 Windows / API 失败）就什么都不做，保持原位置。
        """
        try:
            area = None
            try:
                from ..winwall import cursor_monitor_workarea
                area = cursor_monitor_workarea()
            except Exception:      # noqa: BLE001 - 非 Windows / API 缺失
                area = None
            if area is None:
                return
            self.update_idletasks()
            left, top, width, height = area
            w, h = self.winfo_width(), self.winfo_height()
            x, y = self.winfo_x(), self.winfo_y()
            # 只在越界时挪，且优先保证"整窗可见"（贴边也不要露出去）
            nx = min(max(x, left), max(left, left + width - w))
            ny = min(max(y, top), max(top, top + height - h))
            if (nx, ny) != (x, y):
                self.geometry(f"+{nx}+{ny}")
        except tk.TclError:
            pass

    def _slider_row(self, parent: ttk.Frame, label: str, hint: str):
        """一行滑块：`标签 [滑块] 数值`，说明文字对齐在滑块下面。

        以前说明是用「全角空格缩进」+ 单独一行实现的，字号一变就错位；
        改成 grid 之后说明跟着滑块那一列走，窗口宽度变了也不会歪。
        """
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=(0, 8))
        row.columnconfigure(1, weight=1)
        ttk.Label(row, text=label, width=6).grid(row=0, column=0, sticky="w")
        var = tk.StringVar(value="")          # 空串 = 未设置 = 继承总分
        scale = ttk.Scale(row, from_=SCORE_MIN, to=SCORE_MAX,
                          orient="horizontal", variable=var)
        scale.grid(row=0, column=1, sticky="ew", padx=(0, 10))
        lbl = ttk.Label(row, text="跟随", width=5, style="Muted.TLabel")
        lbl.grid(row=0, column=2, sticky="e")

        def _moved(*_a: Any) -> None:
            try:
                lbl.configure(text=str(int(round(float(var.get())))),
                              style="TLabel")
            except (tk.TclError, ValueError):
                pass

        var.trace_add("write", _moved)
        # 标记"用户动过这个滑块"。ttk.Scale 没有"已修改"事件，
        # 用第一次产生有效数值来判定——初始值设为不存在的状态，
        # 只有真正拖动才会写入。
        var.set("")
        ttk.Label(row, text=hint, style="Hint.TLabel",
                  wraplength=WRAP - 80, justify="left").grid(
            row=1, column=1, columnspan=2, sticky="w", pady=(3, 0))
        return var, scale, lbl

    def _on_total_move(self, _value: Any) -> None:
        try:
            self.lbl_total.configure(text=str(int(round(float(self.var_total.get())))))
        except (tk.TclError, ValueError):
            pass

    # ------------------------------------------------------------ 位置
    def _center(self) -> None:
        """放在**光标所在那块屏**的右下角，不遮住正在看的壁纸中心区域。

        2026-09-24 改（N19）：以前按主屏算，双屏时用户在副屏工作、弹窗却跑到主屏
        右下角——而打分窗是"刚看到一张图"的即时反馈，跑错屏很难被注意到。

        取不到光标所在屏（非 Windows / API 失败）就回落到原来的主屏算法：
        **定位失败不该让弹窗不显示**。
        """
        try:
            self.update_idletasks()
            w = self.winfo_reqwidth()
            h = self.winfo_reqheight()
            area = None
            try:
                from ..winwall import cursor_monitor_workarea
                area = cursor_monitor_workarea()
            except Exception:      # noqa: BLE001 - 非 Windows / API 缺失
                area = None
            if area is not None:
                left, top, width, height = area
                # 工作区不含任务栏，所以贴右下角不会被任务栏压住
                self.geometry(f"+{max(left, left + width - w - 48)}"
                              f"+{max(top, top + height - h - 80)}")
                return
            sw = self.winfo_screenwidth()
            sh = self.winfo_screenheight()
            self.geometry(f"+{max(0, sw - w - 48)}+{max(0, sh - h - 120)}")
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
