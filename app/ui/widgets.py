"""可复用控件：自适应列数 + 无限滚动的缩略图网格。

**这个控件的核心约束是"数据全留、格子回收"**（2026-09-24 起，见
`docs/fixed-defects.md` D7）：

* `_items` / `_order` / `_index` / `_photos` / `_downloaded` 是**逻辑数据**，
  一直保留（都是小对象），所以"某张图在不在网格里"永远问得出来；
* `_cells`（真正的 `Frame` + 3 个 `Label`）**只给视口附近的行建**，滚远了就
  `destroy()` 掉，滚回来再重建。

为什么非做不可：以前 `_cells` 只增不减，无限滚动到第 N 页就是 N×24 个 widget
加等量 `PhotoImage`。搜索页是全程序使用频次最高的页面，长滚动之后内存和
`_relayout()` 的 O(n) 都会咬人。

⚠️ **回收一旦出任何问题就永久退回"全部保留"**（`_recycling = False`）。
它是省资源的优化，不该成为"页面变空白"的原因——宁可多占内存。
"""
from __future__ import annotations

import tkinter as tk
from collections import OrderedDict
from collections.abc import Callable
from tkinter import ttk
from typing import Any

from PIL import Image, ImageTk

from ..config import as_int
from ..logsetup import get_logger
from . import theme

log = get_logger("ui.widgets")

# 本地二次排序（#22）支持的键 → (显示名, 取值函数名)。
#
# 为什么要有这个：服务端 `sorting` 只有 favorites / views / date_added / random
# 这几档，用户想"把这一页按分辨率从大到小排"做不到。本地排序是纯内存操作，
# **不需要再发请求**，所以代价几乎为零。
LOCAL_SORTS: tuple[tuple[str, str], ...] = (
    ("", "按服务端顺序"),
    ("favorites", "收藏数"),
    ("views", "浏览量"),
    ("pixels", "分辨率（像素总数）"),
    ("size", "文件大小"),
)


def iter_wrapped_hints(root: tk.Misc, exclude: tk.Misc | None = None) -> list[ttk.Label]:
    """找出容器里所有「带折行」的灰色提示标签。

    只收集原本就设了 `wraplength` 的（长说明文字），不碰短小的行内标签
    （如「共 N 张」），否则它们会被压成两行。
    """
    out: list[ttk.Label] = []

    def walk(widget: tk.Misc) -> None:
        for child in widget.winfo_children():
            if exclude is not None and child is exclude:
                continue
            try:
                if (isinstance(child, ttk.Label)
                        and str(child.cget("style")) == "Hint.TLabel"):
                    try:
                        wrap = float(child.cget("wraplength") or 0)
                    except (TypeError, ValueError):
                        wrap = 0.0
                    try:
                        text = str(child.cget("text") or "")
                    except tk.TclError:
                        text = ""
                    # 长说明文字（原本有 wraplength，或文本本身就超过一行）才收；
                    # 「共 N 张」这类短行内标签不动。
                    if wrap > 0 or len(text) > 24:
                        out.append(child)
            except tk.TclError:
                pass
            walk(child)

    walk(root)
    return out


def bind_dynamic_wrap(container: tk.Misc, labels: list[ttk.Label], *,
                      padding: int = 40, min_width: int = 240) -> None:
    """让提示标签的 `wraplength` 跟着容器宽度走（窗口缩放后重新排版）。

    固定 `wraplength=760` 的毛病：窗口变宽时文字仍提前在 760px 处折断，
    变窄时又可能溢出容器；固定像素还不随 DPI/字号变化。这里改成
    「容器宽度 - padding」，并按 2px 阈值去重，避免 Configure 回环。
    """
    labels = list(labels)
    if not labels:
        return
    state: dict[str, int | None] = {"wrap": None}

    def _apply(width: int) -> None:
        if width <= 1:
            return
        wrap = max(int(min_width), int(width) - int(padding))
        if state["wrap"] is not None and abs(wrap - int(state["wrap"])) < 2:
            return
        state["wrap"] = wrap
        for lbl in labels:
            try:
                lbl.configure(wraplength=wrap, justify="left")
            except tk.TclError:
                pass

    def _on_configure(event: tk.Event) -> None:
        if event.widget is container:
            _apply(int(event.width))

    container.bind("<Configure>", _on_configure, add="+")
    try:
        container.after_idle(lambda: _apply(container.winfo_width()))
    except tk.TclError:
        pass


