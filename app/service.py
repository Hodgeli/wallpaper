"""业务服务层：下载壁纸、设为桌面、随机换一张。GUI 与 --random 共用。"""
from __future__ import annotations

import math
import os
import random
import re
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:                     # 只为类型标注，运行时零开销
    from .prefs import PrefsLike

from .api import (
    WALLPAPER_API,
    NoResult,
    ParseError,
    WallhavenClient,
    WallpaperError,
)
from .config import (
    FALLBACK_KEYWORDS,
    LOW_SCORE_MAX,
    RATIO_LANDSCAPE,
    RATIO_PORTRAIT,
    RESOLUTION_MODE_DEFAULT,
    Config,
    as_int,
    get_config,
    ratio_orientation,
)
from .images import Downloader, cleanup_empty_dirs
from .logsetup import get_logger
from .naming import guess_ext, target_path
from .store import DownloadStore, get_store
from .wallpaper_history import WallpaperHistory, get_history, same_path
from .winwall import (
    auto_resolution_text,
    get_current_wallpaper,
    move_to_recycle_bin,
    resolve_ratio_value,
    set_wallpaper,
)

log = get_logger("service")

ProgressCb = Callable[[str], None]
BytesCb = Callable[[int, int], None]

# 「默认关键词」的分隔符：中英文逗号、顿号、分号、换行都认
KEYWORD_SPLIT = re.compile(r"[,，、;；\r\n]")

# 低分线 `LOW_SCORE_MAX` 定义在 `config` 里（打分窗也要用它写提示文案）。
# 打到这个分数及以下的壁纸：
#   · 打分当场就回退桌面 + 把这张丢进回收站（`discard_wallpaper(force_delete=True)`）；
#   · 历史遗留的低分图靠 `purge_low_rated()` 批量清。

# 这些错误说明**上游整体不可用**，换个页码再搜一次不可能有不同结果。
# 撞上就立刻停手，别再跑完剩下的尝试次数。
#
# 为什么必须停：`_get_json` 内部对可重试错误已经退避重试 3 次，
# 外面这层再换 4 个页码，就是 4×4=16 次请求、累计约 36 秒才报错
# （2026-09-20 wallhaven 宕机时日志实测：09:06:14 → 09:06:50）。
# 对上游故障重试再多次也不会好，纯粹是让用户白等、还加重对方压力。
UPSTREAM_DOWN_KINDS = frozenset({
    "maintenance",   # wallhaven 官方服务器故障/维护
    "server",        # 5xx
    "network",       # 连不上 / DNS / 代理挂了
    "timeout",       # 超时
    "ratelimit",     # 被限流（内层已经按 Retry-After 睡过了）
})


# --------------------------------------------------------------------- 工具
def resolve_resolution(cfg: Config, ratios: Any = None) -> tuple[str, str]:
    """把配置里的分辨率设置解析成 `(mode, value)`。

    `mode` 是 `atleast` / `exact`，`value` 是 `WxH`（不限制时为空串）。
    `resolution="auto"` 时按比例方向算目标显示器分辨率（横屏/竖屏分别算）。
    """
    mode = str(cfg.get("resolution_mode") or RESOLUTION_MODE_DEFAULT).strip().lower()
    if mode not in ("atleast", "exact"):
        mode = "atleast"
    raw = str(cfg.get("resolution") or "auto").strip()
    if not raw or raw == "auto":
        ratio_csv = resolve_ratio_value(
            ratios if ratios is not None else cfg.get("ratio"))
        value = auto_resolution_text(ratio_orientation(ratio_csv))
    else:
        value = raw
    return mode, value


def resolve_atleast(cfg: Config) -> str:
    """兼容旧调用：返回当前配置解析出的分辨率值（`atleast` 或精确值）。"""
    _mode, value = resolve_resolution(cfg)
    return value


def split_keywords(raw: Any) -> list[str]:
    """把「默认关键词」拆成列表。

    支持逗号分隔（中英文逗号、顿号、分号、换行都认），去空白、去空项，
    并把项内部的连续空白压成单个空格。单个关键词原样返回成一项，
    所以不带分隔符时行为跟以前完全一样。
    """
    if not raw:
        return []
    items: list[str] = []
    for seg in KEYWORD_SPLIT.split(str(raw)):
        seg = re.sub(r"\s+", " ", seg).strip()
        if seg:
            items.append(seg)
    return items


def keyword_pool(cfg: Config, override: Any = None) -> tuple[list[str], str]:
    """返回 (候选关键词列表, 来源)。

    来源有三种：
      "override" —— 命令行 `--keyword` 临时指定的（只对这一次运行生效）
      "config"   —— 设置页的「默认关键词」+ 偏好自动维护的 `learned_keywords`
      "fallback" —— 配置为空，用内置分类列表

    `override` 走**参数**，而不是去改全局单例的 `default_keyword`。
    以前 `main.run_random()` 直接 `cfg.set(...)`，靠"这条路径上恰好没人调
    `cfg.save()`"来保证临时值不落盘——那是个**隐式契约**，将来任何一处新增的
    配置回写都会把临时关键词永久写进配置，而且不会报错
    （见 docs/fixed-defects.md D6）。
    """
    items = split_keywords(override) if override else []
    if items:
        return items, "override"
    items = split_keywords(cfg.get("default_keyword"))
    learned = split_keywords(cfg.get("learned_keywords"))
    if learned:
        seen = {w.lower() for w in items}
        for word in learned:
            key = word.lower()
            if key not in seen:
                seen.add(key)
                items.append(word)
    if items:
        return items, "config"
    return list(FALLBACK_KEYWORDS), "fallback"


def pick_keyword(cfg: Config, prefs: PrefsLike | None = None,
                 override: Any = None) -> tuple[str, str, int]:
    """从候选里随机挑一个关键词。返回 (关键词, 来源, 候选总数)。

    有偏好数据时走 Thompson Sampling（管"这次搜什么"这个大方向），
    否则退化为均匀随机。任何异常都吞掉并回落到均匀——偏好逻辑绝不能
    影响"能不能换到壁纸"这件事。

    `override`（命令行 `--keyword`）存在时**不让偏好插手**：那是"我这次就要
    这个词"，再按偏好去挑会把明确的意图变成"参考建议"。
    """
    pool, source = keyword_pool(cfg, override)
    if prefs is not None and source != "override":
        try:
            from .prefs import PrefParams
            p = PrefParams(cfg)
            if p.enabled:
                chosen = prefs.sample_keyword(pool, p)
                if chosen:
                    return chosen, source, len(pool)
        except Exception as exc:      # noqa: BLE001 - 偏好坏了也得能换壁纸
            log.warning("按偏好挑关键词失败，回落到均匀随机：%s", exc)
    return random.choice(pool), source, len(pool)


# --------------------------------------------------------------------- 搜索
def search(client: WallhavenClient, keyword: str, page: int, *,
           atleast: str | None = None, resolutions: str | None = None,
           ratios: str | None = None,
           sorting: str | None = None, color: str | None = None,
           seed: str | None = None, on_wait: Callable[[float, str], None] | None = None,
           ) -> dict[str, Any]:
    """一次搜索。atleast/resolutions/ratios 传 None 表示用配置里的值。"""
    return client.search(
        keyword=keyword,
        page=page,
        atleast=atleast,
        resolutions=resolutions,
        ratios=ratios,
        sorting=sorting,
        color=color,
        seed=seed,
        on_wait=on_wait,
    )


def pick_random_item(items: list[dict[str, Any]], store: DownloadStore,
                     skip_downloaded: bool = True,
                     prefs: PrefsLike | None = None,
                     cfg: Config | None = None,
                     ) -> dict[str, Any] | None:
    """从一批结果里随机挑一张，默认跳过已经下载过的。

    带偏好时用 softmax 软权重（管"这批里挑哪张"这个细粒度选择）。

    ⚠️ `fresh` 优先的语义必须保留：一旦改成"全池加权"，已经下载过的图会被
    反复抽出来，use_count 暴涨，去重形同虚设。
    """
    if not items:
        return None
    pool = items
    if skip_downloaded:
        fresh = [it for it in items if not store.has(str(it.get("id")))]
        if fresh:
            pool = fresh

    if prefs is not None and cfg is not None and len(pool) > 1:
        try:
            from .prefs import PrefParams
            p = PrefParams(cfg)
            if p.enabled:
                chosen = prefs.pick_weighted(
                    pool, p, fill_mode=str(cfg.get("fill_mode") or "fill"))
                if chosen is not None:
                    return chosen
        except Exception as exc:      # noqa: BLE001 - 同上，宁可均匀也不能不换
            log.warning("按偏好挑图失败，回落到均匀随机：%s", exc)
    return random.choice(pool)


# --------------------------------------------------------------------- 详情字段
# 详情接口 `/api/v1/w/{id}` 才有的字段（搜索接口给不了）。下载和回填两条路
# 共用这一份抽取逻辑——两处各写一份迟早会不一致。
DETAIL_FIELDS: tuple[str, ...] = (
    "tags", "uploader", "views", "favorites", "dimension_x", "dimension_y",
)


def detail_fields(detail: dict[str, Any]) -> dict[str, Any]:
    """从详情接口的响应里抽出我们关心的字段。纯函数，方便单测。

    返回的字典**只包含确实取到值的键**——没取到的键干脆不出现。这样调用方能用
    `"uploader" in extra` 区分"接口没给这个字段"和"取回来是空的"，
    而后者不该覆盖掉记录里已有的值。
    """
    from .prefs import tag_names

    out: dict[str, Any] = {}
    names = tag_names(detail.get("tags") or [])
    if names:
        out["tags"] = names
    uploader = detail.get("uploader")
    if isinstance(uploader, dict):
        username = str(uploader.get("username") or "").strip()
        if username:
            out["uploader"] = username
    for key in ("dimension_x", "dimension_y", "views", "favorites"):
        value = as_int(detail.get(key), 0)
        if value > 0:
            out[key] = value
    return out


