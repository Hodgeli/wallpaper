"""设置页的「偏好学习」面板。

单独开一个模块而不是塞进 `settings_tab.py`：那块已经有 570 行、五个分组，
再加一个带统计展示 + 参数调节 + 重置 + 评分明细的分组会变得没法读。

设计要点（见 docs/preference-learning-design.md §11 P5）：
    · **可解释**——把学到的东西用人话摊开，不是给一堆数字
    · **可重置**——一键清空，重置是"后悔药"，必须显眼且带确认
    · **可调节**——学习率/冷启动阈值这类参数暴露出来，但给足默认值
    · 面板里的所有读取都**不抛异常**：偏好数据坏了不该让设置页打不开
"""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any

from ..config import (
    DECAY_LABEL_TO_KEY,
    DECAY_MODES,
    DEFAULT_CONFIG,
    RATINGS_PATH,
    as_float,
    as_int,
    clamp,
)
from ..logsetup import get_logger
from ..prefs import ADV_PARAM_SPECS
from . import theme
from .widgets import bind_dynamic_wrap, iter_wrapped_hints

log = get_logger("ui.prefs_panel")

# 「评分明细」窗口最多列多少条。太多了翻起来累，而且这只是一个"看和纠错"的窗口，
# 不是分析工具。
RATINGS_SHOWN = 80

# 均分到文字评价的分档。用词要跟"十分制"直觉一致，别出现"中等偏上"这种
# 需要再解释的说法。
def _score_word(avg: float) -> str:
    if avg >= 8.5:
        return "很喜欢"
    if avg >= 7.0:
        return "喜欢"
    if avg >= 5.8:
        return "还行"
    if avg >= 4.2:
        return "一般"
    return "不太喜欢"


def _bar(avg: float, width: int = 10) -> str:
    """用方块画一条 0~10 的横条。比一个裸数字直观得多。

    ⚠️ 必须配合等宽字体（`theme.mono_font`）使用：在「微软雅黑」下
    `█` 和 `░` 的宽度不一样（实测 9px vs 12px），画出来是一坨歪的灰块。
    """
    filled = int(round(clamp(avg, 0.0, 10.0) / 10.0 * width))
    return "█" * filled + "░" * (width - filled)


def _display_width(text: str) -> int:
    """按"占几个字符格"算宽度。中日韩全角字符占 2 格，其余占 1 格。

    tag 名字大多是英文（占 1 格），但中文关键词（用户可能自己填）
    会占 2 格。不区分的话中文 tag 会把整行顶出去。
    """
    width = 0
    for ch in text:
        code = ord(ch)
        # 常见全角区间：CJK 统一表意文字、全角符号、CJK 标点、假名、谚文
        if (0x1100 <= code <= 0x115F or 0x2E80 <= code <= 0xA4CF
                or 0xAC00 <= code <= 0xD7A3 or 0xF900 <= code <= 0xFAFF
                or 0xFE30 <= code <= 0xFE6F or 0xFF00 <= code <= 0xFF60
                or 0xFFE0 <= code <= 0xFFE6):
            width += 2
        else:
            width += 1
    return width


def _fit_width(text: str, limit: int) -> str:
    """把文本截到 limit 个字符格，超出用 `…` 收尾。"""
    if _display_width(text) <= limit:
        return text
    out = ""
    used = 0
    for ch in text:
        w = _display_width(ch)
        if used + w > limit - 1:
            break
        out += ch
        used += w
    return out + "…"


