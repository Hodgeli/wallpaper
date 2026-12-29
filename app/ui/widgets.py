"""可复用控件：等高行缩略图网格（Justified Gallery）。

**核心约束是"数据全留、格子回收"**（2026-09-24 起，见 `docs/fixed-defects.md` D7）：

* `_items` / `_order` / `_index` / `_photos` / `_downloaded` 是**逻辑数据**，
  一直保留（都是小对象），所以"某张图在不在网格里"永远问得出来；
* `_cells`（真正的 `Frame` + 图片 Label + 角标）**只给视口附近的行建**，
  滚远了就 `destroy()` 掉，滚回来再重建。

布局（2026-12-29 改）：不同比例（横屏 / 竖屏 / 超宽）混排时不再用固定列宽
的方格——竖屏会缩成一条、超宽上下留大洞。现在按「等高行」排：
每一行先按目标行高估算宽度，攒满一行后整行等比缩放到容器宽度；最后一行
不够满就按目标行高左对齐，不强行拉大。图片完整显示、不裁剪。

缩略图本身在解码线程里就按目标槽位尺寸缩放好，并把底部文字条（半透明底 +
分辨率 · 收藏）直接画进图片里——Tk 的 Label 不支持真半透明，烘焙进图片是最
稳的做法，也省掉了一个会随布局错位的文字 Label。
"""
from __future__ import annotations

import os
import tkinter as tk
from collections import OrderedDict
from collections.abc import Callable
from tkinter import ttk
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageTk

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

# 缩略图大小设置 → 目标行高（像素，100% 缩放下的逻辑值）
THUMB_TARGET_H: dict[str, int] = {"small": 130, "medium": 170, "large": 220}
THUMB_GAP = 8
THUMB_PAD = 6
THUMB_BORDER = 4          # 2px 选中框 × 2 边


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
    """图片底部文字：分辨率 + 收藏数（backlog #16）。"""
    res = str(item.get("resolution") or "")
    fav = as_int(item.get("favorites"), 0)
    if fav > 0:
        return f"{res} · 收藏 {fav}" if res else f"收藏 {fav}"
    return res


# --------------------------------------------------------------------- 等高行布局
def _item_aspect(item: dict) -> float:
    """从搜索结果取宽高比；缺失/脏数据时退回 16:9。极端比例夹到 [0.25, 6]。"""
    try:
        w = float(item.get("dimension_x") or 0)
        h = float(item.get("dimension_y") or 0)
    except (TypeError, ValueError):
        w = h = 0.0
    if w <= 0 or h <= 0:
        text = str(item.get("resolution") or "").strip().lower().replace(" ", "")
        a, sep, b = text.partition("x")
        if sep and a.isdigit() and b.isdigit():
            w, h = float(a), float(b)
    if w <= 0 or h <= 0:
        return 16 / 9
    return max(0.25, min(6.0, w / h))