# --------------------------------------------------------------------- 下载
def download_wallpaper(item: dict[str, Any], keyword: str, cfg: Config,
                       downloader: Downloader, store: DownloadStore,
                       *, apply: bool = True,
                       extra: dict[str, Any] | None = None,
                       on_progress: BytesCb | None = None,
                       on_stage: ProgressCb | None = None) -> dict[str, Any]:
    """下载一张图（已存在则复用），可选立即设为壁纸，返回记录字典。

    extra 来自详情接口（`detail_fields()`），携带 tags / uploader / 浏览数这些
    搜索结果里没有的字段。**None 或缺少某个键表示"这次没取到"**，此时沿用旧记录
    里的同名字段，免得把已经回填好的数据覆盖成空。

    返回的记录里多两个**只存在于返回值、不落盘**的键：`fresh_download`（这次
    是不是真的新下了文件，而不是复用已有的本地文件）和 `applied`（这次有没有
    真的动过桌面）。它们是"这一次动作"的属性，打分窗的「换回上一张」靠它们决定
    要不要删文件、该不该给这个按钮。
    """
    iid = str(item.get("id") or "")
    if not iid:
        raise WallpaperError("这条结果缺少 id，无法下载")

    resolution = str(item.get("resolution") or "unknown")
    url = str(item.get("path") or "")
    if not url:
        raise WallpaperError("这条结果没有原图地址")

    save_dir = cfg.save_dir
    naming = cfg.get("naming") or "keyword_res_id"
    ext = guess_ext(str(item.get("file_type") or ""), url)
    dest, subdir, filename = target_path(save_dir, keyword, resolution, iid, ext, naming)

    # 去重：同一张图已经有本地文件就直接复用
    existing = store.existing_file(iid)
    if existing:
        dest = existing
        subdir = dest.parent.name
        filename = dest.name
        if on_stage:
            on_stage(f"已存在，直接复用：{filename}")
    else:
        if on_stage:
            on_stage(f"正在下载 {filename} …")
        downloader.download_to_file(url, dest, on_progress=on_progress)

    if apply:
        if on_stage:
            on_stage("正在设为桌面壁纸 …")
        apply_wallpaper(dest, cfg)

    record = {
        "id": iid,
        "keyword": keyword,
        "subdir": subdir,
        "filename": filename,
        "path": str(dest),
        "url": url,                    # 原图直链，本地文件被删后靠它重新下载
        "resolution": resolution,
        "file_size": _safe_size(dest) or int(item.get("file_size") or 0),
        "page_url": str(item.get("url") or ""),
        "thumb_url": str(((item.get("thumbs") or {}).get("large"))
                         or ((item.get("thumbs") or {}).get("small")) or ""),
        "category": str(item.get("category") or ""),
        "favorites": int(item.get("favorites") or 0),
        # 浏览数：搜索接口就返回，所以是**免费**的；老记录靠回填补
        "views": int(item.get("views") or 0),
        "colors": item.get("colors") or [],
    }
    # 详情接口才有的字段：优先用 extra，其次用搜索结果里自带的（dimension_x/y
    # 搜索接口也返回），最后才沿用旧记录里的。一个都没取到就不写这个键。
    old = store.get(iid) or {}
    for key in DETAIL_FIELDS:
        value = (extra or {}).get(key) or item.get(key)
        if key in ("views", "favorites", "dimension_x", "dimension_y"):
            value = as_int(value, 0)
        if value:
            record[key] = value
        elif old.get(key):
            record[key] = old[key]

    store.upsert(record)
    # 上面 upsert 内部是 dict(old) + update，存的是副本，所以这里再改返回值
    # 不会污染落盘的记录。
    #
    # 这两个键都是"**这一次动作**"的属性，只活在返回值里、不落盘：
    #   fresh_download —— 这次是不是真的新下了文件（而不是复用已有的本地文件）
    #   applied        —— 这次有没有真的动过桌面
    # 打分窗的「换回上一张」靠它们决定"要不要删文件""该不该给这个按钮"。
    # 存进记录里下次读出来就是错的了（比如 `applied` 会永远停在 True）。
    record["fresh_download"] = existing is None
    record["applied"] = bool(apply)
    log.info("下载并处理完成：%s（%s）", dest, "已设为壁纸" if apply else "仅下载")
    return record


# --------------------------------------------------------------------- 详情并行获取
DETAIL_PREFETCH_TIMEOUT = 3.0


def _detail_already_known(store: DownloadStore, image_id: str) -> bool:
    """本地记录里已经有 tags 和作者时，不再为这张图发详情请求。"""
    iid = str(image_id or "").strip()
    if not iid:
        return False
    try:
        rec = store.get(iid)
    except Exception as exc:      # noqa: BLE001 - 读不到就照常取详情
        log.debug("读取本地记录失败（照常取详情）：%s", exc)
        return False
    if not isinstance(rec, dict):
        return False
    tags = rec.get("tags")
    return bool(isinstance(tags, list) and tags) and bool(rec.get("uploader"))


class _DetailPrefetch:
    """后台取详情，与图片下载并行；`finish()` 取回结果。

    「搜索 + 详情」以前是串行的：搜索完固定等 0.6s 节流、再等约 0.3s 网络，
    然后才开始下载。现在详情线程和下载同时跑，详情延迟被下载时间盖住。
    本地记录已有 tags/作者时直接跳过（省一次请求和 ~0.9s）。
    """

    def __init__(self, client: WallhavenClient, item: dict[str, Any],
                 store: DownloadStore, on_stage: ProgressCb | None) -> None:
        self._iid = str(item.get("id") or "").strip()
        self._result: dict[str, Any] = {}
        self._thread: threading.Thread | None = None
        if not self._iid or _detail_already_known(store, self._iid):
            return

        def _run() -> None:
            try:
                self._result = fetch_detail_fields(client, item, on_stage)
            except Exception as exc:      # noqa: BLE001 - 详情失败不能连累换壁纸
                log.warning("并行获取 %s 的详情失败：%s", self._iid, exc)

        thread = threading.Thread(target=_run, name=f"detail-{self._iid}", daemon=True)
        self._thread = thread
        thread.start()

    def finish(self, timeout: float = DETAIL_PREFETCH_TIMEOUT) -> dict[str, Any]:
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                log.warning("获取 %s 的详情超时（%.1fs），本次没有标签/作者",
                            self._iid, timeout)
                return {}
        return dict(self._result)


def _merge_detail_after_download(record: dict[str, Any],
                                 extra: dict[str, Any],
                                 store: DownloadStore) -> dict[str, Any]:
    """下载完成后把并行的详情结果补进记录和返回值（不重复 upsert/use_count）。"""
    if not extra:
        return record
    record.update(extra)
    iid = str(record.get("id") or "").strip()
    if iid:
        try:
            store.update_fields(iid, extra, save=True)
        except Exception as exc:      # noqa: BLE001 - 记录补齐失败不影响壁纸
            log.warning("把详情字段补进下载记录失败：%s", exc)
    return record


def download_wallpaper_with_detail(
    item: dict[str, Any], keyword: str, cfg: Config,
    downloader: Downloader, store: DownloadStore, client: WallhavenClient, *,
    apply: bool = True,
    on_progress: BytesCb | None = None,
    on_stage: ProgressCb | None = None,
) -> dict[str, Any]:
    """下载壁纸 + 并行取详情（随机换壁纸 / 搜索页手动应用 / 批量下载共用）。"""
    t0 = time.perf_counter()
    prefetch = _DetailPrefetch(client, item, store, on_stage)
    record = download_wallpaper(
        item, keyword, cfg, downloader, store, apply=apply,
        on_progress=on_progress, on_stage=on_stage)
    t_download = time.perf_counter()
    extra = prefetch.finish()
    t_all = time.perf_counter()
    log.info("下载+详情完成：%s（下载 %.2fs，等详情 %.2fs，合计 %.2fs）",
             record.get("filename") or record.get("id"),
             t_download - t0, t_all - t_download, t_all - t0)
    return _merge_detail_after_download(record, extra, store)


# --------------------------------------------------------------------- 设为桌面 / 回退
def apply_wallpaper(path: str | Path, cfg: Config, *,
                    remember: bool = True,
                    history: WallpaperHistory | None = None) -> None:
    """把 `path` 设为桌面壁纸；默认**把"被换掉的那张"压进回退栈**。

    所有"设壁纸"的地方都应该走这里，而不是直接调 `winwall.set_wallpaper`——
    漏一处就多一个"换了壁纸却回退不了"的洞。

    remember=False 是给**回退自己**用的：回退时若把当前那张再压回去，
    「上一张」就变成 A/B 来回弹跳（A→B 退到 A，再点一次又回 B）。

    压栈在 `set_wallpaper` **成功之后**才做：设壁纸失败（图坏了、文件被锁）
    是最常见的失败，那种情况下桌面根本没变，不该在栈里留一条"假的上一次"。
    """
    target = Path(path)
    previous: str | None = None
    if remember:
        try:
            current = get_current_wallpaper()
            if current and not same_path(current, target):
                previous = current
        except Exception as exc:      # noqa: BLE001 - 读不到当前壁纸不影响换
            log.warning("读取当前壁纸失败（不影响换壁纸，但这次记不了回退点）：%s", exc)

    set_wallpaper(target, cfg.get("fill_mode") or "fill")

    if previous:
        try:
            # 判 `is None` 而不是 `or`：WallpaperHistory 定义了 __len__，
            # **空栈是 falsy 的**，写 `history or get_history()` 会让显式传进来的
            # 空栈被悄悄换成全局单例，调用方拿到的是另一个对象（踩过）。
            hist = get_history() if history is None else history
            hist.push(previous)
        except Exception as exc:      # noqa: BLE001 - 记不上也不能算换壁纸失败
            log.warning("记录上一张壁纸失败（不影响换壁纸）：%s", exc)


def rollback_wallpaper(cfg: Config, *, history: WallpaperHistory | None = None,
                       on_stage: ProgressCb | None = None) -> dict[str, Any] | None:
    """换回上一张壁纸。没有可回退的了（栈空 / 文件全被删）回 None。

    纯本地操作：不联网、不下载，所以上游挂了、代理断了它照样能用。
    """
    # 同样判 `is None`：空栈是 falsy 的，`history or get_history()` 会把它换掉。
    hist = get_history() if history is None else history
    target = hist.pop_existing()
    if not target:
        log.info("回退请求：回退栈里已经没有可用的壁纸了")
        return None
    path = Path(target)
    if on_stage:
        on_stage(f"正在换回上一张：{path.name}")
    try:
        apply_wallpaper(path, cfg, remember=False, history=hist)
    except Exception:
        # 回退失败时**把这一项放回栈**。`pop_existing()` 弹出时就已经落盘了，
        # 不还回去的话：用户看到"回退失败"，但那个回退点从此消失，下次点会退到
        # 更早的一张——一次失败白白吃掉一个回退点，而且完全没有提示。
        try:
            hist.push(target)
        except Exception as exc:      # noqa: BLE001 - 放不回去也不能盖掉原错误
            log.warning("回退失败后把壁纸放回栈也失败了：%s", exc)
        raise
    log.info("已换回上一张壁纸：%s", path)
    return {"path": str(path), "filename": path.name}


