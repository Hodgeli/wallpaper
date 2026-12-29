"""历史页：已经下载/设置过的壁纸，可预览、重新设为壁纸、重新下载或移入回收站。

两个容易踩的点，改代码前先读：

* **选中集合就是唯一的目标集合。** 没有复选框列（Tk 8.6 的 Treeview 里图片只能放
  树列 `#0`，而 `#0` 永远在最左，做不到"复选框在最前"；靠 x 偏移猜命中在 DPI
  变化下会错位）。所以"选中"同时承担单选和批量：选中 1 条时 4 个按钮都可用，
  选中多条时只剩批量语义明确的「重新下载」「移到回收站」。
* **分组行会被展开成组内全部记录。** 见 `_expand_group_selection()`。
"""
from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any

from ..api import WallpaperError
from ..config import as_int
from ..images import fetch_thumbs
from ..logsetup import get_logger
from ..service import apply_wallpaper, delete_wallpaper, redownload_wallpaper
from ..winwall import open_in_explorer
from . import theme
from .image_viewer import open_viewer
from .tooltip import Tooltip
from .widgets import open_scaled

log = get_logger("ui.history")

THUMB_W, THUMB_H = 64, 36
GROUP_PREFIX = "grp::"          # 分组节点的 iid 前缀，用来跟图片 id 区分开
UNGROUPED = "（未记录关键词）"

# 历史页的时间范围过滤（backlog #20）→ 天数（0 = 不限）。
#
# 用"近 N 天"而不是日期区间选择器：记录是**按设置时间**排序的，用户找东西时
# 想的是"我上周换的那张"，不是"3 月 14 日到 3 月 21 日"。
TIME_RANGES: dict[str, int] = {
    "全部时间": 0,
    "今天": 1,
    "近 7 天": 7,
    "近 30 天": 30,
    "近 90 天": 90,
}

# 「删除」按钮的文案。2026-09-24 起这个动作是**移入回收站**（不是永久删除），
# 文案必须跟着说实话——不然用户没法判断"删错了能不能捞回来"
# （见 docs/fixed-defects.md D9）。和「换回上一张」的删除语义也统一了。
DELETE_LABEL = "移到回收站"

# 缩略图列宽。**不能按"图片宽 + 两侧留白"算**：Treeview 的树列会在左侧预留缩进
# 空间，而且按层级递增（实测 depth 0 占 18px、depth 1 占 37px）。分组视图里的
# 子项就是 depth 1——列宽只给 84 时，64px 的缩略图右边只剩 7px，又贴回时间列了，
# 正是这次要修的毛病（原来 76 更糟：缩略图直接压到时间文字上）。
#
# 取 108 = 37（最深层级的缩进）+ 64（图）+ 7（右侧留白），两种视图都不挤。
# 多出来的宽度从「文件」列让——那列吃剩余空间，常年 700px 用不完。
THUMB_COL = "#0"
THUMB_COL_WIDTH = THUMB_W + 44          # 108
THUMB_COL_MIN = THUMB_W + 40            # 104：再窄 depth 1 的图就会撞上时间列

# 列定义：(key, 表头, 默认宽, 最小宽, 对齐, 是否吃剩余空间)
# 每一列都给 minwidth——不设的话用户能把列拖到 0 宽，内容全糊在一起。
# 时间列用居中：左对齐时文字紧贴前一个控件，是最显挤的那种排法。
#
# **这个顺序就是显示顺序，而行取值一律按 key 组装**（见 `row_values`）。
# 别再回到"按位置摆一个 values 元组"——列一多，改顺序必然漏改一处，
# 而且漏了不报错，只是数据错列（"作者"格里显示点赞数）。
COLUMNS: tuple[tuple[str, str, int, int, str, bool], ...] = (
    ("time",       "设置时间", 150, 140, "center", False),
    ("rating",     "评分",      60,  52, "center", False),
    ("keyword",    "关键词",   170, 110, "w",      False),
    ("resolution", "分辨率",   100,  80, "w",      False),
    ("size",       "大小",      90,  70, "e",      False),
    ("uploader",   "作者",     110,  80, "w",      False),
    ("favorites",  "点赞",      70,  56, "e",      False),
    ("views",      "浏览",      80,  60, "e",      False),
    ("category",   "分类",      70,  56, "w",      False),
    ("tags",       "标签",      86,  70, "w",      False),
    # 文件列吃剩余空间，所以放最后：把它夹在中间，其余列的宽度会跟着窗口忽宽忽窄
    ("filename",   "文件",     300, 160, "w",      True),
)
COLUMN_KEYS: tuple[str, ...] = tuple(c[0] for c in COLUMNS)
HEAD_LABELS: dict[str, str] = {c[0]: c[1] for c in COLUMNS}
ALL_COL_IDS: tuple[str, ...] = (THUMB_COL,) + COLUMN_KEYS

# wallhaven 的三个分类。认不出来就原样显示——别把将来新增的分类吞掉。
CATEGORY_LABELS: dict[str, str] = {
    "general": "综合",
    "anime": "动漫",
    "people": "人物",
}

COL_WIDTH_SAVE_DELAY = 600      # 拖完列宽松手后等这么久再落盘，别逐像素写盘

# 「列 ▾」菜单里表示勾选的两个字符。
#
# **勾必须写进 label 文字里，不能用 Tk 的 checkbutton 指示器。** Windows 上 Tk 把
# 对勾画在菜单项左侧的"指示器区"，那个区的宽度是按字体估的，中文 label 下不够宽
# ——实测「✓设置时间」的勾直接压在「设」字上（截图确认过）。写进 label 就是普通
# 文字排版，不存在重叠的可能。
#
# 两个状态都用等宽字符（✓ 和全角空格），切换时后面的列名不会左右跳。
COL_MENU_CHECK = "✓"
COL_MENU_BLANK = "\u3000"

PREVIEW_MAX_W, PREVIEW_MAX_H = 3840, 2400   # 4K 原图能按原始尺寸看，更大的降采样
DELETE_LIST_LIMIT = 10          # 批量删除确认框里最多摊开几条路径
FAIL_LIST_LIMIT = 10            # 汇总弹窗里最多列几条失败


def _pixels(raw: Any) -> int | None:
    """把 "3840x2160" 折成像素总数。

    分辨率**不能按字符串排**：那样 "1080x1920" 会排到 "3840x2160" 后面，竖图横图
    全乱套。解析不出来（空值、脏数据）返回 None，排序时统一沉底。
    """
    text = str(raw or "").strip().lower().replace(" ", "")
    width, sep, height = text.partition("x")
    if not sep or not width.isdigit() or not height.isdigit():
        return None
    return int(width) * int(height)


def _rating_total(rec: dict) -> float | None:
    """记录附带的 `_rating`（见 `HistoryTab.refresh`）里的总分。没有就 None。"""
    row = rec.get("_rating")
    if not isinstance(row, dict):
        return None
    try:
        return float(row.get("total"))
    except (TypeError, ValueError):
        return None


# 排序列 -> 取值函数。返回 None 表示"这条没这个字段"，排序时沉底（且不随方向翻转）。
SORT_VALUE: dict[str, Callable[[dict], Any]] = {
    # added_at 是 ISO 字符串，字典序就是时间序
    "time": lambda r: str(r.get("added_at") or "") or None,
    "rating": lambda r: _rating_total(r),
    "keyword": lambda r: str(r.get("keyword") or "").casefold() or None,
    "resolution": lambda r: _pixels(r.get("resolution")),
    # 按字节数排，不是按 "12.34 MB" 这个字符串
    "size": lambda r: as_int(r.get("file_size"), 0) or None,
    "uploader": lambda r: str(r.get("uploader") or "").casefold() or None,
    "favorites": lambda r: as_int(r.get("favorites"), 0) or None,
    "views": lambda r: as_int(r.get("views"), 0) or None,
    "category": lambda r: str(r.get("category") or "").casefold() or None,
    # 标签列**故意不给排序**：19 个标签之间没有大小可比，「按标签排」无论怎么实现
    # 都会让人困惑（按第一个？按个数？按字母？），不如干脆不提供。
    # 表头因此不绑 command，点了没反应。
    "filename": lambda r: str(r.get("filename") or "").casefold() or None,
}
SORTABLE_KEYS: frozenset[str] = frozenset(SORT_VALUE)


# ---------------------------------------------------------------- 单元格取值
# 每个 key 一个纯函数：(记录, 文件是否存在) -> 单元格文字。
#
# **做成模块级纯函数是为了能单测**：表格里的东西肉眼很难核，而"标签列显示
# `19 个标签`"这种规则一旦写错，只有靠人一行行看才发现得了。
CellFn = Callable[[dict, bool], str]

