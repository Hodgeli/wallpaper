"""设置页：保存位置、默认搜索配置、显示方式、内容与网络、配置文件位置。"""
from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

from ..api import WallpaperError, resolve_proxies, system_proxy
from ..config import (
    CATEGORY_CHOICES,
    CONFIG_PATH,
    FILL_LABEL_TO_KEY,
    FILL_MODE_LABELS,
    LOW_SCORE_MAX,
    NAMING_LABEL_TO_KEY,
    NAMING_MODES,
    QUICK_TAGS,
    RATIO_AUTO,
    SORTING_CHOICES,
    THEME_LABEL_TO_KEY,
    THEME_MODES,
    THUMB_SIZE_CHOICES,
    THUMB_SIZE_LABELS,
    as_int,
)
from ..images import cache_size_mb, clear_cache, evict_cache
from ..logsetup import get_logger
from ..service import migrate_wallpapers, split_keywords
from ..winwall import describe_displays, open_in_explorer
from .filter_widgets import RatioPicker, ResolutionPicker
from .prefs_panel import PrefsPanel
from .widgets import bind_dynamic_wrap, iter_wrapped_hints

log = get_logger("ui.settings")


class SettingsTab(ttk.Frame):
    def __init__(self, master: tk.Misc, app: Any) -> None:
        super().__init__(master, style="TFrame")
        self.app = app
        self.pal = app.pal
        self.cfg = app.cfg
        self.ui = app.ui
        # 清掉"已保存 ✓"的那个定时器 id，关窗时要用它取消
        self._saved_job: str | None = None

        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self._build()
        self.load_from_config()
        self.ui.on("migrate_ok", self._on_migrate_done)
        self.ui.on("migrate_err", self._on_migrate_err)
        # 迁移的**数值进度**（backlog #24）。以前只有文本，进度条停在 0.1 不动。
        self.ui.on("migrate_progress", self._on_migrate_progress)
        # 低分壁纸清理（2026-12-10）：删文件在后台跑，别让界面卡住
        self.ui.on("purge_low_ok", self._on_purge_low_ok)
        self.ui.on("purge_low_err", self._on_purge_low_err)
        # 等界面起来再数一次"当前阈值下有多少张"，别在构造里同步读盘
        self.after(400, self._refresh_low_count)

    def cancel_pending_timers(self) -> None:
        """关窗时取消还没触发的定时器。

        不取消的话，窗口 `destroy()` 之后它照样触发，Tcl 会打
        `invalid command name "...<lambda>"` —— 纯噪音，但看着像坏了。
        """
        if self._saved_job is not None:
            try:
                self.after_cancel(self._saved_job)
            except (tk.TclError, ValueError):
                pass
            self._saved_job = None

    # ================================================================= 构建
    def _build(self) -> None:
        canvas = tk.Canvas(self, highlightthickness=0, bd=0, bg=self.pal["bg"])
        vbar = ttk.Scrollbar(self, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vbar.set)
        vbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        holder = ttk.Frame(canvas, style="TFrame")
        win = canvas.create_window((0, 0), window=holder, anchor="nw")

        def _resize(event: tk.Event) -> None:
            canvas.itemconfigure(win, width=event.width)

        def _scrollregion(_e: tk.Event) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))

        canvas.bind("<Configure>", _resize)
        holder.bind("<Configure>", _scrollregion)
        canvas.bind("<Enter>", lambda _e: canvas.bind_all(
            "<MouseWheel>", lambda e: canvas.yview_scroll(int(-e.delta / 120), "units")))
        canvas.bind("<Leave>", lambda _e: canvas.unbind_all("<MouseWheel>"))

        holder.columnconfigure(0, weight=1)
        pad = {"padx": 14, "pady": (10, 0), "sticky": "ew"}

        # ---------------------------------------------------- 保存与命名
        g1 = ttk.Labelframe(holder, text=" 保存与命名 ")
        g1.grid(row=0, column=0, **pad)
        g1.columnconfigure(1, weight=1)

        ttk.Label(g1, text="保存目录").grid(row=0, column=0, sticky="w", padx=10, pady=8)
        self.var_save_dir = tk.StringVar()
        ttk.Entry(g1, textvariable=self.var_save_dir).grid(row=0, column=1, sticky="ew",
                                                          pady=8)
        btns = ttk.Frame(g1, style="TFrame")
        btns.grid(row=0, column=2, padx=8, pady=8)
        ttk.Button(btns, text="浏览…", width=8, command=self._pick_dir).pack(side="left")
        ttk.Button(btns, text="打开", width=6, command=self._open_save_dir).pack(
            side="left", padx=(6, 0))

        ttk.Label(g1, text="命名方式").grid(row=1, column=0, sticky="w", padx=10, pady=(0, 8))
        self.var_naming = tk.StringVar()
        ttk.Combobox(g1, textvariable=self.var_naming, state="readonly",
                     values=list(NAMING_MODES.values())).grid(row=1, column=1, sticky="w",
                                                              pady=(0, 8))
        ttk.Label(g1, text="按关键词自动建子目录，例如 nature\\nature_2500x1401_rddgwm.jpg",
                  style="Hint.TLabel").grid(row=2, column=0, columnspan=3, sticky="w",
                                            padx=10, pady=(0, 10))

        # ---------------------------------------------------- 默认搜索
        g2 = ttk.Labelframe(holder, text=" 默认搜索配置（「随机换一张」使用，关键词会预填到搜索页） ")
        g2.grid(row=1, column=0, **pad)
        g2.columnconfigure(1, weight=1)

        ttk.Label(g2, text="默认关键词").grid(row=0, column=0, sticky="w", padx=10, pady=8)
        self.var_keyword = tk.StringVar()
        ttk.Entry(g2, textvariable=self.var_keyword).grid(row=0, column=1, sticky="ew",
                                                          pady=8, padx=(0, 10))
        # 按偏好体检关键词（2026-12-10）。只**填进输入框**、不直接保存——
        # 这是"建议"，用户看过之后再点「保存设置」，否则改错了都不知道改了什么。
        ttk.Button(g2, text="按偏好优化",
                   command=self._optimize_keywords).grid(row=0, column=2,
                                                         sticky="w", pady=8, padx=(0, 10))
        self.lbl_keyword_hint = ttk.Label(
            g2, text="可填多个，用逗号隔开（如 cyberpunk, anime, space）。"
                     "「随机换一张」每次从里面随机取一个，搜索页关键词框留空时也这样。\n"
                     "整个留空时回落到内置分类（nature、cyberpunk…）。"
                     "注意 wallhaven 只认英文关键词。",
            style="Hint.TLabel")
        self.lbl_keyword_hint.grid(row=1, column=0, columnspan=2, sticky="w",
                                   padx=10, pady=(0, 10))

        ttk.Label(g2, text="默认分辨率").grid(row=2, column=0, sticky="w", padx=10, pady=(0, 8))
        self.res_picker = ResolutionPicker(
            g2, custom_resolver=self.app.ask_custom_resolution,
            on_change=self._on_filter_changed)
        self.res_picker.grid(row=2, column=1, sticky="w", pady=(0, 8), padx=(0, 10))
        self.lbl_displays = ttk.Label(g2, text=describe_displays(), style="Hint.TLabel")
        self.lbl_displays.grid(row=3, column=0, columnspan=2, sticky="w", padx=10, pady=(0, 10))

        ttk.Label(g2, text="默认比例").grid(row=4, column=0, sticky="w", padx=10, pady=(0, 8))
        self.ratio_picker = RatioPicker(g2, on_change=self._on_filter_changed)
        self.ratio_picker.grid(row=4, column=1, sticky="w", pady=(0, 8), padx=(0, 10))

        ttk.Label(g2, text="默认排序").grid(row=5, column=0, sticky="w", padx=10, pady=(0, 8))
        self.var_sorting = tk.StringVar()
        ttk.Combobox(g2, textvariable=self.var_sorting, state="readonly",
                     values=list(SORTING_CHOICES)).grid(row=5, column=1, sticky="w",
                                                        pady=(0, 8), padx=(0, 10))

        ttk.Label(g2, text="默认分类").grid(row=6, column=0, sticky="w", padx=10, pady=(0, 8))
        self.var_category = tk.StringVar()
        ttk.Combobox(g2, textvariable=self.var_category, state="readonly",
                     values=list(CATEGORY_CHOICES)).grid(row=6, column=1, sticky="w",
                                                         pady=(0, 8), padx=(0, 10))

        ttk.Label(g2, text="颜色筛选").grid(row=7, column=0, sticky="w", padx=10, pady=(0, 8))
        self.var_color = tk.StringVar()
        ttk.Entry(g2, textvariable=self.var_color, width=14).grid(
            row=7, column=1, sticky="w", pady=(0, 8), padx=(0, 10))
        ttk.Label(g2, text="填 16 进制色值（如 0066cc）只搜主色调接近的图，留空表示不筛选。",
                  style="Hint.TLabel").grid(row=8, column=0, columnspan=2, sticky="w",
                                            padx=10, pady=(0, 6))

        # ---- 首次使用引导（N17）
        #
        # 以前这里什么都没有：第一次用的人点「随机换一张」会被一个弹窗拦住
        # （"默认关键词为空，要现在去设置页填吗？"），而设置页本身也没告诉他
        # 该填什么——两个地方互相推。现在直接把可用的词摆出来，点一下就行。
        ttk.Label(g2, text="没想好填什么？点一个试试（可重复点，会追加）：",
                  style="Hint.TLabel").grid(row=9, column=0, columnspan=2, sticky="w",
                                            padx=10, pady=(0, 4))
        quick_box = ttk.Frame(g2, style="TFrame")
        quick_box.grid(row=10, column=0, columnspan=2, sticky="w", padx=10,
                       pady=(0, 10))
        for i, word in enumerate(QUICK_TAGS):
            ttk.Button(quick_box, text=word, width=13,
                       command=lambda w=word: self._add_keyword(w)).grid(
                row=i // 4, column=i % 4, padx=(0, 6), pady=(0, 4))

        # ---------------------------------------------------- 显示与内容
        g3 = ttk.Labelframe(holder, text=" 显示与内容 ")
        g3.grid(row=2, column=0, **pad)
        g3.columnconfigure(1, weight=1)

        ttk.Label(g3, text="壁纸填充方式").grid(row=0, column=0, sticky="w", padx=10, pady=8)
        self.var_fill = tk.StringVar()
        ttk.Combobox(g3, textvariable=self.var_fill, state="readonly",
                     values=list(FILL_MODE_LABELS.values())).grid(
            row=0, column=1, sticky="w", pady=8, padx=(0, 10))
        ttk.Label(g3, text="原脚本用的是「拉伸」，在非原生分辨率下会把图片拉变形；"
                           "「填充」等比放大铺满、不变形，是 Windows 的默认行为。",
                  style="Hint.TLabel").grid(row=1, column=0, columnspan=2, sticky="w",
                                            padx=10, pady=(0, 10))

        ttk.Label(g3, text="界面主题").grid(row=2, column=0, sticky="w", padx=10, pady=(0, 8))
        self.var_theme = tk.StringVar()
        ttk.Combobox(g3, textvariable=self.var_theme, state="readonly",
                     values=list(THEME_MODES.values())).grid(
            row=2, column=1, sticky="w", pady=(0, 8), padx=(0, 10))
        ttk.Label(g3, text="配色是全局 ttk 样式，改完要重启程序才生效。",
                  style="Hint.TLabel").grid(row=3, column=0, columnspan=2, sticky="w",
                                            padx=10, pady=(0, 10))

        ttk.Label(g3, text="缩略图大小").grid(row=4, column=0, sticky="w",
                                             padx=10, pady=(0, 8))
        self.var_thumb_size = tk.StringVar()
        ttk.Combobox(g3, textvariable=self.var_thumb_size, state="readonly",
                     values=list(THUMB_SIZE_CHOICES)).grid(
            row=4, column=1, sticky="w", pady=(0, 8), padx=(0, 10))
        ttk.Label(g3, text="只影响搜索页缩略图行高，保存后立即生效。",
                  style="Hint.TLabel").grid(row=5, column=0, columnspan=2, sticky="w",
                                            padx=10, pady=(0, 10))

        self.var_nsfw = tk.BooleanVar()
        ttk.Checkbutton(g3, text="允许 NSFW / Sketchy 内容（需要填 API Key，默认关闭）",
                        variable=self.var_nsfw).grid(row=6, column=0, columnspan=2,
                                                     sticky="w", padx=10, pady=(0, 6))

        self.var_offline_fallback = tk.BooleanVar()
        ttk.Checkbutton(g3, text="wallhaven 连不上时，改从本地已下载的图里换一张（默认关闭）",
                        variable=self.var_offline_fallback).grid(row=7, column=0,
                                                                 columnspan=2, sticky="w",
                                                                 padx=10, pady=(0, 2))
        ttk.Label(g3, text="开启后，对方服务器故障 / 网络不通时不会直接报错，"
                           "而是从历史图库里随机换一张。换到的不是新图，所以默认关闭。",
                  style="Hint.TLabel").grid(row=8, column=0, columnspan=2, sticky="w",
                                            padx=10, pady=(0, 10))

        ttk.Label(g3, text="wallhaven API Key").grid(row=9, column=0, sticky="w",
                                                     padx=10, pady=(0, 8))
        self.var_apikey = tk.StringVar()
        ttk.Entry(g3, textvariable=self.var_apikey, show="●").grid(
            row=9, column=1, sticky="ew", pady=(0, 8), padx=(0, 10))
        ttk.Label(g3, text="到 wallhaven.cc → My Account → Settings → API Key 免费申请。"
                           "留空则只能搜 SFW 内容。",
                  style="Hint.TLabel").grid(row=10, column=0, columnspan=2, sticky="w",
                                            padx=10, pady=(0, 10))

        # ---------------------------------------------------- 偏好学习
        # 排在「显示与内容」之后、「网络代理」之前：它跟画面选择直接相关，
        # 属于"内容"那一挂；网络是纯配置，往后放。
        self.prefs_panel = PrefsPanel(holder, self.app)
        self.prefs_panel.grid(row=3, column=0, **pad)

        # ---------------------------------------------------- 网络
        g4 = ttk.Labelframe(holder, text=" 网络代理 ")
        g4.grid(row=4, column=0, **pad)
        g4.columnconfigure(1, weight=1)

        ttk.Label(g4, text="代理模式").grid(row=0, column=0, sticky="w", padx=10, pady=8)
        self.var_proxy_mode = tk.StringVar()
        ttk.Combobox(g4, textvariable=self.var_proxy_mode, state="readonly", width=26,
                     values=["自动跟随系统代理", "不使用代理", "手动指定"]).grid(
            row=0, column=1, sticky="w", pady=8, padx=(0, 10))
        self.var_proxy_mode.trace_add("write", lambda *_: self._sync_proxy_state())
        self.var_proxy_url = tk.StringVar()

        ttk.Label(g4, text="代理地址").grid(row=1, column=0, sticky="w", padx=10, pady=(0, 8))
        self.ent_proxy = ttk.Entry(g4, textvariable=self.var_proxy_url)
        self.ent_proxy.grid(row=1, column=1, sticky="ew", pady=(0, 8), padx=(0, 10))

        self.lbl_proxy_info = ttk.Label(g4, text="", style="Hint.TLabel", wraplength=760,
                                        justify="left")
        self.lbl_proxy_info.grid(row=2, column=0, columnspan=2, sticky="w", padx=10,
                                 pady=(0, 6))
        ttk.Button(g4, text="测试连接", command=self._test_connection).grid(
            row=3, column=0, sticky="w", padx=10, pady=(0, 10))

        # ---------------------------------------------------- 缓存与关于
        g5 = ttk.Labelframe(holder, text=" 缓存与配置文件 ")
        g5.grid(row=5, column=0, **pad)
        g5.columnconfigure(1, weight=1)

        ttk.Label(g5, text="缩略图缓存上限").grid(row=0, column=0, sticky="w", padx=10, pady=8)
        box = ttk.Frame(g5, style="TFrame")
        box.grid(row=0, column=1, sticky="w", pady=8)
        self.var_cache_mb = tk.IntVar(value=200)
        ttk.Spinbox(box, from_=50, to=5000, increment=50, width=8,
                    textvariable=self.var_cache_mb).pack(side="left")
        ttk.Label(box, text=" MB", style="Muted.TLabel").pack(side="left")
        self.lbl_cache = ttk.Label(box, text="", style="Hint.TLabel")
        self.lbl_cache.pack(side="left", padx=10)
        ttk.Button(box, text="立即清理", command=self._clear_cache).pack(side="left")

        # 后台任务的回执处理器**在这里注册一次**。绝不能放进点击回调里：
        # `UiQueue.on` 是往列表里 append，既不查重也不注销，每次点击都注册一遍
        # 会让闭包越积越多、同一次响应被处理 N 遍（原来 `_test_connection` 就是
        # 这么写的，点几次「测试连接」就多几份）。
        self.app.ui.on("cache_evicted", self._on_cache_evicted)
        self.app.ui.on("settings_test_ok", self._on_test_ok)
        self.app.ui.on("settings_test_err", self._on_test_err)

        # ---- 并发数（backlog #19）
        ttk.Label(g5, text="缩略图并发").grid(row=2, column=0, sticky="w", padx=10,
                                              pady=(0, 4))
        self.var_workers_thumb = tk.IntVar(value=6)
        ttk.Spinbox(g5, from_=1, to=16, increment=1, width=8,
                    textvariable=self.var_workers_thumb).grid(
            row=2, column=1, sticky="w", pady=(0, 4), padx=(0, 10))
        ttk.Label(g5, text="界面后台线程").grid(row=3, column=0, sticky="w", padx=10,
                                                pady=(0, 4))
        self.var_workers_ui = tk.IntVar(value=8)
        ttk.Spinbox(g5, from_=2, to=32, increment=1, width=8,
                    textvariable=self.var_workers_ui).grid(
            row=3, column=1, sticky="w", pady=(0, 4), padx=(0, 10))
        ttk.Label(g5, text="默认值对多数网络环境已经合适。**调大「界面后台线程」要小心**"
                           "（它的每个任务都可能解码图片）；这一项改了要重启程序生效。",
                  style="Hint.TLabel", wraplength=700, justify="left").grid(
            row=4, column=0, columnspan=2, sticky="w", padx=10, pady=(0, 10))

        # ---- 删除低分壁纸（2026-12-10；2026-12-14 改成自定阈值 + 永久删除）
        # 打分窗里打低分的那张会当场被丢掉（走回收站），但**历史**攒下来的低分图
        # 还在盘上，所以这里给一把扫帚。阈值让用户自己填——清旧账时想一次清到
        # 4 分是常见需求，写死 2 分只会逼着人反复点。
        # **不做成自动执行**：删文件这种事得用户自己点，而且这条路不进回收站。
        ttk.Label(g5, text="低分壁纸").grid(row=5, column=0, sticky="w", padx=10,
                                            pady=(0, 8))
        low_box = ttk.Frame(g5, style="TFrame")
        low_box.grid(row=5, column=1, sticky="w", pady=(0, 8))
        ttk.Label(low_box, text="评分 ≤").pack(side="left")
        self.var_low_score = tk.DoubleVar(value=LOW_SCORE_MAX)
        spin = ttk.Spinbox(low_box, from_=0, to=10, increment=0.5, width=5,
                           textvariable=self.var_low_score,
                           command=self._refresh_low_count)
        spin.pack(side="left", padx=4)
        # 键盘输入不会触发 Spinbox 的 command，补一个按键回调。
        # 计数只是遍历内存里的评分明细（最多几百条），察觉不到开销。
        spin.bind("<KeyRelease>", lambda _e: self._refresh_low_count())
        ttk.Label(low_box, text="分").pack(side="left")
        ttk.Button(low_box, text="永久删除这些壁纸",
                   command=self._purge_low_scores).pack(side="left", padx=(10, 0))
        self.lbl_low = ttk.Label(low_box, text="", style="Hint.TLabel")
        self.lbl_low.pack(side="left", padx=10)
        ttk.Label(g5, text="把评分 ≤ 上面这个分数的壁纸从磁盘上永久删除"
                           "（不进回收站，无法恢复），并从历史记录里移除。"
                           "打分记录会保留，正在桌面上的那张会跳过。",
                  style="Hint.TLabel", wraplength=700, justify="left").grid(
            row=6, column=0, columnspan=2, sticky="w", padx=10, pady=(0, 10))

        ttk.Label(g5, text="配置文件").grid(row=1, column=0, sticky="w", padx=10, pady=(0, 8))
        path_box = ttk.Frame(g5, style="TFrame")
        path_box.grid(row=1, column=1, sticky="ew", pady=(0, 8))
        lbl = ttk.Label(path_box, text=str(CONFIG_PATH), style="Muted.TLabel")
        lbl.pack(side="left")
        ttk.Button(path_box, text="打开所在文件夹",
                   command=lambda: open_in_explorer(CONFIG_PATH)).pack(side="left", padx=10)

        # ---------------------------------------------------- 底部按钮
        bar = ttk.Frame(holder, style="TFrame")
        bar.grid(row=6, column=0, sticky="ew", padx=14, pady=16)
        ttk.Button(bar, text="保存设置", style="Accent.TButton",
                   command=self.save_to_config).pack(side="left")
        ttk.Button(bar, text="恢复默认", command=self._reset).pack(side="left", padx=8)
        self.lbl_saved = ttk.Label(bar, text="", style="Muted.TLabel")
        self.lbl_saved.pack(side="left", padx=10)

        self._refresh_cache_label()
        # 本页的灰色提示文字折行宽度跟随窗口宽度；偏好面板自己管自己的。
        bind_dynamic_wrap(
            canvas, iter_wrapped_hints(holder, exclude=self.prefs_panel),
            padding=56, min_width=280)

    # ================================================================= 数据
    def load_from_config(self) -> None:
        cfg = self.cfg
        self.var_save_dir.set(str(cfg.save_dir))

        naming = cfg.get("naming") or "keyword_res_id"
        self.var_naming.set(NAMING_MODES.get(naming, NAMING_MODES["keyword_res_id"]))

        self.var_keyword.set(cfg.get("default_keyword") or "")
        self._refresh_keyword_hint()

        ratio = cfg.get("ratio")
        self.ratio_picker.set_ratio(RATIO_AUTO if ratio is None else ratio)
        self.res_picker.set_orientation(self.ratio_picker.orientation())

        res = str(cfg.get("resolution") or "auto")
        self.res_picker.set_resolution(
            str(cfg.get("resolution_mode") or "atleast"), res)

        sorting = (cfg.get("sorting") or "favorites")
        self.var_sorting.set(_label_of(
            {k: v[0] for k, v in SORTING_CHOICES.items()}, sorting, "收藏数"))

        self.var_category.set(_label_of(CATEGORY_CHOICES, cfg.get("category") or "111", "全部"))

        self.var_color.set(cfg.get("color") or "")
        self.var_fill.set(FILL_MODE_LABELS.get(cfg.get("fill_mode") or "fill",
                                               FILL_MODE_LABELS["fill"]))
        self.var_theme.set(THEME_MODES.get(cfg.get("theme") or "auto",
                                           THEME_MODES["auto"]))
        self.var_thumb_size.set(THUMB_SIZE_LABELS.get(
            str(cfg.get("thumb_size") or "medium"), "中"))
        self.var_nsfw.set(bool(cfg.get("nsfw")))
        self.var_offline_fallback.set(bool(cfg.get("offline_fallback")))
        self.var_apikey.set(cfg.get("api_key") or "")
        # 走 as_int：配置里的值可能是手改坏的（比如 "200MB"），
        # 这里直接 int() 的话抛在 App 初始化路径上，程序直接起不来
        self.var_cache_mb.set(as_int(cfg.get("thumb_cache_mb") or 200, 200))
        self.var_workers_thumb.set(as_int(cfg.get("workers_thumb") or 6, 6))
        self.var_workers_ui.set(as_int(cfg.get("workers_ui") or 8, 8))

        mode = cfg.get("proxy_mode") or "auto"
        self.var_proxy_mode.set({"auto": "自动跟随系统代理", "off": "不使用代理",
                                 "manual": "手动指定"}.get(mode, "自动跟随系统代理"))
        self.var_proxy_url.set(cfg.get("proxy_url") or "")
        self._sync_proxy_state()

    def save_to_config(self) -> None:
        cfg = self.cfg
        old_dir = Path(cfg.save_dir)
        save_dir = Path(self.var_save_dir.get().strip() or str(cfg.save_dir))
        try:
            save_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("目录不可用",
                                 f"无法创建或写入这个目录：\n{save_dir}\n\n{exc}", parent=self)
            return

        resolution = self.res_picker.get_value()
        resolution_mode = self.res_picker.get_mode()

        color = self.var_color.get().strip().lstrip("#")
        if color and not _is_hex(color):
            messagebox.showerror("颜色格式不对", "颜色筛选请填 16 进制色值，例如 0066cc。",
                                 parent=self)
            return

        if self.var_nsfw.get() and not self.var_apikey.get().strip():
            if not messagebox.askokcancel(
                "缺少 API Key",
                "开启 NSFW 内容必须提供 wallhaven API Key，否则请求会被拒绝。\n\n"
                "确定要保存吗？（保存后请尽快补上 Key）",
                parent=self,
            ):
                return

        # 缓存上限：`ttk.Spinbox` **不拦键盘输入**，空串 / "abc" / "200MB" 都会让
        # `IntVar.get()` 抛 `TclError`。而这个值是在 `cfg.update(...)` 的
        # **参数求值阶段**读的——异常一抛，后面的 `cfg.save()` 根本不执行：
        # 用户点了「保存设置」，既没有「已保存 ✓」也没有任何提示，同一屏里改的
        # 其它设置一起丢。原来的 `or 200` 兜不住，因为 `.get()` 先炸。
        try:
            cache_raw: Any = self.var_cache_mb.get()
        except tk.TclError:
            cache_raw = None
        cache_mb = as_int(cache_raw, 200)

        new_keyword = self.var_keyword.get().strip()

        # 偏好参数先校验：不合法就在这里停下，不要把其它设置写一半再弹错。
        # （开关本身不在这里，它在面板里点一下就已经落盘了。）
        if not self.prefs_panel.save_to_config():
            return

        cfg.update(
            save_dir=str(save_dir),
            naming=NAMING_LABEL_TO_KEY.get(self.var_naming.get(), "keyword_res_id"),
            default_keyword=new_keyword,
            resolution=resolution,
            resolution_mode=resolution_mode,
            ratio=self.ratio_picker.get_ratio(),
            sorting=SORTING_CHOICES.get(self.var_sorting.get(), ("favorites", "desc"))[0],
            order=SORTING_CHOICES.get(self.var_sorting.get(), ("favorites", "desc"))[1],
            category=CATEGORY_CHOICES.get(self.var_category.get(), "111"),
            color=color,
            fill_mode=FILL_LABEL_TO_KEY.get(self.var_fill.get(), "fill"),
            theme=THEME_LABEL_TO_KEY.get(self.var_theme.get(), "auto"),
            thumb_size=THUMB_SIZE_CHOICES.get(self.var_thumb_size.get(), "medium"),
            nsfw=bool(self.var_nsfw.get()),
            offline_fallback=bool(self.var_offline_fallback.get()),
            api_key=self.var_apikey.get().strip(),
            thumb_cache_mb=cache_mb,
            workers_thumb=as_int(self._safe_var(self.var_workers_thumb), 6),
            workers_ui=as_int(self._safe_var(self.var_workers_ui), 8),
            proxy_mode={"自动跟随系统代理": "auto", "不使用代理": "off",
                        "手动指定": "manual"}.get(self.var_proxy_mode.get(), "auto"),
            proxy_url=self.var_proxy_url.get().strip(),
        )
        cfg.save()
        # 把夹紧/纠错后的值回写到控件上：用户输入了 "abc" 时能立刻看见它变成了
        # 200，而不是以为自己的输入被接受了。
        try:
            self.var_cache_mb.set(cache_mb)
        except tk.TclError:
            pass

        # 把「默认关键词」同步给搜索页的输入框。要不要覆盖由搜索页自己判断：
        # 只有在框里是空的、或还停在上一版默认值上时才写进去，
        # 用户手敲的别的关键词不会被冲掉。
        search_tab = getattr(self.app, "search_tab", None)
        if search_tab is not None:
            try:
                search_tab.set_default_keyword(new_keyword)
            except Exception as exc:  # noqa: BLE001
                log.warning("同步默认关键词到搜索页失败：%s", exc)
            try:
                search_tab.set_thumb_size(str(cfg.get("thumb_size") or "medium"))
            except Exception as exc:  # noqa: BLE001
                log.warning("同步缩略图大小到搜索页失败：%s", exc)

        # 清缓存会 glob 整个缓存目录并逐文件 stat——缓存攒到几百 MB 时是实打实的
        # 一次卡顿（历史第 6 条就是为这个把同一调用挪进工作线程的，这里当初漏了）。
        # `evict_err` 的处理器注册在搜索页、`cache_evicted` 在本页，事件总线是全局的。
        self.app.ui.run_bg(lambda: evict_cache(cfg.get("thumb_cache_mb")),
                           on_ok="cache_evicted", on_error="evict_err")
        self._refresh_cache_label()      # 先按当前值刷一次，清理完由回调再刷
        # 偏好面板上的参数框要跟着回显（保存时可能被夹紧了）
        self.prefs_panel.refresh()
        self.lbl_saved.configure(text="已保存 ✓")
        # 2.5 秒后把"已保存 ✓"清掉。先取消上一次的：连点两次保存时不会两个定时器
        # 叠着，关窗时也能干净地取消（见 cancel_pending_timers）。
        self.cancel_pending_timers()
        self._saved_job = self.after(
            2500, lambda: self.lbl_saved.configure(text=""))
        self.app.set_status("设置已保存", "ok")
        log.info("设置已保存：%s", {k: v for k, v in cfg.as_dict().items() if k != "api_key"})

        # 保存目录变了就把已经下载的壁纸一起搬过去，别让历史记录里的路径全失效
        if save_dir.resolve() != old_dir.resolve():
            self._start_migration(old_dir, save_dir)

    # ================================================================= 目录迁移
    def _start_migration(self, old_dir: Path, new_dir: Path) -> None:
        records = self.app.store.all()
        pending = [r for r in records
                   if Path(str(r.get("path") or "")).is_file()]
        if not pending:
            self.app.set_status(f"保存目录已改到 {new_dir}（没有需要迁移的文件）", "ok")
            return

        def _job() -> dict:
            return migrate_wallpapers(
                old_dir, new_dir, self.app.store,
                on_progress=lambda text: self.ui.post("stage", text),
                on_count=lambda done, total: self.ui.post("migrate_progress",
                                                          done, total),
            )

        self.app.set_status(f"保存目录已改，正在迁移 {len(pending)} 个已下载文件 …")
        self.app.set_progress(0.1)
        self.ui.run_bg(_job, on_ok="migrate_ok", on_error="migrate_err")

    def _on_migrate_done(self, stats: dict) -> None:
        self.app.set_progress(None)
        moved = int(stats.get("moved") or 0)
        already = int(stats.get("already") or 0)
        renamed = int(stats.get("renamed") or 0)
        missing = int(stats.get("missing") or 0)
        outside = int(stats.get("outside") or 0)
        failed = int(stats.get("failed") or 0)
        errors = stats.get("errors") or []

        done = moved + already
        bits = []
        if moved:
            bits.append(f"迁移 {moved} 个")
        if already:
            bits.append(f"{already} 个目标已有相同文件（源文件保留）")
        if renamed:
            bits.append(f"{renamed} 个重命名")
        if missing:
            bits.append(f"{missing} 个源文件已丢失")
        if outside:
            bits.append(f"{outside} 个不在旧目录、未处理")
        if failed:
            bits.append(f"{failed} 个失败")
        summary = "；".join(bits) or "没有需要迁移的文件"

        self.app.set_status(f"目录迁移完成：{summary}", "warn" if failed else "ok")
        self.app.refresh_history()
        log.info("目录迁移：%s", summary)

        # 「源文件已丢失」是迁移之前就存在的情况，不值得每次都弹窗打断，
        # 状态栏里说一句就够了；只有真的出错、或有文件没被搬走才弹窗。
        if failed or outside:
            detail = summary
            if errors:
                detail += "\n\n失败明细（前 5 条）：\n" + "\n".join(errors[:5])
            if outside:
                detail += "\n\n不在旧目录里的文件没有搬动——那些是你自己挪过位置的，" \
                          "程序不会擅自替你搬。"
            messagebox.showwarning("目录迁移完成，但有需要留意的地方", detail, parent=self)
        elif done:
            self.app.set_status(f"已迁移 {done} 个文件到新目录", "ok")

    def _on_migrate_progress(self, done: int, total: int) -> None:
        """迁移进度（#24）：把 done/total 喂给状态栏的进度条。"""
        try:
            self.app.set_progress(done / total if total > 0 else None)
        except Exception as exc:      # noqa: BLE001 - 进度只是装饰
            log.debug("更新迁移进度失败：%s", exc)

    def _on_migrate_err(self, exc: Exception) -> None:
        self.app.set_progress(None)
        log.error("目录迁移失败：%s", exc)
        self.app.set_status("目录迁移失败，详见日志", "error")
        messagebox.showerror(
            "目录迁移失败",
            f"{exc}\n\n保存目录已经改了，但旧文件还留在原处。\n"
            "历史记录里对应的文件会显示为「已丢失」，可以逐个「重新下载」。",
            parent=self,
        )

    def _reset(self) -> None:
        if not messagebox.askyesno("恢复默认", "把所有设置恢复成默认值？（不会删除已下载的壁纸）",
                                   parent=self):
            return
        self.cfg.reset()
        self.cfg.save()
        self.load_from_config()
        # 偏好面板上不少控件不读 var_*，得单独刷一次
        self.prefs_panel.refresh()
        self.lbl_saved.configure(text="已恢复默认 ✓")
        self.app.set_status("设置已恢复默认", "ok")

    # ================================================================= 交互
    def _safe_var(self, var: tk.Variable) -> Any:
        """读一个 Spinbox / IntVar 的值，读不出来回 None。

        `ttk.Spinbox` **不拦键盘输入**：空串 / "abc" 都会让 `IntVar.get()` 抛
        `TclError`。而这个值是在 `cfg.update(...)` 的**参数求值阶段**读的——
        异常一抛，后面的 `cfg.save()` 根本不执行（同一个坑在缓存上限那里踩过）。
        """
        try:
            return var.get()
        except tk.TclError:
            return None

    def _refresh_keyword_hint(self) -> None:
        """更新「默认关键词」下方的提示，把自动维护区里的词展示出来。"""
        try:
            learned = split_keywords(self.cfg.get("learned_keywords"))
        except Exception:      # noqa: BLE001
            learned = []
        base = ("可填多个，用逗号隔开（如 cyberpunk, anime, space）。"
                "「随机换一张」每次从里面随机取一个，搜索页关键词框留空时也这样。\n"
                "整个留空时回落到内置分类（nature、cyberpunk…）。"
                "注意 wallhaven 只认英文关键词。")
        if learned:
            base += ("\n偏好自动补充的关键词（生效时会和上面的词一起参与抽取）："
                     + "、".join(learned))
        else:
            base += "\n偏好自动补充的关键词：暂无（可在「偏好学习」里开启自动维护）"
        try:
            self.lbl_keyword_hint.configure(text=base)
        except tk.TclError:
            pass

    def refresh_keywords_from_config(self) -> None:
        """自动维护改了配置后，把输入框和提示同步过来（不碰其它设置项）。"""
        try:
            self.var_keyword.set(self.cfg.get("default_keyword") or "")
        except tk.TclError:
            pass
        self._refresh_keyword_hint()

    def _add_keyword(self, word: str) -> None:
        """把候选词追加进「默认关键词」输入框（N17）。

        **追加而不是覆盖**：`default_keyword` 支持逗号分隔的多个词，
        「随机换一张」每次从里面随机挑一个。连点几个就是"我想要这几类"。
        已经有这个词就跳过，免得点两下变成 `nature, nature`。

        拆分走 `service.split_keywords`（中英文逗号、顿号、分号、换行都认），
        别在这里手写 `.replace("，", ",").split(",")` —— 那样用户用顿号分隔的词
        会被当成一个整词，追加之后变成两个词粘在一起。
        """
        items = split_keywords(self.var_keyword.get())
        if word.lower() in {x.lower() for x in items}:
            self.app.set_status(f"「{word}」已经在列表里了")
            return
        items.append(word)
        self.var_keyword.set(", ".join(items))

    def _optimize_keywords(self) -> None:
        """按学到的偏好给关键词做一次体检：去低分、留高分、补新词（2026-12-10）。

        只**填进输入框**，不落盘——用户要自己看过、点「保存设置」才生效。
        直接改配置的后果是"我什么都没点，词全变了"，比不做还糟。
        """
        try:
            from ..prefs import suggest_keywords
            pool = split_keywords(self.var_keyword.get())
            try:
                records = self.app.store.all()
            except Exception:      # noqa: BLE001 - 读不到图库就退回只按统计
                records = None
            info = suggest_keywords(
                pool, self.cfg, records=records,
                limit=as_int(self.cfg.get("pref_keyword_pool_max"), 24),
                max_add=as_int(self.cfg.get("pref_auto_keyword_add"), 2))
        except Exception as exc:      # noqa: BLE001 - 这是建议，失败不影响别的
            log.warning("生成关键词建议失败：%s", exc)
            self.app.set_status(f"生成关键词建议失败：{exc}", "warn")
            return

        keep, drop, add = info["keep"], info["drop"], info["add"]
        if not drop and not add:
            # 两种原因都会走到这里：①列表已经是最优的；②评分太少，判断不了。
            # 措辞要同时站得住——别一口咬定"数据不够"，那会让已经调好的用户
            # 以为按钮坏了（自检时就撞到过这个）。
            if not keep:
                self.app.set_status("关键词是空的，先填几个再来优化", "muted")
            else:
                self.app.set_status(
                    f"按现有评分看，这 {len(keep)} 个关键词都不需要调整", "muted")
            return

        self.var_keyword.set(", ".join(info["keywords"]))
        parts = [f"保留 {len(keep)} 个"]
        if drop:
            parts.append(f"淘汰 {len(drop)} 个（{'、'.join(drop[:4])}"
                         + ("…" if len(drop) > 4 else "") + "）")
        if add:
            parts.append(f"新增 {len(add)} 个（{'、'.join(add[:4])}"
                         + ("…" if len(add) > 4 else "") + "）")
        text = "关键词已更新：" + "，".join(parts) + "。**记得点「保存设置」**。"
        log.info("关键词建议：保留 %s / 淘汰 %s / 新增 %s", keep, drop, add)
        self.app.set_status(text, "ok")
        self.lbl_saved.configure(text=text)

    def _low_threshold(self) -> float:
        """输入框里的分数。脏值（空、字母、超范围）一律退回 `LOW_SCORE_MAX`。

        夹到 0–10 是因为打分窗的分值域就是 0–10；填 99 等于"全删"，
        那种手滑不该被安静地执行。
        """
        try:
            value = float(self.var_low_score.get())
        except (tk.TclError, TypeError, ValueError):
            return float(LOW_SCORE_MAX)
        return min(10.0, max(0.0, value))

    def _refresh_low_count(self) -> None:
        """在按钮旁边显示"当前阈值下有多少张**真正可删除**"。

        用 `count_purge_candidates()` 而不是直接数评分明细：评分明细在批量删除后
        会保留，直接数会把已经删掉文件、撤掉记录的旧 id 也算进去，数字永远不降。
        失败就留空——这只是个提示。
        """
        try:
            from ..service import count_purge_candidates
            info = count_purge_candidates(self.cfg, self._low_threshold())
            n = int(info.get("deletable") or 0)
            skipped = int(info.get("skipped_current") or 0)
            missing = int(info.get("missing") or 0)
            outside = int(info.get("outside") or 0)
            if n:
                text = f"待删除 {n} 张"
                extra = []
                if skipped:
                    extra.append(f"跳过 {skipped} 张")
                if missing:
                    extra.append(f"{missing} 张已不在本地")
                if outside:
                    extra.append(f"{outside} 张不在保存目录")
                if extra:
                    text += "（" + "，".join(extra) + "）"
            elif skipped:
                text = f"没有可删除的壁纸（{skipped} 张正在桌面上）"
            elif missing:
                text = f"没有可删除的壁纸（{missing} 张已不在本地）"
            elif outside:
                text = f"没有可删除的壁纸（{outside} 张不在保存目录）"
            else:
                text = "没有符合条件的壁纸"
            self.lbl_low.configure(text=text)
        except Exception as exc:      # noqa: BLE001 - 提示数字，出错不该打扰用户
            log.debug("统计低分壁纸失败：%s", exc)
            try:
                self.lbl_low.configure(text="")
            except tk.TclError:
                pass

    def _purge_low_scores(self) -> None:
        """把评分 ≤ 输入框阈值的壁纸**永久删除**（2026-12-14）。

        三步：先数（**不删任何东西**）、再问、最后在后台删。
        "先数"很关键：没有符合条件的图时不该弹一个"要不要删 0 张"的框。

        删除是 `unlink()`，不进回收站——所以确认框必须把"无法恢复"说清楚，
        并说明打分记录会保留（用户要的是清文件，不是清历史）。
        """
        threshold = self._low_threshold()
        try:
            from ..service import count_purge_candidates
            info = count_purge_candidates(self.cfg, threshold)
        except Exception as exc:      # noqa: BLE001
            log.warning("统计低分壁纸失败：%s", exc)
            self.app.set_status(f"统计低分壁纸失败：{exc}", "warn")
            return

        n = int(info.get("deletable") or 0)
        skipped = int(info.get("skipped_current") or 0)
        missing = int(info.get("missing") or 0)
        outside = int(info.get("outside") or 0)
        if n <= 0:
            self._refresh_low_count()
            self.app.set_status(f"没有可删除的、评分 ≤ {threshold:g} 的壁纸", "muted")
            return

        detail = [f"符合条件、待删除的壁纸有 {n} 张（评分 ≤ {threshold:g}）。"]
        extras = []
        if skipped:
            extras.append(f"{skipped} 张正在桌面上会跳过")
        if missing:
            extras.append(f"{missing} 张文件已不在")
        if outside:
            extras.append(f"{outside} 张不在保存目录里会跳过")
        if extras:
            detail.append("另外：" + "，".join(extras) + "。")
        if not messagebox.askokcancel(
            "永久删除低分壁纸",
            "\n\n".join(detail) + "\n\n"
            "它们会被从磁盘上永久删除，不进回收站，无法恢复；\n"
            "同时从历史记录里移除。打分记录会保留。\n\n"
            "确定要继续吗？",
            parent=self, icon="warning",
        ):
            return

        from ..service import purge_low_rated

        self.lbl_low.configure(text="正在删除…")
        self.ui.run_bg(
            lambda: purge_low_rated(
                self.cfg, threshold=threshold, permanent=True,
                on_progress=lambda text: self.ui.post("stage", text)),
            on_ok="purge_low_ok", on_error="purge_low_err",
        )

    def _on_purge_low_ok(self, stats: dict) -> None:
        stats = stats or {}
        deleted = int(stats.get("deleted") or 0)
        missing = int(stats.get("missing") or 0)
        skipped = int(stats.get("skipped_current") or 0)
        failed = int(stats.get("failed") or 0)
        verb = "已永久删除" if stats.get("permanent") else "已清理"
        parts = [f"{verb} {deleted} 张"]
        if skipped:
            parts.append(f"跳过 {skipped} 张（正在桌面上）")
        if missing:
            parts.append(f"{missing} 张文件已不在")
        if failed:
            parts.append(f"{failed} 张失败（详见日志）")
        text = "低分壁纸" + "，".join(parts)
        # 收据放状态栏，按钮旁边那行留给"当前阈值下还剩多少张"
        self.app.set_status(text, "ok" if not failed else "warn")
        self._refresh_low_count()
        # 历史页整表重建：删掉的是中间若干行，增量删反而更麻烦
        try:
            self.app.refresh_history()
        except Exception as exc:      # noqa: BLE001
            log.warning("刷新历史记录失败：%s", exc)

    def _on_purge_low_err(self, exc: Exception) -> None:
        log.warning("清理低分壁纸失败：%s", exc)
        self.lbl_low.configure(text="删除失败")
        self.app.set_status(f"删除低分壁纸失败：{exc}", "warn")

    def _pick_dir(self) -> None:
        current = self.var_save_dir.get().strip()
        chosen = filedialog.askdirectory(
            title="选择壁纸保存目录",
            initialdir=current if Path(current).is_dir() else str(Path.home()),
            parent=self,
        )
        if chosen:
            self.var_save_dir.set(chosen)

    def _open_save_dir(self) -> None:
        folder = Path(self.var_save_dir.get().strip() or ".")
        try:
            folder.mkdir(parents=True, exist_ok=True)
            open_in_explorer(folder)
        except OSError as exc:
            self.app.report_error(WallpaperError(f"打开目录失败：{exc}"))

    def _on_filter_changed(self) -> None:
        self.res_picker.set_orientation(self.ratio_picker.orientation())

    def _sync_proxy_state(self) -> None:
        manual = self.var_proxy_mode.get() == "手动指定"
        self.ent_proxy.configure(state="normal" if manual else "disabled")
        auto = system_proxy()
        if self.var_proxy_mode.get() == "自动跟随系统代理":
            self.lbl_proxy_info.configure(
                text=(f"检测到系统代理：{auto}（来自 Windows 设置，Clash 等软件开「系统代理」就写在这里）"
                      if auto else
                      "当前系统没有配置代理。若访问 wallhaven 失败，请检查 Clash 是否开启了「系统代理」，"
                      "或改用手动指定。"))
        elif self.var_proxy_mode.get() == "不使用代理":
            self.lbl_proxy_info.configure(text="直连 wallhaven。国内网络通常无法直连，可能一直超时。")
        else:
            self.lbl_proxy_info.configure(text="手动填写形如 http://127.0.0.1:7890 的地址。")

    def _test_connection(self) -> None:
        # 先落盘再测，保证用的是界面上当前的设置
        self.save_to_config()
        self.lbl_proxy_info.configure(text="正在测试…")
        # 处理器在 _build 里注册过一次了（见那里的注释），这里只投任务
        self.app.ui.run_bg(self._test_job,
                           on_ok="settings_test_ok", on_error="settings_test_err")

    def _test_job(self) -> str:
        """在工作线程里跑，**不能碰任何控件**。"""
        client = self.app.client
        proxies = resolve_proxies(self.cfg)
        result = client.search(keyword="nature", page=1)
        total = (result.get("meta") or {}).get("total")
        return f"连接正常：{total} 条结果，代理={proxies or '直连'}"

    def _on_test_ok(self, text: str) -> None:
        self.lbl_proxy_info.configure(text=text)

    def _on_test_err(self, exc: Exception) -> None:
        msg = exc.message if isinstance(exc, WallpaperError) else str(exc)
        self.lbl_proxy_info.configure(text=f"连接失败：{msg}")

    def _on_cache_evicted(self, _freed: Any = None) -> None:
        """后台清理缓存跑完了，回来刷一下「已用 X MB」。

        清理是丢给工作线程的（见 `save_to_config`），所以标签必须等它回来再刷，
        否则显示的永远是清理前的大小。
        """
        self._refresh_cache_label()

    def _clear_cache(self) -> None:
        clear_cache()
        self._refresh_cache_label()
        self.app.set_status("缩略图缓存已清空", "ok")

    def _refresh_cache_label(self) -> None:
        try:
            self.lbl_cache.configure(text=f"当前占用 {cache_size_mb():.1f} MB")
        except tk.TclError:
            pass


def _label_of(mapping: dict[str, Any], value: Any, fallback: str) -> str:
    for label, val in mapping.items():
        if val == value:
            return label
    return fallback


def _is_hex(text: str) -> bool:
    if len(text) not in (3, 6):
        return False
    try:
        int(text, 16)
        return True
    except ValueError:
        return False