def _inside_save_dir(path: Path, save_dir: Path) -> bool:
    """这个文件在保存目录里面吗。

    给"丢进回收站"当护栏用。`move_to_recycle_bin` 走的是 `FOF_ALLOWUNDO`，
    而 **ALLOWUNDO 只对本地固定磁盘有效**：网络盘、部分 U 盘上没有回收站，
    那时它等同于**永久删除**。所以路径必须先确认是自己图库里的，绝不能
    因为记录里的路径被改坏（或用户手改了 `downloaded.json`）就去删别处的文件。
    """
    try:
        root = Path(os.path.normcase(os.path.abspath(str(save_dir))))
        target = Path(os.path.normcase(os.path.abspath(str(path))))
    except (OSError, ValueError):
        return False
    # 必须是 root **底下**的东西，root 自己不算——判据要和函数名一致，
    # 否则"路径被改坏成保存目录本身"这种情况会被当成合法目标放过去。
    return target != root and target.is_relative_to(root)


def discard_wallpaper(record: dict[str, Any], cfg: Config, *,
                      history: WallpaperHistory | None = None,
                      store: DownloadStore | None = None,
                      prefs: Any = None,
                      on_stage: ProgressCb | None = None,
                      record_feedback: bool = True,
                      force_delete: bool = False) -> dict[str, Any]:
    """「换回上一张」：把刚换上的这张撤掉，桌面退回上一张。

    打分窗和 `--random` 的打分窗共用这一个入口，所以它必须能脱离界面运行——
    里面一行 Tk 都没有。四步的顺序不能乱：

    1. **先回退桌面**（弹回退栈顶那张）。回退不成功就**到此为止**：桌面还指着
       这张图，这时候去删文件只会让桌面指向一个不存在的路径。
    2. 回退成了就**立刻记一次弱负反馈**（`_record_rejection` → `rejected`，
       `REJECT_SCORE` 配减半的 α）——这一步跟文件无关，桌面已经变了，偏好层
       就该知道这张被否掉了。**不是** NEUTRAL 的跳过（2026-09-24，D5）。
    3. 只有"这次真的新下了文件"（`fresh_download`）才丢进**回收站**。复用本地
       已有文件的情况不删——那是图库里的老成员，不是这次动作产生的垃圾，
       删掉等于顺手毁掉用户早就存着的图。
    4. **丢成功了才**把记录从图库里移除。丢失败就留着记录，否则文件还在盘上、
       库里却没它了，下次会被当成新图重新下载一份。

    两个 2026-12-10 加的开关（**默认值等于老行为**）：

    `record_feedback=False` —— 调用方已经记过这次评分了（低分自动丢弃那条路：
      用户打的分已经进了统计，再补一条 `rejected` 就是同一件事记两遍，
      会把这张图对偏好的影响放大一倍）。跳过第 2 步，其余照旧。

    `force_delete=True` —— 复用本地已有文件也删（低分清理那条路：用户明确说
      "这张 2 分"，那就不该因为是图库老成员就留着。原来的"复用不删"是给
      「换回上一张」用的——那次动作没产生新文件，删掉是误伤）。

    **不抛异常**，结果全从返回字典里读：
        rolled_back     桌面有没有真的换回去（False 时后面几项必然都是 False）
        path/filename   换回去的那张
        recycled        文件有没有进回收站
        recycled_name   被丢进回收站的那个文件名
        removed_record  记录有没有从图库里删掉
    """
    out: dict[str, Any] = {
        "rolled_back": False, "path": "", "filename": "",
        "recycled": False, "recycled_name": "", "removed_record": False,
    }
    # 判 `is None`：WallpaperHistory 定义了 __len__，**空栈是 falsy 的**，
    # 写 `history or get_history()` 会把调用方显式传进来的空栈悄悄换掉（踩过）。
    hist = get_history() if history is None else history
    db = get_store() if store is None else store

    try:
        back = rollback_wallpaper(cfg, history=hist, on_stage=on_stage)
    except Exception as exc:          # noqa: BLE001 - 回退失败就什么都别做
        log.warning("换回上一张失败，这张保持不动：%s", exc)
        return out
    if not back:
        # 正常路径下按钮已经置灰，走不到这里；留个兜底，免得静默什么都不发生
        log.info("请求丢弃壁纸，但回退栈里没有可用的上一张，不做任何改动")
        return out

    out["rolled_back"] = True
    out["path"] = str(back.get("path") or "")
    out["filename"] = str(back.get("filename") or "")
    if record_feedback:
        _record_rejection(record, cfg, prefs)

    iid = str(record.get("id") or "")
    target = Path(str(record.get("path") or ""))

    if not record.get("fresh_download") and not force_delete:
        log.info("这张是复用本地已有文件，回退但不删文件：%s", target)
        return out

    if same_path(target, out["path"]):
        # 理论上不可能（要丢的那张和刚换回去的是两张不同的图）。真发生了就以
        # "保住文件"为准——宁可留下一个多余文件，也不能把桌面指着的那张删了。
        log.warning("要丢弃的文件和刚换回去的是同一个，不删：%s", target)
        return out

    if not _inside_save_dir(target, cfg.save_dir):
        log.warning("这张图不在保存目录里，不删：%s（保存目录 %s）", target, cfg.save_dir)
        return out

    out["recycled_name"] = target.name
    out["recycled"] = move_to_recycle_bin(target)
    if not out["recycled"]:
        log.warning("文件没能移入回收站，保留记录，免得它变成没人管的孤儿文件：%s", target)
        return out

    try:
        cleanup_empty_dirs(cfg.save_dir, target.parent)
    except Exception as exc:          # noqa: BLE001 - 清目录失败不影响结果
        log.warning("清理空目录失败：%s", exc)
    try:
        db.remove(iid)
        out["removed_record"] = True
    except Exception as exc:          # noqa: BLE001 - 文件已经进回收站了，这是收尾
        log.warning("从图库移除记录失败（文件已进回收站）：%s", exc)
    log.info("「换回上一张」完成：已丢弃 %s，回到 %s", target.name, out["filename"])
    return out


def _record_rejection(record: dict[str, Any], cfg: Config,
                      prefs: PrefsLike | None = None) -> None:
    """把"这张被否掉了"记成一次**弱负反馈**。

    2026-09-24 改（见 docs/fixed-defects.md D5）。原来是记成一次跳过（NEUTRAL），
    理由是"**'我没看上'和'我觉得它很差'不是一回事**，真打 0 分会连坐它身上那些
    其实无辜的标签（比如 `nature`）"。那个理由**是对的**，但结论过头了：
    把信号整段扔掉，等于让"我看了、明确不要"和"我没空看"变成同一种样本。

    现在折中成"有方向但很轻"：偏好层用一个偏低的分数（`REJECT_SCORE`）配
    **减半的 α** 吃进这次否定——既不会让一次误触把一个主题整体压下去，
    也不再丢掉这个信号。真正的"跳过"（弹窗超时 / 点「跳过」）仍然记 NEUTRAL。

    prefs 传 None 表示用全局单例；传进来一个 `PreferenceStore` 就走它（单测用）。
    """
    try:
        from .prefs import apply_rating
        apply_rating(record, {"rejected": True}, cfg, prefs=prefs)
    except Exception as exc:          # noqa: BLE001 - 偏好写不进去不影响换回
        log.warning("记录「换回上一张」的弱负反馈失败：%s", exc)


# --------------------------------------------------------------------- 随机换一张
def local_library_pick(store: DownloadStore,
                       *, exclude: set[str] | None = None) -> dict[str, Any] | None:
    """从本地已下载的图里随机挑一张（只认文件确实还在的）。

    exclude 是「不想再抽到」的文件路径集合（按大小写不敏感比较），一般传当前
    壁纸，免得"换了个寂寞"。但如果排除之后一张都不剩（本地只剩当前这一张），
    就退回未过滤的列表——换回同一张也强过换不了。一条可用记录都没有时回 None。
    """
    alive: list[dict[str, Any]] = []
    for rec in store.all():
        path = str(rec.get("path") or "")
        if path and Path(path).is_file():
            alive.append(rec)
    if not alive:
        return None
    skip = {str(p).lower() for p in (exclude or ())}
    fresh = [r for r in alive if str(r.get("path") or "").lower() not in skip]
    return random.choice(fresh or alive)


def latest_ratings(prefs: Any) -> dict[str, float]:
    """image_id → **最近一次**评分的总分（跳过的不算）。

    一张图可能被打过多次分；复用图库时只认最后那一次——用户改过的分数才是他
    现在的看法。读不到明细就回空字典（这个函数只服务"要不要复用"）。
    """
    out: dict[str, float] = {}
    for row in getattr(prefs, "ratings", None) or ():
        if not isinstance(row, dict) or row.get("skipped"):
            continue
        try:
            total = float(row.get("total"))
        except (TypeError, ValueError):
            continue
        iid = str(row.get("image_id") or "").strip()
        if iid:
            out[iid] = total      # 后出现的覆盖先出现的 = 最新一次
    return out


def _record_dims(rec: dict[str, Any]) -> tuple[int, int]:
    """从下载记录里取 (宽, 高)：优先 dimension_x/y，缺失时解析 resolution。"""
    try:
        w = int(rec.get("dimension_x") or 0)
        h = int(rec.get("dimension_y") or 0)
    except (TypeError, ValueError):
        w = h = 0
    if w > 0 and h > 0:
        return w, h
    text = str(rec.get("resolution") or "").strip().lower().replace(" ", "")
    a, sep, b = text.partition("x")
    if sep and a.isdigit() and b.isdigit():
        return int(a), int(b)
    return 0, 0


