"""搜索页：筛选栏 + 缩略图网格 + 右侧大图预览。

预览面板的实现搬到了 `preview_pane.py`（它有自己的状态机：延迟触发 → 可中断下载
→ 解码 → LRU 缓存）。这里只负责"选中了哪一张"和"下载要用的关键词/配置"。
"""
from __future__ import annotations

import random
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor, as_completed
from tkinter import messagebox, ttk
from typing import Any

from ..api import WallpaperError
from ..config import (
    CATEGORY_CHOICES,
    QUICK_TAGS,
    RATIO_AUTO,
    RATIO_PORTRAIT,
    SORTING_CHOICES,
    ratio_orientation,
)
from ..images import evict_cache, fetch_thumbs
from ..logsetup import get_logger
from ..naming import primary_keyword
from ..prefs import FAVORITE_SCORE, apply_rating
from ..service import (
    download_wallpaper_with_detail,
    random_wallpaper,
    rollback_wallpaper,
    split_keywords,
)
from ..wallpaper_history import get_history
from ..winwall import describe_displays, resolve_ratio_value, target_resolution_text
from .filter_widgets import RatioPicker, ResolutionPicker
from .preview_pane import PreviewPane
from .rating import parse_quick_scores
from .widgets import LOCAL_SORTS, ThumbGrid, _caption_text, render_thumb

log = get_logger("ui.search")

# 缩略图缓存清理的最小间隔（秒）。每翻一页都扫一遍缓存目录纯属浪费，
# 而且这个清理丢在工作线程里做，跟界面无关，一分钟一次足够了。
EVICT_MIN_INTERVAL = 60.0


def _label_of(mapping: dict[str, Any], value: Any, fallback: str) -> str:
    """按"值"反查"显示文案"。查不到就用 fallback。"""
    for label, val in mapping.items():
        if val == value:
            return label
    return fallback