def layout_justified(items: list[dict], width: int, *,
                     target_h: int = 170,
                     gap: int = THUMB_GAP,
                     pad: int = THUMB_PAD,
                     border: int = THUMB_BORDER) -> tuple[list[dict], int]:
    """把一串图片排成等高行。返回 `(rows, total_height)`。

    每行是 `{"y", "card_h", "slots": [{"iid", "x", "y", "img_w", "img_h",
    "card_w", "card_h"}, ...]}`。规则：
      * 按顺序攒图，估算宽度达到容器可用宽度就收行；
      * 非最后一行（后面还有图）整行等比缩放铺满可用宽度，行高夹在
        `[target_h*0.72, target_h*1.35]`，避免某一行特别高或特别矮；
      * 最后一行如果没攒满，按目标行高左对齐、不拉伸；
      * 单张极端超宽图单独成行时按可用宽度反算高度，不产生横向溢出。
    """
    usable = max(1, int(width) - 2 * int(pad))
    if usable <= 0 or not items:
        return [], 0
    min_h = max(60.0, float(target_h) * 0.72)
    max_h = max(min_h, float(target_h) * 1.35)
    rows: list[dict] = []
    idx = 0
    y = int(pad)
    total = len(items)
    while idx < total:
        row_items: list[dict] = []
        aspects: list[float] = []
        sum_a = 0.0
        while idx < total:
            it = items[idx]
            a = _item_aspect(it)
            n_next = len(row_items) + 1
            est_next = ((sum_a + a) * target_h
                        + border * n_next + gap * (n_next - 1))
            if row_items and est_next > usable:
                break
            row_items.append(it)
            aspects.append(a)
            sum_a += a
            idx += 1
            est = sum_a * target_h + border * len(row_items) + gap * (len(row_items) - 1)
            if est >= usable:
                break
        n = len(row_items)
        if n == 0:
            break
        est = sum_a * target_h + border * n + gap * (n - 1)
        # 后面还有图 → 这一行必须拉伸铺满；只有最后一行且没攒满才左对齐
        full = (idx < total) or (est >= usable)
        usable_imgs = max(1.0, usable - border * n - gap * (n - 1))
        if full:
            h = usable_imgs / sum_a if sum_a > 0 else float(target_h)
            h = max(min_h, min(max_h, h))
            if h * sum_a > usable_imgs:
                h = usable_imgs / sum_a
        else:
            h = float(target_h)
            if h * sum_a > usable_imgs:
                h = usable_imgs / sum_a
        img_h = max(1, int(round(h)))
        widths = [max(1, int(round(img_h * a))) for a in aspects]
        if full:
            diff = usable - (sum(widths) + border * n + gap * (n - 1))
            if diff:
                step = 1 if diff > 0 else -1
                order = sorted(range(n), key=lambda i: widths[i], reverse=True)
                k = 0
                guard = 0
                while diff != 0 and guard < n * 8 + 16:
                    j = order[k % n]
                    if step < 0 and widths[j] <= 1:
                        k += 1
                        guard += 1
                        continue
                    widths[j] += step
                    diff -= step
                    k += 1
                    guard += 1
        slots: list[dict] = []
        x = int(pad)
        card_h = img_h + border
        for it, w in zip(row_items, widths, strict=True):
            slots.append({
                "iid": str(it.get("id") or ""),
                "x": x, "y": y, "img_w": w, "img_h": img_h,
                "card_w": w + border, "card_h": card_h,
            })
            x += w + border + gap
        rows.append({"y": y, "card_h": card_h, "slots": slots})
        y += card_h + gap
    total_h = (y - gap + int(pad)) if rows else 0
    return rows, total_h


# --------------------------------------------------------------------- 缩略图渲染
_FONT_PATH: str | None = None
_FONT_CACHE: dict[int, Any] = {}


def _thumb_font(size: int):
    global _FONT_PATH
    if _FONT_PATH is None:
        windir = os.environ.get("WINDIR") or r"C:\Windows"
        _FONT_PATH = ""
        for name in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf", "arial.ttf"):
            cand = os.path.join(windir, "Fonts", name)
            if os.path.isfile(cand):
                _FONT_PATH = cand
                break
    font = _FONT_CACHE.get(size)
    if font is None:
        try:
            font = (ImageFont.truetype(_FONT_PATH, size) if _FONT_PATH
                    else ImageFont.load_default())
        except Exception:      # noqa: BLE001 - 字体不可用就退回默认字体
            font = ImageFont.load_default()
        _FONT_CACHE[size] = font
    return font


def _hex_rgb(color: str) -> tuple[int, int, int]:
    text = str(color or "").strip().lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6:
        return (40, 43, 47)
    try:
        return (int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))
    except ValueError:
        return (40, 43, 47)


def _fit_text(draw: ImageDraw.ImageDraw, text: str, font: Any,
              max_width: int) -> str:
    """把文字截到 max_width 内，末尾加省略号。"""
    if not text:
        return ""
    try:
        if draw.textlength(text, font=font) <= max_width:
            return text
    except Exception:          # noqa: BLE001
        return text
    ell = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        try:
            fits = draw.textlength(text[:mid] + ell, font=font) <= max_width
        except Exception:      # noqa: BLE001
            return text[:mid] + ell
        if fits:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + ell if lo > 0 else ell