def open_scaled(path, width: int, height: int) -> Image.Image:
    """打开图片并等比缩放到给定框内。

    线程安全，但**必须在工作线程里调用**：解码 + LANCZOS 重采样是纯 CPU 活，
    放在主线程（UI 事件回调里）会让界面明显卡住。

    先 `draft()` 再 `load()`：JPEG 支持按 1/2、1/4、1/8 降采样解码，
    对 3840x2160 这种大图做 240x135 缩略图，解码量能降一个数量级。
    源图本来就接近目标尺寸时 draft 不起作用（wallhaven 的缩略图约 640x400，
    这里就是空操作），多这一步没有代价。其它格式 draft 也是空操作。
    请求 2 倍目标尺寸是为了给后面的 LANCZOS 留够重采样余量——宁可多解码一点，
    也不要把图缩得刚好等于目标尺寸、让重采样失去余量。
    """
    img = Image.open(path)
    img.draft("RGB", (width * 2, height * 2))
    img.load()
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGB")
    img.thumbnail((width, height), Image.LANCZOS)
    return img


def placeholder_image(width: int, height: int, color: str) -> Image.Image:
    return Image.new("RGB", (width, height), color)


def _caption_text(item: dict) -> str:
    """格子下面那行小字：分辨率 + 收藏数（backlog #16）。

    收藏数是**搜索接口免费返回**的，而挑图时"这张有多少人收藏"是最有用的一个
    参考量——以前那行只有分辨率，等于没给任何决策信息。
    """
    res = str(item.get("resolution") or "")
    fav = as_int(item.get("favorites"), 0)
    if fav > 0:
        return f"{res} · 收藏 {fav}" if res else f"收藏 {fav}"
    return res


