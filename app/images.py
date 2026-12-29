"""缩略图磁盘缓存 + 原图下载。网络部分跑在线程池里，UI 侧只负责取结果。"""
from __future__ import annotations

import hashlib
import itertools
import os
import shutil
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import requests

from .api import (
    REQUEST_TIMEOUT,
    USER_AGENT,
    DiskError,
    NetworkUnreachable,
    RequestTimeout,
    WallpaperError,
    resolve_proxies,
)
from .config import THUMB_CACHE_DIR, Config, as_int, ensure_dirs, get_config
from .logsetup import get_logger

log = get_logger("images")

# 缩略图并发的**默认值**。实际值取配置 `workers_thumb`（backlog #19）。
#
# 注意这里原来还有个 `ORIGINAL_WORKERS = 3`——它唯一的消费者 `download_many`
# 早就作为死代码删掉了（历史第 7 条），常量却留到现在。2026-09-24 一并删除：
# **没有调用方就不留代码**，常量也一样。
THUMB_WORKERS = 6


class _ThumbPool:
    """进程级缩略图线程池：复用线程 = 复用 Downloader 的 thread-local Session。

    以前每批缩略图都新建/销毁 `ThreadPoolExecutor`，线程里的 `Session` 跟着消失，
    翻页时每个线程都要重新做一次 DNS + TLS 握手。现在线程常驻，连接可以复用；
    `workers_thumb` 配置变了且当前没有批次在跑时会按新并发数重建。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pool: ThreadPoolExecutor | None = None
        self._size = 0
        self._active = 0

    def get(self, workers: int) -> ThreadPoolExecutor:
        workers = max(1, int(workers))
        with self._lock:
            if self._pool is None or (workers != self._size and self._active == 0):
                old = self._pool
                self._pool = ThreadPoolExecutor(
                    max_workers=workers, thread_name_prefix="thumb")
                self._size = workers
                self._active = 0
                if old is not None:
                    old.shutdown(wait=False)
            self._active += 1
            return self._pool

    def release(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)


_THUMB_POOL = _ThumbPool()
CHUNK = 64 * 1024
EVICT_TARGET_RATIO = 0.9  # 清理到上限的 90%


class DownloadAborted(Exception):
    """调用方主动放弃的下载。

    故意**不继承** `WallpaperError`：它不是错误，不该出现在状态栏或弹窗里，
    也不该被 `report_error` 当成故障上报。上层要么静默丢掉，要么只记 debug 日志。
    """


class PermanentDownloadError(WallpaperError):
    """**重试也没用**的下载失败（HTTP 4xx）。

    单独一个类是为了让 `download_to_file()` 知道该不该清掉 `.part`：
    4xx 说明这张图不存在 / 被删 / 没权限，断点永远不会被续上（下次还是同样的
    4xx），留着只是占地方；而 5xx / 网络抖动是**暂时的**，那才值得留着续传。

    `kind` 取 `notfound`，于是 `service.UPSTREAM_DOWN_KINDS` 不会命中它——
    "这张图 404 了"该换一张重试，而不是判定"上游整体挂了"立刻收手。
    """

    kind = "notfound"
    title = "资源不存在"


def _check_image_type(resp: requests.Response, url: str) -> None:
    """`Content-Type` 必须像图片。**没有这个头就不管** —— 有些 CDN / 反代
    就是不返回它，那种响应得照收（不能因为缺个头就把正常图片拒了）。

    为什么单独拆出来：**两条下载路径都要查**。`get_bytes`（缩略图 / 预览）和
    `download_to_file`（原图）是分开实现的，只给其中一条加校验的话，另一条照样
    会把维护页存成 `.jpg` —— 而原图那条的症状正是"设为壁纸时打不开"。
    """
    ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype and not ctype.startswith("image/"):
        raise WallpaperError(
            f"下载到的不是图片（Content-Type: {ctype}）——"
            f"多半是上游故障时返回的网页。{_short(url)}"
        )


def _check_status(resp: requests.Response, url: str) -> None:
    """状态码必须是 200，而且**返回的得真是图片**。

    只验状态码不够：上游出故障时会返回 **HTTP 200 的 HTML 维护页**
    （`api.py` 里记着实测——2026-09-20 wallhaven 整站宕机，`/` 返回的就是
    200 的"taking a little nap"页面）。那种响应会被当图片存盘：设为壁纸时
    打不开，而且这张图此后会被当成"已有本地文件"复用；缩略图那边更黏，
    一次污染就永远命中缓存、永远解码失败。
    """
    if resp.status_code != 200:
        raise WallpaperError(f"下载图片失败：HTTP {resp.status_code}（{_short(url)}）")
    _check_image_type(resp, url)


class Downloader:
    """带代理、UA、错误分类的下载器（线程安全，内部用 Session 池）。"""

    def __init__(self, cfg: Config | None = None) -> None:
        self.cfg = cfg or get_config()
        self._local = threading.local()

    # -------------------------------------------------------------- 内部
    @property
    def session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            s.trust_env = False
            s.headers.update({
                "User-Agent": USER_AGENT,
                "Referer": "https://wallhaven.cc/",
                "Accept": "image/avif,image/webp,image/jpeg,image/png,*/*;q=0.8",
            })
            self._local.session = s
        return s

    def _proxies(self) -> dict[str, str] | None:
        return resolve_proxies(self.cfg)

    # -------------------------------------------------------------- 对外
    def get_bytes(self, url: str, timeout: int | tuple[int, int] = REQUEST_TIMEOUT,
                  *, should_abort: Callable[[], bool] | None = None) -> bytes:
        """下载到内存，失败抛分类好的 WallpaperError。

        `should_abort` 给了就改用流式下载，每读一块问一次"还要不要"，返回 True
        立刻抛 `DownloadAborted` 放弃。原图预览靠它避免用户已经切走了、还在傻下
        几十 MB（见 `search_tab._fetch_full_image`）。
        """
        # 开连接之前先问一次：任务可能在队列里排了一会儿，用户早就切走了
        if should_abort is not None and should_abort():
            raise DownloadAborted()
        try:
            if should_abort is None:
                resp = self.session.get(url, timeout=timeout, proxies=self._proxies())
                _check_status(resp, url)
                return resp.content
            with self.session.get(url, stream=True, timeout=timeout,
                                  proxies=self._proxies()) as resp:
                _check_status(resp, url)
                buf = bytearray()
                for chunk in resp.iter_content(CHUNK):
                    if not chunk:
                        continue
                    if should_abort():
                        raise DownloadAborted()
                    buf += chunk
                return bytes(buf)
        except DownloadAborted:
            raise                      # 主动放弃，不是网络错误，别被下面的分支包装
        except requests.exceptions.ProxyError as exc:
            raise NetworkUnreachable("代理不可用，请检查代理软件或在设置里切换代理模式",
                                     detail=str(exc)) from exc
        except requests.exceptions.SSLError as exc:
            raise NetworkUnreachable("HTTPS 证书校验失败（通常是代理拦截）",
                                     detail=str(exc)) from exc
        except (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout) as exc:
            raise RequestTimeout(f"下载超时：{_short(url)}", detail=str(exc)) from exc
        except requests.exceptions.ConnectionError as exc:
            raise NetworkUnreachable(f"下载失败，网络不可达：{_short(url)}",
                                     detail=str(exc)) from exc
        except requests.exceptions.RequestException as exc:
            raise NetworkUnreachable(f"下载失败：{exc}", detail=str(exc)) from exc
        except OSError as exc:
            # RequestException 是 OSError 的子类，这一支必须排在它后面
            raise NetworkUnreachable(
                "HTTPS 证书校验失败，无法建立安全连接。"
                "若这是打包版程序，说明打包时漏掉了 certifi 的证书文件，请重新打包。",
                detail=str(exc),
            ) from exc

    def download_to_file(
        self,
        url: str,
        dest: Path,
        on_progress: Callable[[int, int], None] | None = None,
        timeout: int = 60,
    ) -> Path:
        """流式下载到文件：先写 `.part`，下完再原子改名。

        **中断不会丢掉已经下到的部分。** `.part` 留在原地，下次对同一个目标文件
        再来一遍时带上 `Range` 从断点接着下。wallhaven 的原图常有 10–30MB，
        "每次从 0 开始"在弱网下代价太大——下到 95% 断一次就要全部重来。

        `.part` 的文件名里带了 URL 指纹（`xxx.jpg.<8位十六进制>.part`），所以换了
        下载地址绝不会把两段不同的数据拼成一个坏文件；同一个目标下别的地址留下的
        `.part` 会被顺手清掉，不会越积越多。
        """
        dest = Path(dest)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DiskError(f"无法创建目录：{dest.parent}（{exc.strerror or exc}）") from exc

        if not _is_writable(dest.parent):
            raise DiskError(f"目录没有写入权限：{dest.parent}")

        part = _part_path(dest, url)
        _prune_stale_parts(dest, keep=part)

        try:
            self._fetch_to_part(url, part, on_progress, timeout)
            if part.stat().st_size == 0:
                raise WallpaperError("下载到的文件是空的")
            os.replace(part, dest)
            return dest
        except PermanentDownloadError:
            # 4xx：永久性错误，断点留着没用，清掉（见 docs/fixed-defects.md D15）。
            # 这一支必须在 `except OSError` 之前——WallpaperError 不是 OSError，
            # 但放在前面读起来更清楚："先处理明确知道该怎么办的"。
            _safe_unlink(part)
            raise
        except DiskError as exc:
            # 写盘出错多半是"没空间了"，留着那半截只会占地方
            _safe_unlink(part)
            raise DiskError(f"写入文件失败：{dest}（{exc.strerror or exc}）") from exc
        except requests.exceptions.RequestException as exc:
            # **保留 .part**：网络抖一下而已，下次带上 Range 接着下。
            # 这一支必须排在 OSError 之前——RequestException 本身就是 OSError 的子类，
            # 顺序反了会把网络错误误报成"写入文件失败"。
            raise NetworkUnreachable(f"下载中断：{exc}", detail=str(exc)) from exc
        except OSError as exc:
            _safe_unlink(part)
            raise DiskError(f"写入文件失败：{dest}（{exc.strerror or exc}）") from exc
        # 其余 WallpaperError（含 5xx / 维护页）往上抛，.part 留着——
        # 5xx 之类的服务端故障是暂时的，等它好了还能接着下。

    def _fetch_to_part(
        self,
        url: str,
        part: Path,
        on_progress: Callable[[int, int], None] | None,
        timeout: int,
    ) -> None:
        """把 `url` 的内容写进 `part`，能续就续。

        最多两趟：第一趟带 `Range`；服务器说"这个范围不认"（416）就清掉重来一趟，
        第二趟不带 Range。只重来一次，避免和服务器来回扯皮。
        """
        for restart in (False, True):
            start = part.stat().st_size if part.is_file() else 0
            headers = {"Range": f"bytes={start}-"} if start else {}
            with self.session.get(url, stream=True, timeout=timeout,
                                  headers=headers, proxies=self._proxies()) as resp:
                if resp.status_code == 416:
                    # 我们手里的 .part 不比资源短。常见的原因是"上次其实已经下完了，
                    # 只差最后那步改名就断电了"——用 Content-Range 里的总长度确认。
                    total = _total_from_content_range(resp.headers.get("Content-Range"))
                    if start and total == start:
                        return                      # 已经是完整的，交给上层改名
                    if restart:
                        raise WallpaperError(
                            f"下载原图失败：服务器拒绝了断点续传（{_short(url)}）")
                    _safe_unlink(part)
                    continue                        # 第二趟不带 Range

                if resp.status_code == 206:
                    pass                            # 服务器接受了 Range，从 start 往后写
                elif resp.status_code == 200:
                    # 服务器无视了 Range（或者本来就是第一次下）。从头写，
                    # 不能把新数据追加到旧数据后面。
                    start = 0
                    _safe_unlink(part)
                elif 400 <= resp.status_code < 500:
                    # 4xx 是**永久性**的（这张图被删了 / 没权限）。用专门的类型
                    # 抛出去，让 `download_to_file()` 顺手清掉 `.part`——断点
                    # 永远续不上，留着只占地方（见 docs/fixed-defects.md D15）。
                    raise PermanentDownloadError(
                        f"下载原图失败：HTTP {resp.status_code}（{_short(url)}）")
                else:
                    raise WallpaperError(
                        f"下载原图失败：HTTP {resp.status_code}（{_short(url)}）")

                # 状态码对了还不够。**这条路径原来漏了这一步**：上游故障时返回的是
                # **HTTP 200 的 HTML 维护页**，不查 `Content-Type` 的话那段网页会被
                # 写进 `.part`、再 `os.replace` 成 `.jpg` —— 设为壁纸时打不开，而且
                # 此后会被当成"已有本地文件"复用，重启也不好。
                # 放在 `open(part, ...)` **之前**，所以一个字节的网页都不会落盘。
                # （206 也要查：续传时服务器同样可能改吐网页。）
                _check_image_type(resp, url)

                total = _expected_total(resp, start)
                done = start
                if on_progress:
                    on_progress(done, total)
                with open(part, "ab" if start else "wb") as fh:
                    for chunk in resp.iter_content(CHUNK):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        done += len(chunk)
                        if on_progress:
                            on_progress(done, total)
                return


# --------------------------------------------------------------------- 缩略图缓存
def thumb_cache_path(image_id: str) -> Path:
    # `.orig` 版本后缀：wallhaven 的 `thumbs.large` 是 16:9 裁剪图（432x243），
    # 竖屏/超宽会只显示中间一块；改用 `thumbs.original`（保持原始比例，最长边 300）。
    # 换后缀是为了让旧缓存（裁剪版）自然失效、不污染新逻辑。
    return THUMB_CACHE_DIR / f"{image_id}.orig.jpg"


def _deliver(iid: str, path: Path, decode: Callable[[Path], Any] | None,
             on_done: Callable[..., None], *,
             item: dict[str, Any] | None = None,
             decode_item: Callable[[dict[str, Any], Path], Any] | None = None) -> None:
    """把一张缩略图交给回调。有 decode / decode_item 就先在工作线程里解码/缩放。

    `decode_item(item, path)` 给需要按每张图的目标尺寸渲染的调用方（搜索页的
    等高行网格）；老的 `decode(path)` 保留给历史页和测试。

    解码失败时**把缓存文件删掉**。缓存命中判定只看"文件存在且非空"，
    所以一张坏图（历史上被 200 的 HTML 维护页污染过、或者磁盘写坏了）如果留在
    原地，之后每次翻到这页都会命中它、每次解码失败——用户看到的是一个永远空着的
    格子，重启程序也不好。删掉它，下次自然会重新下载。
    """
    try:
        if decode_item is not None and item is not None:
            result = decode_item(item, path)
        elif decode is not None:
            result = decode(path)
        else:
            on_done(iid, path, None)
            return
    except Exception as exc:  # noqa: BLE001 - 单张解码失败不该拖垮整批
        log.warning("缩略图解码失败 %s（已丢弃缓存文件，下次会重下）：%s", iid, exc)
        _safe_unlink(path)
        on_done(iid, None, exc)
        return
    on_done(iid, result, None)


def fetch_thumbs(
    items: Iterable[dict[str, Any]],
    downloader: Downloader,
    on_done: Callable[..., None],
    workers: int | None = None,
    decode: Callable[[Path], Any] | None = None,
    decode_item: Callable[[dict[str, Any], Path], Any] | None = None,
) -> None:
    """并发下载一批缩略图，每张完成就回调一次。

    - 命中磁盘缓存的直接回调，不发网络请求（这种情况连 url 都不需要）；
    - `decode` 不为 None 时，在工作线程里对文件做一次解码/缩放，
      回调拿到的是它的返回值；否则回调拿到的是路径。

    `decode` 存在的意义：解码 + 重采样是纯 CPU 活，放在主线程（UI 事件里）
    会让界面明显卡住——一页 24 张缩略图几乎同时到达时尤其明显。
    调用方应该把 `decode` 传成自己的"打开并缩放"函数。

    注意 `decode` 是在**调用本函数的那个线程**里串行执行的（缩略图线程池只负责
    下载）。这是有意的：一张 640x400 的缩略图解码加缩放只要几毫秒，24 张加起来
    也就 200ms 上下，而界面全程不卡、图是一张张"流"出来的。把解码塞进池子里能
    再快一点，但会让下载线程同时干 CPU 活，收益不值这个复杂度。
    """
    if workers is None:
        # 每次现取配置：设置页改完并发数不该要求重启（backlog #19）。
        workers = as_int(get_config().get("workers_thumb"), THUMB_WORKERS)
    ensure_dirs()
    cached: list[tuple[str, Path, dict[str, Any]]] = []
    todo: list[tuple[str, str, Path, dict[str, Any]]] = []
    for it in items:
        iid = str(it.get("id") or "")
        if not iid:
            continue
        path = thumb_cache_path(iid)
        # 走 `_cached_ok` 而不是内联 `is_file() and stat().st_size > 0`：
        # 这个判据在两个地方各写一遍，只有一处接了 `OSError`（`is_file()` 通过之后
        # 文件仍可能被并发的 `evict_cache` 清掉，那时 `stat()` 会抛）。
        if _cached_ok(path):
            cached.append((iid, path, it))
            continue
        # 优先 `thumbs.original`：它保持原始宽高比（最长边 300），而 large/small
        # 是 16:9 裁剪图——竖屏/超宽壁纸会只剩中间一块，网格里就不是完整图片了。
        thumbs = it.get("thumbs") or {}
        url = (thumbs.get("original") or thumbs.get("large")
               or thumbs.get("small") or "")
        if not url:
            continue
        todo.append((iid, url, path, it))

    if not todo:
        for iid, path, it in cached:
            _deliver(iid, path, decode, on_done, item=it, decode_item=decode_item)
        return

    pool = _THUMB_POOL.get(max(1, workers))
    try:
        futures = {
            pool.submit(_fetch_one_thumb, downloader, iid, url, path): iid
            for iid, url, path, _it in todo
        }
        item_by_id = {iid: it for iid, _url, _path, it in todo}
        item_by_id.update({iid: it for iid, _path, it in cached})
        # 下载已经跑起来了，这时候再解码命中的缓存，两边并行
        for iid, path, it in cached:
            _deliver(iid, path, decode, on_done, item=it, decode_item=decode_item)
        for fut in as_completed(futures):
            iid = futures[fut]
            try:
                path = fut.result()
            except Exception as exc:  # noqa: BLE001 - 单张失败不影响整批
                log.warning("缩略图 %s 下载失败：%s", iid, exc)
                on_done(iid, None, exc)
            else:
                _deliver(iid, path, decode, on_done,
                         item=item_by_id.get(iid), decode_item=decode_item)
    finally:
        _THUMB_POOL.release()


def _cached_ok(path: Path) -> bool:
    """磁盘上这份缩略图能不能直接用。

    只看"存在且非空"。`stat()` 单拎出来是因为它自己会抛：`is_file()` 通过之后
    文件仍可能被并发清理掉（`evict_cache` 跑在设置页的另一个线程里），
    那时 `stat()` 就是一个没接住的 `FileNotFoundError`，整批缩略图陪葬。
    """
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _fetch_one_thumb(downloader: Downloader, image_id: str, url: str, path: Path) -> Path:
    data = downloader.get_bytes(url)
    if not data:
        raise WallpaperError("缩略图内容为空")
    ensure_dirs()
    # 用 `with_name` 追加后缀，不用 `with_suffix` —— 后者会把 id 里最后一个点
    # 之后的部分当后缀换掉（`a.b.jpg` → `a.b.jpg.part` 只是碰巧对，`a.b` 就错了）。
    tmp = path.with_name(path.name + ".part")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except OSError as exc:
        _safe_unlink(tmp)
        raise DiskError(f"写入缩略图缓存失败：{path}（{exc.strerror or exc}）") from exc
    return path


def evict_cache(max_mb: int | None = None) -> int:
    """把缓存压到上限以内，返回删除的文件数。"""
    # 注意不能用 `max_mb or 默认值`：0 是合法上限（清空缓存），会被当成假值
    limit_mb = (as_int(get_config().get("thumb_cache_mb") or 200, 200)
                if max_mb is None else as_int(max_mb, 200))
    limit = max(0, limit_mb) * 1024 * 1024
    # 一次 stat 把大小和 mtime 都取回来：分开取等于给每个文件两次抛异常的机会，
    # 而且 `sort(key=...st_mtime)` 是在排序过程中调用，那里抛异常没有 try 可接。
    entries: list[tuple[Path, int, float]] = []
    try:
        # `*.jpg*` 而不是 `*.jpg`：缩略图的临时文件叫 `<id>.jpg.part`
        # （见 `_fetch_one_thumb`），`*.jpg` **匹配不到**它——下载中途被打断时
        # 留下的半截文件永远不会被清掉，只能一直占地方（见 fixed-defects.md D14）。
        #
        # 正在写的那一份 `.part` mtime 很新，而下面按 mtime 升序删，
        # 所以它天然排在最后，几乎不会被误删。
        candidates = list(THUMB_CACHE_DIR.glob("*.jpg*"))
    except OSError:
        return 0
    for p in candidates:
        try:
            st = p.stat()
        except OSError:
            continue                      # 并发被删掉了，或者坏了，跳过就好
        if not p.is_file():
            continue
        entries.append((p, st.st_size, st.st_mtime))

    total = sum(size for _, size, _ in entries)
    if total <= limit:
        return 0

    target = int(limit * EVICT_TARGET_RATIO)
    entries.sort(key=lambda e: e[2])
    removed = 0
    for p, size, _ in entries:
        if total <= target:
            break
        try:
            p.unlink()
        except OSError:
            continue                      # 删不掉就不算它的体积
        total -= size
        removed += 1
    if removed:
        log.info("缩略图缓存清理：删除 %d 个文件，剩余 %.1f MB", removed, total / 1024 / 1024)
    return removed


def cache_size_mb() -> float:
    """缓存目录当前占用（MB）。**把 `.part` 半截文件也算进去**——
    它们确实占着磁盘，不报的话"当前占用"和实际对不上（见 fixed-defects.md D14）。"""
    try:
        return sum(p.stat().st_size for p in THUMB_CACHE_DIR.glob("*.jpg*")
                   if p.is_file()) / 1024 / 1024
    except OSError:
        return 0.0


def clear_cache() -> None:
    try:
        shutil.rmtree(THUMB_CACHE_DIR, ignore_errors=True)
    except OSError:
        pass
    ensure_dirs()


# --------------------------------------------------------------------- 小工具
def _part_path(dest: Path, url: str) -> Path:
    """下载中的临时文件名，带 URL 指纹。

    **指纹是为了防止把两个不同地址的数据拼在一起**：下载地址变了（换了 CDN、
    或者记录里的 url 被回查改过）时，旧的那半截数据跟新地址对不上，续传拼出来的
    就是个坏文件——而且它长得跟正常文件一样，用户要等设成壁纸才发现。
    带上指纹，旧数据天然是另一个文件名，用不上。
    """
    tag = hashlib.sha1(url.encode("utf-8", "replace")).hexdigest()[:8]
    return dest.with_name(f"{dest.name}.{tag}.part")


def _prune_stale_parts(dest: Path, keep: Path) -> None:
    """清掉同一个目标文件下、别的地址留下的 `.part`。

    它们永远不会再被用上（指纹对不上），只会占地方。只匹配
    `<dest.name>.*.part` 这个形状，不会误伤同目录里的其他文件。
    """
    prefix = f"{dest.name}."
    try:
        entries = list(dest.parent.iterdir())
    except OSError:
        return
    for p in entries:
        if p.name == keep.name or not p.name.startswith(prefix):
            continue
        if p.name.endswith(".part") and p.is_file():
            _safe_unlink(p)


def _total_from_content_range(value: str | None) -> int | None:
    """从 `Content-Range: bytes 100-999/1000` 里取出总长度 1000。

    416 的响应头里总长度写在 `*` 的位置（`bytes */1000`），所以不能用
    `start-end/total` 这种固定格式去切。取不到就返回 None。
    """
    if not value or "/" not in value:
        return None
    tail = value.rsplit("/", 1)[1].strip()
    return int(tail) if tail.isdigit() else None


def _expected_total(resp: requests.Response, start: int) -> int:
    """这次下载完成后，文件最终应该有多大。拿不到就返回 0。

    续传时 `Content-Length` 是**剩余**的字节数，得加上已经下到的 `start`；
    `Content-Range` 里则是完整长度，直接可用。
    """
    if resp.status_code == 206:
        total = _total_from_content_range(resp.headers.get("Content-Range"))
        if total is not None:
            return total
    length = resp.headers.get("Content-Length")
    if length and str(length).isdigit():
        return start + int(length)
    return 0


def _short(url: str, n: int = 60) -> str:
    return url if len(url) <= n else url[:n] + "…"


_PROBE_SEQ = itertools.count()


def _is_writable(folder: Path) -> bool:
    """试着在目标目录里建一个空文件，能建就说明可写。

    探针名带上 pid 和自增序号：只用毫秒时间戳的话，同一毫秒里两个线程（或者
    两个进程）会撞同一个名字，后到的那个删掉前者正在用的探针，前一个线程就会
    把 `unlink()` 的 `FileNotFoundError` 当成"目录不可写"，把一个完全正常的
    目录判成只读。
    """
    probe = folder / f".wp_write_test_{os.getpid()}_{next(_PROBE_SEQ)}"
    try:
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError:
        return False


def _safe_unlink(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass


def cleanup_empty_dirs(root: Path, subdir: Path) -> bool:
    """删除壁纸后顺手清掉变空的子目录。返回是否删掉了目录。"""
    try:
        root = Path(root).resolve()
        target = Path(subdir).resolve()
        if target == root or root not in target.parents:
            return False          # 只允许删 root 底下的子目录
        if any(target.iterdir()):
            return False
        target.rmdir()
        return True
    except OSError:
        return False