def _ratio_match(w: int, h: int, ratio_csv: Any) -> bool:
    """记录的方向/比例是否匹配所选比例（空 = 不限比例）。"""
    tokens = [t.strip().lower() for t in str(ratio_csv or "").split(",") if t.strip()]
    if not tokens:
        return True
    if w <= 0 or h <= 0:
        return False
    ar = w / h
    for token in tokens:
        if token == RATIO_PORTRAIT:
            if h > w:
                return True
        elif token == RATIO_LANDSCAPE:
            if w > h:
                return True
        else:
            a, sep, b = token.partition("x")
            if sep and a.isdigit() and b.isdigit() and int(b) > 0:
                target = int(a) / int(b)
                if abs(math.log(ar / target)) <= 0.06:
                    return True
    return False


def _resolution_match(w: int, h: int, mode: str, value: Any) -> bool:
    """记录的分辨率是否满足 `atleast` / `exact` 约束（空值 = 不限）。"""
    text = str(value or "").strip().lower()
    if not text:
        return True
    a, sep, b = text.partition("x")
    if not (sep and a.isdigit() and b.isdigit()):
        return True
    rw, rh = int(a), int(b)
    if w <= 0 or h <= 0:
        return False
    if str(mode or "").strip().lower() == "exact":
        return w == rw and h == rh
    return w >= rw and h >= rh


def _library_reuse_pick(cfg: Config, store: DownloadStore, prefs: Any, *,
                        filters: dict[str, Any] | None = None,
                        on_stage: ProgressCb | None = None
                        ) -> dict[str, Any] | None:
    """掷骰子决定"这次要不要复用本地图库里的高分图"。要就设成桌面并返回记录。

    这是「随机换一张」的一条**旁路**（2026-12-14）：不动网络、不发请求，直接从
    `downloaded.json` 里挑一张"你打过 `pref_reuse_min_score` 分及以上"的图。
    挑不到（没评过高分 / 文件都没了 / 只剩当前这张）就返回 None，调用方照常去
    下载新图——**绝不能因为这条通道失败就换不了壁纸**。

    复用同样会弹打分窗（返回的 `applied` 是 True），而且再次打分**覆盖**这张图
    之前的分数（见 `prefs.apply_rating`）。
    """
    try:
        from .prefs import PrefParams
        p = PrefParams(cfg)
        if not p.enabled or p.reuse_p <= 0:
            return None
        if random.random() >= p.reuse_p:
            return None
        scores = latest_ratings(prefs)
        if not scores:
            return None
        try:
            current = get_current_wallpaper()
        except Exception:             # noqa: BLE001 - 读不到就当没有当前壁纸
            current = ""
        ratio_csv = ""
        res_mode = "atleast"
        res_value = ""
        if filters:
            ratio_csv = resolve_ratio_value(filters.get("ratios", cfg.get("ratio")))
            res_mode = str(filters.get("resolution_mode") or "atleast")
            if res_mode == "exact":
                res_value = str(filters.get("resolutions") or "")
            else:
                res_value = str(filters.get("atleast") or "")
        candidates: list[tuple[dict[str, Any], float]] = []
        for rec in store.all():
            iid = str(rec.get("id") or "").strip()
            score = scores.get(iid)
            if score is None or score < p.reuse_min_score:
                continue
            path = Path(str(rec.get("path") or ""))
            if not path.is_file():
                continue
            if current and same_path(path, current):
                continue
            if filters:
                # 搜索页的随机换一张带了比例/分辨率条件：复用的旧图也要满足，
                # 否则选了竖屏却复用了横屏旧图，界面上完全看不出原因。
                w, h = _record_dims(rec)
                if not _ratio_match(w, h, ratio_csv) or not _resolution_match(
                        w, h, res_mode, res_value):
                    continue
            candidates.append((rec, score))
        if not candidates:
            log.info("复用图库：没有评分 ≥ %g 且文件还在的图，改为下载新图",
                     p.reuse_min_score)
            return None
        rec, score = random.choice(candidates)
        path = Path(str(rec.get("path") or ""))
        if on_stage:
            on_stage(f"这次不下载新图：从本地图库挑了一张你打过 {score:g} 分的")
        apply_wallpaper(path, cfg)
        store.upsert(rec)
        out = store.get(str(rec.get("id") or "")) or dict(rec)
        out["applied"] = True
        out["fresh_download"] = False
        # 这两个键只活在返回值里（和 `_explore` / `_fallback_reason` 同一个套路）：
        # 落盘就成了"这张图永远是从图库复用的"，下次读出来是错的。
        out["_library_reuse"] = True
        out["_library_score"] = score
        log.info("复用本地图库：%s（评分 %g）", path, score)
        return out
    except Exception as exc:          # noqa: BLE001 - 旁路失败不能影响换壁纸
        log.warning("复用本地图库失败，改为下载新图：%s", exc)
        return None


def _apply_local_fallback(cfg: Config, store: DownloadStore,
                          on_stage: ProgressCb | None = None,
                          *, exclude: set[str] | None = None,
                          reason: str = "") -> dict[str, Any] | None:
    """上游不可用时，退回本地图库换一张。任何失败都回 None，让调用方照常报错。

    这条路径是**纯本地**的：不碰网络，所以哪怕代理挂了、wallhaven 宕机，
    也一定能把壁纸换掉。代价是换到的不是新图，所以默认关闭
    （配置项 `offline_fallback`）——「换一张新的」和「换回旧的」是两种意图，
    不能替用户做主。

    `reason` 是给**打分窗**看的一句话（"wallhaven 不可用（network）"）。
    这条路同样会弹打分窗——桌面确实换了，用户也确实看到了这张图，该问就得问；
    但如果不说明"这是本地的旧图、不是新下载的"，用户会以为随机换一张失灵了，
    打的分也就带着情绪（2026-12-10 加）。
    """
    try:
        rec = local_library_pick(store, exclude=exclude)
        if rec is None:
            log.warning("本地图库没有可用文件，无法回退")
            return None
        path = Path(str(rec.get("path")))
        if on_stage:
            on_stage(f"wallhaven 不可用，改从本地图库换一张：{path.name}")
        apply_wallpaper(path, cfg)
        # 这确实是一次"使用"，所以走 upsert 让 use_count 正常累加
        store.upsert(rec)
        log.info("已回退到本地图库：%s", path)
        out = store.get(str(rec.get("id") or "")) or rec
        # 这条路径同样**动过桌面**，所以打分窗该给「换回上一张」。但它是复用图库里
        # 已有的文件，`fresh_download` 是 False —— 回退时只换桌面、不删文件，
        # 那是对的：这张图本来就在图库里，不是这次产生的。
        out["applied"] = True
        out["fresh_download"] = False
        # 这个键只活在返回值里（和 `_explore` / `_explore_pair` 同一个套路）：
        # 落盘就成了"这张图永远是从本地退回来的"，下次读出来是错的。
        out["_fallback_reason"] = reason or "wallhaven 暂时不可用"
        return out
    except Exception as exc:          # noqa: BLE001 - 回退失败也不能盖掉原始错误
        log.warning("本地图库回退失败：%s", exc)
        return None


def describe_filters(filters: dict[str, Any], keyword: str = "") -> str:
    """把一次随机用的搜索条件压成一行人话（状态栏用）。

    存在的理由（2026-09-24 加，见 docs/fixed-defects.md 的 N5）：搜索页的
    「随机换一张」以前**完全忽略搜索页上的筛选**，一律走设置页的默认配置——
    用户把关键词填成 `cyberpunk`、比例改成 21:9，点下去却按 `nature` + 16:9 出图，
    而且界面上看不出任何原因。现在条件跟搜索页走，并且**把用了什么条件说出来**。
    """
    kw = keyword or str(filters.get("keyword") or "")
    parts = [f"关键词「{kw}」" if kw else "不限关键词"]
    mode = str(filters.get("resolution_mode") or "atleast")
    if mode == "exact":
        res = str(filters.get("resolutions") or "")
        if res:
            parts.append(f"={res}")
    else:
        res = str(filters.get("atleast") or "")
        if res:
            parts.append(f"≥{res}")
    ratio = str(filters.get("ratios") or "")
    if ratio == "portrait":
        parts.append("竖屏")
    elif ratio == "landscape":
        parts.append("横屏")
    else:
        parts.append(ratio.replace("x", ":") if ratio else "不限比例")
    sorting = str(filters.get("sorting") or "")
    if sorting:
        parts.append(sorting)
    return " · ".join(parts)


def _search_with_sort_fallback(client: WallhavenClient, *, keyword: str, page: int,
                               atleast: Any, resolutions: Any = None,
                               categories: Any, ratios: Any,
                               sorting: Any, order: Any, color: Any,
                               ) -> tuple[dict[str, Any], Any]:
    """搜一次；`toplist` 排序下零结果时自动退回 `favorites` 再搜一次。

    为什么（2026-12-17 实测）：wallhaven 的 `toplist` 只覆盖"收藏量够高"的
    一小撮图。`studio ghibli` + 1920x1080 + 16x9 在 `toplist` 下 `total=0`，
    换 `favorites` 有 273 张——用户手动搜（搜索页默认 favorites）明明有结果，
    随机换壁纸却报"没有搜到结果"。只换排序，其余筛选条件原样保留。

    返回 `(结果, 实际生效的排序)`：调用方后续重试应沿用生效后的排序，
    免得每次都先撞一次 toplist 的空结果。
    """
    result = client.search(keyword=keyword, page=page, atleast=atleast,
                           resolutions=resolutions,
                           categories=categories, ratios=ratios, sorting=sorting,
                           order=order, color=color)
    if str(sorting or "").lower() != "toplist":
        return result, sorting
    meta = result.get("meta") or {}
    if (result.get("items") or []) or int(meta.get("total") or 0) > 0:
        return result, sorting
    log.info("关键词「%s」在 toplist 排序下没有结果，改用 favorites 再搜", keyword)
    result = client.search(keyword=keyword, page=1, atleast=atleast,
                           resolutions=resolutions,
                           categories=categories, ratios=ratios,
                           sorting="favorites", order=order, color=color)
    return result, "favorites"