class PrefsPanel(ttk.Labelframe):
    """「偏好学习」分组。由 SettingsTab 嵌入。"""

    def __init__(self, master: tk.Misc, app: Any) -> None:
        super().__init__(master, text=" 偏好学习 ")
        self.app = app
        self.cfg = app.cfg
        self.pal = app.pal
        self.columnconfigure(1, weight=1)
        self._build()
        # 提示文字的折行宽度跟着面板宽度走：窗口缩放后不会停在固定 760px。
        bind_dynamic_wrap(self, iter_wrapped_hints(self), padding=34, min_width=260)
        self.refresh()

    # ================================================================= 构建
    def _build(self) -> None:
        row = 0

        # ---------------------------------------------------- 总开关
        self.var_enabled = tk.BooleanVar()
        ttk.Checkbutton(
            self, text="启用偏好学习（「随机换一张」出图后弹窗打分）",
            variable=self.var_enabled, command=self._on_toggle,
        ).grid(row=row, column=0, columnspan=3, sticky="w", padx=10, pady=(8, 2))
        row += 1

        ttk.Label(
            self,
            text="关掉后完全不弹窗、也不影响选图（回到纯均匀随机）；"
                 "已经学到的统计会保留，重新打开即可继续。",
            style="Hint.TLabel",
        ).grid(row=row, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 8))
        row += 1

        # ---------------------------------------------------- 自动维护关键词
        self.var_auto_kw = tk.BooleanVar()
        ttk.Checkbutton(
            self, text="按偏好自动维护默认关键词（写入自动维护区，手填的词不动）",
            variable=self.var_auto_kw, command=self._on_toggle_auto_kw,
        ).grid(row=row, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 2))
        row += 1
        ttk.Label(
            self,
            text="开启后，每次评分并满足冷却条件时，会从图库高分图的标签里挖掘可搜索的新词"
                 "（仅限白名单，排除回声与负面标签）。\n"
                 "新词并入「默认关键词」的自动维护区；表现差的自动词会被淘汰，"
                 "手填的词永不自动删除。",
            style="Hint.TLabel", wraplength=760, justify="left",
        ).grid(row=row, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 8))
        row += 1

        ttk.Separator(self, orient="horizontal").grid(
            row=row, column=0, columnspan=3, sticky="ew", padx=10, pady=(0, 8))
        row += 1

        # ---------------------------------------------------- 学到了什么
        ttk.Label(self, text="学到的偏好", style="TLabel").grid(
            row=row, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 4))
        row += 1

        self.lbl_summary = ttk.Label(self, text="", style="Hint.TLabel", justify="left")
        self.lbl_summary.grid(row=row, column=0, columnspan=3, sticky="w",
                              padx=10, pady=(0, 8))
        row += 1

        # 三张并排的小表：主题 / 风格 / 关键词
        tables = ttk.Frame(self, style="TFrame")
        tables.grid(row=row, column=0, columnspan=3, sticky="ew", padx=10, pady=(0, 6))
        for i in range(3):
            tables.columnconfigure(i, weight=1, uniform="preftbl")
        row += 1

        self._texts: dict[str, tk.Text] = {}
        # 五个维度分两行摆：主题 / 风格 / 关键词（第一行），配色 / 分类（第二行）。
        #
        # 配色和分类是**搜索接口免费返回**的两个维度——细层（"这批里挑哪张"）
        # 在真实数据下主要靠它们起作用，因为 tags 只有详情接口才有。
        # 学到的东西必须看得见，否则用户没法理解"为什么推荐的图变了"
        # （见 docs/fixed-defects.md D4）。
        for i, (kind, title) in enumerate((
            ("theme", "主题（画的是什么）"),
            ("style", "风格（怎么画的）"),
            ("keyword", "关键词（搜什么）"),
            ("color", "配色（主色调）"),
            ("category", "分类（通用/动漫/人物）"),
        )):
            r, col = divmod(i, 3)
            box = ttk.Frame(tables, style="TFrame")
            box.grid(row=r, column=col, sticky="nsew",
                     padx=(0 if col == 0 else 6, 0),
                     pady=(0 if r == 0 else 8, 0))
            box.columnconfigure(0, weight=1)
            ttk.Label(box, text=title, style="Muted.TLabel").grid(
                row=0, column=0, sticky="w", pady=(0, 2))
            txt = tk.Text(
                box, height=8, width=34, wrap="none", relief="flat", bd=0,
                highlightthickness=1, font=theme.mono_font(9),
                state="disabled", cursor="arrow",
            )
            txt.grid(row=1, column=0, sticky="nsew")
            self._texts[kind] = txt

        self.lbl_empty = ttk.Label(
            self,
            text="还没有任何评分。点几次「随机换一张」并在弹窗里打分，"
                 "这里就会长出你的偏好画像。",
            style="Hint.TLabel", wraplength=760, justify="left",
        )
        self.lbl_empty.grid(row=row, column=0, columnspan=3, sticky="w",
                            padx=10, pady=(0, 6))
        row += 1

        ttk.Label(
            self,
            text="说明：「均分」是带时间衰减的加权平均（老评分会慢慢向 5.0 回归），"
                 "「样本」是累计有效样本数。只有样本够多、又确实不一样的词才会显示——"
                 "每张图都带的通用词（如 artwork）会被自动压掉。",
            style="Hint.TLabel", wraplength=760, justify="left",
        ).grid(row=row, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 10))
        row += 1

        # ---------------------------------------------------- 参数
        ttk.Separator(self, orient="horizontal").grid(
            row=row, column=0, columnspan=3, sticky="ew", padx=10, pady=(0, 8))
        row += 1

        self.var_adv = tk.BooleanVar(value=False)
        ttk.Checkbutton(self, text="高级参数（不懂就保持默认）", variable=self.var_adv,
                        command=self._toggle_adv).grid(
            row=row, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 4))
        row += 1

        # 快捷打分三档的分数。**放在高级参数外面**：它是个"手感"设置，
        # 有人就是喜欢 3/6/9 这种更细的档位，改起来应该顺手（2026-09-24 加，N6）。
        ttk.Label(self, text="快捷打分三档").grid(row=row, column=0, sticky="w",
                                                  padx=10, pady=(0, 2))
        self.var_quick = tk.StringVar()
        ttk.Entry(self, textvariable=self.var_quick, width=14).grid(
            row=row, column=1, sticky="w", pady=(0, 2))
        row += 1
        ttk.Label(self, text="打分窗上「不喜欢 / 还行 / 喜欢」三个按钮的分数，"
                             "逗号分隔、必须从小到大（如 2,5,8 或 3,6,9）。",
                  style="Hint.TLabel").grid(row=row, column=0, columnspan=3,
                                            sticky="w", padx=10, pady=(0, 8))
        row += 1

        # ---- 衰减方式（N22）
        ttk.Label(self, text="偏好衰减方式").grid(row=row, column=0, sticky="w",
                                                 padx=10, pady=(0, 2))
        self.var_decay = tk.StringVar()
        ttk.Combobox(self, textvariable=self.var_decay, state="readonly", width=24,
                     values=list(DECAY_MODES.values())).grid(
            row=row, column=1, sticky="w", pady=(0, 2))
        row += 1
        ttk.Label(self, text="老偏好会慢慢回到中性分 5.0。「按时间」适合天天用的人；"
                             "「按次数」适合低频用户——一周换两次的话，90 天半衰期"
                             "几乎等于不衰减，而口味变化在低频用户身上反而更明显。",
                  style="Hint.TLabel", wraplength=760, justify="left").grid(
            row=row, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 8))
        row += 1

        self.adv = ttk.Frame(self, style="TFrame")
        self.adv.grid(row=row, column=0, columnspan=3, sticky="ew", padx=10, pady=(0, 8))
        self.adv.columnconfigure(1, weight=1)
        row += 1
        self._build_adv()
        self.adv.grid_remove()

        # ---------------------------------------------------- 操作
        bar = ttk.Frame(self, style="TFrame")
        bar.grid(row=row, column=0, columnspan=3, sticky="ew", padx=10, pady=(4, 4))
        ttk.Button(bar, text="查看评分明细", command=self._show_ratings).pack(side="left")
        ttk.Button(bar, text="按历史重算", command=self._rebuild).pack(side="left", padx=8)
        ttk.Button(bar, text="重新开始学习", command=self._reset).pack(side="left")
        ttk.Button(bar, text="刷新", command=self.refresh).pack(side="left", padx=8)
        ttk.Label(bar, text=str(RATINGS_PATH), style="Muted.TLabel").pack(
            side="right", padx=(10, 0))
        row += 1

        ttk.Label(
            self,
            text="「重新开始学习」会清空全部统计与评分明细，但**不会删除已下载的壁纸**。"
                 "「按历史重算」用评分明细按当前参数重放一遍统计——"
                 "改了学习率 / 半衰期之后用它让历史也生效。",
            style="Hint.TLabel", wraplength=760, justify="left",
        ).grid(row=row, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 10))

    def _build_adv(self) -> None:
        """高级参数。渲染规格来自 `prefs.ADV_PARAM_SPECS`——**唯一来源**。

        以前这份规格在本文件里抄了两遍（渲染 Spinbox 一份、提交时校验一份），
        而且默认值在 `DEFAULT_CONFIG` / `PrefParams` / 这里各有一份，改一处
        另外两处不会报错、只会静默不一致（见 docs/fixed-defects.md D11）。
        """
        self._adv_vars: dict[str, tk.Variable] = {}
        for i, (key, label, low, high, step, hint) in enumerate(ADV_PARAM_SPECS):
            ttk.Label(self.adv, text=label).grid(row=i * 2, column=0, sticky="w",
                                                 pady=(4, 0))
            var = tk.StringVar()
            self._adv_vars[key] = var
            ttk.Spinbox(self.adv, from_=low, to=high, increment=step, width=10,
                        textvariable=var).grid(row=i * 2, column=1, sticky="w",
                                               padx=10, pady=(4, 0))
            ttk.Label(self.adv, text=hint, style="Hint.TLabel", wraplength=700,
                      justify="left").grid(row=i * 2 + 1, column=0, columnspan=2,
                                           sticky="w", pady=(0, 2))

    def _toggle_adv(self) -> None:
        if self.var_adv.get():
            self.adv.grid()
        else:
            self.adv.grid_remove()

    # ================================================================= 读取
    def refresh(self) -> None:
        """重读配置与统计刷到界面上。任何时候调用都安全。"""
        try:
            self.var_enabled.set(bool(self.cfg.get("pref_enabled", True)))
        except Exception as exc:      # noqa: BLE001
            log.warning("读取偏好开关失败：%s", exc)
        try:
            self.var_auto_kw.set(bool(self.cfg.get("pref_auto_keywords", False)))
        except Exception as exc:      # noqa: BLE001
            log.warning("读取自动维护关键词开关失败：%s", exc)
        self._sync_adv()
        self._sync_quick()
        self._sync_decay()
        self._refresh_stats()

    def _sync_decay(self) -> None:
        """回显「偏好衰减方式」（N22）。认不出来的值回默认的"按时间"。"""
        try:
            mode = str(self.cfg.get("pref_decay_mode") or "time").strip().lower()
            self.var_decay.set(DECAY_MODES.get(mode, DECAY_MODES["time"]))
        except Exception as exc:      # noqa: BLE001
            log.warning("读取偏好衰减方式失败：%s", exc)

    def _sync_quick(self) -> None:
        """把「快捷打分三档」的当前值回显出来。"""
        try:
            self.var_quick.set(
                str(self.cfg.get("pref_quick_scores")
                    or DEFAULT_CONFIG["pref_quick_scores"]))
        except Exception as exc:      # noqa: BLE001
            log.warning("读取快捷打分三档失败：%s", exc)

    def _sync_adv(self) -> None:
        """把配置里的当前值回显到参数框。

        默认值从 `DEFAULT_CONFIG` 取，**不再在这里抄一份字面量**——以前本方法
        自带一份 `defaults` 字典，改了 `DEFAULT_CONFIG` 面板还显示旧值，
        而且不会报错（见 docs/fixed-defects.md D11）。
        """
        for key, var in self._adv_vars.items():
            fallback = DEFAULT_CONFIG.get(key)
            if fallback is None:
                continue
            try:
                raw = self.cfg.get(key, fallback)
                value = (as_float(raw, fallback) if isinstance(fallback, float)
                         else as_int(raw, int(fallback)))
            except Exception:      # noqa: BLE001
                value = fallback
            var.set(str(value))

    def _refresh_stats(self) -> None:
        """把学到的东西画出来。统计坏了就显示空状态，绝不让设置页崩。"""
        try:
            from ..prefs import get_prefs
            prefs = get_prefs()
            total = prefs.effective_ratings()
            skipped = prefs.skip_count
            corpus = prefs.total_images
        except Exception as exc:      # noqa: BLE001
            log.warning("读取偏好统计失败：%s", exc)
            total = skipped = corpus = 0
            self._fill_tables({})
            self.lbl_summary.configure(text="偏好数据读取失败，详见日志。")
            self.lbl_empty.grid()
            return

        if total <= 0:
            self._fill_tables({})
            self.lbl_empty.grid()
            self.lbl_summary.configure(
                text=f"尚无评分（跳过 {skipped} 次）｜已登记语料 {corpus} 张图")
            return

        self.lbl_empty.grid_remove()

        try:
            from ..prefs import PrefParams
            p = PrefParams(self.cfg)
        except Exception:      # noqa: BLE001
            p = None

        stage = "冷启动期（选图仍是完全均匀随机，不会被带偏）"
        if p is not None:
            if total >= p.ramp_count:
                stage = "成熟期（偏好已完全生效）"
            elif total >= p.warmup_count:
                left = p.ramp_count - total
                stage = f"过渡期（偏好正在生效，再攒 {left} 次就完全放开）"
            else:
                left = p.warmup_count - total
                stage = f"冷启动期（还差 {left} 次评分才开始影响选图）"

        self.lbl_summary.configure(
            text=f"有效评分 {total} 次｜跳过 {skipped} 次｜已登记语料 {corpus} 张图\n"
                 f"当前阶段：{stage}\n{self._explore_line()}")

        data: dict[str, list[tuple[str, float, int]]] = {}
        for kind in ("theme", "style", "keyword", "color", "category"):
            data[kind] = self._top(kind)
        self._fill_tables(data)

    def _explore_line(self) -> str:
        """「反差探索」通道的一行战绩。

        **必须让人看得见**（见 docs/fixed-defects.md 的 N10）：探索是"系统替你
        做主推了一张跨界的图"，不说清楚的话，用户只会觉得"它开始乱推了"。
        看得见才会愿意给它打分，而打分是它唯一的学习来源。
        """
        try:
            from ..prefs import PrefParams, get_prefs
            prefs = get_prefs()
            p = PrefParams(self.cfg)
            if p.explore_p <= 0:
                return "反差探索：已关闭"
            chance = prefs.effective_explore_p(p)
            stats = prefs.explore_record()
            ex_sum, ex_n = stats["explore"]
            us_sum, us_n = stats["exploit"]
            if not ex_n:
                return (f"反差探索：开启（每次换图约 {chance * 100:.0f}% 的概率）"
                        "｜还没走过，攒够素材（喜欢的主题 + 评分低/没试过的风格）就会开始")
            ex_avg = ex_sum / ex_n
            us_avg = (us_sum / us_n) if us_n else 0.0
            note = "（均分明显偏低，已自动降频）" if chance < p.explore_p - 1e-9 else ""
            return (f"反差探索：开启（约 {chance * 100:.0f}%）｜"
                    f"探索 {ex_n} 条均分 {ex_avg:.1f} vs 常规 {us_n} 条均分 {us_avg:.1f}{note}")
        except Exception as exc:      # noqa: BLE001
            log.debug("读取探索战绩失败：%s", exc)
            return "反差探索：读取失败（详见日志）"

    def _top(self, kind: str) -> list[tuple[str, float, int]]:
        try:
            from ..prefs import preview_top
            return preview_top(self.cfg, kind, limit=12)
        except Exception as exc:      # noqa: BLE001
            log.warning("读取 %s 统计失败：%s", kind, exc)
            return []

    def _fill_tables(self, data: dict[str, list[tuple[str, float, int]]]) -> None:
        pal = self.app.pal
        for kind, txt in self._texts.items():
            rows = data.get(kind) or []
            if not rows:
                body = "（还没有足够的数据）"
            else:
                body = "\n".join(self._row(name, avg, n) for name, avg, n in rows)
            try:
                txt.configure(state="normal", bg=pal["panel_alt"], fg=pal["fg"],
                              insertbackground=pal["fg"])
                txt.delete("1.0", "end")
                txt.insert("1.0", body)
                txt.configure(state="disabled")
            except tk.TclError:
                pass

    @staticmethod
    def _row(name: str, avg: float, n: int) -> str:
        """一行统计。

        排版上刻意把**变长的部分全部放到最右边**：`█░` 条和数字用等宽字体
        能对齐，但标签名一旦带中文就会占两格宽，左边对齐右边就全歪。
        所以格式是「条 分数 评价 名字」，前四段宽度固定，只有名字长度可变，
        这样每一行至少前四段是齐的。

        名字按显示宽度截断（中文算 2 格），避免长 tag 把三栏顶出去。
        """
        bar = _bar(avg)
        word = _score_word(avg)
        label = _fit_width(name, 18)
        return f"{bar} {avg:4.1f} {word} {label} ×{n}"

    # ================================================================= 交互
    def _on_toggle(self) -> None:
        """开关立即生效并落盘——不跟底部的「保存设置」绑在一起。

        理由：这是个"我马上想让它别弹了"的动作，多一步保存很容易被漏掉。
        """
        try:
            self.cfg.set("pref_enabled", bool(self.var_enabled.get()))
            self.cfg.save()
            state = "已开启" if self.var_enabled.get() else "已关闭"
            self.app.set_status(f"偏好学习{state}", "ok")
        except Exception as exc:      # noqa: BLE001
            log.error("保存偏好开关失败：%s", exc)
            messagebox.showerror("保存失败", str(exc), parent=self)

    def _on_toggle_auto_kw(self) -> None:
        """自动维护关键词开关：立即生效并落盘（和偏好总开关一个套路）。"""
        try:
            on = bool(self.var_auto_kw.get())
            self.cfg.set("pref_auto_keywords", on)
            self.cfg.save()
            self.app.set_status(
                "已开启自动维护默认关键词" if on else "已关闭自动维护默认关键词", "ok")
            if on:
                self._run_auto_keywords_now()
        except Exception as exc:      # noqa: BLE001
            log.error("保存自动维护关键词开关失败：%s", exc)
            messagebox.showerror("保存失败", str(exc), parent=self)

    def _run_auto_keywords_now(self) -> None:
        """开启时立即按当前图库算一次（不等下一条评分）。失败只记日志。"""
        try:
            from ..prefs import auto_update_keywords
            from ..store import get_store
            info = auto_update_keywords(
                self.cfg, get_store().all(), force=True)
            if not info:
                return
            if info.get("changed"):
                self.app.on_keywords_updated(info)
            parts = []
            if info.get("added"):
                parts.append("新增 " + "、".join(info["added"]))
            if info.get("dropped"):
                parts.append("淘汰 " + "、".join(info["dropped"]))
            if parts:
                self.app.set_status("默认关键词已更新：" + "；".join(parts), "ok")
        except Exception as exc:      # noqa: BLE001
            log.warning("立即自动维护关键词失败：%s", exc)

    def _collect_adv(self) -> dict[str, Any] | None:
        """从高级参数里读出配置。有任何一项不合法就返回 None 并提示。

        上下限来自 `ADV_PARAM_SPECS`——**和渲染 Spinbox 用的是同一份**。
        以前这里和 `_build_adv` 各写一遍范围，改一处另一处不报错、只是
        校验和界面不一致（见 docs/fixed-defects.md D11）。
        """
        out: dict[str, Any] = {}
        for key, label, low, high, _step, _hint in ADV_PARAM_SPECS:
            var = self._adv_vars.get(key)
            if var is None:
                continue
            raw = ""
            try:
                raw = str(var.get()).strip()
            except tk.TclError:
                return None
            try:
                value: Any = float(raw) if isinstance(low, float) else int(float(raw))
            except (TypeError, ValueError):
                messagebox.showerror(
                    "参数格式不对",
                    f"「{label}」请填 {low}~{high} 之间的数字。", parent=self)
                return None
            if not (low <= value <= high):
                messagebox.showerror(
                    "参数超出范围",
                    f"「{label}」的有效范围是 {low}~{high}，当前填的是 {value}。",
                    parent=self)
                return None
            out[key] = value
        return out

    def _collect_quick(self) -> str | None:
        """读「快捷打分三档」。不合法就返回 None 并提示。

        **这里不能复用 `rating.parse_quick_scores()`**：那个函数对坏值是静默回默认
        值的（打分窗那边"绝不能因为这个键写坏而弹不出来"，静默兜底是对的）；
        而这里在保存设置，用户需要知道"我填的没被接受"。
        """
        try:
            raw = str(self.var_quick.get()).strip()
        except tk.TclError:
            raw = ""
        if not raw:
            return DEFAULT_CONFIG["pref_quick_scores"]
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        values: list[float] = []
        if len(parts) == 3:
            try:
                values = [float(p) for p in parts]
            except ValueError:
                values = []
        if not (values and all(0 <= v <= 10 for v in values)
                and values[0] <= values[1] <= values[2]):
            messagebox.showerror(
                "快捷打分三档格式不对",
                "请填三个 0~10 之间的数字、逗号分隔、从小到大，例如 2,5,8。",
                parent=self)
            return None
        return ",".join(f"{v:g}" for v in values)

    def save_to_config(self) -> bool:
        """由 SettingsTab 的「保存设置」调用。成功返回 True。

        只写偏好相关的键，开关本身已经在 _on_toggle 里落过盘了。
        """
        adv = self._collect_adv()
        if adv is None:
            return False
        quick = self._collect_quick()
        if quick is None:
            return False
        try:
            self.cfg.update(**adv)
            self.cfg.set("pref_quick_scores", quick)
            self.cfg.set("pref_decay_mode",
                         DECAY_LABEL_TO_KEY.get(self.var_decay.get(), "time"))
            self.cfg.save()
            return True
        except Exception as exc:      # noqa: BLE001
            log.error("保存偏好参数失败：%s", exc)
            return False

    def _rebuild(self) -> None:
        """按评分明细重放一遍统计。

        2026-09-24 加（见 docs/fixed-defects.md D20）。两个用途：

        * 改了学习率 / 半衰期之后让**历史**也按新参数生效。以前改完只影响
          "以后"的评分，而面板把参数暴露出来了，用户会以为调参没作用；
        * 评分明细里删掉打错的那条之后，让统计跟得上
          （EWMA 没法单独撤回一次更新，只能重放）。
        """
        try:
            from ..prefs import get_prefs
            rows = get_prefs().ratings
            n = len(rows)
        except Exception as exc:      # noqa: BLE001
            log.warning("读取评分明细失败：%s", exc)
            n = 0
        if n <= 0:
            messagebox.showinfo("按历史重算", "还没有任何评分记录。", parent=self)
            return
        if not messagebox.askyesno(
            "按历史重算",
            f"用最近 {n} 条评分明细，按**当前参数**重新计算全部统计？\n\n"
            "当前统计会被替换掉；评分明细和已下载的壁纸都不受影响。\n"
            "（改了学习率 / 半衰期之后用它，让历史也按新参数生效。）",
            parent=self,
        ):
            return
        try:
            from ..prefs import get_prefs
            prefs = get_prefs()
            count = prefs.rebuild_from_ratings(self.cfg)
            prefs.save()
            self.refresh()
            self.app.set_status(f"已按 {count} 条评分重算偏好统计", "ok")
            log.info("用户按历史重算了偏好统计（%d 条）", count)
        except Exception as exc:      # noqa: BLE001
            log.error("重算偏好失败：%s", exc)
            messagebox.showerror("重算失败", str(exc), parent=self)

    def _reset(self) -> None:
        try:
            from ..prefs import get_prefs
            prefs = get_prefs()
            n = prefs.effective_ratings()
        except Exception:      # noqa: BLE001
            n = 0
        if not messagebox.askyesno(
            "重新开始学习",
            f"清空全部偏好统计和评分明细（当前 {n} 次有效评分）？\n\n"
            "已经下载的壁纸不受影响；下次「随机换一张」会像刚装好一样完全随机。\n"
            "这个操作不可撤销。",
            parent=self,
        ):
            return
        try:
            from ..prefs import get_prefs
            get_prefs().reset()
            get_prefs().save()
            # 自动维护区是"学出来的"——重置学习时一并清掉；手填的默认关键词不动
            if self.cfg.get("learned_keywords"):
                self.cfg.set("learned_keywords", "")
                self.cfg.save()
                try:
                    self.app.on_keywords_updated({"manual": [], "auto": [],
                                                  "added": [], "dropped": []})
                except Exception:      # noqa: BLE001
                    pass
            self.refresh()
            self.app.set_status("偏好学习已重置", "ok")
            log.info("用户重置了偏好学习")
        except Exception as exc:      # noqa: BLE001
            log.error("重置偏好失败：%s", exc)
            messagebox.showerror("重置失败", str(exc), parent=self)

    def _show_ratings(self) -> None:
        try:
            from ..prefs import get_prefs
            all_rows = list(get_prefs().ratings)
        except Exception as exc:      # noqa: BLE001
            log.error("读取评分明细失败：%s", exc)
            messagebox.showerror("读取失败", str(exc), parent=self)
            return
        rows = all_rows[-RATINGS_SHOWN:]
        # 显示顺序和存储顺序是反的（最近的排最上面），删除时要用这个偏移量
        # 把"第几行"换算回"ratings 里的第几条"。
        base = len(all_rows) - len(rows)
        if not rows:
            messagebox.showinfo("评分明细", "还没有任何评分记录。", parent=self)
            return

        win = tk.Toplevel(self)
        win.title(f"评分明细（最近 {len(rows)} 条）")
        win.transient(self.winfo_toplevel())
        win.geometry("880x460")
        pal = self.app.pal
        win.configure(background=pal["bg"])

        cols = ("time", "total", "style", "theme", "fit", "keyword", "feedback", "tags")
        heads = {"time": "时间", "total": "总分", "style": "风格", "theme": "主题",
                 "fit": "适配", "keyword": "关键词", "feedback": "反馈", "tags": "标签"}
        widths = {"time": 140, "total": 50, "style": 50, "theme": 50,
                  "fit": 50, "keyword": 100, "feedback": 70, "tags": 330}
        aligns = {"total": "center", "style": "center", "theme": "center",
                  "fit": "center", "feedback": "center"}

        wrap = ttk.Frame(win, style="TFrame")
        wrap.pack(fill="both", expand=True, padx=10, pady=10)
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)

        tv = ttk.Treeview(wrap, columns=cols, show="headings", selectmode="browse")
        for c in cols:
            tv.heading(c, text=heads[c])
            tv.column(c, width=widths[c], anchor=aligns.get(c, "w"),
                      stretch=(c == "tags"))
        ysb = ttk.Scrollbar(wrap, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=ysb.set)
        tv.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")

        # 倒序：最近的排最上面。同时记住"这一行对应 ratings 里的第几条"，
        # 删除时要用（显示顺序和存储顺序是反的，不能直接拿行号当索引）。
        index_of: dict[str, int] = {}
        for offset, r in enumerate(reversed(rows)):
            fit = r.get("fit_score")
            themes = r.get("themes") or []
            styles = r.get("styles") or []
            tag_text = " ".join(list(themes)[:4] + list(styles)[:4]) or "—"
            item = tv.insert("", "end", values=(
                str(r.get("rated_at") or ""),
                f"{float(r.get('total') or 0):.1f}",
                f"{float(r.get('style') or 0):.1f}",
                f"{float(r.get('theme') or 0):.1f}",
                f"{float(fit) * 100:.0f}%" if fit is not None else "—",
                str(r.get("keyword") or "—"),
                # 「换回上一张」记的弱负反馈（比跳过多了方向、比打低分轻）
                "退回" if r.get("rejected") else "",
                tag_text,
            ))
            index_of[item] = base + (len(rows) - 1 - offset)

        def _delete_selected() -> None:
            """删掉选中的评分，并按剩下的重算统计。

            统计必须跟着重算：EWMA 没法单独撤回一次更新，只删明细的话
            "明细说没有这条、统计里却算着它"——这种不一致比不能删更糟。
            """
            selected = tv.selection()
            if not selected:
                messagebox.showinfo("删除评分", "先在上面选中要删的那条。", parent=win)
                return
            if not messagebox.askyesno(
                "删除评分",
                f"删掉选中的 {len(selected)} 条评分？\n\n"
                "统计会按剩下的评分重算一遍（这个操作不可撤销）。",
                parent=win,
            ):
                return
            try:
                prefs = get_prefs()
                # 从后往前删：先删下标大的，前面那些的下标才不会跟着位移
                for idx in sorted((index_of[i] for i in selected if i in index_of),
                                  reverse=True):
                    prefs.drop_rating(idx)
                count = prefs.rebuild_from_ratings(self.cfg)
                prefs.save()
            except Exception as exc:      # noqa: BLE001
                log.error("删除评分失败：%s", exc)
                messagebox.showerror("删除失败", str(exc), parent=win)
                return
            self.refresh()
            self.app.set_status(f"已删除评分，并按剩余 {count} 条重算", "ok")
            try:
                win.destroy()
            except tk.TclError:
                pass

        ttk.Label(
            win,
            text="「风格」「主题」是带继承的最终值：弹窗里没动滑块就跟随总分。"
                 "「反馈」列标「退回」的是「换回上一张」记下的弱负反馈。",
            style="Hint.TLabel", wraplength=840, justify="left",
        ).pack(anchor="w", padx=12, pady=(0, 6))
        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=12, pady=(0, 10))
        ttk.Button(btns, text="删除选中", command=_delete_selected).pack(side="left")
        ttk.Button(btns, text="关闭", command=win.destroy).pack(side="right")