def render_thumb(path, width: int, height: int, caption: str,
                 bg_color: str = "#33373c") -> Image.Image:
    """解码一张缩略图到精确槽位尺寸，并把底部文字条烘焙进图片。

    底部条用 RGBA 合成实现半透明（约 60% 深色），文字白色；Tk 控件本身
    做不到真半透明，烘焙进图片最稳。线程安全，可在解码线程里调用。
    """
    width = max(1, int(width))
    height = max(1, int(height))
    img = Image.open(path)
    img.draft("RGB", (width * 2, height * 2))
    img.load()
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGB")
    # 槽位宽高比就是按原图算出来的，用 cover 方式精确填满槽位；缩略图比槽位
    # 小时也能放大铺满，不留灰边（只裁掉取整造成的 1~2px 误差）。
    fitted = ImageOps.fit(img, (width, height), method=Image.LANCZOS,
                          centering=(0.5, 0.5))
    base = fitted.convert("RGBA")
    if caption:
        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        bar_h = max(18, min(28, int(round(height * 0.15))))
        draw.rectangle([0, height - bar_h, width, height], fill=(12, 16, 22, 150))
        size = max(9, min(14, int(round(bar_h * 0.55))))
        font = _thumb_font(size)
        max_w = max(1, width - 12)
        text = caption
        try:
            if draw.textlength(text, font=font) > max_w:
                # 窄竖图放不下「分辨率 · 收藏」：先退成只显示分辨率
                short = caption.split(" · ")[0].strip()
                if short and draw.textlength(short, font=font) <= max_w:
                    text = short
                else:
                    text = _fit_text(draw, text, font, max_w)
        except Exception:      # noqa: BLE001
            pass
        try:
            bbox = draw.textbbox((0, 0), text, font=font)
            th = bbox[3] - bbox[1]
            ty = height - bar_h + max(0, (bar_h - th) // 2 - bbox[1])
        except Exception:      # noqa: BLE001
            ty = height - bar_h + 2

        def _draw_caption(value: str) -> None:
            draw.text((6, ty), value, font=font, fill=(255, 255, 255, 235))

        try:
            _draw_caption(text)
        except Exception:      # noqa: BLE001 - 字体不支持中文时退回 ASCII 文案
            try:
                safe = text.replace("收藏", "fav")
                safe = safe.encode("ascii", "ignore").decode("ascii").strip()
                if safe:
                    _draw_caption(safe)
            except Exception:  # noqa: BLE001 - 文字画不上也不能让整张缩略图失败
                pass
        base = Image.alpha_composite(base, overlay)
    return base.convert("RGB")


class ThumbGrid(ttk.Frame):
    """缩略图网格：等高行自适应布局，滚到底自动请求下一页。"""

    THUMB_W = 240            # 兼容旧引用；实际尺寸由布局决定
    THUMB_H = 135
    GAP = THUMB_GAP
    MAX_LIVE_ROWS = 12
    ROW_BUFFER = 2
    MAX_PHOTOS = 600

    def __init__(self, master: tk.Misc, pal: dict[str, str], *,
                 on_select: Callable[[dict], None],
                 on_open: Callable[[dict], None],
                 on_need_more: Callable[[], None] | None = None,
                 on_hover: Callable[[dict | None], None] | None = None,
                 on_need_photo: Callable[[dict], None] | None = None,
                 on_context: Callable[[dict], None] | None = None,
                 thumb_size: str = "medium") -> None:
        super().__init__(master, style="TFrame")
        self.pal = pal
        self.on_select = on_select
        self.on_open = on_open
        self.on_need_more = on_need_more
        self.on_hover = on_hover
        self.on_need_photo = on_need_photo
        self.on_context = on_context

        self._cells: dict[str, dict[str, Any]] = {}
        self._all_order: list[str] = []
        self._order: list[str] = []
        self._index: dict[str, int] = {}
        self._photos: OrderedDict[str, ImageTk.PhotoImage] = OrderedDict()
        self._items: dict[str, dict] = {}
        self._downloaded: set[str] = set()
        self._selected: str | None = None
        self._multi: set[str] = set()
        self._anchor: str | None = None
        self._filter: Callable[[dict], bool] | None = None
        self._sort_key = ""
        self._sort_desc = True
        self._loading_more = False

        self._target_h = THUMB_TARGET_H.get(str(thumb_size or ""),
                                            THUMB_TARGET_H["medium"])
        self._rows_layout: list[dict] = []
        self._slots: dict[str, dict] = {}
        self._total_h = 0
        self._canvas_w = 0
        self._relayout_job: str | None = None
        self._cols = 0            # 兼容外部/测试：宽度拿到后至少为 1
        self._row_h = 0
        self._recycling = True

        self.canvas = tk.Canvas(self, highlightthickness=0, bd=0, bg=pal["bg"])
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self._on_scroll_set)
        self.vbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.inner = tk.Frame(self.canvas, bg=pal["bg"])
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")

        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind("<Enter>", self._bind_wheel)
        self.canvas.bind("<Leave>", self._unbind_wheel)

        self.empty_label = tk.Label(
            self.canvas, text="", bg=pal["bg"], fg=pal["muted"],
            font=theme.font(10), justify="center", wraplength=520,
        )

    # ------------------------------------------------------------ 数据
    def clear(self) -> None:
        if self._relayout_job is not None:
            try:
                self.after_cancel(self._relayout_job)
            except (tk.TclError, ValueError):
                pass
            self._relayout_job = None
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
        self._rows_layout = []
        self._slots = {}
        self._total_h = 0
        try:
            self.canvas.itemconfigure(self._win, height=1)
            self.canvas.configure(scrollregion=(0, 0, 0, 0))
            self.canvas.yview_moveto(0)
        except tk.TclError:
            pass

    def add_items(self, items: list[dict]) -> list[str]:
        """追加一批结果，返回新加入的 id 列表（只登记数据，格子按视口建）。"""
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
        if self._canvas_w:
            self._relayout_now(invalidate_all=False)
        return new_ids

    # ------------------------------------------------------------ 过滤 / 本地排序
    def set_filter(self, keep: Callable[[dict], bool] | None) -> None:
        self._filter = keep
        self._rebuild_order()

    def set_sort(self, key: str, desc: bool = True) -> None:
        self._sort_key = str(key or "")
        self._sort_desc = bool(desc)
        self._rebuild_order()

    def sort_key(self) -> tuple[str, bool]:
        return (self._sort_key, self._sort_desc)

    def _sort_value(self, iid: str) -> float:
        item = self._items.get(iid) or {}
        key = self._sort_key
        if key == "favorites":
            return float(as_int(item.get("favorites"), 0))
        if key == "views":
            return float(as_int(item.get("views"), 0))
        if key == "size":
            return float(as_int(item.get("file_size"), 0))
        if key == "pixels":
            return float(as_int(item.get("dimension_x"), 0)
                         * as_int(item.get("dimension_y"), 0))
        return 0.0

    def _rebuild_order(self) -> None:
        ids = [i for i in self._all_order
               if self._filter is None or self._filter(self._items[i])]
        if self._sort_key:
            ids.sort(key=self._sort_value, reverse=self._sort_desc)
        self._order = ids
        self._index = {iid: i for i, iid in enumerate(ids)}
        for iid in list(self._cells):
            self._drop_cell(iid)
        self._multi &= set(ids)
        if self._selected not in self._multi:
            self._selected = next(iter(self._multi), None)
        if self._canvas_w:
            self._relayout_now(invalidate_all=False)
        try:
            self.canvas.yview_moveto(0)
        except tk.TclError:
            pass

    def show_message(self, text: str, color_key: str = "muted") -> None:
        self.empty_label.configure(text=text, fg=self.pal[color_key])
        self.empty_label.place(relx=0.5, rely=0.42, anchor="center")

    def hide_message(self) -> None:
        self.empty_label.place_forget()

    # ------------------------------------------------------------ 缩略图渲染接口
    def slot_size(self, item: dict) -> tuple[int, int]:
        """这张图在当前布局里的目标图片尺寸（宽, 高）。"""
        iid = str(item.get("id") or "")
        slot = self._slots.get(iid)
        if slot is not None:
            return int(slot["img_w"]), int(slot["img_h"])
        w = max(1, int(round(self._target_h * _item_aspect(item))))
        return w, self._target_h

    def set_thumb_size(self, key: str) -> None:
        """切换缩略图大小（small/medium/large），立即重排。"""
        h = THUMB_TARGET_H.get(str(key or ""), THUMB_TARGET_H["medium"])
        if h == self._target_h:
            return
        self._target_h = h
        try:
            top = self.canvas.yview()[0]
        except tk.TclError:
            top = 0.0
        self._relayout_now(invalidate_all=True)
        try:
            self.canvas.yview_moveto(top)
        except tk.TclError:
            pass
        self._sync_live_cells()

    def set_photo(self, image_id: str, image: Image.Image) -> None:
        """收下一张**已渲染好**的缩略图（尺寸必须匹配当前槽位）。"""
        iid = str(image_id)
        slot = self._slots.get(iid)
        if slot is not None:
            try:
                size = tuple(image.size)
            except Exception:      # noqa: BLE001
                size = None
            if size is not None and size != (int(slot["img_w"]), int(slot["img_h"])):
                # 布局在下载期间变了：丢弃旧尺寸，让宿主按新尺寸重渲染
                item = self._items.get(iid)
                if item is not None and self.on_need_photo is not None:
                    self.on_need_photo(item)
                return
        try:
            photo = ImageTk.PhotoImage(image)
        except Exception as exc:      # noqa: BLE001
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
                cell["badge"].place(relx=1.0, rely=0.0, anchor="ne", x=-6, y=6)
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
        return [self._items[i] for i in self._all_order if i in self._items]

    def count(self) -> int:
        return len(self._order)

    def loaded_count(self) -> int:
        return len(self._all_order)

    # ------------------------------------------------------------ 布局 / 回收
    def _relayout_now(self, *, invalidate_all: bool) -> None:
        if not self._canvas_w:
            return
        items = [self._items[i] for i in self._order if i in self._items]
        rows, total_h = layout_justified(
            items, self._canvas_w, target_h=self._target_h,
            gap=THUMB_GAP, pad=THUMB_PAD, border=THUMB_BORDER)
        new_slots: dict[str, dict] = {}
        for row in rows:
            for slot in row["slots"]:
                iid = slot["iid"]
                if iid:
                    new_slots[iid] = slot
        if invalidate_all:
            self._photos.clear()
            for iid in list(self._cells):
                self._drop_cell(iid)
        else:
            # 槽位尺寸变了的图需要重新渲染（例如最后一行被新图撑开）
            for iid, slot in new_slots.items():
                old = self._slots.get(iid)
                if old is not None and (old["img_w"], old["img_h"]) != (
                        slot["img_w"], slot["img_h"]):
                    self._photos.pop(iid, None)
                    if iid in self._cells:
                        self._drop_cell(iid)
            for iid in list(self._cells):
                if iid not in new_slots:
                    self._drop_cell(iid)
        self._slots = new_slots
        self._rows_layout = rows
        self._total_h = total_h
        self._cols = max(1, max((len(r["slots"]) for r in rows), default=1))
        self._row_h = self._target_h + THUMB_BORDER
        try:
            self.canvas.itemconfigure(self._win, width=self._canvas_w,
                                      height=max(1, total_h))
            self.canvas.configure(
                scrollregion=(0, 0, self._canvas_w, max(1, total_h)))
        except tk.TclError:
            pass
        self._sync_live_cells()

    def _visible_range(self) -> tuple[int, int]:
        rows = self._rows_layout
        if not rows:
            return (0, -1)
        try:
            top, bottom = self.canvas.yview()
        except tk.TclError:
            top, bottom = 0.0, 1.0
        total = max(1, self._total_h)
        y0 = top * total
        y1 = bottom * total
        if y1 - y0 < 1:
            y1 = y0 + max(1, self.canvas.winfo_height())
        buf = self._target_h * self.ROW_BUFFER
        first = last = -1
        for idx, row in enumerate(rows):
            ry0 = row["y"]
            ry1 = ry0 + row["card_h"]
            if ry1 >= y0 - buf and ry0 <= y1 + buf:
                if first < 0:
                    first = idx
                last = idx
        if first < 0:
            first = 0
            last = min(len(rows) - 1, max(0, self.MAX_LIVE_ROWS - 1))
        return (first, last)

    def _sync_live_cells(self) -> None:
        try:
            self._sync_live_cells_inner()
        except Exception as exc:      # noqa: BLE001 - 布局失败不该让界面空白
            log.warning("缩略图格子同步失败：%s", exc)

    def _sync_live_cells_inner(self) -> None:
        rows = self._rows_layout
        if not rows or not self._order:
            for iid in list(self._cells):
                self._drop_cell(iid)
            return
        first, last = self._visible_range()
        keep: set[str] = set()
        for idx in range(max(0, first), min(len(rows) - 1, last) + 1):
            for slot in rows[idx]["slots"]:
                if slot["iid"]:
                    keep.add(slot["iid"])
        for iid in [i for i in self._cells if i not in keep]:
            self._drop_cell(iid)
        for iid in keep:
            if iid not in self._cells:
                item = self._items.get(iid)
                if item is not None:
                    self._make_cell(item, iid)
            else:
                self._place_cell(iid)

    def _place_cell(self, iid: str) -> None:
        slot = self._slots.get(iid)
        cell = self._cells.get(iid)
        if slot is None or cell is None:
            return
        try:
            cell["frame"].place(x=slot["x"], y=slot["y"],
                                width=slot["card_w"], height=slot["card_h"])
        except tk.TclError:
            pass

    def _make_cell(self, item: dict, iid: str) -> None:
        slot = self._slots.get(iid)
        if slot is None:
            return
        frame = tk.Frame(self.inner, bg=self.pal["panel"],
                         highlightthickness=2,
                         highlightbackground=self.pal["border"],
                         highlightcolor=self.pal["border"], bd=0, cursor="hand2")
        frame.place(x=slot["x"], y=slot["y"],
                    width=slot["card_w"], height=slot["card_h"])
        img_label = tk.Label(frame, bg=self.pal["thumb_bg"], bd=0, cursor="hand2")
        img_label.pack(fill="both", expand=True)
        badge = tk.Label(frame, text="已下载", bg=self.pal["accent_soft"],
                         fg=self.pal["accent"], font=theme.font(7), padx=4)
        widgets = [frame, img_label, badge]
        for w in widgets:
            w.bind("<Button-1>", lambda e, i=iid: self._click(i, e))
            w.bind("<Double-Button-1>", lambda _e, i=iid: self._double(i))
            w.bind("<Button-3>", lambda _e, i=iid: self._context(i))
            w.bind("<Enter>", lambda _e, i=iid: self._hover(i))
            w.bind("<Leave>", lambda _e: self._hover(None))
        self._cells[iid] = {
            "frame": frame, "img_label": img_label, "badge": badge,
        }
        photo = self._photos.get(iid)
        if photo is not None:
            try:
                img_label.configure(image=photo)
            except tk.TclError:
                pass
        elif self.on_need_photo is not None:
            try:
                self.on_need_photo(item)
            except Exception as exc:      # noqa: BLE001
                log.debug("请求缩略图失败 %s：%s", iid, exc)
        if iid in self._multi:
            try:
                frame.configure(highlightbackground=self.pal["accent"])
            except tk.TclError:
                pass
        if iid in self._downloaded:
            try:
                badge.place(relx=1.0, rely=0.0, anchor="ne", x=-6, y=6)
            except tk.TclError:
                pass

    def _drop_cell(self, iid: str) -> None:
        cell = self._cells.pop(str(iid), None)
        if cell is None:
            return
        try:
            cell["frame"].destroy()
        except tk.TclError:
            pass

    # ------------------------------------------------------------ 交互
    _CTRL_MASK = 0x0004
    _SHIFT_MASK = 0x0001

    def _click(self, image_id: str, event: tk.Event | None = None) -> None:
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
        try:
            first = self._order.index(anchor)
            last = self._order.index(str(image_id))
        except ValueError:
            self._set_single(image_id)
            return
        lo, hi = (first, last) if first <= last else (last, first)
        self._multi = set(self._order[lo:hi + 1])
        self._selected = str(image_id)
        self._paint_selection()

    def _paint_selection(self) -> None:
        for iid, cell in self._cells.items():
            try:
                cell["frame"].configure(
                    highlightbackground=(self.pal["accent"] if iid in self._multi
                                         else self.pal["border"]))
            except tk.TclError:
                continue

    def select(self, image_id: str) -> None:
        self._set_single(image_id)

    def selected_items(self) -> list[dict]:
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

    # ------------------------------------------------------------ 滚动 / 尺寸
    def _on_scroll_set(self, first: str, last: str) -> None:
        self.vbar.set(first, last)
        self._maybe_need_more()
        self._sync_live_cells()

    def _on_canvas_configure(self, event: tk.Event) -> None:
        width = max(1, int(event.width))
        if width == self._canvas_w:
            return
        first = self._canvas_w <= 0
        self._canvas_w = width
        if first:
            self._cols = 1
            self._relayout_now(invalidate_all=True)
        else:
            if self._relayout_job is not None:
                try:
                    self.after_cancel(self._relayout_job)
                except (tk.TclError, ValueError):
                    pass
            self._relayout_job = self.after(100, self._relayout_after_resize)
        try:
            self.empty_label.configure(wraplength=max(240, width - 80))
        except tk.TclError:
            pass

    def _relayout_after_resize(self) -> None:
        self._relayout_job = None
        try:
            top = self.canvas.yview()[0]
        except tk.TclError:
            top = 0.0
        self._relayout_now(invalidate_all=True)
        try:
            self.canvas.yview_moveto(top)
        except tk.TclError:
            pass
        self._sync_live_cells()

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
        if bottom >= 0.92:
            self.on_need_more()

    def _is_scrollable(self) -> bool:
        try:
            return self._total_h > self.canvas.winfo_height() + 8
        except tk.TclError:
            return False