def random_wallpaper(cfg: Config | None = None, *,
                     client: WallhavenClient | None = None,
                     downloader: Downloader | None = None,
                     store: DownloadStore | None = None,
                     prefs: PrefsLike | None = None,
                     filters: dict[str, Any] | None = None,
                     keyword_override: str | None = None,
                     apply: bool = True,
                     on_stage: ProgressCb | None = None,
                     allow_local_fallback: bool | None = None) -> dict[str, Any]:
    """抓一张随机壁纸并设为桌面。读设置页的默认配置。

    prefs 传 None 表示不启用偏好（内部会尝试取全局单例，取不到就退化为
    和以前完全一样的行为）。

    `filters` 是**搜索页当前的筛选条件**（`search_tab._current_filters()` 的形状：
    keyword / categories / atleast / ratios / sorting / order）。给了就用它，
    没给的键回落到配置。这是为了让搜索页的「随机换一张」跟搜索页看到的条件一致。

    `keyword_override` 给命令行 `--keyword` 用：**只影响这一次调用**，不碰配置
    （见 `keyword_pool` 的说明）。`filters` 里的 keyword 优先级低于它。

    `apply=False` = **只下载，不设为壁纸**（命令行 `--download-only`，backlog #28）。
    攒图库时用得上。这条路径上：
      * 不会动桌面，所以也不会压回退栈；
      * 打分窗**不会弹**（`record["applied"]` 是 False，`prompt_rating` 会跳过）
        ——连"这张壁纸怎么样"都问不出口，因为用户根本没看到它；
      * 上游故障时的"从本地图库换一张"**整个不适用**（那是"换壁纸"的降级路径）。

    allow_local_fallback 传 None 表示跟随配置项 `offline_fallback`（默认关闭）。
    打开后，上游整体不可用时会退回本地已下载的图，而不是直接失败。

    另有一条**复用图库**的旁路（2026-12-14，配置项 `pref_reuse_p` /
    `pref_reuse_min_score`）：按概率不下载新图，直接从本地挑一张你打过高分的。
    只在没指定关键词、且 `apply=True` 时生效；挑不到就照常下载，不会失败。
    """
    cfg = cfg or get_config()
    client = client or WallhavenClient(cfg)
    downloader = downloader or Downloader(cfg)
    store = store or get_store()
    if prefs is None:
        prefs = _safe_prefs()

    f = dict(filters or {})
    override = keyword_override or (str(f.get("keyword") or "").strip() or None)

    # 先把比例 / 分辨率解析出来：复用图库过滤和后面的搜索都要用同一份，
    # 免得"搜索条件按竖屏搜、复用却拿了一张横屏旧图"。
    if f:
        ratios = resolve_ratio_value(f.get("ratios", cfg.get("ratio")))
        mode = str(f.get("resolution_mode") or "atleast").strip().lower()
        if mode == "exact":
            resolutions = str(f.get("resolutions") or "")
            atleast = ""
        else:
            atleast = str(f.get("atleast") or "")
            resolutions = ""
        if not atleast and not resolutions:
            mode, value = resolve_resolution(cfg, ratios)
            atleast = value if mode == "atleast" else ""
            resolutions = value if mode == "exact" else ""
        f = {**f, "ratios": ratios, "resolution_mode": mode,
             "atleast": atleast, "resolutions": resolutions}
    else:
        ratios = resolve_ratio_value(cfg.get("ratio"))
        mode, value = resolve_resolution(cfg, ratios)
        atleast = value if mode == "atleast" else ""
        resolutions = value if mode == "exact" else ""

    # ---- 复用本地图库（2026-12-14）
    #
    # 概率命中的话**直接设桌面并返回**，连搜索都不发——这是唯一一条"不下载新图"
    # 的随机路径。只在用户没指定关键词时走：指定了主题却给一张别的图，等于没按
    # 他说的做。挑不到高分图时自动退回下面的正常流程，用户不会看到失败。
    if apply and not override and not str(f.get("keyword") or "").strip():
        reused = _library_reuse_pick(
            cfg, store, prefs,
            filters={"ratios": ratios, "resolution_mode": mode,
                     "atleast": atleast, "resolutions": resolutions},
            on_stage=on_stage)
        if reused is not None:
            return reused

    keyword, source, pool_size = pick_keyword(cfg, prefs, override)
    if on_stage:
        if f:
            # 条件来自搜索页时，直接把"这次按什么搜"摊开说——一句话顶掉下面
            # 那几条只讲关键词的提示，免得状态栏被两条互相盖掉。
            on_stage(f"按搜索页的条件：{describe_filters(f, keyword)}")
        elif source == "override":
            on_stage(f"使用命令行指定的关键词「{keyword}」")
        elif source == "fallback":
            on_stage(f"使用关键词「{keyword}」（默认关键词为空，已回落到内置分类）")
        elif pool_size > 1:
            on_stage(f"从 {pool_size} 个关键词中随机选了「{keyword}」")
        else:
            on_stage(f"使用关键词「{keyword}」")

    sorting = f.get("sorting", cfg.get("sorting"))
    order = f.get("order", cfg.get("order"))
    categories = f.get("categories")
    color = f.get("color", cfg.get("color"))
    last_error: Exception | None = None

    # ---- 反差探索（"意外惊喜"）
    #
    # 以小概率换一条「你喜欢的主题 × 你评分低 / 没试过的风格」的查询，比如
    # `forest anime`。**不动 API 调用次数**——只是换了个 q 参数，因为 wallhaven
    # 的查询语法里空格 = AND（见 docs/fixed-defects.md 的 N10）。
    #
    # 只在**没给搜索页条件、也没给 `--keyword`** 时走：那两种都是"我就要按这些
    # 条件搜"，替它们做主不合适。
    explore = None if (f or keyword_override) else _explore_pick(prefs, cfg)
    if explore is not None:
        picked = _try_explore(
            cfg, client, downloader, store, prefs, explore,
            atleast=atleast, categories=categories, ratios=ratios,
            sorting=sorting, order=order, color=color,
            resolutions=resolutions, apply=apply,
            on_stage=on_stage,
        )
        if picked is not None:
            return picked
        # 没成就退回普通通道（`keyword` 一个字都没改，`_try_explore` 全在自己的
        # 局部里用探索查询）。**不能因为一次探索失败就整次换壁纸失败。**

    # 多试几页，尽量避开已经下载过的图
    # `page_cap`：拿到 `last_page` 后记住它，后续重试只在有效页范围内抽。
    # 以前固定 `randint(1, 5)`，遇到结果不足 5 页的关键词（toplist 下
    # `one piece` 只有 1 页、`cyberpunk anime` 只有 1 页）有 80% 概率抽到空页，
    # 4 次全空就误报"没有搜到结果"。
    page_cap: int | None = None
    for attempt in range(4):
        page = random.randint(1, min(5, page_cap) if page_cap else 5)
        try:
            result, sorting = _search_with_sort_fallback(
                client, keyword=keyword, page=page, atleast=atleast,
                resolutions=resolutions,
                categories=categories, ratios=ratios, sorting=sorting,
                order=order, color=color,
            )
        except WallpaperError as exc:
            last_error = exc
            log.warning("第 %d 次搜索失败：%s", attempt + 1, exc)
            if exc.kind in UPSTREAM_DOWN_KINDS:
                # 上游整体不可用，换页码不可能有不同结果，别再白等剩下的次数
                log.warning("上游不可用（%s），不再换页重试", exc.kind)
                break
            continue

        items = result.get("items") or []
        meta = result.get("meta") or {}
        total = int(meta.get("total") or 0)
        last_page = int(meta.get("last_page") or 0)
        if not items:
            last_error = NoResult(f"关键词「{keyword}」没有搜到结果")
            if total > 0 and last_page > 0 and page > last_page:
                # 页码越过最后一页：接口返回空列表但 total>0，不是"没结果"
                page_cap = last_page
                continue
            if total == 0:
                # 真没结果：换页也不会有不同答案，别再白烧配额
                break
            continue
        if last_page > 0:
            page_cap = last_page
        item = pick_random_item(items, store, prefs=prefs, cfg=cfg)
        if item is None:
            last_error = NoResult(f"关键词「{keyword}」没有搜到结果")
            continue

        # 详情与下载并行（tags / 作者只有详情接口有；只对最终选中的这一张请求，
        # 本地记录已齐全时直接跳过）。详见 `download_wallpaper_with_detail`。
        try:
            return download_wallpaper_with_detail(
                item, keyword, cfg, downloader, store, client,
                apply=apply, on_stage=on_stage)
        except WallpaperError as exc:
            last_error = exc
            log.warning("下载失败，换一张重试：%s", exc)
            # 图片地址本身有问题（404 / 解析失败 / 磁盘写不进）值得换一张再试；
            # 但网络层挂了的话，换哪张都一样，立刻收手。
            if exc.kind in UPSTREAM_DOWN_KINDS:
                log.warning("下载阶段上游不可用（%s），不再换图重试", exc.kind)
                break
            continue

    # 上游整体不可用 + 用户开了降级开关 → 从本地图库换一张，别让"换壁纸"彻底失败。
    # `apply=False`（只下载）时整条路不适用：它做的事就是"换一张桌面"，
    # 而这次我们压根不该动桌面。
    if allow_local_fallback is None:
        allow_local_fallback = bool(cfg.get("offline_fallback", False))
    if (apply and allow_local_fallback and isinstance(last_error, WallpaperError)
            and last_error.kind in UPSTREAM_DOWN_KINDS):
        record = _apply_local_fallback(
            cfg, store, on_stage, exclude={get_current_wallpaper()},
            # 原因写清楚：打分窗要把它原样告诉用户（"为什么给我看旧图"）。
            reason=f"wallhaven 不可用（{last_error.kind}）",
        )
        if record is not None:
            return record

    if isinstance(last_error, WallpaperError):
        raise last_error
    raise WallpaperError("随机换壁纸失败，重试多次仍未成功")


def _safe_prefs() -> PrefsLike | None:
    """拿全局偏好单例。失败时回 None，让调用方走原来的均匀随机。"""
    try:
        from .prefs import get_prefs
        return get_prefs()
    except Exception as exc:          # noqa: BLE001
        log.warning("偏好模块不可用，本次按均匀随机：%s", exc)
        return None


# --------------------------------------------------------------------- 反差探索
def _prefs_call(prefs: PrefsLike | None, method: str, *args: Any) -> None:
    """调偏好层的一个方法并落盘。**失败只记日志**——探索是锦上添花。"""
    fn = getattr(prefs, method, None)
    if not callable(fn):
        return
    try:
        fn(*args)
        save = getattr(prefs, "save", None)   # 测试用的假实现可能没有 save
        if callable(save):
            save()
    except Exception as exc:          # noqa: BLE001
        log.warning("偏好层 %s 调用失败：%s", method, exc)