class ThumbGrid(ttk.Frame):
    """缩略图网格：随宽度自适应列数，滚到底自动请求下一页。"""

    THUMB_W = 240
    THUMB_H = 135
    GAP = 8

    # 同时保留多少"活"的格子（按行算），以及视口外上下各多留几行。
    # 12 行 ≈ 3~4 屏，滚动时不会看到空白；60 个格子对 Tk 来说毫无压力。
    MAX_LIVE_ROWS = 12
    ROW_BUFFER = 2
    # PhotoImage 的 LRU 上限。一张 240×135 约 130KB，600 张约 78MB。
    # 回收格子时**不回收图片**（那样滚回去会变空白），但也不能无限攒。
    MAX_PHOTOS = 600

    def __init__(self, master: tk.Misc, pal: dict[str, str], *,
                 on_select: Callable[[dict], None],
                 on_open: Callable[[dict], None],
                 on_need_more: Callable[[], None] | None = None,
                 on_hover: Callable[[dict | None], None] | None = None,
                 on_need_photo: Callable[[dict], None] | None = None,
                 on_context: Callable[[dict], None] | None = None) -> None:
        super().__init__(master, style="TFrame")
        self.pal = pal
        self.on_select = on_select
        self.on_open = on_open
        self.on_need_more = on_need_more
        self.on_hover = on_hover
        # 重建的格子如果手上没有这张缩略图，就通过它让宿主去补一张。
        # 传 None 表示"没有就算了"，格子会先显示占位色块。
        self.on_need_photo = on_need_photo
        # 右键：宿主负责弹菜单（控件自己不认识"喜欢 / 不喜欢"这些语义）。
        self.on_context = on_context

        self._cells: dict[str, dict[str, Any]] = {}
        # `_all_order` = 加入顺序（**源头**，只增不减）；`_order` = 当前显示顺序
        # （过滤 + 本地排序之后的结果）。分开存是为了"关掉过滤/换回服务端顺序"
        # 能原样恢复——直接改 `_order` 就回不去了。
        self._all_order: list[str] = []
        self._order: list[str] = []
        self._index: dict[str, int] = {}
        self._photos: OrderedDict[str, ImageTk.PhotoImage] = OrderedDict()
        self._items: dict[str, dict] = {}
        self._downloaded: set[str] = set()
        self._cols = 0
        self._selected: str | None = None
        # 多选（#21）：`_multi` 是全部选中项，`_selected` 是"主选中项"（预览面板看它）
        self._multi: set[str] = set()
        self._anchor: str | None = None      # Shift 连选的起点
        # 过滤（#23）与本地排序（#22）
        #
        # `_filter` 是**谓词**而不是"要保留的 id 集合"：集合在翻页时会过期
        # ——新来的图不在集合里，会被整批过滤掉。谓词则天然对新数据也成立。
        self._filter: Callable[[dict], bool] | None = None
        self._sort_key = ""
        self._sort_desc = True
        self._loading_more = False
        self._row_h = 0            # 实测的行高；0 = 还没测出来
        self._recycling = True     # 回收失败一次就永久关掉，退回"全部保留"

        self._ph_img = placeholder_image(self.THUMB_W, self.THUMB_H, pal["thumb_bg"])
        self._ph_photo = ImageTk.PhotoImage(self._ph_img)

        self.canvas = tk.Canvas(self, highlightthickness=0, bd=0, bg=pal["bg"])
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self._on_scroll_set)
        self.vbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.inner = tk.Frame(self.canvas, bg=pal["bg"])
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")

        # 上下两块"留白"，用来在只渲染一部分行的情况下**撑住滚动区域**。
        # 没有它们的话 grid 会把没有格子的行压成 0 高，滚动条会越滚越短。
        self._pad_top = tk.Frame(self.inner, bg=pal["bg"], height=0)
        self._pad_bottom = tk.Frame(self.inner, bg=pal["bg"], height=0)
        for pad in (self._pad_top, self._pad_bottom):
            pad.grid_propagate(False)

        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Enter>", self._bind_wheel)
        self.canvas.bind("<Leave>", self._unbind_wheel)

        self.empty_label = tk.Label(
            self.canvas, text="", bg=pal["bg"], fg=pal["muted"],
            font=theme.font(10), justify="center", wraplength=520,
        )

    # ------------------------------------------------------------ 数据
    def clear(self) -> None:
        for iid in list(self._cells):
            self._drop_cell(iid)
        self._all_order.clear()
        self._order.clear()
        self._index.clear()
        self._photos.clear()
        self._items.clear()
        self._downloaded.clear()
        self._selected = None
        self._multi.clear()
        self._anchor = None
        self._loading_more = False
        self._row_h = 0
        for pad in (self._pad_top, self._pad_bottom):
            try:
                pad.configure(height=0)
                pad.grid_forget()
            except tk.TclError:
                pass
        try:
            self.canvas.yview_moveto(0)
        except tk.TclError:
            pass

    def add_items(self, items: list[dict]) -> list[str]:
        """追加一批结果，返回新加入的 id 列表。

        **只登记数据，不建格子**——格子交给 `_sync_live_cells()` 按视口位置建，
        这样"加载了 20 页但只看第 1 页"时不会白建 480 个 widget。

        新来的图**按当前过滤条件**决定进不进 `_order`（"只看未下载"开着时，
        已下载的直接不显示），但**不重新排序**——排序只在用户主动改排序方式、
        或重新搜索时生效。否则每翻一页都会把滚到一半的列表重排一遍，
        用户的滚动位置就废了。
        """
        new_ids: list[str] = []
        for it in items:
            iid = str(it.get("id") or "")
            if not iid or iid in self._items:
                continue
            self._items[iid] = it
            self._all_order.append(iid)
            new_ids.append(iid)
            if self._filter is None or self._filter(it):
                self._index[iid] = len(self._order)
                self._order.append(iid)
        if self._cols:
            self._sync_live_cells()
        return new_ids

    # ------------------------------------------------------------ 过滤 / 本地排序
    def set_filter(self, keep: Callable[[dict], bool] | None) -> None:
        """只显示让 `keep(item)` 为真的图；传 None 表示不过滤（#23 的「只看未下载」）。

        收的是**谓词**而不是 id 集合：集合在翻页时会过期（新来的图不在集合里，
        会被整批滤掉），谓词对新数据天然成立。

        过滤是在 `_all_order` 上做的，所以关掉之后原来那些图原样回来——
        数据一直留着，只是不进 `_order`。
        """
        self._filter = keep
        self._rebuild_order()

    def set_sort(self, key: str, desc: bool = True) -> None:
        """本地二次排序（backlog #22）。`key` 为空串 = 回到服务端给的顺序。"""
        self._sort_key = str(key or "")
        self._sort_desc = bool(desc)
        self._rebuild_order()

    def sort_key(self) -> tuple[str, bool]:
        return (self._sort_key, self._sort_desc)

    def _sort_value(self, iid: str) -> float:
        """本地排序的取值。取不到就当 0（沉底），别让一条脏数据把排序搞崩。"""
        item = self._items.get(iid) or {}
        key = self._sort_key
        if key == "favorites":
            return float(as_int(item.get("favorites"), 0))
        if key == "views":
            return float(as_int(item.get("views"), 0))
        if key == "size":
            return float(as_int(item.get("file_size"), 0))
        if key == "pixels":
            # 分辨率按**像素总数**比，而不是拿 "5120x1440" 这种字符串比大小
            # （字符串比的话 "5120x1440" < "3840x2160"，完全反了）
            return float(as_int(item.get("dimension_x"), 0)
                         * as_int(item.get("dimension_y"), 0))
        return 0.0

    def _rebuild_order(self) -> None:
        """按当前过滤 + 排序重算显示顺序，并重建全部格子。

        顺序变了之后"停在原来的滚动位置"已经没有意义（那一屏内容整个换了），
        所以滚回顶部。
        """
        ids = [i for i in self._all_order
               if self._filter is None or self._filter(self._items[i])]
        if self._sort_key:
            ids.sort(key=self._sort_value, reverse=self._sort_desc)
        self._order = ids
        self._index = {iid: i for i, iid in enumerate(ids)}
        for iid in list(self._cells):
            self._drop_cell(iid)
        # 过滤可能把选中的图藏起来 → 顺手清掉失效的选中项
        self._multi &= set(ids)
        if self._selected not in self._multi:
            self._selected = next(iter(self._multi), None)
        if self._cols:
            self._sync_live_cells()
        try:
            self.canvas.yview_moveto(0)
        except tk.TclError:
            pass

    def show_message(self, text: str, color_key: str = "muted") -> None:
        """在网格中央显示一段提示（无结果 / 错误 / 引导）。"""
        self.empty_label.configure(text=text, fg=self.pal[color_key])
        self.empty_label.place(relx=0.5, rely=0.42, anchor="center")

    def hide_message(self) -> None:
        self.empty_label.place_forget()

    def set_photo(self, image_id: str, image: Image.Image) -> None:
        """收下一张缩略图。**没有对应格子也照样缓存**（滚回来时要用）。"""
        iid = str(image_id)
        try:
            photo = ImageTk.PhotoImage(image)
        except Exception as exc:      # noqa: BLE001 - 单张转换失败不该影响整批
            log.warning("缩略图转成 PhotoImage 失败 %s：%s", iid, exc)
            return
        self._photos[iid] = photo
        self._photos.move_to_end(iid)
        while len(self._photos) > self.MAX_PHOTOS:
            self._photos.popitem(last=False)
        cell = self._cells.get(iid)
        if cell:
            try:
                cell["img_label"].configure(image=photo)
            except tk.TclError:
                pass

    def mark_downloaded(self, image_id: str, downloaded: bool = True) -> None:
        """给格子打/撤「已下载」角标。

        状态存在 `_downloaded` 里而不是只画到格子上：格子可能正被回收着，
        只画上去的话滚回来角标就没了。
        """
        iid = str(image_id)
        if downloaded:
            self._downloaded.add(iid)
        else:
            self._downloaded.discard(iid)
        cell = self._cells.get(iid)
        if not cell:
            return
        try:
            if downloaded:
                cell["badge"].place(relx=1.0, rely=0.0, anchor="ne", x=-4, y=4)
            else:
                cell["badge"].place_forget()
        except tk.TclError:
            pass

    def set_loading_more(self, loading: bool) -> None:
        self._loading_more = loading

    def get_selected(self) -> dict | None:
        if self._selected is None:
            return None
        return self._items.get(self._selected)

    def all_items(self) -> list[dict]:
        """所有已加载的图（**不管当前过滤 / 排序**），按加入顺序。

        给"只看未下载"算过滤集合用：它要看的正是"哪些已经下载过"，
        而当前显示集合可能已经被过滤过了。
        """
        return [self._items[i] for i in self._all_order if i in self._items]

    def count(self) -> int:
        return len(self._order)

    def loaded_count(self) -> int:
        """已加载的总数（含被过滤掉的）。状态栏用得上。"""
        return len(self._all_order)

    # ------------------------------------------------------------ 格子生命周期
    def _row_of(self, iid: str) -> int:
        cols = max(1, self._cols)
        return self._index.get(iid, 0) // cols

    def _rows(self) -> int:
        if not self._cols or not self._order:
            return 0
        return (len(self._order) + self._cols - 1) // self._cols

    def _make_cell(self, item: dict, iid: str) -> None:
        frame = tk.Frame(self.inner, bg=self.pal["panel"],
                         highlightthickness=2, highlightbackground=self.pal["border"],
                         highlightcolor=self.pal["border"], bd=0, cursor="hand2")
        img_label = tk.Label(frame, image=self._ph_photo, bg=self.pal["thumb_bg"],
                             bd=0, cursor="hand2")
        img_label.pack(padx=2, pady=(2, 0))

        caption = tk.Label(
            frame, text=_caption_text(item),
            bg=self.pal["panel"], fg=self.pal["muted"],
            font=theme.font(8), cursor="hand2",
        )
        caption.pack(fill="x", pady=(2, 2))

        badge = tk.Label(frame, text="已下载", bg=self.pal["accent_soft"],
                         fg=self.pal["accent"], font=theme.font(7), padx=4)

        widgets = [frame, img_label, caption, badge]
        for w in widgets:
            # 单击要把 event 传进去：Ctrl / Shift 的修饰键状态在它身上（#21 多选）
            w.bind("<Button-1>", lambda e, i=iid: self._click(i, e))
            w.bind("<Double-Button-1>", lambda _e, i=iid: self._double(i))
            w.bind("<Button-3>", lambda _e, i=iid: self._context(i))
            w.bind("<Enter>", lambda _e, i=iid: self._hover(i))
            w.bind("<Leave>", lambda _e: self._hover(None))

        self._cells[iid] = {
            "frame": frame, "img_label": img_label,
            "caption": caption, "badge": badge,
        }

        # 重建时把"逻辑状态"补画回去：图、选中框、已下载角标
        photo = self._photos.get(iid)
        if photo is not None:
            try:
                img_label.configure(image=photo)
            except tk.TclError:
                pass
        elif self.on_need_photo is not None:
            # 图被 LRU 淘汰了（或者这张的缩略图还没到）→ 让宿主去补一张。
            # 不补的话滚回来的格子会永远停在占位色块上。
            try:
                self.on_need_photo(item)
            except Exception as exc:      # noqa: BLE001
                log.debug("请求补缩略图失败 %s：%s", iid, exc)
        if iid in self._multi:
            try:
                frame.configure(highlightbackground=self.pal["accent"])
            except tk.TclError:
                pass
        if iid in self._downloaded:
            try:
                badge.place(relx=1.0, rely=0.0, anchor="ne", x=-4, y=4)
            except tk.TclError:
                pass

    def _drop_cell(self, iid: str) -> None:
        """销毁一个格子的 widget，但**不动**它的数据与图片缓存。"""
        cell = self._cells.pop(str(iid), None)
        if cell is None:
            return
        try:
            cell["frame"].destroy()
        except tk.TclError:
            pass

    # ------------------------------------------------------------ 回收 / 布局
    def _sync_live_cells(self) -> None:
        """按视口位置重建/回收格子。**失败就退回"全部保留"。**"""
        if not self._cols or not self._order or not self._recycling:
            return
        try:
            self._sync_live_cells_inner()
        except Exception as exc:      # noqa: BLE001
            self._recycling = False
            log.warning("缩略图格子回收失败，本次起改为全部保留（不影响功能）：%s",
                        exc)

    def _sync_live_cells_inner(self) -> None:
        rows = self._rows()
        if rows <= 0:
            return
        first, last = self._visible_rows()
        lo = max(0, first - self.ROW_BUFFER)
        hi = min(rows - 1, last + self.ROW_BUFFER)
        # 视口本身比预留窗口还高（超高分辨率 / 窗口最大化）→ 至少铺满视口
        hi = max(hi, min(rows - 1, lo + self.MAX_LIVE_ROWS - 1))

        keep = set(range(lo, hi + 1))
        for iid in [i for i in self._cells if self._row_of(i) not in keep]:
            self._drop_cell(iid)
        for row in range(lo, hi + 1):
            start = row * self._cols
            for idx in range(start, min(start + self._cols, len(self._order))):
                iid = self._order[idx]
                if iid not in self._cells:
                    item = self._items.get(iid)
                    if item is not None:
                        self._make_cell(item, iid)
        self._grid_live_cells()

    def _visible_rows(self) -> tuple[int, int]:
        """视口当前覆盖到第几行到第几行（0 起，闭区间）。"""
        rows = self._rows()
        if rows <= 0:
            return (0, -1)
        if self._measure_row_h() <= 0:
            # 行高还没测出来（还没有任何格子被渲染过）→ 先铺最前面几行
            return (0, min(rows - 1, self.MAX_LIVE_ROWS - 1))
        try:
            top, bottom = self.canvas.yview()
        except tk.TclError:
            return (0, min(rows - 1, self.MAX_LIVE_ROWS - 1))
        # 用比例乘行数，而不是像素除行高：scrollregion 的高度会随留白变化，
        # 比例换算对"垫了多少"不敏感，少一处会算错的中间量。
        first = int(top * rows)
        last = int(bottom * rows)
        return (max(0, first), min(rows - 1, max(first, last)))

    def _measure_row_h(self) -> int:
        """实测一行有多高（含行间距）。测不出来返回 0。

        ⚠️ **格子刚建出来时几何还没算过，`winfo_reqheight()` 会返回 1**——
        所以第一次测不到就 `update_idletasks()` 把几何算出来再试一次。
        这一步只在 `_row_h` 还是 0 的时候发生（测到一次就缓存住了）。

        实测踩到过：不加这一步的话 `_grid_live_cells()` 会以为"行高未知"，
        于是一个格子都不摆，搜索页看起来是**一片空白**。
        """
        if self._row_h:
            return self._row_h
        height = self._probe_row_height()
        if height <= 0:
            try:
                self.update_idletasks()
            except tk.TclError:
                return 0
            height = self._probe_row_height()
        return height

    def _probe_row_height(self) -> int:
        """扫一遍现有格子，取第一个能用的高度。没有就 0。"""
        for cell in self._cells.values():
            try:
                height = int(cell["frame"].winfo_reqheight())
            except tk.TclError:
                return 0
            if height > 1:
                self._row_h = height + self.GAP
                return self._row_h
        return 0

    def _grid_live_cells(self) -> None:
        """把活格子摆到网格上，并用上下留白把没渲染的行"垫"出来。"""
        if not self._cells or not self._cols:
            return
        row_h = self._measure_row_h()
        lo = min(self._row_of(i) for i in self._cells)
        hi = max(self._row_of(i) for i in self._cells)
        rows = self._rows()

        # **无论行高测没测出来，格子都要摆**：不摆就是一片空白。
        for iid, cell in self._cells.items():
            idx = self._index.get(iid)
            if idx is None:
                continue
            try:
                cell["frame"].grid(row=idx // self._cols - lo + 1,
                                   column=idx % self._cols,
                                   padx=self.GAP // 2, pady=self.GAP // 2,
                                   sticky="n")
            except tk.TclError:
                continue
        if row_h <= 0:
            # 行高还不知道 → 这次先不垫留白（滚动区域会暂时偏短），
            # 下一次滚动 / Configure 会带着测好的行高再来一次。
            return
        try:
            self._pad_top.configure(height=max(0, lo * row_h))
            self._pad_top.grid(row=0, column=0,
                               columnspan=max(1, self._cols), sticky="ew")
            self._pad_bottom.configure(height=max(0, (rows - hi - 1) * row_h))
            self._pad_bottom.grid(row=hi - lo + 2, column=0,
                                  columnspan=max(1, self._cols), sticky="ew")
        except tk.TclError:
            pass

    # ------------------------------------------------------------ 交互
    # 修饰键掩码（Tk 的 `event.state`）。只认 Ctrl / Shift，其余位一概忽略。
    _CTRL_MASK = 0x0004
    _SHIFT_MASK = 0x0001

    def _click(self, image_id: str, event: tk.Event | None = None) -> None:
        """单击：普通点 = 单选；`Ctrl` 点 = 加/减选；`Shift` 点 = 从锚点连选。

        多选是为了"批量仅下载"（backlog #21）——搜索页原来是纯单选模型。
        **选中的集合就是操作目标**，和历史页的约定一致。
        """
        state = int(getattr(event, "state", 0) or 0)
        if state & self._CTRL_MASK:
            self._toggle_multi(image_id)
        elif state & self._SHIFT_MASK and self._anchor:
            self._range_select(self._anchor, image_id)
        else:
            self._set_single(image_id)
        item = self._items.get(image_id)
        if item:
            self.on_select(item)

    def _double(self, image_id: str) -> None:
        item = self._items.get(image_id)
        if item:
            self._set_single(image_id)
            self.on_open(item)

    def _hover(self, image_id: str | None) -> None:
        if self.on_hover:
            self.on_hover(self._items.get(image_id) if image_id else None)

    def _context(self, image_id: str) -> None:
        """右键：把这张图交给宿主去弹菜单。

        **不顺手选中它**：选中会触发预览面板去拉原图（10–30MB）。
        右键只是想快速标一下喜好，不该顺手花掉一次下载。
        """
        item = self._items.get(image_id)
        if item and self.on_context is not None:
            self.on_context(item)

    # ------------------------------------------------------------ 选中集合
    def _set_single(self, image_id: str) -> None:
        iid = str(image_id)
        self._multi = {iid}
        self._selected = iid
        self._anchor = iid
        self._paint_selection()

    def _toggle_multi(self, image_id: str) -> None:
        iid = str(image_id)
        if iid in self._multi:
            self._multi.discard(iid)
            if self._selected == iid:
                self._selected = next(iter(self._multi), None)
        else:
            self._multi.add(iid)
            self._selected = iid
        self._anchor = iid
        self._paint_selection()

    def _range_select(self, anchor: str, image_id: str) -> None:
        """从锚点到这一张之间全选上（按**当前显示顺序**，不是加入顺序）。"""
        try:
            first = self._order.index(anchor)
            last = self._order.index(str(image_id))
        except ValueError:
            # 锚点被过滤掉了之类 → 退化成单选，别什么都不做
            self._set_single(image_id)
            return
        lo, hi = (first, last) if first <= last else (last, first)
        self._multi = set(self._order[lo:hi + 1])
        self._selected = str(image_id)
        self._paint_selection()

    def _paint_selection(self) -> None:
        """按 `_multi` 重画活格子的边框。

        只在"选中集合变了"时调——它要遍历所有活格子，不该挂在滚动路径上
        （`_make_cell` 会自己按 `_multi` 画新格子，所以滚动不需要它）。
        """
        for iid, cell in self._cells.items():
            try:
                cell["frame"].configure(
                    highlightbackground=(self.pal["accent"] if iid in self._multi
                                         else self.pal["border"]))
            except tk.TclError:
                continue

    def select(self, image_id: str) -> None:
        """程序化选中（等价于一次普通单击）。"""
        self._set_single(image_id)

    def selected_items(self) -> list[dict]:
        """当前选中的图，**按显示顺序**返回。多选时给批量动作用。"""
        out: list[dict] = []
        for iid in self._order:
            if iid in self._multi:
                item = self._items.get(iid)
                if item is not None:
                    out.append(item)
        return out

    def selected_count(self) -> int:
        return len(self._multi)

    def clear_selection(self) -> None:
        self._multi.clear()
        self._selected = None
        self._anchor = None
        self._paint_selection()

    def _on_scroll_set(self, first: str, last: str) -> None:
        self.vbar.set(first, last)
        # 拖滚动条、滚轮、程序滚动都会走到这里，统一在这里判断
        # "要不要加载下一页"和"要不要回收/重建格子"
        self._maybe_need_more()
        self._sync_live_cells()

    def _on_canvas_configure(self, event: tk.Event) -> None:
        try:
            self.canvas.itemconfigure(self._win, width=event.width)
        except tk.TclError:
            pass
        cols = self._compute_cols(event.width)
        if cols != self._cols:
            self._cols = cols
            # 列数一变，每张图的行号全变了 → 现有格子的归属要重新算一遍。
            # 直接清空重来最省事，而且不会留下"上一轮的格子还挂在那儿"。
            for iid in list(self._cells):
                self._drop_cell(iid)
            self._sync_live_cells()
        try:
            self.empty_label.configure(wraplength=max(240, event.width - 80))
        except tk.TclError:
            pass

    def _compute_cols(self, width: int) -> int:
        usable = max(1, width - 4)
        return max(1, usable // (self.THUMB_W + self.GAP))

    def _on_inner_configure(self, _event: tk.Event) -> None:
        # 只按内层 frame 算滚动区域。用 bbox("all") 会把浮在上面的
        # 欢迎页快捷标签也算进去，导致空网格也冒出滚动条。
        try:
            bbox = self.canvas.bbox(self._win)
            self.canvas.configure(scrollregion=bbox or (0, 0, 0, 0))
        except tk.TclError:
            pass

    def _bind_wheel(self, _event: tk.Event) -> None:
        self.canvas.bind_all("<MouseWheel>", self._on_wheel)

    def _unbind_wheel(self, _event: tk.Event) -> None:
        self.canvas.unbind_all("<MouseWheel>")

    def _on_wheel(self, event: tk.Event) -> None:
        self.canvas.yview_scroll(int(-event.delta / 120), "units")
        self._maybe_need_more()
        self._sync_live_cells()

    def _maybe_need_more(self) -> None:
        if not self.on_need_more or self._loading_more:
            return
        if not self._is_scrollable():
            return
        try:
            _top, bottom = self.canvas.yview()
        except tk.TclError:
            return
        # 注意不能写成 `bottom < 1.0`：真滚到底时 bottom 恰好是 1.0，
        # 那个条件会把唯一需要加载的情况排除掉。
        if bottom >= 0.92:
            self.on_need_more()

    def _is_scrollable(self) -> bool:
        """内容比视口高才算"能滚"，否则到底了也不该继续加载。"""
        try:
            bbox = self.canvas.bbox(self._win)
            if not bbox:
                return False
            return (bbox[3] - bbox[1]) > self.canvas.winfo_height() + 8
        except tk.TclError:
            return False