# 统一的"没有这个字段"占位符。用全角破折号，跟列里的汉字一样宽，不会显得凹进去。
DASH = "—"


def _cell_time(rec: dict, _exists: bool) -> str:
    try:
        return datetime.fromisoformat(str(rec.get("added_at"))).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return str(rec.get("added_at") or DASH)


def _cell_size(rec: dict, _exists: bool) -> str:
    """字节 -> "12.34 MB"。没有大小（0 / 缺字段）显示占位符。"""
    size = as_int(rec.get("file_size"), 0)
    return f"{size / 1024 / 1024:.2f} MB" if size else DASH


def _cell_count(raw: Any) -> str:
    """点赞 / 浏览这类计数列。

    **"0 个赞"和"不知道几个赞"是两回事**，所以缺字段显示 `—`、真有 0 就显示 `0`。
    都写成 `0` 会让人以为这张图没人点赞，其实只是老记录没存过这个字段。
    """
    if raw is None or raw == "":
        return DASH
    return f"{as_int(raw, 0):,}"


def _cell_tags(raw: Any) -> str:
    """标签列只显示个数，完整列表走鼠标悬停提示（见 `ui/tooltip.py`）。

    19 个标签横排能占 300px 以上，没有哪一列放得下；压缩成"19 个标签"至少能一眼
    看出"这张图信息全不全"。
    """
    if not isinstance(raw, (list, tuple)):
        return DASH
    count = sum(1 for tag in raw if str(tag or "").strip())
    return f"{count} 个标签" if count else DASH


def tag_names(raw: Any) -> list[str]:
    """从记录里取出干净的标签名列表。"""
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(tag).strip() for tag in raw if str(tag or "").strip()]


def format_tag_list(names: list[str]) -> str:
    """把标签列表排成提示框里那段文字。

    用顿号而不是逗号：**标签本身就可能含逗号**（"Studio Ghibli, 2020" 这种），
    再用逗号分隔就分不清哪是分隔符哪是标签内容了。

    **分隔符后面必须跟一个空格**：Tk 的 `wraplength` 只在空白处折行，
    用「、」把 19 个标签连成一整串之后，它就是一个"不可断的长单词"，
    放不下时会**从词中间硬断**（实测出现 `locks、wo` / `od、apples`）。
    加个空格，折行点就回到了标签边界上。
    """
    return "、 ".join(names)


def _cell_category(rec: dict, _exists: bool) -> str:
    raw = str(rec.get("category") or "").strip()
    return CATEGORY_LABELS.get(raw.lower(), raw) or DASH


def _cell_filename(rec: dict, exists: bool) -> str:
    # 注意 `Path("").name` 是空串而不是 "." —— 记录里 filename 和 path 都缺的时候
    # 会得到空字符串，那样这一格就是"什么都没有"，看不出是缺数据还是真的空文件。
    name = str(rec.get("filename") or "").strip()
    if not name:
        name = Path(str(rec.get("path") or "")).name
    if not name:
        return DASH
    return ("[已丢失] " if not exists else "") + name


def _cell_rating(rec: dict, _exists: bool) -> str:
    """评分列：`8` / `10 ★`；没有真实评分显示占位符。"""
    total = _rating_total(rec)
    if total is None:
        return DASH
    text = f"{total:g}"
    if total >= 10.0:
        text += " ★"
    return text


CELL_FMT: dict[str, CellFn] = {
    "time": _cell_time,
    "rating": _cell_rating,
    "keyword": lambda r, e: str(r.get("keyword") or "").strip() or DASH,
    "resolution": lambda r, e: str(r.get("resolution") or "").strip() or DASH,
    "size": _cell_size,
    "uploader": lambda r, e: str(r.get("uploader") or "").strip() or DASH,
    "favorites": lambda r, e: _cell_count(r.get("favorites")),
    "views": lambda r, e: _cell_count(r.get("views")),
    "category": _cell_category,
    "tags": lambda r, e: _cell_tags(r.get("tags")),
    "filename": _cell_filename,
}


def row_values(rec: dict, *, exists: bool) -> tuple[str, ...]:
    """按 `COLUMN_KEYS` 的顺序组装一行。

    取值**只认 key**，不认位置：以后往 `COLUMNS` 里插一列，只要在 `CELL_FMT`
    里补一条，行的顺序自动跟上。
    """
    return tuple(CELL_FMT[key](rec, exists) for key in COLUMN_KEYS)


def group_row_values(items: list[dict], label: str) -> tuple[str, ...]:
    """分组行的取值。

    组的"聚合值"语义有歧义（点赞取总和还是最大值？浏览呢？），所以只有条数、
    关键词、总大小三格有内容，其余一律留空——**宁可空着，也不要给一个
    需要用户猜定义的数**。
    """
    total = sum(as_int(r.get("file_size"), 0) for r in items)
    cells = dict.fromkeys(COLUMN_KEYS, "")
    cells["time"] = f"共 {len(items)} 张"
    cells["keyword"] = label
    cells["size"] = f"{total / 1024 / 1024:.1f} MB"
    return tuple(cells[key] for key in COLUMN_KEYS)


