"""主窗口：三个标签页 + 状态栏 + 全局错误提示。"""
from __future__ import annotations

import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk
from typing import Any

from PIL import Image, ImageTk

from ..api import WallhavenClient, WallpaperError
from ..config import APP_NAME, APP_VERSION, Config, get_config
from ..images import Downloader
from ..logsetup import get_logger
from ..store import get_store
from ..winwall import enable_dpi_awareness, list_monitors, system_dpi
from . import theme
from .async_util import UiQueue
from .history_tab import HistoryTab
from .search_tab import SearchTab
from .settings_tab import SettingsTab

log = get_logger("ui.app")

# 需要弹窗打断用户的错误类型；其余只在状态栏提示
SEVERE_KINDS = {"network", "auth", "disk", "timeout"}
POPUP_COOLDOWN = 30.0

ICON_CANDIDATES = [
    Path(__file__).resolve().parent.parent / "assets" / "icon.ico",
    Path(__file__).resolve().parent.parent.parent / "assets" / "icon.ico",
]


class WallpaperPickerApp(tk.Tk):
    def __init__(self, cfg: Config | None = None) -> None:
        t0 = time.perf_counter()
        dpi_mode = enable_dpi_awareness()
        super().__init__()
        t_tk = time.perf_counter()

        self.cfg = cfg or get_config()
        # 主题在窗口构造前就要定下来：ttk 样式是全局的，运行时换不了
        self.pal = theme.apply_theme(self, self.cfg.get("theme"))
        self._apply_scaling()
        log.info("启动 %s %s（DPI 感知=%s）", APP_NAME, APP_VERSION, dpi_mode)

        self.title(f"{APP_NAME} — wallhaven 壁纸助手 v{APP_VERSION}")
        self.minsize(1000, 640)
        self._normal_geom: tuple[int, int, int, int] | None = None
        self._restore_geometry()
        self.bind("<Configure>", self._on_configure, add="+")
        self._set_icon()
        t_geo = time.perf_counter()

        self.client = WallhavenClient(self.cfg)
        self.downloader = Downloader(self.cfg)
        self.store = get_store()
        self.ui = UiQueue(self)
        self._last_popup: dict[str, float] = {}
        # 每个标签页各自记一条状态，切回来时恢复，避免「在设置页看到搜索的分页信息」
        self._status_by_tab: dict[str, tuple[str, str]] = {}

        self._build()
        t_build = time.perf_counter()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.set_status("就绪")
        # 给老记录补一次详情字段（标签/作者/浏览数/分辨率）。延后一点启动，
        # 免得跟窗口首帧渲染抢资源；失败也只是历史页少显示几列，不影响使用。
        # job id 要留着——1.2 秒内关窗的话得能把它取消掉（见 _on_close）。
        self._backfill_job: str | None = self.after(1200, self._start_backfill)
        # 启动耗时埋点（毫秒）：Tk 初始化 / 窗口几何 / 界面构建，方便定位回归
        log.info("启动耗时：Tk %.0fms · 几何 %.0fms · 界面 %.0fms · 合计 %.0fms",
                 (t_tk - t0) * 1000, (t_geo - t_tk) * 1000,
                 (t_build - t_geo) * 1000, (time.perf_counter() - t0) * 1000)

    # ================================================================= 初始化
    def _apply_scaling(self) -> None:
        try:
            self.tk.call("tk", "scaling", max(1.0, system_dpi() / 72.0))
        except Exception:
            pass

    def _set_icon(self) -> None:
        for path in ICON_CANDIDATES:
            if path.is_file():
                try:
                    self.iconbitmap(default=str(path))
                    return
                except tk.TclError:
                    continue

    def _virtual_desktop(self) -> tuple[int, int, int, int]:
        """所有显示器拼起来的虚拟桌面矩形 (x, y, w, h)。

        用 `list_monitors()` 而不是 `winfo_screenwidth()`：后者只有主屏尺寸，
        副屏在主屏左边时坐标是负的，只看主屏会把合法的上次位置判成"越界"。
        """
        try:
            mons = list_monitors()
        except Exception as exc:      # noqa: BLE001
            log.debug("枚举显示器失败，按主屏处理：%s", exc)
            mons = []
        if not mons:
            return 0, 0, self.winfo_screenwidth(), self.winfo_screenheight()
        try:
            left = min(int(m["x"]) for m in mons)
            top = min(int(m["y"]) for m in mons)
            right = max(int(m["x"]) + int(m["width"]) for m in mons)
            bottom = max(int(m["y"]) + int(m["height"]) for m in mons)
            return left, top, max(1, right - left), max(1, bottom - top)
        except (KeyError, TypeError, ValueError):
            return 0, 0, self.winfo_screenwidth(), self.winfo_screenheight()

    def _restore_geometry(self) -> None:
        w, h, x, y = self.cfg.window_geometry()
        vx, vy, vw, vh = self._virtual_desktop()
        # 下不小于 minsize，上不超过虚拟桌面：配置里写了 99999 时窗口会大得只剩
        # 一角，而 `geometry()` 本身也可能对荒谬的值抛 TclError。
        w = min(max(1000, int(w)), max(1000, vw))
        h = min(max(640, int(h)), max(640, vh))
        px: int | None = None
        py: int | None = None
        if x is not None and y is not None:
            try:
                x, y = int(x), int(y)
                # 允许负坐标：副屏在主屏左边/上边时坐标本来就是负的，Windows
                # 最大化时 Tk 也会报 -8。只要窗口还有足够区域落在虚拟桌面里
                # 就恢复上次的位置，别把它当成"越界"踢回居中。
                if (x + w > vx + 100 and x < vx + vw - 100
                        and y + h > vy + 80 and y < vy + vh - 80):
                    px, py = x, y
            except (TypeError, ValueError):
                px, py = None, None
        if px is None or py is None:
            px = max(vx, vx + (vw - w) // 2)
            py = max(vy, vy + (vh - h) // 3)
        # 居中/恢复两支都必须兜住 TclError：这是启动路径，抛出去就是
        # `--noconsole` 打包版"双击没反应"（配置里的值再离谱也不能走到这一步）。
        try:
            self.geometry(f"{w}x{h}+{px}+{py}")
            self._normal_geom = (w, h, px, py)
        except tk.TclError as exc:
            log.warning("恢复窗口几何失败（%s），改用默认尺寸", exc)
            try:
                self.geometry(
                    f"1280x820+{max(0, (vw - 1280) // 2)}+{max(0, (vh - 820) // 3)}")
                self._normal_geom = (1280, 820,
                                     max(0, (vw - 1280) // 2),
                                     max(0, (vh - 820) // 3))
            except tk.TclError:
                pass
        if self.cfg.window_maximized():
            # 等窗口真正映射后再最大化；直接 state("zoomed") 在部分 Tk 版本上
            # 会被后面的 geometry 覆盖回普通窗口。
            self.after(0, self._apply_zoomed)

    def _apply_zoomed(self) -> None:
        try:
            self.state("zoomed")
        except tk.TclError as exc:
            log.debug("恢复最大化状态失败：%s", exc)

    def _on_configure(self, event: tk.Event) -> None:
        """记录**普通状态**下的窗口几何。

        最大化/最小化时 `winfo_x/y/width/height` 是屏幕尺寸或异常值，直接存下来
        下次就会开成"看着像最大化其实不是"的固定大窗；所以只跟踪 normal 状态，
        最大化由 `zoomed` 标志单独记，取消最大化后还能回到原来的大小。
        """
        if event.widget is not self:
            return
        try:
            if self.state() != "normal":
                return
            w, h = self.winfo_width(), self.winfo_height()
            if w <= 1 or h <= 1:
                return
            self._normal_geom = (w, h, self.winfo_x(), self.winfo_y())
        except (tk.TclError, TypeError, ValueError):
            pass

    def _save_geometry(self) -> None:
        try:
            self.update_idletasks()
            state = self.state()
            zoomed = state == "zoomed"
            geom = self._normal_geom
            if geom is None or state == "normal":
                w, h = self.winfo_width(), self.winfo_height()
                if w > 1 and h > 1:
                    geom = (w, h, self.winfo_x(), self.winfo_y())
            if geom is None:
                w, h, x, y = self.cfg.window_geometry()
                geom = (w, h, 0 if x is None else x, 0 if y is None else y)
            w, h, x, y = geom
            self.cfg.set("window", {
                "w": int(w), "h": int(h), "x": int(x), "y": int(y),
                "zoomed": bool(zoomed),
            })
            self.cfg.save()
        except (tk.TclError, TypeError, ValueError):
            pass

    def _build(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        self.notebook = ttk.Notebook(self)
        self.notebook.grid(row=0, column=0, sticky="nsew", padx=8, pady=(8, 0))

        t_tabs = time.perf_counter()
        self.search_tab = SearchTab(self.notebook, self)
        t_s = time.perf_counter()
        self.history_tab = HistoryTab(self.notebook, self)
        t_h = time.perf_counter()
        self.settings_tab = SettingsTab(self.notebook, self)
        t_set = time.perf_counter()
        log.info("界面构建：搜索 %.0fms · 历史 %.0fms · 设置 %.0fms",
                 (t_s - t_tabs) * 1000, (t_h - t_s) * 1000,
                 (t_set - t_h) * 1000)

        self._tabs = {"search": self.search_tab, "history": self.history_tab,
                      "settings": self.settings_tab}
        self.notebook.add(self.search_tab, text="  搜索  ")
        self.notebook.add(self.history_tab, text="  历史  ")
        self.notebook.add(self.settings_tab, text="  设置  ")
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        # 标签补录的结果处理器。`run_bg(on_error=...)` 必须配套 ui.on() 注册，
        # 否则异常会被静默丢掉（这个坑项目里踩过）。
        self.ui.on("backfill_ok", self._on_backfill_ok)
        self.ui.on("backfill_err", self._on_backfill_err)

        bar = ttk.Frame(self, style="TFrame")
        bar.grid(row=1, column=0, sticky="ew")
        bar.columnconfigure(0, weight=1)

        self.status_wrap = tk.Frame(bar, bg=self.pal["status_bg"])
        self.status_wrap.grid(row=0, column=0, sticky="ew", padx=8, pady=(4, 8))
        self.status_wrap.columnconfigure(0, weight=1)

        self.lbl_status = tk.Label(self.status_wrap, text="", anchor="w",
                                   bg=self.pal["status_bg"], fg=self.pal["fg"],
                                   font=theme.font(9), padx=8, pady=4)
        self.lbl_status.grid(row=0, column=0, sticky="ew")

        self.progress = ttk.Progressbar(self.status_wrap, mode="determinate",
                                        maximum=1.0, length=200)
        self._progress_visible = False

        self._bind_shortcuts()

    # ================================================================= 快捷键
    # 焦点在这些控件上时不抢按键（用户正在打字）。类名按 Tk 的 `winfo_class()`
    # 写法：ttk 的 Entry/Combobox 分别是 `TEntry` / `TCombobox`。
    _TEXT_CLASSES = frozenset({
        "Entry", "TEntry", "Text", "Spinbox", "TSpinbox",
        "Combobox", "TCombobox",
    })

    def _bind_shortcuts(self) -> None:
        """全局快捷键。

        2026-09-24 加（见 docs/fixed-defects.md D8）：在此之前「随机换一张 /
        换回上一张」只能用鼠标点按钮，而它们是日常最频繁的两个动作。

        用 `bind_all` 就得自己管住"别抢输入框的按键"——在关键词框里按 Ctrl+R
        应该是"没反应"，而不是把正在输入的词丢掉去换壁纸。
        """
        self.bind_all("<Control-r>", lambda _e: self._hotkey(self._hotkey_random))
        self.bind_all("<Control-z>", lambda _e: self._hotkey(self._hotkey_rollback))
        self.bind_all("<Control-f>",
                      lambda _e: self._hotkey(self._hotkey_focus_keyword))

    def _hotkey(self, action: Any) -> str | None:
        """跑一个快捷键动作。焦点在输入控件里就整个跳过。"""
        try:
            if self._focus_is_text():
                return None
            action()
        except Exception as exc:      # noqa: BLE001 - 快捷键绝不能崩栈
            log.warning("快捷键执行失败：%s", exc)
        return "break"

    def _focus_is_text(self) -> bool:
        try:
            widget = self.focus_get()
            if widget is None:
                return False
            return str(widget.winfo_class()) in self._TEXT_CLASSES
        except (KeyError, tk.TclError):
            return False

    def _hotkey_random(self) -> None:
        # 和按钮一样先切回搜索页：`apply_ok` / `rollback_ok` 的处理函数只注册在
        # 搜索页上，不切过去的话状态栏会永远停在"正在……"（见 search_tab 的说明）。
        self.select_tab("search")
        self.search_tab.do_random()

    def _hotkey_rollback(self) -> None:
        # 打分窗开着的时候**不接这个键**：那个窗口里也有一个「换回上一张」，
        # 而且它的语义更完整（回退桌面 **+** 把刚下的那张丢进回收站）。
        # 两边都响应会变成"回退两次"；只让主窗口响应又会让人觉得"退了一半、
        # 文件还留着"。索性什么都不做——打分窗是当前该被处理的交互。
        # （`Ctrl+R` 不拦：再换一张在任何时候都是个合理动作。）
        try:
            from .rating import has_open_dialog
            if has_open_dialog():
                return
        except Exception:      # noqa: BLE001 - 判不出来就照常执行
            pass
        self.select_tab("search")
        self.search_tab.do_rollback()

    def _hotkey_focus_keyword(self) -> None:
        self.select_tab("search")
        entry = getattr(self.search_tab, "ent_keyword", None)
        if entry is not None:
            entry.focus_set()

    # ================================================================= 状态栏
    def _current_tab_name(self) -> str:
        try:
            cur = str(self.notebook.select())
        except tk.TclError:
            return "search"
        for name, tab in getattr(self, "_tabs", {}).items():
            if str(tab) == cur:
                return name
        return "search"

    def _default_status(self, name: str) -> tuple[str, str]:
        if name == "history":
            return f"共 {len(self.store.all())} 条下载记录", "info"
        if name == "settings":
            return "设置改动会立即保存", "info"
        return "就绪", "info"

    def _on_tab_changed(self, _event=None) -> None:
        name = self._current_tab_name()
        text, kind = self._status_by_tab.get(name) or self._default_status(name)
        self._paint_status(text, kind)
        # 切回设置页时重数一次"待删除低分壁纸"：别的页面里可能刚删过壁纸，
        # 固定只在启动后 400ms 数一次的话数字会过期。
        if name == "settings":
            try:
                refresh = getattr(getattr(self, "settings_tab", None),
                                  "_refresh_low_count", None)
                if callable(refresh):
                    refresh()
            except Exception as exc:      # noqa: BLE001 - 只是刷新提示数字
                log.debug("刷新低分壁纸计数失败：%s", exc)

    def set_status(self, text: str, kind: str = "info") -> None:
        self._status_by_tab[self._current_tab_name()] = (text, kind)
        self._paint_status(text, kind)

    def _paint_status(self, text: str, kind: str) -> None:
        colors = {"info": self.pal["fg"], "ok": self.pal["ok"],
                  "warn": self.pal["warn"], "error": self.pal["error"]}
        lbl = getattr(self, "lbl_status", None)
        if lbl is None:          # _build() 还没跑到状态栏
            return
        try:
            lbl.configure(text=text, fg=colors.get(kind, self.pal["fg"]))
        except tk.TclError:
            pass

    def set_progress(self, value: float | None) -> None:
        try:
            if value is None:
                if self._progress_visible:
                    self.progress.grid_forget()
                    self._progress_visible = False
            else:
                self.progress.configure(value=max(0.0, min(1.0, value)))
                if not self._progress_visible:
                    self.progress.grid(row=0, column=1, sticky="e", padx=10)
                    self._progress_visible = True
        except tk.TclError:
            pass

    def report_error(self, exc: WallpaperError) -> None:
        log.error("用户可见错误 [%s]：%s", exc.kind, exc)
        self.set_progress(None)
        self.set_status(exc.message, "error")

        if exc.kind not in SEVERE_KINDS:
            return
        now = time.monotonic()
        if now - self._last_popup.get(exc.kind, 0.0) < POPUP_COOLDOWN:
            return
        self._last_popup[exc.kind] = now
        detail = f"\n\n技术细节：{exc.detail}" if exc.detail else ""
        messagebox.showerror(exc.title, f"{exc.message}{detail}", parent=self)

    # ================================================================= 工具
    def photo(self, image: Image.Image) -> ImageTk.PhotoImage:
        return ImageTk.PhotoImage(image)

    def select_tab(self, name: str) -> None:
        tab = self._tabs.get(name)
        if tab is not None:
            self.notebook.select(tab)
        # 切页的副作用是 `_on_tab_changed` 在 `<NotebookTabChanged>` 事件里跑的。
        # Tk 会在**回到事件循环之后**才发这个事件，所以同一轮调用里紧接着读
        # `_current_tab_name()` 拿到的还是旧页名——状态栏因此可能被写到上一页去。
        # 先手动跑一遍把状态栏钉在新页上；等 Tk 的事件真到了，那次 `_on_tab_changed`
        # 只会把同一页的同一段文字再画一遍（幂等），没有别的副作用。
        self._on_tab_changed()

    def refresh_history(self) -> None:
        """整表重建。保存目录迁移这种"所有记录都变了"的场景才需要。"""
        try:
            self.history_tab.refresh()
        except Exception as exc:  # noqa: BLE001
            log.warning("刷新历史记录失败：%s", exc)

    def add_history_record(self, record: dict) -> None:
        """下载完一张就往历史里加一条，不重建整表。"""
        try:
            self.history_tab.add_record(record)
        except Exception as exc:  # noqa: BLE001
            log.warning("新增历史记录失败：%s", exc)
            self.refresh_history()

    def on_keywords_updated(self, info: dict) -> None:
        """自动维护关键词改了配置后同步界面（搜索框 + 设置页提示）。

        生效池 = 手填的 default_keyword + 自动维护的 learned_keywords。
        失败只记日志：界面同步不该影响评分结果。
        """
        try:
            from ..service import split_keywords
            manual = list(info.get("manual") or [])
            if not manual:
                manual = split_keywords(self.cfg.get("default_keyword"))
            auto = list(info.get("auto") or [])
            merged = manual + [w for w in auto if w.lower() not in
                               {m.lower() for m in manual}]
            try:
                self.search_tab.set_default_keyword(", ".join(merged))
            except Exception as exc:      # noqa: BLE001
                log.warning("同步默认关键词到搜索页失败：%s", exc)
            try:
                self.settings_tab.refresh_keywords_from_config()
            except Exception as exc:      # noqa: BLE001
                log.warning("同步默认关键词到设置页失败：%s", exc)
        except Exception as exc:      # noqa: BLE001
            log.warning("同步自动维护关键词失败：%s", exc)

    # ================================================================= 打分
    def prompt_rating(self, record: dict) -> None:
        """弹出打分窗，把结果喂给偏好学习。

        整个流程**不抛异常**：调用点在"壁纸已经换好了"之后，打分只是附加动作。

        **只对"这次真的动过桌面"的图弹**（`record["applied"]`）。「仅下载」是
        "先囤起来以后再说"，连桌面都没变，这时候弹窗问"这张壁纸怎么样"完全
        没有对象——用户根本没看到它，打了分也是一条噪音样本。

        `apply` 由 `download_wallpaper()` 作为"本次动作的属性"放在返回值里，
        **不落盘**（历史记录里读出来的老记录没有这个键）。
        这里用 `is False` 而不是 `not record.get(...)` 判，是为了兼容老记录和
        老调用点：缺键时按原来的行为弹，只有明确知道"没动桌面"才跳过。

        打 **`LOW_SCORE_MAX` 分及以下**时，除了记分还会把这张撤掉（回退桌面 +
        移入回收站）——见 `_discard_applied`。
        """
        if record.get("applied") is False:
            log.debug("本次是「仅下载」，没有应用壁纸，跳过打分窗")
            return
        try:
            from .rating import prompt_rating as _prompt

            def _submitted(result: dict) -> None:
                # 记分 + 要不要撤图，全在 `service.handle_rating_result()` 里。
                # **别再在这里重写一遍判定**：`--random` 那条路也要用同一份，
                # 两处各写一次的话，改一处忘另一处就会变成"界面里删图、右键菜单里不删"。
                from ..service import handle_rating_result
                res = handle_rating_result(record, result, self.cfg)
                kw_info = res.get("keywords")
                if kw_info and kw_info.get("changed"):
                    self.on_keywords_updated(kw_info)
                if res["discarded"]:
                    self._after_discard(record, res)
                    return
                if not res["recorded"]:
                    return
                if result.get("skipped"):
                    self.set_status("已跳过打分", "muted")
                else:
                    self.set_status("已记录评分，下次会更懂你", "ok")

            _prompt(self, record, self.cfg, on_submit=_submitted)
        except Exception as exc:      # noqa: BLE001
            log.error("打分流程失败：%s", exc)

    def _after_discard(self, record: dict, res: dict) -> None:
        """撤图之后的**界面收尾**：撤角标 / 收历史行 / 状态栏收据。

        动作本身（回退桌面 → 回收站 → 撤记录）在 `service.handle_rating_result()`
        里做完了，这里只读 `res["outcome"]`。

        两种入口的差别只在文案和"该不该删"：
            · `reason == "reverted"`：用户点了「换回上一张」，复用图库老成员时不删文件；
            · `reason == "low_score"`：打 ≤`LOW_SCORE_MAX` 分，评分已经记过，
              复用老图也删。

        「仅下载」走不到这里——那条路 `record["applied"]` 是 False，打分窗的
        「换回上一张」本来就是灰的（见 `rating._can_use_previous`）。
        """
        outcome = res.get("outcome") or {}
        low_score = res.get("reason") == "low_score"
        score = float(res.get("score") or 0)

        if not outcome.get("rolled_back"):
            # 回退栈空了（比如这是第一次换壁纸）。这时**不能删文件**：桌面还指着它。
            if low_score:
                self.set_status(
                    f"已记录 {score:g} 分，但没有可回退的上一张，这张先留着"
                    "（再换一张后会自动清掉低分图）", "warn")
            else:
                self.set_status("回退栈里没有可用的上一张壁纸，这张保持不动", "warn")
            return

        iid = str(record.get("id") or "")
        # 只在**记录真的被撤掉了**的时候才撤界面上的标记。
        # 判据必须用 `removed_record` 而不是 `rolled_back`：复用本地已有文件的那次
        # （fresh_download=False）只换桌面、不删文件，记录还在图库里——那时候把
        # 历史行和「已下载」角标抹掉，界面就和 store 对不上了（下次刷新又冒出来）。
        if iid and outcome.get("removed_record"):
            # 两处标记都要撤。搜不到对应格子/标签时 mark_downloaded 自己会返回，
            # 所以这里不需要先判断"那张图还在不在屏幕上"。
            try:
                self.search_tab.grid_view.mark_downloaded(iid, downloaded=False)
                self.search_tab.preview.mark_downloaded(iid, "")
            except Exception as exc:      # noqa: BLE001
                log.warning("撤销搜索页的已下载标记失败：%s", exc)
            try:
                self.history_tab.remove_record(iid)
            except Exception as exc:      # noqa: BLE001
                log.warning("撤销历史记录失败：%s", exc)

        name = str(outcome.get("filename") or "上一张")
        prefix = f"已记录 {score:g} 分" if low_score else "已换回上一张"
        if outcome.get("recycled"):
            self.set_status(
                f"{prefix}：{name}；{outcome.get('recycled_name')} 已移入回收站", "ok")
        elif record.get("fresh_download") or low_score:
            # 想删但没删成（路径不在保存目录里 / 回收站不可用）。说清楚，
            # 免得用户以为盘上那张已经没了。
            self.set_status(f"{prefix}：{name}；文件没能移入回收站，仍留在图库里",
                            "warn")
        else:
            # 复用本地已有文件时本来就不该删，不算异常，别吓人
            self.set_status(f"{prefix}：{name}", "ok")

    def backfill_meta(self) -> None:
        """给历史记录补详情字段（标签/作者/浏览数/分辨率）。后台执行不阻塞界面。"""
        try:
            from ..prefs import get_prefs
            from ..service import backfill_meta, need_backfill

            if not need_backfill(self.cfg, self.store):
                return

            def _job() -> dict:
                return backfill_meta(
                    self.cfg, self.client, self.store, prefs=get_prefs(),
                    on_progress=lambda text: self.ui.post("stage", text),
                )

            self.ui.run_bg(_job, on_ok="backfill_ok", on_error="backfill_err")
            self.set_status("正在为历史记录补录信息…")
        except Exception as exc:      # noqa: BLE001
            log.warning("补录信息启动失败：%s", exc)

    def _start_backfill(self) -> None:
        """`after` 回调不可靠地抛异常（会打到一个没人接的栈上），包一层。"""
        try:
            self.backfill_meta()
        except Exception as exc:      # noqa: BLE001
            log.warning("补录信息启动失败：%s", exc)

    def _on_backfill_ok(self, stats: dict) -> None:
        ok = int((stats or {}).get("ok") or 0)
        failed = int((stats or {}).get("failed") or 0)
        aborted = int((stats or {}).get("aborted") or 0)
        log.info("信息补录完成：成功 %d 条，失败 %d 条，因上游不可用中断 %d 条",
                 ok, failed, aborted)
        if ok:
            self.set_status(f"已为 {ok} 条历史记录补录信息", "ok")
        if aborted:
            # 上游挂了不是错误，只是这次没跑完；说清楚，免得用户以为记录坏了
            self.set_status(f"wallhaven 暂时不可用，补录信息中断，剩余 {aborted} 条下次再补",
                            "warn")

    def _on_backfill_err(self, exc: Exception) -> None:
        log.warning("信息补录失败（不影响使用）：%s", exc)

    def ask_custom_resolution(self) -> str | None:
        """弹出对话框让用户填 WxH，返回规范化的字符串或 None。"""
        value = simpledialog.askstring(
            "自定义分辨率",
            "输入分辨率（宽 x 高），例如 2560x1440，竖屏填 1080x1920：",
            parent=self,
            initialvalue="2560x1440",
        )
        if not value:
            return None
        text = value.strip().lower().replace(" ", "").replace("*", "x")
        parts = text.split("x")
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            messagebox.showerror("格式不对", "请按「宽x高」的格式填写，例如 2560x1440。",
                                 parent=self)
            return None
        w, h = int(parts[0]), int(parts[1])
        if not (320 <= w <= 20000 and 200 <= h <= 20000):
            messagebox.showerror("数值不合理", "宽高请填 320~20000 之间的整数。", parent=self)
            return None
        return f"{w}x{h}"

    # ================================================================= 收尾
    def _on_close(self) -> None:
        self._save_geometry()
        # 1.2 秒内关窗时，补录的 `after` 还没触发。不取消的话它会在 `destroy()`
        # 之后被 Tcl 触发一次（有 try 兜着不会崩，但会往日志里写噪音，
        # 而且 `_start_backfill` 里还会去投一个已经停掉的后台任务）。
        if self._backfill_job is not None:
            try:
                self.after_cancel(self._backfill_job)
            except (tk.TclError, ValueError):
                pass
            self._backfill_job = None
        # 打分窗是个独立的 Toplevel，不关掉的话主窗 destroy() 之后它会变成
        # 一个没有主的孤儿窗口挂在桌面上。
        try:
            from .rating import close_dialog
            close_dialog()
        except Exception as exc:      # noqa: BLE001
            log.debug("收打分窗失败：%s", exc)
        # 先把各页还挂着的 after 定时器取消掉。窗口 destroy() 之后它们照样会触发，
        # Tcl 于是打一串 `invalid command name "..."`——纯噪音，但很容易被当成 bug。
        # 各页自己实现 cancel_pending_timers()，没有这个方法的页面跳过。
        for tab in (self.search_tab, self.history_tab, self.settings_tab):
            cancel = getattr(tab, "cancel_pending_timers", None)
            if cancel is None:
                continue
            try:
                cancel()
            except Exception as exc:  # noqa: BLE001 - 关窗不能被这里拖住
                log.debug("取消定时器失败：%s", exc)
        try:
            self.ui.stop()
        except Exception:
            pass
        log.info("程序退出")
        self.destroy()


def run_gui(cfg: Config | None = None) -> int:
    app = WallpaperPickerApp(cfg)
    app.mainloop()
    return 0