def _explore_pick(prefs: PrefsLike | None,
                  cfg: Config) -> tuple[str, tuple[str, str]] | None:
    """问一次"这次要不要走反差探索"。要就返回 `(查询串, (主题, 风格))`。

    所有异常都吞掉——探索只是锦上添花，绝不能影响"能不能换到壁纸"。
    """
    if prefs is None:
        return None
    try:
        from .prefs import PrefParams
        p = PrefParams(cfg)
        if not p.enabled:
            return None
        # `effective_explore_p` 会按探索通道的历史战绩自动降频（护栏之一）
        chance = prefs.effective_explore_p(p)
        if chance <= 0 or random.random() >= chance:
            return None
        return prefs.pick_explore_query(p)
    except Exception as exc:          # noqa: BLE001
        log.warning("反差探索不可用，本次走普通通道：%s", exc)
        return None


def _try_explore(cfg: Config, client: WallhavenClient, downloader: Downloader,
                 store: DownloadStore, prefs: PrefsLike | None,
                 explore: tuple[str, tuple[str, str]], *,
                 atleast: str, categories: Any, ratios: Any, sorting: Any,
                 order: Any, color: Any, resolutions: str = "",
                 apply: bool = True,
                 on_stage: ProgressCb | None = None
                 ) -> dict[str, Any] | None:
    """走一次探索通道。成功返回记录，失败返回 None（调用方退回普通通道）。

    **只试一次、只搜第 1 页**：探索查询是"两个 tag 的交集"，命中面本来就窄，
    搜不到就是没货——换页码也没用，只会白烧配额（`random_wallpaper` 那个 4 次
    换页循环是给普通通道准备的）。
    """
    query, pair = explore
    if on_stage:
        on_stage(f"惊喜探索：{pair[0]} × {pair[1]}"
                 "（你喜欢的主题 × 你较少尝试的风格）")
    try:
        result, _used_sorting = _search_with_sort_fallback(
            client, keyword=query, page=1, atleast=atleast,
            resolutions=resolutions,
            categories=categories, ratios=ratios,
            sorting=sorting, order=order, color=color)
    except WallpaperError as exc:
        log.warning("探索查询「%s」搜索失败：%s", query, exc)
        return None

    item = pick_random_item(result.get("items") or [], store, prefs=prefs, cfg=cfg)
    if item is None:
        # 这组词没货 → 记一笔重罚（比"打低分"重：搜不出东西说明这个词组合
        # 根本不存在，再试一百次也一样）
        _prefs_call(prefs, "penalize_combo", pair[0], pair[1])
        log.info("探索查询「%s」没有结果，已拉黑这组组合", query)
        if on_stage:
            on_stage(f"「{pair[0]} × {pair[1]}」没搜到图，改走普通通道")
        return None

    try:
        record = download_wallpaper_with_detail(
            item, query, cfg, downloader, store, client,
            apply=apply, on_stage=on_stage)
    except WallpaperError as exc:
        log.warning("探索通道下载失败，改走普通通道：%s", exc)
        return None

    # 这三个键**只活在返回值里**（`download_wallpaper` 内部已经 upsert 完了，
    # 所以不会落进 downloaded.json）——和 `fresh_download` / `applied` 同一个套路。
    record["_explore"] = True
    record["_explore_pair"] = pair
    _prefs_call(prefs, "mark_explored")
    log.info("探索通道出图：%s（%s × %s）", record.get("filename"), pair[0], pair[1])
    return record


def fetch_detail_fields(client: WallhavenClient, item: dict[str, Any],
                         on_stage: ProgressCb | None) -> dict[str, Any]:
    """取这张图**详情接口才有的**字段（tags / 作者 / 浏览数…）。

    这个请求是**尽力而为**的：拿不到就当作"没取到"，绝不能让整次换壁纸失败，
    所以吞掉全部异常只记日志。返回空字典表示没取到。

    以前这里叫 `_fetch_tags` 并且只在 `pref_enabled` 时才发请求——那时 tags 只服务
    偏好学习。现在标签和作者是**要显示给人看的**，所以关掉偏好学习也得取。
    """
    iid = str(item.get("id") or "")
    if not iid:
        return {}
    try:
        detail = client.fetch_detail(iid)
    except Exception as exc:          # noqa: BLE001 - 尽力而为，失败不阻断换壁纸
        log.warning("获取 %s 的详情失败，本次没有标签/作者：%s", iid, exc)
        return {}
    out = detail_fields(detail)
    # 详情接口还带回了 dimension_x/y，顺手补进 item，让分辨率适配度能算
    for key in ("dimension_x", "dimension_y"):
        if not item.get(key) and detail.get(key):
            item[key] = detail[key]
    names = out.get("tags") or []
    if on_stage and names:
        on_stage(f"已获取 {len(names)} 个标签")
    return out


def delete_wallpaper(record: dict[str, Any], cfg: Config) -> None:
    """把本地文件**移入回收站**并清理空目录（历史面板用）。

    两道护栏，缺一不可（都是 2026-09-24 补的，见 docs/fixed-defects.md D1 / D9）：

    * **必须在保存目录里**（`_inside_save_dir`）。`record["path"]` 是会被改坏的
      数据——用户手改 `downloaded.json`、迁移中断留下半截路径、别的版本写坏字段。
      没有这道检查，历史页点一下「删除」就会把保存目录**之外**的任意文件删掉。
      `discard_wallpaper()` 一直有这道护栏，这里原本是漏的。
    * **走回收站，不用 `unlink()`**。历史页的「删除」和「换回上一张」是同一个
      用户意图（"这张我不要了"），行为必须一致——都进回收站，误删了能捞回来。
      以前这里直接永久删除，两条删除语义不一致，用户没法判断"删错了能不能捞回来"。

    失败抛 `WallpaperError`（让调用方能提示用户）；**静默返回会让用户以为删掉了**。
    """
    path = Path(str(record.get("path") or ""))
    if not _inside_save_dir(path, cfg.save_dir):
        raise WallpaperError(f"这条记录的文件不在保存目录里，拒绝删除：{path}")
    if not path.is_file():
        return                      # 文件已经不在了，没什么可删的
    if not move_to_recycle_bin(path):
        raise WallpaperError(f"文件没能移入回收站（可能被占用、或磁盘只读）：{path}")
    cleanup_empty_dirs(cfg.save_dir, path.parent)


# --------------------------------------------------------------------- 打分结果
def is_low_score(result: dict[str, Any]) -> bool:
    """这次打分算不算"不要了"（≤ `LOW_SCORE_MAX`）。

    跳过不算，读不出来也不算——判不了就当正常评分，别替用户删东西。
    """
    if not isinstance(result, dict) or result.get("skipped"):
        return False
    try:
        return float(result.get("total")) <= LOW_SCORE_MAX
    except (TypeError, ValueError):
        return False


def _auto_update_keywords_after_rating(cfg: Config, prefs: Any,
                                       out: dict[str, Any]) -> None:
    """评分落盘后按开关尝试自动维护 `learned_keywords`。

    只在真的记了分、且 `pref_auto_keywords` 打开时干活；没到冷却/冷启动直接返回。
    任何失败都吞掉——自动维护关键词绝不能影响"打分已经成功"这件事。
    变更信息放进 `out["keywords"]`，供界面同步搜索框与状态栏。
    """
    if not out.get("recorded") or not cfg.get("pref_auto_keywords", False):
        return
    try:
        from .prefs import auto_update_keywords
        records = get_store().all()
        info = auto_update_keywords(cfg, records, prefs=prefs)
        if info and info.get("changed"):
            out["keywords"] = info
    except Exception as exc:      # noqa: BLE001
        log.warning("自动维护默认关键词失败：%s", exc)


def handle_rating_result(record: dict[str, Any], result: dict[str, Any],
                         cfg: Config, *, prefs: Any = None) -> dict[str, Any]:
    """把打分窗的 `result` 变成"记分 + 必要时撤图"。

    **GUI（`ui/app.py`）和 `--random`（`main.py`）共用这一份。** 以前两个入口各写
    一遍这个判断，改一处忘另一处就会出现"界面里打 2 分会删图、右键菜单里打 2 分
    不删"——而且不报错、日志里也看不出来，只有用户能发现。撤图这条路上还牵着
    `record_feedback` / `force_delete` 两个开关，重复实现迟早会漂。

    三种结果：
      · `use_previous`（点了「换回上一张」）→ 撤图，记一次 `rejected` 弱负反馈；
      · 普通评分 ≤ `LOW_SCORE_MAX` → **先记分再撤图**，且不再补 `rejected`
        （同一件事记两遍会把这张图的影响放大一倍）；
      · 其余 → 只记分。

    返回：
        recorded  偏好层有没有真的吃下这次结果（`pref_enabled` 关掉时是 False）
        discarded 有没有走到"撤图"这一步（**回退栈空时也是 True**，看 outcome 判）
        reason    "reverted" / "low_score" / ""
        score     这次的分数（没打就是 0）
        outcome   `discard_wallpaper()` 的返回；没撤图时是 None

    **不抛异常**——调用点在"壁纸已经换好了"之后。
    """
    out: dict[str, Any] = {"recorded": False, "discarded": False, "reason": "",
                           "score": 0.0, "outcome": None}
    try:
        if result.get("use_previous"):
            out["discarded"] = True
            out["reason"] = "reverted"
            # 复用本地图库的那张不是"这次新下的"，但用户明确说不要了，所以同样
            # 删文件（`force_delete`）。评分记录留着——那是"打分数据"，不随文件走。
            out["outcome"] = discard_wallpaper(
                record, cfg, prefs=prefs,
                force_delete=bool(record.get("_library_reuse")))
            # 撤图这条路上 `discard_wallpaper` 会自己记 `rejected`——但它只在
            # **回退成功之后**才记（回退失败就到此为止），所以这里按结果如实写。
            out["recorded"] = bool((out["outcome"] or {}).get("rolled_back"))
            _auto_update_keywords_after_rating(cfg, prefs, out)
            return out

        from .prefs import apply_rating
        if not apply_rating(record, result, cfg, prefs=prefs):
            return out
        out["recorded"] = True
        out["score"] = float(result.get("total") or 0)

        if is_low_score(result):
            out["discarded"] = True
            out["reason"] = "low_score"
            out["outcome"] = discard_wallpaper(record, cfg, prefs=prefs,
                                               record_feedback=False,
                                               force_delete=True)
        _auto_update_keywords_after_rating(cfg, prefs, out)
        return out
    except Exception as exc:      # noqa: BLE001 - 打分是附加动作，绝不能连累壁纸
        log.error("处理评分结果失败：%s", exc)
        return out