class HistoryTab(ttk.Frame):
    def __init__(self, master: tk.Misc, app: Any) -> None:
        super().__init__(master, style="TFrame")
        self.app = app
        self.pal = app.pal
        self.cfg = app.cfg
        self.store = app.store
        self.ui = app.ui
        self._photos: dict[str, Any] = {}
        self._rows: dict[str, dict] = {}
        self._grouped = bool(self.cfg.get("history_grouped"))
        self._pending_apply = False

        view = self.cfg.history_view()
        self._saved_widths: dict[str, int] = view["columns"]
        # 配置里可能留着已经不存在的列名（改过版本），认不出来就当作没隐藏
        self._hidden_cols: set[str] = {k for k in view["hidden"] if k in COLUMN_KEYS}
        # 配置里可能留着已经不存在的列名（改过版本），认不出来就退回默认排序
        saved_sort = str(view["sort_by"])
        self._sort_by: str = saved_sort if saved_sort in SORT_VALUE else ""
        self._sort_desc: bool = bool(view["sort_desc"])

        self._in_select = False         # 选中事件的递归守卫
        self._cols_job: str | None = None
        # 列显隐的**唯一**状态源。曾经还有一个 `_col_vars`（BooleanVar 字典）
        # 想当"勾选状态"，但菜单项是 add_command 而不是 add_checkbutton，
        # Tk 根本不会去同步它 —— 它变成了一个只写不读的影子，读它的那段代码
        # 于是永远拿到 True（"勾上的列取消不掉"）。别再把它加回来。
        self.tip: Tooltip | None = None

        self._redownloading = False
        self._stop_redownload = False
        self._redownload_queue: list[dict] = []
        self._redownload_total = 0
        self._redownload_done = 0
        self._redownload_current: dict | None = None
        self._redownload_failed: list[tuple[str, str]] = []

        self._preview_token = 0
        # 评分明细缓存：image_id -> {total, rated_at, favorite}（见 `_load_ratings`）
        self._ratings: dict[str, dict] = {}

        self._build()
        self.ui.on("hist_thumb", self._on_thumb)
        self.ui.on("hist_batch_err", self._on_batch_err)
        self.ui.on("redownload_ok", self._on_redownload_ok)
        self.ui.on("redownload_err", self._on_redownload_err)
        self.ui.on("history_preview", self._on_preview)
        self.ui.on("history_preview_err", self._on_preview_err)

    # ================================================================= 构建
    def _build(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)

        head = ttk.Frame(self, style="TFrame")
        head.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 6))
        ttk.Label(head, text="历史记录", style="Title.TLabel").pack(side="left")
        self.lbl_count = ttk.Label(head, text="", style="Muted.TLabel")
        self.lbl_count.pack(side="left", padx=12)
        ttk.Button(head, text="刷新", command=self.refresh).pack(side="right")
        ttk.Button(head, text="清理失效记录", command=self._prune).pack(side="right", padx=(0, 8))
        self.var_grouped = tk.BooleanVar(value=self._grouped)
        ttk.Checkbutton(head, text="按关键词分组", variable=self.var_grouped,
                        command=self._on_group_toggle).pack(side="right", padx=(0, 12))
        self._build_col_menu(head)

        self._build_filter_bar()

        wrap = ttk.Frame(self, style="TFrame")
        wrap.grid(row=2, column=0, sticky="nsew", padx=12, pady=(0, 6))
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)

        self.tree = ttk.Treeview(wrap, columns=COLUMN_KEYS, show="tree headings",
                                 selectmode="extended")
        self._setup_columns()

        self.tree.grid(row=0, column=0, sticky="nsew")
        vbar = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        vbar.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=vbar.set)
        # 横向滚动条：列多起来（10 列）之后，用户把某列拖宽就会溢出。
        # 没有它就只能靠拖回去，而"内容看不见"这件事在 Treeview 里没有任何提示。
        hbar = ttk.Scrollbar(wrap, orient="horizontal", command=self.tree.xview)
        hbar.grid(row=1, column=0, sticky="ew")
        self.tree.configure(xscrollcommand=hbar.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-Button-1>", self._on_double_click)
        # 拖列宽是低频操作，但拖动过程里每次 <Configure> 都会变；松手后再落盘
        self.tree.bind("<ButtonRelease-1>", self._on_mouse_release)

        # 标签列只显示"19 个标签"，完整列表靠悬停看——19 个标签横排能占 300px 以上，
        # 没有哪一列放得下。提示只挂在标签列上（见 `_tag_tooltip`）。
        self.tip = Tooltip(self.tree, self._tag_tooltip, palette=self.pal)
        # persist=False：构建期只把配置读出来画一遍，**不要**顺手写盘
        self._apply_display_columns(persist=False)

        self.lbl_path = ttk.Label(self, text="", style="Muted.TLabel",
                                  wraplength=1100, justify="left")
        self.lbl_path.grid(row=3, column=0, sticky="w", padx=12)

        bar = ttk.Frame(self, style="TFrame")
        bar.grid(row=4, column=0, sticky="ew", padx=12, pady=10)
        self.btn_apply = ttk.Button(bar, text="设为桌面壁纸", style="Accent.TButton",
                                    command=self.apply_selected, state="disabled")
        self.btn_apply.pack(side="left")
        self.btn_rate = ttk.Button(bar, text="重新打分", command=self.rerate_selected,
                                   state="disabled")
        self.btn_rate.pack(side="left", padx=(8, 0))
        self.btn_open = ttk.Button(bar, text="在资源管理器中打开", command=self.open_selected,
                                   state="disabled")
        self.btn_open.pack(side="left", padx=8)
        self.btn_redownload = ttk.Button(bar, text="重新下载", command=self.redownload_selected,
                                         state="disabled")
        self.btn_redownload.pack(side="left")
        self.btn_delete = ttk.Button(bar, text=DELETE_LABEL, command=self.delete_selected,
                                     state="disabled")
        self.btn_delete.pack(side="left", padx=8)
        ttk.Label(bar, text="双击一行看大图 · Ctrl/Shift 可多选", style="Hint.TLabel").pack(
            side="right")

        self.refresh()

    # ================================================================= 筛选（#20）
    def _build_filter_bar(self) -> None:
        """关键词 / 时间范围过滤（backlog #20）。

        列头排序解决的是"按某一列排"，缺的是**"找"**——记录攒到几百条时，
        "上周换的那张森林图叫什么来着"靠排序解决不了。
        """
        row = ttk.Frame(self, style="TFrame")
        row.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 6))

        ttk.Label(row, text="找").grid(row=0, column=0, padx=(0, 6))
        self.var_search = tk.StringVar()
        ent = ttk.Entry(row, textvariable=self.var_search, width=26)
        ent.grid(row=0, column=1, padx=(0, 12))
        ent.bind("<Return>", lambda _e: self.refresh())

        ttk.Label(row, text="时间").grid(row=0, column=2, padx=(0, 6))
        self.var_time = tk.StringVar(value="全部时间")
        cmb = ttk.Combobox(row, textvariable=self.var_time, state="readonly",
                           width=10, values=list(TIME_RANGES))
        cmb.grid(row=0, column=3, padx=(0, 8))
        cmb.bind("<<ComboboxSelected>>", lambda _e: self.refresh())

        ttk.Button(row, text="筛选", command=self.refresh).grid(row=0, column=4,
                                                               padx=(0, 6))
        ttk.Button(row, text="清空", command=self._clear_filters).grid(row=0, column=5)
        self.lbl_filter = ttk.Label(row, text="", style="Hint.TLabel")
        self.lbl_filter.grid(row=0, column=6, padx=(12, 0))

    def _clear_filters(self) -> None:
        self.var_search.set("")
        self.var_time.set("全部时间")
        self.refresh()

    def _filtered_records(self) -> list[dict]:
        """按关键词 / 时间筛一遍记录（#20）。

        **纯内存**：记录本来就在 `store.all()` 里，缺的从来不是性能，而是"没法找"。
        """
        records = self.store.all()
        keyword = self.var_search.get().strip().lower()
        days = TIME_RANGES.get(self.var_time.get(), 0)
        if not keyword and not days:
            self.lbl_filter.configure(text="")
            return records
        now = datetime.now()
        out: list[dict] = []
        for rec in records:
            if days:
                added = _parse_added(rec.get("added_at"))
                if added is None or (now - added).days >= days:
                    continue
            if keyword and not _record_matches(rec, keyword):
                continue
            out.append(rec)
        self.lbl_filter.configure(text=f"筛选后 {len(out)}/{len(records)} 条")
        return out

    def _setup_columns(self) -> None:
        """建列：默认宽 + 最小宽 + 点表头排序 + 恢复用户拖过的列宽。"""
        saved = self._saved_widths

        self.tree.heading(THUMB_COL, text="")
        self.tree.column(THUMB_COL,
                         width=saved.get(THUMB_COL, THUMB_COL_WIDTH),
                         minwidth=THUMB_COL_MIN, stretch=False, anchor="center")

        for key, text, width, minwidth, anchor, stretch in COLUMNS:
            # 表头也要跟着列对齐：不然「大小」标题靠左、数值靠右，两边对不上眼。
            # 不可排序的列（标签）绑空脚本，点了真的什么都不做——比"点了有反应但
            # 没排序"好，后者会让人以为排序坏了。
            command = (lambda k=key: self._on_heading_click(k)) if key in SORTABLE_KEYS else ""
            self.tree.heading(key, text=text, anchor=anchor, command=command)
            self.tree.column(key, width=saved.get(key, width), minwidth=minwidth,
                             anchor=anchor, stretch=stretch)

    # ============================================================= 列显隐
    def _build_col_menu(self, head: ttk.Frame) -> None:
        """表头右侧的「列 ▾」下拉菜单：勾选要显示哪些列。

        用 `displaycolumns` 而不是"把列宽设成 0"：
        * 设 0 会让表头留一条缝，而且**列宽被改掉之后就再也回不去了**
          （"恢复默认列宽"读到的就是那个 0）；
        * `displaycolumns` 只影响显示，`values` 里照样是完整的 10 格，
          重新勾上时数据立刻回来，一行都不用重填。
        """
        self.menu_cols = tk.Menu(self, tearoff=0)
        self._col_menu_index: dict[str, int] = {}
        # 序号**自己数**，不要用 `menu.index("end")`：菜单还是空的时候它返回
        # `None`，`None + 1` 直接 `TypeError`——而这里第一次循环时菜单必定是空的，
        # 所以那一行等于必崩（打包版就是"双击没反应"，编译和导入都查不出来）。
        for index, (key, text, *_rest) in enumerate(COLUMNS):
            # 用 add_command + 文字勾，**不用 add_checkbutton**（理由见模块顶部
            # COL_MENU_CHECK 那段注释：Windows 上指示器区太窄，勾会压住中文列名）。
            # 代价是**没有 BooleanVar 帮你记状态**——状态只有 `_hidden_cols`
            # 一份，勾靠 `_sync_col_menu_labels()` 刷。
            self._col_menu_index[key] = index
            self.menu_cols.add_command(
                label=self._col_menu_label(key, text),
                command=lambda k=key: self._on_col_toggle(k))
        self.menu_cols.add_separator()
        self.menu_cols.add_command(label="全部显示", command=self._show_all_columns)
        self.menu_cols.add_command(label="恢复默认列宽", command=self._reset_col_widths)

        btn = ttk.Menubutton(head, text="列 ▾", style="TButton")
        btn.configure(menu=self.menu_cols)
        btn.pack(side="right", padx=(0, 12))

    def _visible_keys(self) -> list[str]:
        return [k for k in COLUMN_KEYS if k not in self._hidden_cols]

    def _col_menu_label(self, key: str, text: str = "") -> str:
        """菜单项文字：`✓ 列名` 或 `　列名`（全角空格）。

        勾是**文字的一部分**，不是 Tk 的指示器——见模块顶部 COL_MENU_CHECK 的注释。
        两个状态都用等宽字符，切换时后面的列名不会左右跳。
        """
        label = text or HEAD_LABELS.get(key, key)
        mark = COL_MENU_CHECK if key not in self._hidden_cols else COL_MENU_BLANK
        return f"{mark} {label}"

    def _sync_col_menu_labels(self) -> None:
        """把 `_hidden_cols` 的状态刷到菜单文字上。

        `_hidden_cols` 是**唯一**的状态源（`_on_col_toggle` / `_show_all_columns`
        都只改它），菜单里的勾只是它的一个显示——因为勾是文字、不是 Tk 的
        checkbutton 指示器（见模块顶部 `COL_MENU_CHECK` 的注释）。
        **任何"改了状态"的路径都必须调到这里**，否则菜单会一直显示旧的勾。
        """
        for key, index in self._col_menu_index.items():
            try:
                self.menu_cols.entryconfigure(index,
                                              label=self._col_menu_label(key))
            except tk.TclError:
                pass

    def _apply_display_columns(self, *, persist: bool = True) -> None:
        """把 `_hidden_cols` 落到表格上，并同步菜单里的勾选状态。

        `persist=False` 给**构建期**用：`_build()` 里这一下只是把配置读出来的
        状态画到表格上，不该反过来写盘一次（每次启动都白写一遍 config.json）。
        用户真正改列显隐时走的都是默认的 `persist=True`。
        """
        visible = self._visible_keys()
        try:
            self.tree.configure(displaycolumns=visible)
        except tk.TclError:
            # 一个都不显示会让人以为表格坏了（虽然菜单还能救回来），兜一手
            self._hidden_cols = set()
            visible = list(COLUMN_KEYS)
            try:
                self.tree.configure(displaycolumns=visible)
            except tk.TclError:
                return
        self._sync_col_menu_labels()
        if persist:
            self._save_hidden()

    def _save_hidden(self) -> None:
        # 排序固定成 COLUMN_KEYS 的顺序，配置里才不会因为勾选先后而抖动
        self.cfg.set_history_view(
            hidden=[k for k in COLUMN_KEYS if k in self._hidden_cols])

    def _on_col_toggle(self, key: str) -> None:
        """点一下列名：当前显示的就隐藏，当前隐藏的就显示。

        ⚠️ **判据只能是 `self._hidden_cols`，不能读 `_col_vars`**（2026-09-28 修）。
        菜单项是 `add_command` + 文字勾，**`BooleanVar` 根本没和菜单绑定**——
        只有 `add_checkbutton` 才会由 Tk 自动同步。而 `_col_vars` 只在
        `_apply_display_columns` 里被写过，所以用户点菜单时它读出来永远是
        "上一次的显示状态"（True）→ 只会走"显示"分支 →
        **勾上的列怎么点都取消不掉**。而且不报错、不写日志，只能靠手点发现。

        同理，这里**不能**指望"菜单的勾已经翻过来了"：勾是文字，得由
        `_apply_display_columns` → `_sync_col_menu_labels()` 统一刷。
        """
        if key in self._hidden_cols:
            self._hidden_cols.discard(key)
        else:
            if len(self._visible_keys()) <= 1:
                # 最后一列不让隐藏：表格只剩缩略图会让人以为数据没了，
                # 而且"怎么恢复"这件事对着一片空白是想不起来的
                self.app.set_status("至少保留一列，不能再隐藏了", "warn")
                return
            self._hidden_cols.add(key)
        self._apply_display_columns()

    def _show_all_columns(self) -> None:
        if not self._hidden_cols:
            return
        self._hidden_cols.clear()
        self._apply_display_columns()

    def _reset_col_widths(self) -> None:
        """把列宽恢复成默认值（隐藏了哪些列不受影响）。"""
        for key, _text, width, minwidth, anchor, stretch in COLUMNS:
            try:
                self.tree.column(key, width=width, minwidth=minwidth,
                                 anchor=anchor, stretch=stretch)
            except tk.TclError:
                continue
        try:
            self.tree.column(THUMB_COL, width=THUMB_COL_WIDTH,
                             minwidth=THUMB_COL_MIN, stretch=False, anchor="center")
        except tk.TclError:
            pass
        self._save_col_widths()
        self.app.set_status("列宽已恢复默认")

    # ============================================================= 悬停提示
    def _column_key_at(self, x: int) -> str:
        """鼠标 x 坐标 -> 列 key（认不出来返回空串）。

        `identify_column` 返回的 `#n` 里 **`#0` 是缩略图树列**（本表的 `show` 是
        `"tree headings"`），第一个数据列才是 `#1`。实测的边界：

            x=1 → #0（缩略图）  x=206 → #1（设置时间）  …
            x=1806 → #9（标签）  x=2006 → #10（文件）

        所以要 **减 1** 再索引"当前显示出来的列"。

        这里有两个都踩过的坑：
          · 拿 `#n` 直接索引 `_visible_keys()`（不减 1）→ 整体错一位，悬停提示
            长在「分类」列上、真正的「标签」列反而没有提示，而且**不报任何错**；
          · `#n` 是**显示序号**不是数据下标，隐藏一列之后后面全部前移
            （隐藏 keyword/favorites/category 后标签列从 `#9` 变成 `#6`），
            所以必须索引"当前显示的列"而不是 `COLUMN_KEYS`。
        """
        try:
            name = str(self.tree.identify_column(x) or "")
        except tk.TclError:
            return ""
        if not name.startswith("#"):
            return ""
        try:
            index = int(name[1:])
        except ValueError:
            return ""
        if index <= 0:                    # #0 是缩略图树列，没有对应的数据列
            return ""
        visible = self._visible_keys()
        pos = index - 1
        return visible[pos] if 0 <= pos < len(visible) else ""

    def _tag_tooltip(self, event: tk.Event) -> str:
        """只在标签列上、且不是分组行时给提示。

        * 分组行没有标签（它的"标签"格是空的），不该弹提示；
        * **文件已丢失的行照样给**：路径找不回来跟"这张图有什么标签"是两回事，
          标签本来就存在记录里，没有理由不给看。
        """
        if self._column_key_at(int(event.x)) != "tags":
            return ""
        iid = str(self.tree.identify_row(event.y) or "")
        if not iid or iid.startswith(GROUP_PREFIX):
            return ""
        rec = self._rows.get(iid) or {}
        clean = tag_names(rec.get("tags"))
        if not clean:
            return ""
        return f"{len(clean)} 个标签：\n" + format_tag_list(clean)

    def _set_count(self, *, total: int, groups: int | None = None,
                   missing: int = 0) -> None:
        """更新标题旁边那行统计，顺带把**当前排序状态**写在里面。

        排序箭头原来画在表头文字里，列一多就不够用了：一是每列都得跟着改文字
        （要遍历全部列），二是"按哪列排"这件事本来就该有一句完整的话说清楚，
        而不是让用户去 10 个表头里找一个 ▼。
        """
        text = f"共 {total} 条"
        if groups is not None:
            text += f" · {groups} 个关键词"
        if missing:
            text += f"（{missing} 个文件已丢失）"
        if self._sort_by:
            arrow = "▼" if self._sort_desc else "▲"
            text += f" · 按{HEAD_LABELS.get(self._sort_by, self._sort_by)} {arrow} 排序"
        self.lbl_count.configure(text=text)

    # ================================================================= 排序
    def _on_heading_click(self, key: str) -> None:
        """三态：升 -> 降 -> 回默认（设置时间倒序，箭头消失）。

        第一次点的方向分列对待，跟资源管理器一致：时间列从新到旧，其它列从小到大。
        「设置时间」第一下如果也升序，会把最老的记录顶到最上面，几乎没人想要。

        状态机不能写成"同列就取反、再点就回默认"——那样非时间列只有两态（升 ->
        默认），中间的降序被跳过了。判据得是"当前方向是不是这一列的初始方向"。
        """
        if key not in SORTABLE_KEYS:
            return          # 不可排序的列（标签）不该走到这里，防一手
        first_desc = (key == "time")
        if self._sort_by != key:
            self._sort_by, self._sort_desc = key, first_desc
        elif self._sort_desc == first_desc:
            self._sort_desc = not first_desc
        else:
            self._sort_by, self._sort_desc = "", True
        self._save_view()
        self.refresh()

    def _sorted(self, records: list[dict]) -> list[dict]:
        """按当前排序列排。默认排序时原样返回（store.all() 已经是设置时间倒序）。

        缺字段的记录一律沉底，且**不随方向翻转**——升序时"没有大小"的记录跑最前面
        毫无意义。Python 的 sort 是稳定的，reverse=True 也不会打乱等值项的原始顺序。
        """
        if not self._sort_by:
            return records
        value = SORT_VALUE[self._sort_by]
        present: list[tuple[Any, dict]] = []
        absent: list[dict] = []
        for rec in records:
            one = value(rec)
            if one is None:
                absent.append(rec)
            else:
                present.append((one, rec))
        present.sort(key=lambda pair: pair[0], reverse=self._sort_desc)
        return [rec for _, rec in present] + absent

    def _on_mouse_release(self, event: tk.Event) -> None:
        """松手时如果正压在列分隔线上，说明刚拖过列宽，记下来。"""
        try:
            if self.tree.identify_region(event.x, event.y) != "separator":
                return
        except tk.TclError:
            return
        self._schedule_col_save()

    def _schedule_col_save(self) -> None:
        self._cancel_col_job()
        try:
            self._cols_job = self.after(COL_WIDTH_SAVE_DELAY, self._save_col_widths)
        except tk.TclError:
            self._cols_job = None

    def _cancel_col_job(self) -> None:
        if self._cols_job is None:
            return
        try:
            self.after_cancel(self._cols_job)
        except (tk.TclError, ValueError):
            pass
        self._cols_job = None

    def _save_col_widths(self) -> None:
        self._cols_job = None
        widths: dict[str, int] = {}
        for key in ALL_COL_IDS:
            try:
                widths[key] = int(self.tree.column(key, "width"))
            except (tk.TclError, TypeError, ValueError):
                continue
        self.cfg.set_history_view(columns=widths)

    def _save_view(self) -> None:
        self.cfg.set_history_view(sort_by=self._sort_by, sort_desc=self._sort_desc)

    # ================================================================= 数据
    def _load_ratings(self) -> dict[str, dict]:
        """读一遍评分明细（每张图最近一条真实评分）。失败返回空表，不影响表格。"""
        try:
            from ..prefs import get_prefs
            return get_prefs().latest_ratings()
        except Exception as exc:      # noqa: BLE001 - 评分列读不到只是少一列信息
            log.warning("读取评分明细失败：%s", exc)
            return {}

    def refresh(self) -> None:
        keep = {str(i) for i in self.tree.selection()}
        self.tree.delete(*self.tree.get_children())
        self._rows.clear()
        self._ratings = self._load_ratings()
        records = self._filtered_records()
        # 排序/插入前先把评分挂到记录副本上（`SORT_VALUE["rating"]` 读 `_rating`）
        records = [dict(rec, _rating=self._ratings.get(str(rec.get("id") or "")))
                   for rec in records]

        if self._grouped:
            self._fill_grouped(records)
        else:
            for rec in self._sorted(records):
                self._insert_record("", rec)
            self._set_count(total=len(records))

        try:
            self.tree.tag_configure("missing", foreground=self.pal["error"])
            self.tree.tag_configure("group", foreground=self.pal["fg"],
                                    font=theme.font(10, True))
        except tk.TclError:
            pass

        self._restore_selection(keep)
        self._load_thumbs(records)
        if not records:
            # 区分"库里就没有"和"被筛掉了"——后者说成前者会让人以为记录丢了
            if self.store.all():
                self.lbl_path.configure(
                    text="没有符合当前筛选条件的记录。清空筛选条件看看？")
            else:
                self.lbl_path.configure(
                    text="还没有下载过任何壁纸。去「搜索」页挑一张吧。")

    def _fill_grouped(self, records: list[dict]) -> None:
        groups: dict[str, list[dict]] = {}
        for rec in records:
            key = str(rec.get("keyword") or "").strip() or UNGROUPED
            groups.setdefault(key, []).append(rec)

        missing_total = 0
        # 组的顺序按关键词名排，不跟着排序列走——组的"聚合值"语义有歧义
        # （组的"时间"取最早还是最晚？"大小"取总和还是最大？），不值得为它引入定义。
        for name in sorted(groups, key=lambda s: (s == UNGROUPED, s.lower())):
            items = groups[name]
            gone = sum(1 for r in items
                       if not Path(str(r.get("path") or "")).is_file())
            missing_total += gone
            label = f"▾ {name}"
            if gone:
                label += f"（{gone} 个已丢失）"
            gid = f"{GROUP_PREFIX}{name}"
            self.tree.insert(
                "", "end", iid=gid, text="",
                values=group_row_values(items, label),
                open=True, tags=("group",),
            )
            for rec in self._sorted(items):
                self._insert_record(gid, rec)

        self._set_count(total=len(records), groups=len(groups),
                        missing=missing_total)

    def _insert_record(self, parent: str, rec: dict,
                       index: str | int = "end") -> None:
        iid = str(rec.get("id") or "")
        # 副本挂上评分（不写回 downloaded.json），供评分列和排序读取
        row = dict(rec)
        row["_rating"] = self._ratings.get(iid)
        exists = Path(str(row.get("path") or "")).is_file()
        self.tree.insert(
            parent, index, iid=iid, text="",
            values=row_values(row, exists=exists),
            tags=() if exists else ("missing",),
        )
        self._rows[iid] = row

    def add_record(self, rec: dict) -> None:
        """只把这一条记录放进表格，不重建整张表。

        下载完成时走这里。整表重建在记录上百条时要重排全部行，还要给每条没有
        磁盘缓存的记录重新发一次缩略图请求——只为了多一行，代价太大。
        """
        iid = str(rec.get("id") or "")
        if not iid:
            return
        if self._grouped or self._sort_by:
            # 分组视图下位置取决于关键词 + 组内排序；自定义排序下位置取决于排序键。
            # 两种情况增量插都容易插错地方（原来那句"新记录 added_at 最新所以插第一
            # 行"的前提，在用户按大小/分辨率排之后就不成立了），而它们都是低频操作，
            # 重建就重建了——缩略图走磁盘缓存，不会重新下载。
            self.refresh()
            return

        keep = {str(i) for i in self.tree.selection()}
        if self.tree.exists(iid):
            # 已存在（重新下载、重新设为壁纸）：原地替换，别把它挪到最前面。
            # store 里 added_at 保留的是**首次**加入时间，排序位置本来就不该变。
            try:
                index: str | int = int(self.tree.index(iid))
            except tk.TclError:
                index = "end"
            self.tree.delete(iid)
            self._photos.pop(iid, None)
            self._rows.pop(iid, None)
        else:
            index = 0            # 默认排序下，新记录的 added_at 最新，排在第一位

        self._insert_record("", rec, index)
        self._restore_selection(keep)
        self._set_count(total=len(self._rows))
        # 底部提示交给 _restore_selection -> _show_selection_info：选中还在就继续
        # 显示那条的信息，没选中才清空。这里再 configure 一次会把刚设好的覆盖掉。
        self._load_thumbs([rec])

    def remove_record(self, iid: str) -> None:
        """把一条记录从表里收回去（不动磁盘上的文件，也不动 store）。

        「换回上一张」要把刚下载的那条从历史里撤掉，而 store 里的记录已经被
        `service.discard_wallpaper()` 删掉了，这里只负责表格这一行。
        和 `add_record` 对称：**不重建整张表**——重建会重排全部行、还会给每条
        没有磁盘缓存的记录重新发一次缩略图请求，为了少一行，代价太大。

        分组视图下组行的"共 N 张"是插入时算好的，撤一行得跟着更新，那条路径
        干脆走重建（低频操作，且缩略图走磁盘缓存不会重新下载）。
        """
        iid = str(iid or "")
        if not iid or not self.tree.exists(iid):
            return
        if self._grouped:
            self.refresh()
            return

        keep = {str(i) for i in self.tree.selection()} - {iid}
        try:
            self.tree.delete(iid)
        except tk.TclError:
            return
        self._photos.pop(iid, None)
        self._rows.pop(iid, None)
        self._restore_selection(keep)
        self._set_count(total=len(self._rows))

    def _load_thumbs(self, records: list[dict]) -> None:
        """批量补缩略图。

        命中磁盘缓存的那些也一并交给 fetch_thumbs——它会自己查缓存，然后在
        工作线程里解码。以前这里是在主线程直接解码所有命中的缓存，历史记录一
        多，切到历史页就会卡住一下。
        """
        items = []
        for rec in records:
            iid = str(rec.get("id") or "")
            if not iid:
                continue
            items.append({"id": iid, "thumbs": {"large": str(rec.get("thumb_url") or "")}})
        if not items:
            return

        def _job() -> None:
            fetch_thumbs(
                items, self.app.downloader,
                on_done=lambda iid, img, err: self.ui.post("hist_thumb", iid, img, err),
                decode=lambda p: open_scaled(p, THUMB_W, THUMB_H),
            )

        self.ui.run_bg(_job, on_error="hist_batch_err")

    def _on_thumb(self, image_id: str, img: Any, err: Exception | None) -> None:
        """收到一张**已经解码好**的缩略图（解码在 fetch_thumbs 的工作线程里做）。"""
        if err is not None or img is None or not self.tree.exists(str(image_id)):
            return
        photo = self.app.photo(img)
        self._photos[str(image_id)] = photo
        try:
            self.tree.item(str(image_id), image=photo)
        except tk.TclError:
            pass

    def _on_batch_err(self, exc: Exception) -> None:
        """整批缩略图任务失败了（单张失败走 _on_thumb 的 err 分支，只记日志）。"""
        log.warning("历史缩略图批量任务失败：%s", exc)
        self.app.set_status(f"历史缩略图加载失败：{exc}", "warn")

    # ================================================================= 选择
    def _on_group_toggle(self) -> None:
        self._grouped = bool(self.var_grouped.get())
        self.cfg.set("history_grouped", self._grouped)
        self.cfg.save()
        self.refresh()

    def _group_ids(self) -> list[str]:
        """表格里所有分组行的 iid。平铺视图下没有，返回空表。"""
        return [str(i) for i in self.tree.get_children()
                if str(i).startswith(GROUP_PREFIX)]

    def _selected_records(self) -> list[dict]:
        """当前选中的记录。分组行展开成组内全部记录，并且按 id 去重。

        选中集合同时是批量目标和单条目标（没有复选框列），所以这里返回的顺序
        就是用户看到的顺序，批量执行时按它来。
        """
        seen: set[str] = set()
        out: list[dict] = []
        for iid in self.tree.selection():
            iid = str(iid)
            ids = ([str(c) for c in self.tree.get_children(iid)]
                   if iid.startswith(GROUP_PREFIX) else [iid])
            for one in ids:
                if one in seen or one not in self._rows:
                    continue
                seen.add(one)
                out.append(self._rows[one])
        return out

    def _selected_record(self) -> dict | None:
        """恰好选中一条时返回它；0 条或多条都返回 None（单条动作用）。"""
        recs = self._selected_records()
        return recs[0] if len(recs) == 1 else None

    def _on_select(self, _event: tk.Event) -> None:
        self._selection_changed()

    def _selection_changed(self) -> None:
        """选中集合变了：展开分组行 -> 点亮满员的组 -> 刷新按钮和底部提示。

        递归守卫是必须的：下面两个方法都会调 `selection_set()`，而 Treeview 会
        因此再发一次 `<<TreeviewSelect>>`。没有守卫就是无限递归。
        """
        if self._in_select:
            return
        self._in_select = True
        try:
            self._expand_group_selection()
            self._sync_group_rows()
        finally:
            self._in_select = False
        self._refresh_actions()

    def _expand_group_selection(self) -> None:
        """选中分组行 = 选中组内全部记录。

        分组视图存在的实际价值就是这个，否则分组只剩好看。幂等：集合没变化时
        不碰 Treeview，避免多打一次选中事件。
        """
        sel = {str(i) for i in self.tree.selection()}
        groups = [i for i in sel if i.startswith(GROUP_PREFIX)]
        if not groups:
            return
        wanted = set(sel)
        for gid in groups:
            wanted.update(str(c) for c in self.tree.get_children(gid))
        if wanted == sel:
            return
        try:
            self.tree.selection_set(tuple(sorted(wanted)))
        except tk.TclError:
            pass

    def _sync_group_rows(self) -> None:
        """组内记录全被选中时，把组行也点亮（反方向由 _expand_group_selection 管）。"""
        sel = {str(i) for i in self.tree.selection()}
        wanted = set(sel)
        changed = False
        for gid in self._group_ids():
            kids = {str(c) for c in self.tree.get_children(gid)}
            if not kids:
                continue
            if kids <= sel:
                if gid not in wanted:
                    wanted.add(gid)
                    changed = True
            elif gid in wanted:
                wanted.discard(gid)
                changed = True
        if not changed:
            return
        try:
            self.tree.selection_set(tuple(sorted(wanted)))
        except tk.TclError:
            pass

    def _restore_selection(self, keep: set[str]) -> None:
        """重建表格后把还在的选中行恢复回来。

        以前是重建即清空选中，于是"重新下载完想接着点设为壁纸"得重新选一次。
        """
        alive = tuple(i for i in keep if self.tree.exists(i))
        if alive:
            self._in_select = True
            try:
                self.tree.selection_set(alive)
            except tk.TclError:
                pass
            finally:
                self._in_select = False
        self._selection_changed()

    def _refresh_actions(self) -> None:
        """按钮可用性完全由选中集合驱动，别在各处零散地 configure。"""
        if self._redownloading:
            self.btn_redownload.configure(state="normal", text="停止重新下载")
            self.btn_delete.configure(state="disabled", text=DELETE_LABEL)
            self.btn_apply.configure(state="disabled")
            self.btn_rate.configure(state="disabled")
            self.btn_open.configure(state="disabled")
            return

        recs = self._selected_records()
        count = len(recs)
        single = count == 1

        # 单条动作：多选时语义不明确（选中 5 条，「设为壁纸」是设哪一张？），直接禁用
        for btn in (self.btn_apply, self.btn_rate, self.btn_open):
            btn.configure(state="normal" if single else "disabled")

        # 批量动作：文案带上数量，让"这一下会影响几条"是看得见的
        for btn, label in ((self.btn_redownload, "重新下载"),
                           (self.btn_delete, DELETE_LABEL)):
            btn.configure(state="normal" if count else "disabled",
                          text=label if count < 2 else f"{label} ({count})")

        self._show_selection_info(recs)

    def _show_selection_info(self, recs: list[dict]) -> None:
        if not recs:
            # 没选中就把上一条的提示清掉（但别覆盖"还没有下载过任何壁纸"那句空状态）
            if self._rows:
                self.lbl_path.configure(text="")
            return
        if len(recs) == 1:
            rec = recs[0]
            path = Path(str(rec.get("path") or ""))
            if path.is_file():
                try:
                    size = path.stat().st_size / 1024 / 1024
                except OSError:
                    size = 0.0
                self.lbl_path.configure(text=f"{path}　（{size:.2f} MB）")
            else:
                self.lbl_path.configure(
                    text=f"{path}　— 文件已丢失，点「重新下载」可以找回")
            return
        total = sum(int(r.get("file_size") or 0) for r in recs)
        gone = sum(1 for r in recs if not Path(str(r.get("path") or "")).is_file())
        text = f"已选中 {len(recs)} 项 · 共 {total / 1024 / 1024:.1f} MB"
        if gone:
            text += f"（其中 {gone} 个文件已丢失）"
        self.lbl_path.configure(text=text)

    # ================================================================= 预览
    def _on_double_click(self, event: tk.Event) -> None:
        """双击 = 看大图。分组行不响应；文件丢了先问要不要重新下载。

        原来双击是"设为壁纸"，现在归「设为桌面壁纸」按钮管，这里只负责看。
        """
        iid = str(self.tree.identify_row(event.y) or "")
        if not iid or iid.startswith(GROUP_PREFIX):
            return
        rec = self._rows.get(iid)
        if rec is None:
            return
        path = Path(str(rec.get("path") or ""))
        if path.is_file():
            self._open_preview(path, rec)
            return
        # 下面要走"重新下载选中行"，而 redownload_selected() 读的是当前选中集合。
        # 真实操作里 Treeview 的单击已经先把这一行选上了，但别依赖这个隐式前提——
        # 选中集合一旦不是这一行，双击就会去下别的图（或什么都不做）。
        if iid not in self.tree.selection():
            try:
                self.tree.selection_set(iid)
            except tk.TclError:
                return
        if messagebox.askyesno(
            "文件已丢失",
            f"这个文件已经不在了：\n{path}\n\n要重新下载回来吗？",
            parent=self,
        ):
            self.redownload_selected()

    def _open_preview(self, path: Path, rec: dict) -> None:
        """弹大图窗。解码丢给工作线程——4K 原图在主线程解码会把界面冻住几秒。"""
        self._preview_token += 1
        token = self._preview_token
        title = str(rec.get("filename") or path.name)
        # 复用表格那套格式化，但**把占位符滤掉**：大图窗的副标题是
        # "3840x2160 · 12.34 MB · 2026-09-20 10:00"，缺一项就该少一段，
        # 而不是显示三个破折号。
        subtitle = " · ".join(part for part in (
            str(rec.get("resolution") or ""),
            _cell_size(rec, True),
            _cell_time(rec, True),
        ) if part and part != DASH)
        self.app.set_status(f"正在打开 {title} …")

        def _job() -> None:
            try:
                image = open_scaled(path, PREVIEW_MAX_W, PREVIEW_MAX_H)
            except Exception as exc:  # noqa: BLE001 - 损坏的图不该把后台线程带崩
                self.ui.post("history_preview_err", token, exc)
                return
            self.ui.post("history_preview", token, image, title, subtitle)

        self.ui.run_bg(_job)

    def _on_preview(self, token: int, image: Any, title: str, subtitle: str) -> None:
        if token != self._preview_token:
            return          # 用户已经双击了别的图，这张是迟到的，丢掉
        try:
            open_viewer(self.app, self.pal, image, title=title, subtitle=subtitle)
        except tk.TclError:
            return
        self.app.set_status(f"{title}　（滚轮缩放 · 拖动平移 · Esc 关闭）")

    def _on_preview_err(self, token: int, exc: Exception) -> None:
        if token != self._preview_token:
            return
        self.app.report_error(WallpaperError(f"打开图片失败：{exc}"))

    # ================================================================= 操作
    def apply_selected(self) -> None:
        rec = self._selected_record()
        if not rec:
            return
        path = Path(str(rec.get("path") or ""))
        if not path.is_file():
            if messagebox.askyesno(
                "文件已丢失",
                f"这个文件已经不在了：\n{path}\n\n要重新下载回来吗？",
                parent=self,
            ):
                self.redownload_selected(apply_after=True)
            return
        self._apply_wallpaper(rec, "已设为壁纸")

    def _apply_wallpaper(self, rec: dict, prefix: str) -> None:
        path = Path(str(rec.get("path") or ""))
        if not path.is_file():
            return
        try:
            # 走 service 层而不是直接 set_wallpaper：这样"被换掉的那张"会进回退栈，
            # 从历史页换壁纸之后同样能「回退上一张」。
            apply_wallpaper(path, self.cfg)
        except OSError as exc:
            self.app.report_error(WallpaperError(f"设置壁纸失败：{exc}"))
            return
        self.app.set_status(f"{prefix}：{path.name}", "ok")
        self._record_reuse(rec)

    def _record_reuse(self, rec: dict) -> None:
        """记一条"复用"的弱正样本（N23）。

        历史页「设为桌面壁纸」以前**完全不产生样本**（注释解释了"从历史页换上去
        不弹打分窗"——那个理由成立：用户只是"再用一次"，不是在评价这张图）。
        但"主动从图库里翻出一张重新用"本身是**很强的复用信号**，整个丢掉可惜。

        所以不弹窗，只记一条低权重的正样本（`REUSED_SCORE` + α×0.3）——
        见 `prefs.REUSED_ALPHA_SCALE`。

        **不抛异常**：它是附加动作，出问题不该让"壁纸已经换好了"看起来是失败。
        """
        try:
            from ..prefs import apply_rating
            apply_rating(rec, {"reused": True}, self.cfg)
        except Exception as exc:      # noqa: BLE001
            log.warning("记录「复用」样本失败（不影响换壁纸）：%s", exc)
        # 从历史页换上去的图**不弹打分窗**。这里没有"刚下载"这个语境，你是拿着
        # 一张已经打过分（或明确不打算打分）的图在翻来翻去，每次都问你一遍
        # 「这张壁纸怎么样」纯属骚扰——打分窗只属于"刚抽/刚挑回来一张新图"。
        # ⚠️ 改这里前先读一下 `app.prompt_rating` 的注释：它还会按
        # `record["applied"]` 拦掉「仅下载」。**别把这段搬到那个函数里**，
        # 那会影响 `--random` 那条"真的换了新桌面就该打分"的路，两回事。
        # 之所以显式写一条，是因为 `rec` 是历史记录（不是下载返回值），里面
        # 没有 `applied` 键——将来若有人补上这个键，这里就会开始误弹。

    # ------------------------------------------------------------ 重新打分
    def rerate_selected(self) -> None:
        """给选中的那张已下载壁纸重新打分（只更新偏好，不删文件/不回退桌面）。"""
        rec = self._selected_record()
        if not rec:
            return
        if not self.cfg.get("pref_enabled", True):
            self.app.set_status("偏好学习已关闭，无法打分", "muted")
            return
        from .rating import has_open_dialog, prompt_rerate
        if has_open_dialog():
            self.app.set_status("已有打分窗开着，请先处理它", "muted")
            return
        iid = str(rec.get("id") or "")
        # 去掉表格内部附加的 `_rating`，别把展示字段带进偏好层
        clean = {k: v for k, v in rec.items() if k != "_rating"}
        current = self._ratings.get(iid)
        initial = current.get("total") if isinstance(current, dict) else None
        old_total = initial

        def _submitted(result: dict) -> None:
            if (not isinstance(result, dict) or result.get("cancelled")
                    or result.get("skipped")):
                return
            from ..service import rerate_wallpaper
            if not rerate_wallpaper(clean, result, self.cfg):
                self.app.set_status("更新评分失败（详情见日志）", "warn")
                return
            self._ratings = self._load_ratings()
            try:
                if self.tree.exists(iid):
                    row = dict(clean)
                    row["_rating"] = self._ratings.get(iid)
                    self._rows[iid] = row
                    exists = Path(str(row.get("path") or "")).is_file()
                    self.tree.item(iid, values=row_values(row, exists=exists))
            except tk.TclError:
                pass
            try:
                new_s = f"{float(result.get('total')):g}"
            except (TypeError, ValueError):
                new_s = "?"
            old_s = f"{float(old_total):g}" if old_total is not None else "—"
            self.app.set_status(f"已更新评分：{old_s} → {new_s} 分", "ok")

        dlg = prompt_rerate(self, clean, self.cfg, initial_total=initial,
                            on_submit=_submitted)
        if dlg is None:
            self.app.set_status("无法打开重新打分窗口（详情见日志）", "warn")

    def open_selected(self) -> None:
        rec = self._selected_record()
        if not rec:
            return
        path = Path(str(rec.get("path") or ""))
        try:
            open_in_explorer(path, select_file=path.is_file())
        except OSError as exc:
            self.app.report_error(WallpaperError(f"打开资源管理器失败：{exc}"))

    # ------------------------------------------------------------ 重新下载
    def redownload_selected(self, apply_after: bool = False) -> None:
        """重新下载选中的记录。

        多条时**串行**跑，一条接一条：wallhaven 有限流（api.py 里有 429 重试），
        并发只会更快撞上限流，而瓶颈本来就在网络不在本地。串行还顺带给了"取消"
        的机会——再点一次按钮就停。
        """
        if self._redownloading:
            self._stop_redownload = True
            self.app.set_status("正在停止重新下载，等当前这条下完 …", "warn")
            return

        recs = self._selected_records()
        if not recs:
            return
        if apply_after:
            recs = recs[:1]         # 「设为壁纸」触发的补下载只可能是单条

        if not apply_after:
            existing = [r for r in recs
                        if Path(str(r.get("path") or "")).is_file()]
            if existing and not self._confirm_overwrite(existing):
                return

        self._pending_apply = apply_after
        self._redownloading = True
        self._stop_redownload = False
        self._redownload_queue = list(recs)
        self._redownload_total = len(recs)
        self._redownload_done = 0
        self._redownload_current = None
        self._redownload_failed = []
        self._refresh_actions()
        self._redownload_next()

    def _confirm_overwrite(self, existing: list[dict]) -> bool:
        if len(existing) == 1:
            body = (f"本地已经有这个文件了：\n{existing[0].get('path')}\n\n"
                    "要重新下载覆盖它吗？")
        else:
            lines = [f"其中 {len(existing)} 个本地已经有文件了：", ""]
            lines += [f"· {r.get('path')}" for r in existing[:DELETE_LIST_LIMIT]]
            if len(existing) > DELETE_LIST_LIMIT:
                lines.append(f"…等共 {len(existing)} 个")
            lines += ["", "要重新下载覆盖它们吗？"]
            body = "\n".join(lines)
        return bool(messagebox.askyesno("文件还在", body, parent=self))

    def _redownload_next(self) -> None:
        if self._stop_redownload or not self._redownload_queue:
            self._redownload_finish()
            return

        rec = self._redownload_queue.pop(0)
        self._redownload_current = rec
        iid = str(rec.get("id") or "")
        name = str(rec.get("filename") or iid)
        self.app.set_status(
            f"正在重新下载 {self._redownload_done + 1}/{self._redownload_total}：{name} …")
        self.app.set_progress(self._redownload_done / max(1, self._redownload_total))

        def _job() -> dict:
            return redownload_wallpaper(
                rec, self.cfg, self.app.client, self.app.downloader, self.store,
                on_progress=lambda done, total: self.ui.post("bytes", done, total),
                on_stage=lambda text: self.ui.post("stage", text),
            )

        self.ui.run_bg(_job, on_ok="redownload_ok", on_error="redownload_err")

    def _on_redownload_ok(self, rec: dict) -> None:
        self._redownload_done += 1
        path = Path(str(rec.get("path") or ""))
        # 只换这一行（分组或自定义排序下 add_record 会自己整表重建），别每条都
        # 整表重建——100 条记录批量下就是 100 次重建，卡到没法用。
        #
        # **批量时干脆一条都不插**：上面那句"只换这一行"只在默认视图下成立，
        # 一旦开了分组或点了列排序，`add_record` 内部就是 `refresh()`（它自己的
        # docstring 写了原因）。100 条批量重下 = 100 次整表重建 + 100 次
        # `_load_thumbs` 扫全表。结束的时候 `_redownload_finish` 本来就会统一
        # refresh 一次，中间的进度靠状态栏和进度条看就够了。
        if self._redownload_total <= 1:
            self.add_record(rec)
        if self._pending_apply:
            self._pending_apply = False
            self._apply_wallpaper(rec, "已重新下载并设为壁纸")
        else:
            self.app.set_status(f"已重新下载：{path.name}", "ok")
        self._redownload_next()

    def _on_redownload_err(self, exc: Exception) -> None:
        err = exc if isinstance(exc, WallpaperError) else WallpaperError(f"重新下载失败：{exc}")
        cur = self._redownload_current or {}
        name = str(cur.get("filename") or cur.get("id") or "?")
        self._redownload_failed.append((name, err.message))
        self._pending_apply = False
        if self._redownload_total <= 1:
            # 单条：照旧弹错误框
            self.app.report_error(err)
        else:
            # 批量：不逐条弹（10 条失败弹 10 次谁受得了），最后统一汇总
            log.error("重新下载失败：%s（%s）", name, err.message)
            self.app.set_status(f"重新下载失败：{name}", "error")
        self._redownload_next()

    def _redownload_finish(self) -> None:
        total = self._redownload_total
        done = self._redownload_done
        failed = self._redownload_failed
        stopped = self._stop_redownload

        self._redownloading = False
        self._stop_redownload = False
        self._redownload_queue = []
        self._redownload_current = None
        self.app.set_progress(None)
        self.refresh()              # 全部结束才整表重建一次
        self._refresh_actions()

        if total <= 1:
            return                  # 单条：状态栏在 _on_redownload_ok 里已经说过了

        if stopped:
            head = f"已停止：完成 {done} 个，还剩 {total - done} 个没下"
        elif failed:
            head = f"成功 {done} 个，失败 {len(failed)} 个"
        else:
            head = f"{done} 个全部重新下载完成"
        lines = [head]
        if failed:
            lines += ["", "失败的："]
            lines += [f"· {name} —— {why}" for name, why in failed[:FAIL_LIST_LIMIT]]
            if len(failed) > FAIL_LIST_LIMIT:
                lines.append(f"…等共 {len(failed)} 个")
        body = "\n".join(lines)
        if failed:
            messagebox.showwarning("重新下载结果", body, parent=self)
        else:
            messagebox.showinfo("重新下载结果", body, parent=self)

    # ------------------------------------------------------------ 删除
    def delete_selected(self) -> None:
        """把选中的本地文件移入回收站，并从历史记录里移除。

        2026-09-24 改（见 docs/fixed-defects.md D9）：以前这里是 `unlink()`
        **永久删除**，而搜索页/打分窗的「换回上一张」走的是回收站——同一个程序
        里两个"删除"行为不同，用户没法判断"删错了能不能捞回来"。现在统一进回收站。
        """
        recs = self._selected_records()
        if not recs:
            return
        if not self._confirm_delete(recs):
            return

        failed: list[tuple[str, str]] = []
        for rec in recs:
            path = Path(str(rec.get("path") or ""))
            try:
                delete_wallpaper(rec, self.cfg)
            except (WallpaperError, OSError) as exc:
                # `delete_wallpaper` 现在会为"不在保存目录里""回收站不可用"抛
                # `WallpaperError`（以前是静默 unlink，没有任何拒绝的余地）。
                why = exc.message if isinstance(exc, WallpaperError) else str(exc)
                failed.append((path.name or str(path), why))
                log.warning("移入回收站失败：%s（%s）", path, exc)
                continue
            self.store.remove(str(rec.get("id") or ""))

        ok = len(recs) - len(failed)
        self.refresh()
        if len(recs) == 1:
            if failed:
                self.app.report_error(WallpaperError(f"移入回收站失败：{failed[0][1]}"))
            else:
                name = Path(str(recs[0].get("path") or "")).name
                self.app.set_status(f"已移入回收站：{name}（可从回收站还原）", "ok")
            return

        if failed:
            lines = [f"成功移入回收站 {ok} 个，失败 {len(failed)} 个：", ""]
            lines += [f"· {name} —— {why}" for name, why in failed[:FAIL_LIST_LIMIT]]
            if len(failed) > FAIL_LIST_LIMIT:
                lines.append(f"…等共 {len(failed)} 个")
            messagebox.showwarning("移入回收站结果", "\n".join(lines), parent=self)
        self.app.set_status(
            f"已移入回收站 {ok} 个文件" + (f"，{len(failed)} 个失败" if failed else ""),
            "warn" if failed else "ok")

    def _confirm_delete(self, recs: list[dict]) -> bool:
        """每次都问，而且把要删的路径摊开。

        单条的时候原来的文案就够，但批量必须让用户能一眼扫出"有没有勾错那一条"。
        文案要说清"进的是回收站"——这条信息的价值在于用户知道**删错了还能捞回来**，
        以前写的是"不可撤销（不进回收站）"，行为和说明都变了。
        """
        total = sum(as_int(r.get("file_size"), 0) for r in recs)
        lines = [f"将把 {len(recs)} 个本地文件移入回收站，并从历史记录中移除，"
                 f"共 {total / 1024 / 1024:.1f} MB：", ""]
        lines += [f"· {r.get('path')}" for r in recs[:DELETE_LIST_LIMIT]]
        if len(recs) > DELETE_LIST_LIMIT:
            lines.append(f"…等共 {len(recs)} 个")
        lines += ["", "文件可以从 Windows 回收站还原；历史记录会一并移除。"
                      "确定继续吗？"]
        return bool(messagebox.askyesno("确认移入回收站", "\n".join(lines), parent=self))

    def _prune(self) -> None:
        removed = self.store.prune_missing()
        self.app.set_status(f"已清理 {removed} 条失效记录" if removed else "没有失效记录")
        self.refresh()

    # ================================================================= 收尾
    def cancel_pending_timers(self) -> None:
        """关窗前取消还挂着的 after 定时器。

        不取消的话窗口 destroy() 之后它们照样触发，Tcl 会打一串
        `invalid command name "..."`——纯噪音，但很容易被当成 bug。
        顺手把待写的列宽落盘，别把用户刚拖的那一下丢了。

        悬停提示自己是一个 `Toplevel`，**不跟着主窗一起销毁**，得手动收掉，
        否则关窗后屏幕上会留一个无边框的小方块。
        """
        if self.tip is not None:
            self.tip.destroy()
            self.tip = None
        if self._cols_job is None:
            return
        self._cancel_col_job()
        try:
            self._save_col_widths()
        except tk.TclError:
            pass

    # ================================================================= 工具
def _parse_added(text: Any) -> datetime | None:
    """解析记录里的 `added_at`。读不出来返回 None（调用方当"时间未知"处理）。

    老记录可能是别的时间格式（手工改过、别的版本写的）——**解析失败只影响
    那一条的时间过滤**，不该把整个筛选弄崩。
    """
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None


def _record_matches(rec: dict, keyword: str) -> bool:
    """这条记录里有没有 `keyword`（调用方已经 lower 过）。

    搜的是"用户可能记得住的东西"：关键词、文件名、子目录、作者、分辨率、原页面地址。
    **标签也要搜**——"我存过一张带 forest 标签的图"是很自然的找法，
    漏掉它等于少了一半命中率。
    """
    fields = [rec.get("keyword"), rec.get("filename"), rec.get("subdir"),
              rec.get("uploader"), rec.get("resolution"), rec.get("page_url")]
    tags = rec.get("tags")
    if isinstance(tags, list):
        fields.extend(tags)
    for value in fields:
        if value and keyword in str(value).lower():
            return True
    return False