class SearchTab(ttk.Frame):
    def __init__(self, master: tk.Misc, app: Any) -> None:
        super().__init__(master, style="TFrame")
        self.app = app
        self.pal = app.pal
        self.cfg = app.cfg
        self.store = app.store
        self.ui = app.ui

        self._page = 0
        self._last_page = 1
        self._keyword = ""
        self._seed: str | None = None
        self._inflight_pages = 0
        # **本次搜索**用的筛选条件，在 `do_search(reset=True)` 那一刻定下来。
        # 翻页预取必须复用它，不能现读控件——否则用户改了下拉框、或者只是在
        # 关键词框里敲了新词还没按搜索，下一页就会按新条件去请求（还带着上一次
        # 的 seed），结果被追加进旧列表里，界面上完全看不出哪里不对。
        self._filters: dict[str, Any] = {}
        self._token = 0
        self._selected: dict | None = None
        self._sash_set = False
        self._busy = False
        # 设置页里的「默认关键词」原串（可能是逗号分隔的多个），用于同步判断
        self._default_keyword = (self.cfg.get("default_keyword") or "").strip()
        # 由程序自己写进关键词框的值。用户手敲的内容不在这个集合里，
        # 同步默认关键词时只覆盖「空」或「程序填的」，不冲掉用户输入。
        self._program_keywords: set[str] = set()
        # 上次清理缩略图缓存的时间戳（time.monotonic），用来做节流
        self._last_evict = 0.0
        # 格子被回收后重建、但手上没有缩略图时，攒一小会儿再一起补。
        # 一屏可能同时重建十几个格子，一个一个去起后台任务太浪费。
        self._photo_queue: dict[str, dict] = {}
        self._photo_job: str | None = None
        # 本次会话里已经用右键菜单标记过的图（id → 分数）。同一个不重复记。
        self._quick_rated: dict[str, float] = {}
        # 右键菜单当前作用在哪张图上（菜单是复用的一个实例）
        self._menu_item: dict | None = None
        # 批量「仅下载」（#21）：跑起来之后再点一次就是"停止"
        self._batch_busy = False
        self._batch_stop = False

        self._build()
        self._wire_events()
        # 关键词框默认留空，统一由这里按「默认关键词」填一个可直接搜索的单值
        self.set_default_keyword(self._default_keyword)
        # 上次用的筛选条件**在默认关键词之后**读（N15）：有存过的关键词时它该赢，
        # 因为那是"我上次实际在搜什么"，比设置页的默认值更贴近意图。
        self.restore_filters()
        # 把「只看未下载」「本地排序」落到网格上（此刻网格还是空的，只是把状态同步好）
        self._apply_search_filters()
        # 回退栈里没东西时把「换回上一张」置灰（跨会话保留，所以启动时就要判一次）
        self._sync_rollback_button()

    # ------------------------------------------------------------- 两个外部依赖
    @property
    def client(self) -> Any:
        """搜索用的客户端。**每次从 app 上取**，别在 `__init__` 里存一份。

        存一份的话，测试里 `use_fakes(app, client=...)` 换掉的只是 `app.client`，
        页面手里那份还是真客户端——测试就会真去连网，"离线可跑"就成了假的。
        """
        return self.app.client

    @property
    def downloader(self) -> Any:
        """下载器。同上，必须每次从 `app` 上取。"""
        return self.app.downloader

    # ================================================================= 构建
    def _build(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        self._build_filter_bar()
        body = ttk.PanedWindow(self, orient="horizontal")
        body.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 6))
        self.body = body
        body.bind("<Configure>", self._on_body_configure)

        grid_wrap = ttk.Frame(body, style="TFrame")
        self.grid_view = ThumbGrid(
            grid_wrap, self.pal,
            on_select=self.select_item,
            on_open=self.set_as_wallpaper,
            on_need_more=self._maybe_load_next_page,
            # 格子会被回收，滚回来重建时可能手上没有那张缩略图了
            # （PhotoImage 有 LRU 上限）→ 让它回来找我们要一张。
            on_need_photo=self._ensure_photo,
            # 右键 = 快速标一下喜好（不弹窗、不下载）
            on_context=self._show_thumb_menu,
            thumb_size=str(self.cfg.get("thumb_size") or "medium"),
        )
        self.grid_view.pack(fill="both", expand=True)
        body.add(grid_wrap, weight=4)

        # 缩略图右键菜单。**只建一个、复用**：每次右键都新建 Menu 会漏 Tk 对象。
        self.menu_thumb = tk.Menu(self, tearoff=0)
        self.menu_thumb.add_command(
            label="♥ 喜欢", command=lambda: self._quick_rate(self._menu_item, "like"))
        self.menu_thumb.add_command(
            label="★ 特别喜欢",
            command=lambda: self._quick_rate(self._menu_item, "favorite"))
        self.menu_thumb.add_command(
            label="✓ 不喜欢",
            command=lambda: self._quick_rate(self._menu_item, "dislike"))
        self.menu_thumb.add_separator()
        self.menu_thumb.add_command(
            label="设为壁纸", command=lambda: self.set_as_wallpaper(self._menu_item))
        self.menu_thumb.add_command(
            label="仅下载", command=lambda: self.download_only(self._menu_item))

        # 快捷标签的位置跟着画布尺寸走。**绑定只能做一次**：`show_welcome()`
        # 会被重复调用，绑在那里等于每调一次多挂一个处理器（`add="+"`），
        # resize 时同一件事做 N 遍。
        self.grid_view.canvas.bind("<Configure>", self._place_quicktags, add="+")

        self.preview = PreviewPane(
            body, self.app,
            on_apply=lambda: self.set_as_wallpaper(self._selected),
            on_download=lambda: self.download_only(self._selected),
            on_rate=lambda kind: self._quick_rate(self._selected, kind),
        )
        body.add(self.preview, weight=1)

        self.show_welcome()

    def _build_filter_bar(self) -> None:
        box = ttk.Labelframe(self, text=" 搜索条件 ")
        box.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 6))
        box.columnconfigure(0, weight=1)

        row = ttk.Frame(box, style="TFrame")
        row.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 2))

        pad = {"padx": (0, 6)}

        ttk.Label(row, text="关键词").grid(row=0, column=0, **pad)
        self.var_keyword = tk.StringVar()
        self.ent_keyword = ttk.Entry(row, textvariable=self.var_keyword, width=22)
        self.ent_keyword.grid(row=0, column=1, padx=(0, 14))

        ttk.Label(row, text="分类").grid(row=0, column=2, **pad)
        self.var_category = tk.StringVar(value="全部")
        ttk.Combobox(row, textvariable=self.var_category, state="readonly", width=8,
                     values=list(CATEGORY_CHOICES)).grid(row=0, column=3, padx=(0, 14))

        ttk.Label(row, text="排序").grid(row=0, column=4, **pad)
        self.var_sorting = tk.StringVar(value="收藏数")
        ttk.Combobox(row, textvariable=self.var_sorting, state="readonly", width=10,
                     values=list(SORTING_CHOICES)).grid(row=0, column=5, padx=(0, 14))

        self.btn_search = ttk.Button(row, text="搜索", style="Accent.TButton",
                                     command=lambda: self.do_search(reset=True))
        self.btn_search.grid(row=0, column=6, padx=(0, 8))

        self.btn_random = ttk.Button(row, text="随机换一张", command=self.do_random)
        self.btn_random.grid(row=0, column=7, padx=(0, 8))

        # 「换回上一张」是纯本地操作（不联网、不下载），所以上游挂掉时它照样能用——
        # 这也正是它存在的意义：换到一张不喜欢的图，一键退回去。
        #
        # 名字和打分窗里那个按钮统一。但两者做的事**不一样**：这里只把桌面换回去，
        # 一个文件都不动（"退回到上一张"）；打分窗那个还额外把刚下的那张丢进回收站
        # （"撤销我刚才那一下"）。差别来自上下文——打分窗是紧跟在一次下载之后的，
        # 用户点的"换回"里天然含着"那我不要刚下的这张了"。
        self.btn_rollback = ttk.Button(row, text="换回上一张",
                                       command=self.do_rollback)
        self.btn_rollback.grid(row=0, column=8)

        # 第二行：分辨率（模式 + 预置/自定义）与比例（官网全部分组 + 多选）
        row2 = ttk.Frame(box, style="TFrame")
        row2.grid(row=1, column=0, sticky="ew", padx=8, pady=(0, 4))

        ttk.Label(row2, text="分辨率").grid(row=0, column=0, **pad)
        self.res_picker = ResolutionPicker(
            row2, custom_resolver=self.app.ask_custom_resolution,
            on_change=self._on_resolution_changed)
        self.res_picker.grid(row=0, column=1, padx=(0, 14))

        ttk.Label(row2, text="比例").grid(row=0, column=2, **pad)
        self.ratio_picker = RatioPicker(row2, on_change=self._on_ratio_changed)
        self.ratio_picker.grid(row=0, column=3, padx=(0, 14))

        self.var_portrait = tk.BooleanVar(value=False)
        self.chk_portrait = ttk.Checkbutton(
            row2, text="竖屏", variable=self.var_portrait,
            command=self._on_portrait_toggle)
        self.chk_portrait.grid(row=0, column=4, padx=(0, 14))

        self._last_non_portrait_ratio = RATIO_AUTO
        self._build_filter_bar_row2(box)

        self.lbl_hint = ttk.Label(
            box,
            text=("提示：只认英文关键词（如 nature / cyberpunk），也支持 #标签、@作者 语法。"
                  "关键词框留空时会从设置页的「默认关键词」里随机挑一个，清空再搜可换一个。"
                  "Ctrl / Shift 点缩略图可以多选，然后「仅下载选中」。\n"
                  "当前显示器：" + describe_displays()),
            style="Hint.TLabel",
        )
        self.lbl_hint.grid(row=3, column=0, sticky="w", padx=10, pady=(0, 8))

    def _build_filter_bar_row2(self, box: ttk.Labelframe) -> None:
        """筛选栏第三行：只看未下载（#23）、本地二次排序（#22）、批量下载（#21）。"""
        row = ttk.Frame(box, style="TFrame")
        row.grid(row=2, column=0, sticky="ew", padx=8, pady=(0, 4))

        # ---- 只看未下载（#23）
        self.var_only_fresh = tk.BooleanVar(value=False)
        ttk.Checkbutton(row, text="只看未下载", variable=self.var_only_fresh,
                        command=self._on_only_fresh).grid(row=0, column=0,
                                                          padx=(0, 14))

        # ---- 本地二次排序（#22）
        ttk.Label(row, text="本地排序").grid(row=0, column=1, padx=(0, 6))
        self.var_local_sort = tk.StringVar(value=LOCAL_SORTS[0][1])
        cmb = ttk.Combobox(row, textvariable=self.var_local_sort, state="readonly",
                           width=16, values=[label for _key, label in LOCAL_SORTS])
        cmb.grid(row=0, column=2, padx=(0, 6))
        cmb.bind("<<ComboboxSelected>>", lambda _e: self._on_local_sort())
        self.var_local_desc = tk.BooleanVar(value=True)
        ttk.Checkbutton(row, text="降序", variable=self.var_local_desc,
                        command=self._on_local_sort).grid(row=0, column=3,
                                                          padx=(0, 14))

        # ---- 批量仅下载（#21）
        self.btn_download_sel = ttk.Button(row, text="仅下载选中", state="disabled",
                                           command=self.download_selected)
        self.btn_download_sel.grid(row=0, column=4, padx=(0, 10))
        self.lbl_sel = ttk.Label(row, text="", style="Hint.TLabel")
        self.lbl_sel.grid(row=0, column=5, sticky="w")

    # ================================================================= 筛选：持久化与本地加工
    def restore_filters(self) -> None:
        """把上次用的筛选条件读回来（N15）。

        只认**键**，不存显示文案——「自适应（2880x1800）」这种是运行时算出来的，
        换台机器或改了分辨率就废了。任何一项读不出来就保持默认值。
        """
        try:
            view = self.cfg.search_view()
        except Exception as exc:      # noqa: BLE001
            log.warning("读取搜索页筛选条件失败，用默认值：%s", exc)
            return

        label = _label_of(CATEGORY_CHOICES, view.get("category"), "全部")
        self.var_category.set(label)

        ratio_raw = view.get("ratio")
        self.ratio_picker.set_ratio(RATIO_AUTO if ratio_raw is None else ratio_raw)
        self.res_picker.set_orientation(self.ratio_picker.orientation())

        res = str(view.get("resolution") or "auto")
        if res == "custom":
            res = str(view.get("custom_resolution") or "auto") or "auto"
        mode = str(view.get("resolution_mode") or "atleast")
        self.res_picker.set_resolution(mode, res)
        self._sync_portrait_check()

        self.var_sorting.set(_label_of(
            {k: v[0] for k, v in SORTING_CHOICES.items()},
            view.get("sorting"), "收藏数"))

        self.var_only_fresh.set(bool(view.get("only_fresh")))
        self.var_local_desc.set(bool(view.get("local_desc", True)))
        self.var_local_sort.set(_label_of(
            {text: key for key, text in LOCAL_SORTS},
            view.get("local_sort"), LOCAL_SORTS[0][1]))

        # 关键词：读回来之后**记进"程序填的"集合**，这样设置页改「默认关键词」时
        # 还能把它换掉（见 `set_default_keyword`）。用户手敲的不受影响。
        saved_kw = str(view.get("keyword") or "").strip()
        if saved_kw:
            self.var_keyword.set(saved_kw)
            self._program_keywords.add(saved_kw)

    def _persist_filters(self) -> None:
        """把当前筛选条件写回配置（N15）。失败只记日志——它不影响搜索本身。"""
        try:
            sorting, order = SORTING_CHOICES.get(self.var_sorting.get(),
                                                 ("favorites", "desc"))
            self.cfg.set_search_view(
                keyword=self.var_keyword.get().strip(),
                category=CATEGORY_CHOICES.get(self.var_category.get(), "111"),
                resolution=self.res_picker.get_value(),
                resolution_mode=self.res_picker.get_mode(),
                custom_resolution="",
                ratio=self.ratio_picker.get_ratio(),
                sorting=sorting,
                order=order,
                only_fresh=bool(self.var_only_fresh.get()),
                local_sort=self._local_sort_key(),
                local_desc=bool(self.var_local_desc.get()),
            )
        except Exception as exc:      # noqa: BLE001
            log.warning("保存搜索页筛选条件失败：%s", exc)

    def _sync_portrait_check(self) -> None:
        """竖屏快捷开关跟着比例选择走（不触发 command）。"""
        try:
            self.var_portrait.set(self.ratio_picker.orientation() == "portrait")
        except tk.TclError:
            pass

    def _on_ratio_changed(self) -> None:
        raw = self.ratio_picker.get_ratio()
        orientation = self.ratio_picker.orientation()
        if orientation != "portrait":
            self._last_non_portrait_ratio = raw
        self.res_picker.set_orientation(orientation)
        self._sync_portrait_check()
        self._persist_filters()

    def _on_resolution_changed(self) -> None:
        self._persist_filters()

    def _on_portrait_toggle(self) -> None:
        if self.var_portrait.get():
            if self.ratio_picker.orientation() != "portrait":
                self._last_non_portrait_ratio = self.ratio_picker.get_ratio()
            self.ratio_picker.set_ratio(RATIO_PORTRAIT, notify=True)
            return
        restore = self._last_non_portrait_ratio or RATIO_AUTO
        if ratio_orientation(resolve_ratio_value(restore)) == "portrait":
            restore = RATIO_AUTO
        self.ratio_picker.set_ratio(restore, notify=True)

    def _local_sort_key(self) -> str:
        """本地排序下拉框的文案 → 键（空串 = 按服务端顺序）。"""
        label = self.var_local_sort.get()
        for key, text in LOCAL_SORTS:
            if text == label:
                return key
        return ""

    def _apply_search_filters(self) -> None:
        """把「只看未下载」和「本地排序」落到网格上（#22 / #23）。

        两者都是**纯内存操作**——数据早就加载好了，不用再发一个请求。
        过滤用**谓词**（`store.has`）而不是 id 集合：集合在翻页时会过期。
        """
        keep = None
        if self.var_only_fresh.get():
            keep = lambda it: not self.store.has(str(it.get("id") or ""))  # noqa: E731
        self.grid_view.set_filter(keep)
        self.grid_view.set_sort(self._local_sort_key(),
                                bool(self.var_local_desc.get()))
        self._update_sel_button()

    def _on_only_fresh(self) -> None:
        self._apply_search_filters()
        self._persist_filters()
        shown = self.grid_view.count()
        total = self.grid_view.loaded_count()
        if self.var_only_fresh.get():
            self.app.set_status(f"只看未下载：显示 {shown}/{total} 张", "info")
        else:
            self.app.set_status(f"已显示全部 {shown} 张", "info")

    def _on_local_sort(self) -> None:
        self._apply_search_filters()
        self._persist_filters()
        key = self._local_sort_key()
        self.app.set_status(
            "本地排序已关闭（按服务端顺序）" if not key
            else f"已按「{self.var_local_sort.get()}」重新排序"
                 f"（{'降序' if self.var_local_desc.get() else '升序'}）")

    def _update_sel_button(self) -> None:
        """批量下载按钮的可用性与文案（#21）。选中集合变了就调一次。"""
        if not hasattr(self, "btn_download_sel"):
            return
        count = self.grid_view.selected_count()
        try:
            if self._batch_busy:
                self.btn_download_sel.configure(state="normal", text="停止批量下载")
            else:
                self.btn_download_sel.configure(
                    state="normal" if count else "disabled",
                    text=f"仅下载选中 ({count})" if count else "仅下载选中")
            self.lbl_sel.configure(text=f"已选中 {count} 张" if count > 1 else "")
        except tk.TclError:
            pass

    def set_default_keyword(self, raw: str) -> None:
        """把「默认关键词」同步到搜索框。

        配置里可以填逗号分隔的多个关键词，但框里只放一个能直接搜的单值：
        多个就随机挑一个，一个就用它，一个都没有就留空。
        只在框里是空的、或还停在上一次由程序填进去的值时才覆盖，
        用户自己敲的内容不会被冲掉。
        """
        self._default_keyword = (raw or "").strip()
        current = self.var_keyword.get().strip()
        if current and current not in self._program_keywords:
            return
        items = split_keywords(self._default_keyword)
        picked = random.choice(items) if items else ""
        self.var_keyword.set(picked)
        self._program_keywords = {picked} if picked else set()

    def set_thumb_size(self, key: str) -> None:
        """设置页改了「缩略图大小」后立即生效（不必重启）。"""
        try:
            self.grid_view.set_thumb_size(key)
        except Exception as exc:      # noqa: BLE001
            log.warning("应用缩略图大小失败：%s", exc)

    def _resolve_keyword(self) -> str:
        """搜索前定关键词：框里填了就用它，空着就从「默认关键词」里随机挑一个。

        挑中的会写回框里，让你看得见这次搜的是什么（想换一个就清空再搜）。
        配置也是空的时候就保持空着，交给 wallhaven 返回「不限关键词」的结果。
        """
        typed = self.var_keyword.get().strip()
        if typed:
            return typed
        items = split_keywords(self._default_keyword)
        if not items:
            return ""
        picked = random.choice(items)
        self.var_keyword.set(picked)
        self._program_keywords.add(picked)
        if len(items) > 1:
            self.app.set_status(f"从 {len(items)} 个关键词中随机选了「{picked}」")
        return picked

    # ================================================================= 事件
    def _wire_events(self) -> None:
        # preview_* 那几个事件由 PreviewPane 自己注册（谁用谁注册），这里不再管
        self.ui.on("search_ok", self._on_search_ok)
        self.ui.on("search_err", self._on_search_err)
        self.ui.on("thumb", self._on_thumb)
        # 这两个以前**投了没人接**：`UiQueue._poll` 对没注册处理器的 kind 是
        # 静默丢弃（连日志都没有），所以整批缩略图任务炸掉时，用户只看到一片
        # 空格子，而日志里查不到任何痕迹。事件名两端必须成对，改名时一起改。
        self.ui.on("thumb_batch_err", self._on_thumb_batch_err)
        self.ui.on("evict_err", self._on_evict_err)
        self.ui.on("stage", self._on_stage)
        self.ui.on("bytes", self._on_bytes)
        # ⚠️ 这是**唯一**的 `apply_ok` 处理函数。`UiQueue` 只按事件名分发，
        # **不看当前在哪一页**——2026-09-24 实测确认：切到设置页再投 `apply_ok`，
        # 这里照样被调用（`_busy` 被清掉、状态栏也更新了）。
        #
        # 以前这里的注释写的是"只在当前页是搜索页时才会被调用"，**那是错的**：
        # `async_util.UiQueue._poll` 里没有任何按页过滤。backlog 的 N14 就是冲
        # 那个不存在的机制去的，查证后判定"前提不成立"（见 fixed-defects.md）。
        # 所以 `do_random` / `do_rollback` 里的 `select_tab("search")` **保留**，
        # 但它的作用只是"把搜索页切到前台让你看见结果"，**不是**事件能被处理的前提。
        self.ui.on("apply_ok", self._on_apply_ok)
        self.ui.on("apply_err", self._on_apply_err)
        self.ui.on("rollback_ok", self._on_rollback_ok)
        self.ui.on("rollback_err", self._on_rollback_err)
        # 批量「仅下载」（#21）：一条成功一条，加一个整体收尾
        self.ui.on("batch_item_ok", self._on_batch_item_ok)
        self.ui.on("batch_dl_ok", self._on_batch_dl_ok)
        self.ui.on("batch_dl_err", self._on_batch_dl_err)
        self.ent_keyword.bind("<Return>", lambda _e: self.do_search(reset=True))

    # ================================================================= 欢迎页
    def show_welcome(self) -> None:
        """回到欢迎页（空网格 + 快捷标签）。

        ⚠️ 这个方法**可能被调用不止一次**，所以先 `_clear_welcome()`：
        否则上一次那排快捷标签只是从 `_quicktags` 上"忘掉"了，canvas 里的窗口项
        还在，屏幕上会叠出第二排、第三排按钮。
        （`<Configure>` 的绑定**不在这里**做——见 `_build`，那里只绑一次。）
        """
        self._clear_welcome()
        self.grid_view.clear()
        self._reset_preview()
        self.grid_view.show_message(
            "输入关键词后点「搜索」，或直接点下面的标签快速开始\n"
            "（双击任意缩略图 = 下载并设为桌面壁纸）"
        )
        tags = ttk.Frame(self.grid_view.canvas, style="TFrame")
        for i, tag in enumerate(QUICK_TAGS):
            btn = ttk.Button(tags, text=tag, width=13,
                             command=lambda t=tag: self._quick_search(t))
            btn.grid(row=i // 4, column=i % 4, padx=4, pady=4)
        self.grid_view.canvas.create_window(
            self.grid_view.canvas.winfo_reqwidth() // 2, 0, window=tags,
            anchor="n", tags="quicktags",
        )
        self._quicktags = tags
        self.after(80, self._place_quicktags)

    def _place_quicktags(self, _event: tk.Event | None = None) -> None:
        if not getattr(self, "_quicktags", None) or not self._quicktags.winfo_exists():
            return
        w = self.grid_view.canvas.winfo_width()
        h = self.grid_view.canvas.winfo_height()
        self.grid_view.canvas.coords("quicktags", w // 2, int(h * 0.55))
        self.grid_view.canvas.itemconfigure("quicktags", state="normal")

    def _clear_welcome(self) -> None:
        if getattr(self, "_quicktags", None) is not None:
            try:
                self._quicktags.destroy()
                self.grid_view.canvas.delete("quicktags")
            except tk.TclError:
                pass
            self._quicktags = None
        self.grid_view.hide_message()

    def _quick_search(self, tag: str) -> None:
        self.var_keyword.set(tag)
        self.do_search(reset=True)

    # ================================================================= 搜索
    def _current_filters(self) -> dict[str, Any]:
        mode = self.res_picker.get_mode()
        value = self.res_picker.get_value()
        ratios = self.ratio_picker.resolved_ratio()
        if value == "auto":
            value = target_resolution_text(ratio_orientation(ratios))
        sorting, order = SORTING_CHOICES[self.var_sorting.get()]
        return {
            "keyword": self.var_keyword.get().strip(),
            "categories": CATEGORY_CHOICES[self.var_category.get()],
            "resolution_mode": mode,
            "atleast": value if mode == "atleast" else "",
            "resolutions": value if mode == "exact" else "",
            "ratios": ratios,
            "sorting": sorting,
            "order": order,
        }

    def do_search(self, reset: bool = False) -> None:
        """搜索 / 加载下一页。

        筛选条件在**这一次搜索开始时**定下来（存进 `self._filters`），之后翻页
        一律复用它。不这么做的话，用户改了下拉框、或者只是在关键词框里敲了新词
        还没按搜索，下一页就会按新条件去请求（还带着上一次的 seed），结果被追加
        进旧列表——界面上完全看不出哪里不对。新条件必须走一次「搜索」才生效。
        """
        if self._busy:
            return
        if reset:
            self._resolve_keyword()
            self._filters = self._current_filters()
            # 条件在"点搜索"这一刻定下来，同时也记进配置（N15）
            self._persist_filters()
            self._clear_welcome()
            self.grid_view.clear()
            self._page = 0
            self._last_page = 1
            self._seed = None
            self._inflight_pages = 0
            self._token += 1
            # 新一次搜索 = 新一批图，快捷评分的"已标记"记录跟着清掉
            self._quick_rated.clear()
            self._menu_item = None
            self._keyword = self._filters["keyword"]
            self.preview.set_keyword(self._keyword)   # 弹出大图的副标题要用
            self.grid_view.show_message("正在搜索…")
            self._reset_preview()
        elif not self._filters:
            # 没搜索过就要求下一页（正常流程走不到），兜一下别发出空条件
            self._resolve_keyword()
            self._filters = self._current_filters()
        self._request_page(self._page + 1, self._filters)

    def cancel_pending_timers(self) -> None:
        """关窗时把还挂着的 `after` 定时器取消掉（见 PreviewPane 里的说明）。"""
        if self._photo_job is not None:
            try:
                self.after_cancel(self._photo_job)
            except (tk.TclError, ValueError):
                pass
            self._photo_job = None
        self._photo_queue.clear()
        # 关窗时让批量下载在"当前这张下完"之后收手——后台线程是 daemon，
        # 但让它跑完 20 张的下载再退出纯属浪费。
        self._batch_stop = True
        self.preview.cancel_pending_timers()

    def _reset_preview(self) -> None:
        """新一次搜索时把预览面板清空，免得还挂着上一次选中的图。"""
        self._selected = None
        self.preview.reset()

    def _request_page(self, page: int, filters: dict[str, Any]) -> None:
        token = self._token
        self._inflight_pages += 1
        self.grid_view.set_loading_more(True)
        self.app.set_status(f"正在请求第 {page} 页…")
        self.app.set_progress(0.35)

        def _job() -> dict:
            result = self.client.search(
                keyword=filters["keyword"],
                page=page,
                categories=filters["categories"],
                atleast=filters["atleast"],
                resolutions=filters.get("resolutions"),
                ratios=filters["ratios"],
                sorting=filters["sorting"],
                order=filters["order"],
                seed=self._seed,
                on_wait=lambda secs, why: self.ui.post("stage", f"{why}（{secs}s 后重试）"),
            )
            return {"page": page, "result": result, "token": token}

        self.ui.run_bg(_job, on_ok="search_ok", on_error="search_err")

    def _maybe_load_next_page(self) -> None:
        if self._busy or self._page >= self._last_page:
            return
        if self._inflight_pages >= 2:      # 最多预取 2 页，防止撞限流
            return
        # 复用**本次搜索**的条件，不现读控件（见 do_search 的说明）
        self._request_page(self._page + 1, self._filters or self._current_filters())

    def _on_search_ok(self, payload: dict) -> None:
        self._inflight_pages = max(0, self._inflight_pages - 1)
        self.grid_view.set_loading_more(False)
        if payload.get("token") != self._token:
            return

        result = payload["result"]
        page = int(payload["page"])
        items = result.get("items") or []
        meta = result.get("meta") or {}

        self._page = page
        self._last_page = int(meta.get("last_page") or 1)
        if not self._seed and meta.get("seed"):
            self._seed = meta["seed"]

        if page == 1 and not items:
            self.grid_view.show_message(
                "没有搜到结果。换个关键词试试，或把「分辨率 / 比例」放宽一些。")
            self.app.set_status("没有搜到结果", "warn")
            self.app.set_progress(None)
            return

        new_ids = self.grid_view.add_items(items)
        new_id_set = set(new_ids)
        # 新加载的页已经按当前过滤条件进过 `_order` 了（`add_items` 里判的），
        # 所以这里**不重新排序**——那会把用户滚到一半的列表重排、滚动位置作废。
        # 只需要刷新一下"选中了几张"的显示。
        self._update_sel_button()
        self.grid_view.hide_message()
        self.app.set_status(
            f"第 {self._page}/{self._last_page} 页，已加载 {self.grid_view.count()} 张"
            f"（本页 {len(new_ids)} 张）"
        )
        self.app.set_progress(None)
        # 只给**新加进来**的那些拉缩略图。`set()` 提到循环外算一次：
        # 写在推导式里的话每张图都会重建一遍集合（n=24 无所谓，但读起来像 bug）。
        self._load_photos([it for it in items if str(it.get("id")) in new_id_set])
        self._maybe_evict()

    def _on_search_err(self, exc: Exception) -> None:
        self._inflight_pages = max(0, self._inflight_pages - 1)
        self.grid_view.set_loading_more(False)
        self.app.set_progress(None)
        if isinstance(exc, WallpaperError):
            self.app.report_error(exc)
        else:
            self.app.report_error(WallpaperError(f"搜索失败：{exc}"))
        if self.grid_view.count() == 0:
            self.grid_view.show_message("搜索失败，详情见状态栏与日志。", "error")

    def _maybe_evict(self) -> None:
        """按需清理缩略图缓存，节流 + 后台执行。

        以前每加载一页都在主线程全量扫一遍缓存目录（glob 加逐文件 stat），
        翻页多了就是实打实的卡顿，而且绝大多数时候根本不需要清。现在 60 秒内
        最多跑一次，并且丢给工作线程，主线程不再为它停一下。
        """
        now = time.monotonic()
        if now - self._last_evict < EVICT_MIN_INTERVAL:
            return
        self._last_evict = now
        max_mb = self.cfg.get("thumb_cache_mb")
        self.ui.run_bg(lambda: evict_cache(max_mb), on_error="evict_err")

    # ================================================================= 缩略图
    def _ensure_photo(self, item: dict) -> None:
        """格子被回收后重建、手上却没有这张缩略图 → 攒起来一起补。

        `ThumbGrid` 的 PhotoImage 有 LRU 上限（滚过很多页之后早先的图会被裁掉），
        格子重建时就只剩占位色块。这里按需重新取一次——**命中磁盘缓存的不会发
        网络请求**，所以来回滚动基本是免费的。

        攒 120ms 再一起发：一屏可能同时重建十几个格子，一个一个起后台任务太浪费。
        """
        iid = str(item.get("id") or "")
        if not iid:
            return
        self._photo_queue[iid] = item
        if self._photo_job is None:
            try:
                self._photo_job = self.after(120, self._flush_photo_queue)
            except tk.TclError:
                self._photo_job = None

    def _flush_photo_queue(self) -> None:
        self._photo_job = None
        items = list(self._photo_queue.values())
        self._photo_queue.clear()
        if items:
            self._load_photos(items)

    def _load_photos(self, items: list[dict]) -> None:
        if not items:
            return
        # 目标尺寸必须在进入工作线程前快照：等高行布局会根据窗口宽度变化，
        # 渲染时若尺寸已过期，`ThumbGrid.set_photo` 会丢弃并重新请求。
        sizes = {str(it.get("id") or ""): self.grid_view.slot_size(it)
                 for it in items}
        bg = self.grid_view.pal["thumb_bg"]

        def _decode(item: dict, path: Any) -> Any:
            iid = str(item.get("id") or "")
            w, h = sizes.get(iid) or self.grid_view.slot_size(item)
            return render_thumb(path, w, h, _caption_text(item), bg)

        def _job() -> None:
            fetch_thumbs(
                items, self.downloader,
                on_done=lambda iid, img, err: self.ui.post("thumb", iid, img, err),
                # 解码交给工作线程：一页 24 张缩略图几乎同时到达，主线程逐张做
                # LANCZOS 缩放会连着卡好几百毫秒，滚动时手感很差
                decode_item=_decode,
            )

        self.ui.run_bg(_job, on_error="thumb_batch_err")

    def _on_thumb(self, image_id: str, img: Any, err: Exception | None) -> None:
        """收到一张**已经解码好**的缩略图（解码在 fetch_thumbs 的工作线程里做）。"""
        if err is not None or img is None:
            return
        self.grid_view.set_photo(image_id, img)
        if self.store.has(str(image_id)):
            self.grid_view.mark_downloaded(str(image_id))

    def _on_thumb_batch_err(self, exc: Exception) -> None:
        """整批缩略图任务本身失败了（单张失败不会走到这里，只记日志）。

        这种情况用户看到的是「一片空白格子」，得给句话，不然像是程序卡住了。
        """
        log.warning("缩略图批量任务失败：%s", exc)
        self.app.set_status(f"缩略图加载失败：{exc}", "warn")

    def _on_evict_err(self, exc: Exception) -> None:
        """清理缩略图缓存失败。

        **不打扰用户**——清缓存失败不影响任何功能，下一次翻页还会再试。
        但必须留一条日志：否则"缓存怎么一直没清掉"就成了查无痕迹的事
        （以前这个事件压根没人接，异常连日志都没有）。
        """
        log.warning("清理缩略图缓存失败（不影响使用，下次翻页会再试）：%s", exc)

    # ================================================================= 选中/预览
    def select_item(self, item: dict | None) -> None:
        """网格里选中一张：记下它，剩下的展示交给预览面板。"""
        if not item:
            return
        self._selected = item
        iid = str(item.get("id") or "")
        self.grid_view.select(iid)
        record = self.store.get(iid) if iid else None
        self.preview.show_item(item, record["filename"] if record else "")
        # 把"这张已经标过了"同步给预览面板（`show_item` 会把按钮恢复成可用）
        self.preview.set_rated(self._quick_rated.get(iid))
        # Ctrl / Shift 点会改选中集合（#21），按钮文案和可用性跟着走
        self._update_sel_button()

    # ---------------------------------------------------------------- 快捷评分
    def _show_thumb_menu(self, item: dict) -> None:
        """在缩略图上右键：弹菜单（`ThumbGrid` 通过 `on_context` 调过来）。"""
        self._menu_item = item
        try:
            self.menu_thumb.tk_popup(self.winfo_pointerx(), self.winfo_pointery())
        finally:
            # `tk_popup` 之后必须释放 grab，否则菜单会一直把鼠标事件攥着，
            # 界面看起来"点哪都没反应"
            self.menu_thumb.grab_release()

    def _search_item_record(self, item: dict) -> dict:
        """把一条搜索结果包装成"偏好层能吃下的记录"。

        搜索结果里**没有 tags**（wallhaven 搜索接口不返回），所以主题 / 风格两个
        维度这次不参与；但 `colors` / `category` / 分辨率 / 关键词都有——而这几个
        正是细层在真实数据下的主力（见 docs/fixed-defects.md 的 D4）。
        """
        return {
            "id": str(item.get("id") or ""),
            "keyword": self._keyword or self.var_keyword.get().strip(),
            "colors": item.get("colors") or [],
            "category": str(item.get("category") or ""),
            "dimension_x": item.get("dimension_x"),
            "dimension_y": item.get("dimension_y"),
        }

    def _quick_rate(self, item: dict | None, kind: str) -> None:
        """一键记一条评分（右键菜单 / 预览面板的 ♥ ★ ✓），不弹窗、不下载。

        2026-09-24 加（见 docs/fixed-defects.md 的 N7）。打分系统真正的瓶颈是
        **样本量**：冷启动要 15 次、完全放开要 40 次有效评分，而打分原本只在
        "随机换一张 / 双击下载"之后弹窗——用户在搜索页翻图完全不产生样本。
        按一周换 3 次算，40 次要 3 个月。所以把"表达喜好"的成本降到一次右键。

        分数取设置页的「快捷打分三档」（默认 2/5/8）：喜欢取最高那档、不喜欢取
        最低那档——和打分窗上那三个大按钮是**同一套刻度**，不然学出来的偏好会
        自相矛盾。★ 特别喜欢固定 10 分（不随三档配置变）。
        """
        if not item:
            return
        iid = str(item.get("id") or "")
        if not iid:
            return
        if iid in self._quick_rated:
            self.app.set_status("这张已经标记过了", "muted")
            return

        low, _mid, high = parse_quick_scores(self.cfg.get("pref_quick_scores"))
        if kind == "favorite":
            score = FAVORITE_SCORE
        elif kind == "like":
            score = high
        else:
            score = low
        if not apply_rating(self._search_item_record(item), {"total": score},
                            self.cfg):
            self.app.set_status("标记失败（详情见日志）", "warn")
            return
        self._quick_rated[iid] = score
        if self._selected and str(self._selected.get("id")) == iid:
            self.preview.set_rated(score)
        word = {"like": "喜欢", "favorite": "特别喜欢"}.get(kind, "不喜欢")
        self.app.set_status(f"已记录：{word}（{score:g} 分）—— 下次会更懂你", "ok")
        log.info("搜索页快捷评分：%s → %s（%g 分）", iid, word, score)

    # ---------------------------------------------------------------- 预览区自适应
    def _on_body_configure(self, event: tk.Event) -> None:
        """首次布局时把分隔条挪到合适位置：预览面板约占 40%，最少 480px。"""
        if self._sash_set or event.width < 760:
            return
        try:
            preview_w = max(480, min(700, int(event.width * 0.40)))
            self.body.sashpos(0, event.width - preview_w)
            self._sash_set = True
        except tk.TclError:
            pass

    # ================================================================= 下载
    def set_as_wallpaper(self, item: dict | None) -> None:
        if not item or self._busy:
            return
        iid = str(item.get("id") or "")
        keyword = self._keyword or primary_keyword(self.var_keyword.get()) or "wallpaper"
        stage = lambda text: self.ui.post("stage", text)      # noqa: E731

        def _job() -> dict:
            # 详情与下载并行（本地记录已齐全时直接跳过，不再发详情请求）
            return download_wallpaper_with_detail(
                item, keyword, self.cfg, self.downloader, self.store, self.client,
                apply=True,
                on_progress=lambda done, total: self.ui.post("bytes", done, total),
                on_stage=stage,
            )

        self._set_busy(True)
        self.app.set_status("正在下载并设置壁纸…")
        self.ui.run_bg(_job, on_ok="apply_ok", on_error="apply_err")
        log.info("用户请求设为壁纸：%s（%s）", iid, keyword)

    def download_only(self, item: dict | None) -> None:
        if not item or self._busy:
            return
        keyword = self._keyword or primary_keyword(self.var_keyword.get()) or "wallpaper"
        stage = lambda text: self.ui.post("stage", text)      # noqa: E731

        def _job() -> dict:
            return download_wallpaper_with_detail(
                item, keyword, self.cfg, self.downloader, self.store, self.client,
                apply=False,
                on_progress=lambda done, total: self.ui.post("bytes", done, total),
                on_stage=stage,
            )

        self._set_busy(True)
        self.app.set_status("正在下载…")
        self.ui.run_bg(_job, on_ok="apply_ok", on_error="apply_err")

    def _on_apply_ok(self, record: dict) -> None:
        self._set_busy(False)
        self.app.set_progress(None)
        # 打分窗**先弹**（2026-12-10）。以前它在最后，前面还要打角标、插历史行、
        # 改状态栏——那些都是"事后记录"，而打分窗是"你刚看到这张图"的即时反馈。
        # 壁纸已经换好了，让人多等哪怕几百毫秒都会觉得"它没反应"。
        # 内部保证不抛异常，所以放最前面也是安全的。
        self.app.prompt_rating(record)
        self.grid_view.mark_downloaded(str(record.get("id")))
        if self._selected and str(self._selected.get("id")) == str(record.get("id")):
            self.preview.mark_downloaded(str(record.get("id") or ""),
                                         str(record.get("filename") or ""))
        if record.get("_library_reuse"):
            # 复用图库时"完成：xxx"会让人以为刚下载了；说清楚它是旧图。
            self.app.set_status(
                f"这次没下载新图：复用了图库里的 {record.get('filename')}", "ok")
        else:
            self.app.set_status(f"完成：{record.get('filename')}", "ok")
        self.app.add_history_record(record)

    def _on_apply_err(self, exc: Exception) -> None:
        self._set_busy(False)
        self.app.set_progress(None)
        if isinstance(exc, WallpaperError):
            self.app.report_error(exc)
        else:
            self.app.report_error(WallpaperError(f"操作失败：{exc}"))

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        self.btn_search.configure(state=state)
        self.btn_random.configure(state=state)
        self._sync_rollback_button()

    def _sync_rollback_button(self) -> None:
        """「换回上一张」的可用性跟着回退栈走。

        栈里没有可回退的（或里面的文件都被删了）就置灰——省得用户点一下才被告知
        "没得退"。`peek()` 会顺手跳过已失效的路径，所以判的是"真能退回去"，
        不是"栈非空"。
        """
        if not hasattr(self, "btn_rollback"):
            return
        state = "disabled"
        if not self._busy:
            try:
                state = "normal" if get_history().peek() else "disabled"
            except Exception as exc:      # noqa: BLE001 - 读不到就按"没得退"处理
                log.warning("读取回退栈失败：%s", exc)
        try:
            self.btn_rollback.configure(state=state)
        except tk.TclError:
            pass

    # ================================================================= 随机换一张
    def do_random(self) -> None:
        """按**搜索页当前的条件**随机换一张。

        2026-09-24 改（见 docs/fixed-defects.md 的 N5）。以前这里只把 `cfg` 传下去，
        搜索页上选的关键词 / 分类 / 比例 / 排序**全被忽略**，一律走设置页的默认配置
        ——用户在搜索页把关键词填成 `cyberpunk`、比例改成 21:9，点下去却按
        `nature` + 16:9 出图，而界面上看不出任何原因。

        现在把 `_current_filters()` 一起传下去，状态栏也会把"这次按什么搜"说出来。
        关键词框留空时仍然从「默认关键词」里随机挑（`random_wallpaper` 内部处理），
        **不往框里写**——随机换一张不该改动你正在看的输入框。
        """
        if self._busy:
            return
        typed = self.var_keyword.get().strip()
        keywords = split_keywords(self.cfg.get("default_keyword"))
        if not keywords and not typed:
            use_fallback = messagebox.askokcancel(
                "默认关键词为空",
                "关键词框是空的，设置里的「默认关键词」也是空的，\n"
                "将回落到内置分类列表随机挑选一张。\n\n"
                "要现在去设置页填关键词吗？\n（点「确定」继续随机，点「取消」去设置）",
                parent=self,
            )
            if not use_fallback:
                self.app.select_tab("settings")
                return

        # 条件在**点下去这一刻**定下来，和搜索一样：之后用户再改下拉框也不影响
        # 这一次正在跑的随机。
        filters = self._current_filters()

        def _job() -> dict:
            return random_wallpaper(
                self.cfg, client=self.client, downloader=self.downloader,
                store=self.store, filters=filters,
                on_stage=lambda text: self.ui.post("stage", text),
            )

        self._set_busy(True)
        self.app.set_status("正在随机挑一张壁纸…")
        self.app.set_progress(0.3)
        # 切回搜索页是为了让你**看见**结果（格子上的「已下载」角标、预览面板、
        # 状态栏）。事件分发本身不挑页——`UiQueue` 只按事件名分发（2026-09-24
        # 实测确认，见 `_wire_events` 里的说明），所以留在设置页也不会丢事件，
        # 只是那些变化都在你看不到的地方发生。
        self.app.select_tab("search")
        self.ui.run_bg(_job, on_ok="apply_ok", on_error="apply_err")

    # ================================================================= 换回上一张
    def do_rollback(self) -> None:
        """换回上一张壁纸。

        **纯本地**：只读回退栈 + 设壁纸，不联网也不下载，所以上游宕机、代理挂掉时
        它照样可用。也正因为这样，这里不弹确认框——它就是一次"撤销"，
        再点一次「随机换一张」或从历史页换回去都能覆盖掉。

        注意它和打分窗里同名按钮的区别：**这里不碰任何文件**。刚下载的那张图是
        "换回上一张"该丢的，而这里连"哪张是刚下的"都不知道——用户可能是在翻
        历史页翻了半天才点的。见 `service.discard_wallpaper()`。
        """
        if self._busy:
            return

        def _job() -> dict | None:
            return rollback_wallpaper(
                self.cfg,
                on_stage=lambda text: self.ui.post("stage", text),
            )

        self._set_busy(True)
        self.app.set_status("正在换回上一张壁纸…")
        # 同「随机换一张」：切回搜索页只是为了让状态栏和结果可见，
        # **不是**事件分发的前置条件（见 `_wire_events` 里的说明）。
        self.app.select_tab("search")
        self.ui.run_bg(_job, on_ok="rollback_ok", on_error="rollback_err")
        log.info("用户请求回退上一张壁纸")

    def _on_rollback_ok(self, result: dict | None) -> None:
        self._set_busy(False)
        self.app.set_progress(None)
        if not result:
            # 正常路径下按钮已经置灰，点不到这里；留个兜底，免得静默什么都不发生
            self.app.set_status("回退栈里没有可用的上一张壁纸了", "warn")
            return
        name = str(result.get("filename") or "")
        self.app.set_status(f"已换回上一张：{name}", "ok")
        log.info("回退完成：%s", result.get("path"))

    def _on_rollback_err(self, exc: Exception) -> None:
        self._set_busy(False)
        self.app.set_progress(None)
        if isinstance(exc, WallpaperError):
            self.app.report_error(exc)
        else:
            self.app.report_error(WallpaperError(f"回退失败：{exc}"))

    # ================================================================= 批量仅下载（#21）
    def download_selected(self) -> None:
        """批量「仅下载」选中的图（backlog #21）。

        流水线化（2026-12-16）：最多 2 张同时下载（CDN 并发），每张的详情请求
        与该张下载并行；API 请求仍受 `WallhavenClient` 令牌桶限流（平均 0.6s/次），
        不会因为并发而突破 45 次/分钟。跑起来之后再点一次按钮就是「停止」，
        已排队的任务会立刻跳过，正在下的那张下完即停。

        为什么批量只做「仅下载」不做「设为壁纸」：一次换一张桌面，批量设壁纸
        的语义是"最后一张赢"，没有意义。
        """
        if self._batch_busy:
            self._batch_stop = True
            self.app.set_status("正在停止批量下载（当前这张下完就停）…", "warn")
            return
        items = self.grid_view.selected_items()
        if not items:
            return

        keyword = self._keyword or primary_keyword(self.var_keyword.get()) or "wallpaper"
        total = len(items)
        self._batch_busy = True
        self._batch_stop = False
        self._update_sel_button()
        self._set_busy(True)
        self.app.set_status(f"正在批量下载 {total} 张 …")

        def _job() -> dict:
            done = 0
            failed: list[tuple[str, str]] = []
            lock = threading.Lock()
            started = 0

            def _one(item: dict) -> None:
                nonlocal done, started
                if self._batch_stop:
                    return
                iid = str(item.get("id") or "")
                with lock:
                    started += 1
                    cur = started
                self.ui.post("stage", f"正在批量下载 {cur}/{total} …")
                try:
                    rec = download_wallpaper_with_detail(
                        item, keyword, self.cfg, self.downloader, self.store,
                        self.client, apply=False)
                except Exception as exc:      # noqa: BLE001 - 单条失败不中断整批
                    with lock:
                        failed.append((iid, str(exc)))
                    log.warning("批量下载 %s 失败：%s", iid, exc)
                    return
                with lock:
                    done += 1
                self.ui.post("batch_item_ok", rec)

            # 2 路并发：CDN 下载可以并行；详情走令牌桶，不会突破 API 限流
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="batchdl") as pool:
                futures = [pool.submit(_one, it) for it in items]
                for fut in as_completed(futures):
                    try:
                        fut.result()
                    except Exception as exc:      # noqa: BLE001 - 理论上不会到这里
                        log.warning("批量下载任务异常：%s", exc)
            return {"done": done, "failed": failed,
                    "stopped": self._batch_stop, "total": total}

        self.ui.run_bg(_job, on_ok="batch_dl_ok", on_error="batch_dl_err")
        log.info("开始批量仅下载：%d 张", total)

    def _on_batch_item_ok(self, record: dict) -> None:
        """一条下完了：打「已下载」角标 + 进历史页。

        **不弹打分窗**——这次没动桌面，用户根本没看到这张图，问他"怎么样"
        没有对象（`record["applied"]` 是 False，`prompt_rating` 自己也会跳过）。
        """
        iid = str(record.get("id") or "")
        if iid:
            self.grid_view.mark_downloaded(iid)
            if self._selected and str(self._selected.get("id")) == iid:
                self.preview.mark_downloaded(iid, str(record.get("filename") or ""))
        self.app.add_history_record(record)

    def _on_batch_dl_ok(self, stats: dict) -> None:
        self._finish_batch()
        stats = stats or {}
        done = int(stats.get("done") or 0)
        failed = list(stats.get("failed") or [])
        total = int(stats.get("total") or 0)
        if stats.get("stopped"):
            self.app.set_status(
                f"已停止：完成 {done}/{total} 张"
                + (f"，失败 {len(failed)} 张" if failed else ""), "warn")
        elif failed:
            self.app.set_status(
                f"批量下载完成：成功 {done} 张，失败 {len(failed)} 张", "warn")
        else:
            self.app.set_status(f"批量下载完成：{done} 张", "ok")
        # 「只看未下载」开着时，刚下完的那些该从列表里消失 → 重新筛一遍
        if self.var_only_fresh.get():
            self._apply_search_filters()
        log.info("批量仅下载结束：完成 %d/%d，失败 %d 张", done, total, len(failed))

    def _on_batch_dl_err(self, exc: Exception) -> None:
        self._finish_batch()
        if isinstance(exc, WallpaperError):
            self.app.report_error(exc)
        else:
            self.app.report_error(WallpaperError(f"批量下载失败：{exc}"))

    def _finish_batch(self) -> None:
        self._batch_busy = False
        self._batch_stop = False
        self._set_busy(False)
        self.app.set_progress(None)
        self._update_sel_button()

    # ================================================================= 状态
    def _on_stage(self, text: str) -> None:
        self.app.set_status(text)

    def _on_bytes(self, done: int, total: int) -> None:
        if total > 0:
            self.app.set_progress(min(0.99, done / total))
            self.app.set_status(
                f"下载中 {done / 1024 / 1024:.1f} / {total / 1024 / 1024:.1f} MB")
        else:
            self.app.set_status(f"下载中 {done / 1024 / 1024:.1f} MB")