def rerate_wallpaper(record: dict[str, Any], result: dict[str, Any],
                     cfg: Config, *, prefs: Any = None) -> bool:
    """历史页重新打分：只更新偏好统计，**不做低分撤图 / 回退 / 回收站**。

    与 `handle_rating_result()` 的区别：历史页改分是"修正对一张已有壁纸的
    评价"，不是"刚换上的这张不要了"。所以这里直接走 `apply_rating()`
    （它内部会覆盖同一张图的旧明细并重放统计），绝不调用 `discard_wallpaper()`。
    取消 / 跳过不记任何东西。
    """
    try:
        if not isinstance(result, dict):
            return False
        if result.get("cancelled") or result.get("skipped"):
            return False
        from .prefs import apply_rating
        ok = apply_rating(record, result, cfg, prefs=prefs)
        if ok:
            out: dict[str, Any] = {"recorded": True}
            _auto_update_keywords_after_rating(cfg, prefs, out)
        return bool(ok)
    except Exception as exc:      # noqa: BLE001
        log.error("更新评分失败：%s", exc)
        return False


# --------------------------------------------------------------------- 低分清理
def low_rated_ids(prefs: Any, threshold: float = LOW_SCORE_MAX) -> list[str]:
    """从评分明细里挑出**打过低分**（总分 ≤ threshold）的图片 id。

    只认用户的**真实评分**：跳过 `skipped`（没看）、`reused`（从历史页设为壁纸
    的弱正样本，分数固定 7.0，不是评价）和 `rejected`（换回上一张的弱负样本）。
    同一张图以**最近一次真实评分**为准——以前那张图被打过低分、后来改成了高分，
    不能还留在待清理名单里（`apply_rating` 正常会覆盖旧行，但老数据/重复行仍可能存在）。

    去重、保持首次出现顺序。读不到评分明细就返回空列表——这个函数只服务
    "清理低分壁纸"这一个动作，读不到等于没什么可清，不该抛异常。
    """
    latest: dict[str, dict[str, Any]] = {}
    try:
        rows = getattr(prefs, "ratings", None) or ()
        for row in rows:
            if not isinstance(row, dict) or row.get("skipped"):
                continue
            if row.get("reused") or row.get("rejected"):
                continue
            iid = str(row.get("image_id") or "").strip()
            if not iid:
                continue
            try:
                float(row.get("total"))
            except (TypeError, ValueError):
                continue
            latest[iid] = row          # 后写的覆盖先写的（明细按时间追加）
    except Exception as exc:      # noqa: BLE001 - 读不到就没什么可清
        log.debug("读取低分壁纸明细失败：%s", exc)
        return []
    out: list[str] = []
    for iid, row in latest.items():
        try:
            total = float(row.get("total"))
        except (TypeError, ValueError):
            continue
        if total <= float(threshold):
            out.append(iid)
    return out


def count_purge_candidates(cfg: Config, threshold: float = LOW_SCORE_MAX, *,
                           store: DownloadStore | None = None,
                           prefs: Any = None) -> dict[str, int]:
    """统计当前阈值下**真正符合条件、可删除**的壁纸数量（不删任何东西）。

    和 `purge_low_rated()` 用同一套护栏：只认评分明细里的 id、必须有下载记录
    且文件还在、跳过桌面正在用的那张、必须在保存目录里。`low_rated_ids()` 只数
    评分明细——文件早已删除 / 记录已撤掉的旧 id 也算在内，所以不能直接拿它的
    长度当「待删除数量」（批量删除后评分明细是保留的，那个数字永远不降）。
    """
    out = {"total": 0, "deletable": 0, "skipped_current": 0,
           "missing": 0, "outside": 0}
    try:
        db = get_store() if store is None else store
        if prefs is None:
            from .prefs import get_prefs
            prefs = get_prefs()
        ids = low_rated_ids(prefs, threshold)
        out["total"] = len(ids)
        if not ids:
            return out
        try:
            current = get_current_wallpaper()
        except Exception:             # noqa: BLE001 - 读不到就当没有当前壁纸
            current = ""
        save_dir = cfg.save_dir
        for iid in ids:
            rec = db.get(iid)
            if not rec:
                out["missing"] += 1
                continue
            path = Path(str(rec.get("path") or ""))
            if current and path and same_path(path, current):
                out["skipped_current"] += 1
                continue
            if not path.is_file():
                out["missing"] += 1
                continue
            if not _inside_save_dir(path, save_dir):
                out["outside"] += 1
                continue
            out["deletable"] += 1
        return out
    except Exception as exc:          # noqa: BLE001 - 只是提示数字
        log.debug("统计待删除低分壁纸失败：%s", exc)
        return out


def purge_low_rated(cfg: Config, *, threshold: float = LOW_SCORE_MAX,
                    permanent: bool = False,
                    store: DownloadStore | None = None, prefs: Any = None,
                    on_progress: ProgressCb | None = None) -> dict[str, Any]:
    """把**评分 ≤ `threshold`** 的本地壁纸批量删掉，并撤掉下载记录。

    用户提的"删除本地的低分壁纸"（2026-12-10），2026-12-14 改成可以自定阈值、
    并且支持**永久删除**：设置页填一个分数，把 ≤ 它的图从盘上抹掉，不进回收站。

    删的是**两样东西**：磁盘上的图片文件、`downloaded.json` 里的那条下载记录。
    **`ratings.json` 里的评分明细一条都不动**——那些分数已经进了偏好统计，
    删掉等于让"这张图我不喜欢"这件事从历史里消失，下次还会给你推类似的图。
    文件没了、记录没了，但"它被打了 2 分"这个事实要留着。

    四条护栏，缺一条都可能删错东西：

    * **只认评分明细里的 id**，不按文件名猜。明细是"用户真的给过这个分"的唯一证据。
    * **桌面正在用的那张跳过**（`skipped_current`）。删了它，桌面会指向一个不存在的
      文件，而且没有任何提示。
    * **必须在保存目录里**（`_inside_save_dir`）。记录里的 `path` 是会被改坏的数据。
    * **默认走回收站**（`permanent=False`），误删了还能自己捞回来。只有调用方
      明确要 `permanent=True`（设置页那个按钮，带二次确认）才真的 `unlink()`。
      两种模式都只动"文件 + 下载记录"，都不碰评分明细。

    不抛异常；结果全在返回字典里：
        total / deleted / missing / skipped_current / failed / errors / permanent
    """
    db = get_store() if store is None else store
    if prefs is None:
        try:
            from .prefs import get_prefs
            prefs = get_prefs()
        except Exception as exc:      # noqa: BLE001 - 读不到就没什么可清
            log.warning("读取偏好数据失败，无法清理低分壁纸：%s", exc)
            prefs = None

    stats: dict[str, Any] = {"total": 0, "deleted": 0, "missing": 0,
                             "skipped_current": 0, "failed": 0, "errors": [],
                             "permanent": bool(permanent)}
    ids = low_rated_ids(prefs, threshold)
    stats["total"] = len(ids)
    if not ids:
        return stats

    try:
        current = get_current_wallpaper()
    except Exception:                 # noqa: BLE001 - 读不到就当没有当前壁纸
        current = ""

    for idx, iid in enumerate(ids, 1):
        rec = db.get(iid)
        if not rec:
            # 明细里有、图库里没有：那张图在「换回上一张」时已经被丢掉了。
            stats["missing"] += 1
            continue
        path = Path(str(rec.get("path") or ""))
        if current and path and same_path(path, current):
            stats["skipped_current"] += 1
            log.info("低分壁纸正在桌面上，这次先不动它：%s", path)
            continue
        if not path.is_file():
            stats["missing"] += 1
            # 文件早就没了，记录留着只会在历史页显示成「已丢失」，顺手收掉
            try:
                db.remove(iid)
            except Exception as exc:  # noqa: BLE001
                log.debug("撤掉已失效记录失败：%s", exc)
            continue
        if not _inside_save_dir(path, cfg.save_dir):
            stats["failed"] += 1
            stats["errors"].append(f"{path.name}：不在保存目录里，未删除")
            log.warning("低分壁纸不在保存目录里，跳过：%s（保存目录 %s）",
                        path, cfg.save_dir)
            continue
        if on_progress:
            on_progress(f"清理低分壁纸 {idx}/{len(ids)}：{path.name}")
        # 永久删除走 `unlink()`：没有回收站兜底，所以上面的三道护栏
        # （只认评分明细 / 跳过桌面那张 / 必须在保存目录里）一条都不能省。
        try:
            if permanent:
                path.unlink()
            elif not move_to_recycle_bin(path):
                raise OSError("移入回收站失败")
        except OSError as exc:
            stats["failed"] += 1
            stats["errors"].append(
                f"{path.name}：{'永久删除失败' if permanent else '移入回收站失败'}（{exc}）")
            log.warning("删除低分壁纸失败：%s（%s）", path, exc)
            continue
        try:
            cleanup_empty_dirs(cfg.save_dir, path.parent)
        except Exception as exc:      # noqa: BLE001 - 清目录失败不影响结果
            log.warning("清理空目录失败：%s", exc)
        try:
            db.remove(iid)
            stats["deleted"] += 1
        except Exception as exc:      # noqa: BLE001 - 文件已经删掉了，这是收尾
            stats["failed"] += 1
            stats["errors"].append(f"{path.name}：撤记录失败（{exc}）")

    log.info("低分壁纸清理完成：%s", {k: v for k, v in stats.items() if k != "errors"})
    return stats


# --------------------------------------------------------------------- 迁移保存目录
def _path_fields(dest: Path) -> dict[str, Any]:
    return {"path": str(dest), "subdir": dest.parent.name, "filename": dest.name}


def _unique_target(dest: Path) -> Path:
    """目标已存在时换个带序号的名字，避免覆盖别人的文件。"""
    if not dest.exists():
        return dest
    for i in range(1, 1000):
        cand = dest.with_name(f"{dest.stem}_{i}{dest.suffix}")
        if not cand.exists():
            return cand
    raise OSError(f"目标目录里同名文件太多：{dest.name}")


def migrate_wallpapers(old_dir: Path, new_dir: Path, store: DownloadStore,
                       on_progress: ProgressCb | None = None,
                       on_count: Callable[[int, int], None] | None = None
                       ) -> dict[str, Any]:
    """把已下载的壁纸从旧保存目录搬到新目录，并同步历史记录里的路径。

    只处理历史记录里、且文件确实还在的那些。源文件已经不在的记录原样跳过
    （那是「重新下载」的活）。返回统计字典。

    `on_progress` 给状态栏文字，`on_count(done, total)` 给**进度条**（backlog #24）。
    以前只有前者，所以进度条一直停在 0.1——迁移本身是低频操作，但"搬 200 个文件
    时进度条一动不动"看起来就像卡死了。
    """
    old_dir = Path(old_dir)
    new_dir = Path(new_dir)
    stats: dict[str, Any] = {
        "total": 0, "moved": 0, "already": 0, "renamed": 0,
        "missing": 0, "outside": 0, "failed": 0, "errors": [],
    }

    records = store.all()
    stats["total"] = len(records)
    old_parents: set[Path] = set()
    touched = False

    for idx, rec in enumerate(records, 1):
        iid = str(rec.get("id") or "")
        src = Path(str(rec.get("path") or ""))
        if not src.is_file():
            stats["missing"] += 1
            continue
        try:
            rel = src.relative_to(old_dir)
        except ValueError:
            # 不在旧目录下（用户自己挪过位置），不擅自搬
            stats["outside"] += 1
            continue

        if on_progress and (idx == 1 or idx % 5 == 0 or idx == len(records)):
            on_progress(f"正在迁移 {idx}/{len(records)}：{src.name}")
        if on_count:
            on_count(idx, len(records))

        dest = new_dir / rel
        try:
            if dest.is_file() and dest.stat().st_size == src.stat().st_size:
                # 目标目录已经有同一份了（比如用户先手动拷过），只需改记录
                stats["already"] += 1
                store.update_fields(iid, _path_fields(dest), save=False)
                touched = True
                continue

            if dest.exists():
                dest = _unique_target(dest)
                stats["renamed"] += 1

            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dest))
            stats["moved"] += 1
            store.update_fields(iid, _path_fields(dest), save=False)
            touched = True
            old_parents.add(src.parent)
        except OSError as exc:
            stats["failed"] += 1
            stats["errors"].append(f"{src.name}: {exc}")
            log.warning("迁移失败 %s：%s", src, exc)

    if touched:
        store.save()

    # 旧目录里搬空的子目录顺手清掉（cleanup_empty_dirs 只肯删 root 底下的目录）
    for parent in old_parents:
        cleanup_empty_dirs(old_dir, parent)

    log.info("保存目录迁移完成：%s", {k: v for k, v in stats.items() if k != "errors"})
    return stats


# --------------------------------------------------------------------- 重新下载
def _record_source_url(rec: dict[str, Any], client: WallhavenClient) -> str:
    """拿到重新下载要用的原图直链。老记录没存 url 就回查一次 API。"""
    url = str(rec.get("url") or "").strip()
    if url:
        return url
    iid = str(rec.get("id") or "").strip()
    if not iid:
        raise WallpaperError("这条记录没有 id，无法重新下载")
    payload = client.fetch_json(f"{WALLPAPER_API}/{iid}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ParseError("wallhaven 返回的数据结构不符合预期（data 不是对象）")
    url = str(data.get("path") or "").strip()
    if not url:
        raise WallpaperError(f"wallhaven 没有给出 {iid} 的原图地址")
    return url


def redownload_wallpaper(rec: dict[str, Any], cfg: Config,
                         client: WallhavenClient, downloader: Downloader,
                         store: DownloadStore, *,
                         on_progress: BytesCb | None = None,
                         on_stage: ProgressCb | None = None) -> dict[str, Any]:
    """历史记录里的本地文件被删了，重新下载回来。

    优先放回原来那个位置；原来的目录已经不可用（比如盘符没了）就按当前
    保存目录 + 命名规则重新算一个路径。记录里的 url 缺失时回查一次 API。
    """
    iid = str(rec.get("id") or "")
    if not iid:
        raise WallpaperError("这条记录没有 id，无法重新下载")

    if on_stage:
        on_stage(f"正在获取 {iid} 的原图地址 …")
    url = _record_source_url(rec, client)

    old_path = Path(str(rec.get("path") or ""))
    dest = old_path
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        # 原目录建不出来（盘符没了 / 没权限），退回当前保存目录
        resolution = str(rec.get("resolution") or "unknown")
        naming = cfg.get("naming") or "keyword_res_id"
        dest, _sub, _name = target_path(
            cfg.save_dir, str(rec.get("keyword") or ""), resolution, iid,
            guess_ext(str(rec.get("file_type") or ""), url), naming,
        )
        if on_stage:
            on_stage(f"原目录不可用，改存到 {dest.parent}")

    if on_stage:
        on_stage(f"正在重新下载 {dest.name} …")
    downloader.download_to_file(url, dest, on_progress=on_progress)

    fields = dict(_path_fields(dest))
    fields["url"] = url
    fields["file_size"] = _safe_size(dest)
    store.update_fields(iid, fields)
    log.info("重新下载完成：%s", dest)
    return store.get(iid) or {**rec, **fields}


# --------------------------------------------------------------------- 存量回填
# 判定「这条记录还缺东西」的字段：详情接口能给、而老记录里没有的那些。
#
# `favorites` **不在**其中——搜索接口本来就返回它，记录里一直都有，拿它当触发
# 条件只会让每条记录永远"看起来缺东西"、每次启动都白跑一遍回填。
BACKFILL_KEYS: tuple[str, ...] = (
    "tags", "uploader", "views", "dimension_x", "dimension_y",
)


def _needs_backfill(rec: dict[str, Any]) -> bool:
    """这条记录还缺不缺要显示的详情字段。"""
    return any(not rec.get(key) for key in BACKFILL_KEYS)


def backfill_meta(cfg: Config, client: WallhavenClient, store: DownloadStore,
                  *, prefs: PrefsLike | None = None,
                  on_progress: ProgressCb | None = None,
                  limit: int = 0) -> dict[str, Any]:
    """给历史记录补详情字段：标签 / 作者 / 浏览数 / 分辨率。

    这些记录是在"下载时顺手问一次详情接口"接入之前下的，所以缺这些字段。
    历史页要显示它们，因此**一次详情请求把几个字段一起补上**——以前只补 tags，
    想再补作者和浏览数就得把同一个请求重发一遍（19 条就是白花 6 秒）。

    只补客观字段，**不生成任何评分**——没有用户的主观打分就不能伪造偏好，
    否则用"下载过"当"喜欢"会污染整个学习起点。

    `cfg` 现在用不到了（触发条件不再看 `pref_enabled`，理由见 `need_backfill`），
    留着是为了不破坏调用方签名。

    limit > 0 时最多处理这么多条（调试用）。
    """
    stats: dict[str, Any] = {"total": 0, "ok": 0, "failed": 0, "skipped": 0,
                             "aborted": 0, "errors": []}
    pending = [r for r in store.all() if _needs_backfill(r)]
    stats["total"] = len(pending)
    if limit > 0:
        pending = pending[:limit]
    if not pending:
        return stats

    touched = False
    for idx, rec in enumerate(pending, 1):
        iid = str(rec.get("id") or "")
        if not iid:
            stats["skipped"] += 1
            continue
        if on_progress:
            on_progress(f"补录信息 {idx}/{len(pending)}：{rec.get('filename') or iid}")
        try:
            detail = client.fetch_detail(iid)
        except Exception as exc:      # noqa: BLE001 - 单条失败不中断整体
            kind = getattr(exc, "kind", "")
            if kind in UPSTREAM_DOWN_KINDS:
                # N1：上游整体挂了，剩下的每一条都注定以同样方式失败。原来这里
                # 继续 continue 下去，等于给每次启动都加上"白跑 N 次注定失败的
                # 请求"的固定开销，还给已经出问题的对方加压。剩下的留到下次启动。
                stats["aborted"] = len(pending) - idx + 1
                log.warning("上游不可用（%s），回填中断，剩余 %d 条留到下次：%s",
                            kind, stats["aborted"], exc)
                break
            stats["failed"] += 1
            stats["errors"].append(f"{iid}: {exc}")
            log.warning("回填 %s 的详情字段失败：%s", iid, exc)
            continue
        fields = detail_fields(detail)
        if fields:
            store.update_fields(iid, fields, save=False)
            touched = True
        stats["ok"] += 1

    if touched:
        store.save()

    # 把回填到的 tags 登记进语料统计，IDF 才有多样本可用。
    #
    # 三个要点，都是踩过才知道的：
    #   · **必须带 image_id** —— 幂等的关键。这里遍历的是"全部带 tags 的记录"，
    #     而不是"本次补到的那些"（后者拿不到旧记录里已有的 tags），所以没有幂等
    #     键就会每次启动把整批再累加一遍 `tag_doc_freq`，而分母不涨 → 出现率被
    #     系统性高估 → IDF 把词全压成 0 → 主题 / 风格层**静默失效**。
    #   · **count_image 那个开关已经删了** —— 一张图的 tags 进了分子，它就必须进
    #     分母。原来传 False（理由是"这些图已经存在，不该抬 total_images"）会让
    #     分子分母不是同一批图，算出来的出现率直接偏高。去重交给 corpus_ids。
    #   · **要落盘** —— 改的是偏好数据，以前这里只 `store.save()`，登记结果只活在
    #     内存里，要等下一次评分才顺带写出去。
    if prefs is not None and stats["ok"]:
        try:
            for rec in store.all():
                names = rec.get("tags")
                iid = str(rec.get("id") or "")
                if names and iid:
                    prefs.note_tags(names, image_id=iid)
            save = getattr(prefs, "save", None)      # 假实现（测试）可能没有 save
            if callable(save):
                save()
        except Exception as exc:      # noqa: BLE001
            log.warning("登记回填语料失败：%s", exc)

    log.info("详情字段回填完成：%s", {k: v for k, v in stats.items() if k != "errors"})
    return stats


def need_backfill(cfg: Config, store: DownloadStore) -> bool:
    """要不要跑一次存量回填。

    以前只在启用偏好学习时才回填——那时 tags 只服务偏好学习，关掉就没必要取。
    现在标签/作者/浏览数是**历史页要显示给人看的**，所以关掉偏好学习也得回填。
    """
    try:
        return any(_needs_backfill(r) for r in store.all())
    except Exception:             # noqa: BLE001
        return False


# --------------------------------------------------------------------- 小工具
def _safe_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0
