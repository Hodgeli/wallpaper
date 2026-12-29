"""wallhaven API 客户端：错误分类、指数退避重试、限流保护、代理自动探测。"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import requests

from .config import Config, get_config
from .logsetup import get_logger

log = get_logger("api")

API_BASE = "https://wallhaven.cc/api/v1/search"
WALLPAPER_API = "https://wallhaven.cc/api/v1/w"   # 按 id 查单张（重新下载时用）
CONNECT_TIMEOUT = 8            # 建连超时（秒）。国内直连 wallhaven 会卡在 DNS/建连上，
                               # 给 15 秒会让"网络不通"这种场景等 60 秒以上，体验很糟
READ_TIMEOUT = 20              # 读超时（秒）
REQUEST_TIMEOUT = (CONNECT_TIMEOUT, READ_TIMEOUT)
MAX_RETRY = 3                  # 连接类错误重试次数
BACKOFF = (1, 2, 4)            # 指数退避秒数
RATE_LIMIT_FALLBACK_WAIT = 10  # 429 且没给 Retry-After 时的等待秒数

# 上游整体不可用时，5xx 返回的不是 API 的 JSON，而是一张 HTML 错误页。
# 认出来就**立刻放弃重试**：这类故障不会在几秒内自愈，重试只会让用户白等、
# 顺带给已经出问题的对方服务器再添一把压力。
STATUS_URL = "https://wallhaven.cc/status"
_UPSTREAM_PAGE_MARKERS = (
    "service temporarily unavailable",
    "taking a little nap",                       # wallhaven 官方维护页原话
    "experiencing an issue with our server",     # 同上
    "challenge-platform",                        # Cloudflare 挑战页
    "just a moment",
)
_HTML_PREFIXES = ("<!doctype", "<html", "<?xml")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


# --------------------------------------------------------------------- 错误类型
class WallpaperError(Exception):
    """所有业务异常的基类。message 是给人看的中文说明。"""

    kind = "error"
    title = "出错了"

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail

    def __str__(self) -> str:  # pragma: no cover - 仅用于日志
        return f"{self.message}" + (f" | {self.detail}" if self.detail else "")


class NetworkUnreachable(WallpaperError):
    kind = "network"
    title = "网络不可达"


class RequestTimeout(WallpaperError):
    kind = "timeout"
    title = "请求超时"


class RateLimited(WallpaperError):
    kind = "ratelimit"
    title = "请求过于频繁"


class NotFound(WallpaperError):
    kind = "notfound"
    title = "资源不存在"


class AuthError(WallpaperError):
    kind = "auth"
    title = "鉴权失败"


class ServerError(WallpaperError):
    kind = "server"
    title = "服务端错误"


class ServiceMaintenance(ServerError):
    """wallhaven 整体不可用：维护 / 服务器故障 / 防护层拦截。

    单独成一个类，是因为它和「某次请求恰好撞上 500」性质完全不同：
    这是**上游整体挂了**，重试、换页码、换关键词都不会好。必须立刻停下来
    并把话说清楚——否则用户只会看到一句「服务端错误（HTTP 503）」，
    然后跑去反复检查自己的网络和代理，白折腾半天。

    实测 2026-09-20：wallhaven 整站宕机，`/` `/search` `/status` 都返回
    官方维护页（HTTP 200），而 `/api/v1/*` 统一返回 503 + Cloudflare 错误页。
    换 UA、换请求头、换出口 IP（含第三方服务器代抓）全都是 503 —— 与本机无关。
    """

    kind = "maintenance"
    title = "wallhaven 服务器故障"


class ParseError(WallpaperError):
    kind = "parse"
    title = "返回内容无法解析"


class DiskError(WallpaperError):
    kind = "disk"
    title = "写入文件失败"


class NoResult(WallpaperError):
    kind = "empty"
    title = "没有搜索结果"


# --------------------------------------------------------------------- 代理
def system_proxy() -> str | None:
    """读 Windows 系统代理（Clash 等「系统代理」模式写的是这里，不是环境变量）。"""
    try:
        import winreg

        path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not enabled:
                return None
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except (OSError, ImportError, FileNotFoundError):
        return None

    if not server:
        return None
    server = str(server).strip()
    # 形如 "http=127.0.0.1:7890;https=127.0.0.1:7890" 或 "127.0.0.1:7890"
    if "=" in server:
        parts = {}
        for chunk in server.split(";"):
            if "=" in chunk:
                scheme, addr = chunk.split("=", 1)
                parts[scheme.strip().lower()] = addr.strip()
        server = parts.get("https") or parts.get("http") or ""
    if not server:
        return None
    if not server.startswith(("http://", "https://", "socks")):
        server = "http://" + server
    return server or None


def resolve_proxies(cfg: Config) -> dict[str, str] | None:
    """根据配置决定要不要走代理：auto 跟随系统 / off 直连 / manual 手动地址。"""
    mode = cfg.get("proxy_mode") or "auto"
    if mode == "off":
        return None
    if mode == "manual":
        url = (cfg.get("proxy_url") or "").strip()
        if not url:
            return None
        if not url.startswith(("http://", "https://", "socks")):
            url = "http://" + url
        return {"http": url, "https": url}
    # auto
    auto = system_proxy()
    if not auto:
        return None
    return {"http": auto, "https": auto}


# --------------------------------------------------------------------- 客户端
class WallhavenClient:
    """带重试与错误分类的 wallhaven 搜索客户端。"""

    def __init__(self, cfg: Config | None = None) -> None:
        self.cfg = cfg or get_config()
        self.session = requests.Session()
        # 关掉环境变量推断：代理完全由我们的设置决定，避免被外部 HTTP_PROXY 之类的变量带偏
        self.session.trust_env = False
        self.session.headers.update({
            "User-Agent": USER_AGENT,          # 不带 UA 会被 wallhaven 403
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": "https://wallhaven.cc/",
        })
        self._last_request_at = 0.0
        self._min_interval = 0.6               # 本地限流：平均最快 0.6s 一次，远低于 45 次/分钟
        # 令牌桶：允许短突发 2 个请求（「搜索 + 取详情」本来就是一前一后），
        # 之后按 0.6s/个补充。以前固定 sleep 0.6s 会把这两步之间白等 0.6s。
        self._burst = 2.0
        self._tokens = self._burst
        self._last_refill_at = time.monotonic()
        self._throttle_lock = threading.Lock()
        # requests.Session 不保证线程安全：并行取详情时用它把 session.get 串起来。
        self._session_lock = threading.Lock()

    # -------------------------------------------------------------- 对外
    def search(
        self,
        keyword: str = "",
        page: int = 1,
        *,
        categories: str | None = None,
        atleast: str | None = None,
        resolutions: str | None = None,
        ratios: str | None = None,
        sorting: str | None = None,
        order: str | None = None,
        color: str | None = None,
        seed: str | None = None,
        nsfw: bool | None = None,
        api_key: str | None = None,
        on_wait: Callable[[float, str], None] | None = None,
    ) -> dict[str, Any]:
        """执行一次搜索，返回 {"items": [...], "meta": {...}}。"""
        params: dict[str, Any] = {"page": max(1, int(page))}

        kw = (keyword or "").strip()
        if kw:
            params["q"] = kw

        params["categories"] = categories or self.cfg.get("category") or "111"

        use_nsfw = self.cfg.get("nsfw") if nsfw is None else nsfw
        params["purity"] = "111" if use_nsfw else "100"

        # 精确分辨率（官网 Exactly 模式）用 `resolutions`，最低分辨率用 `atleast`；
        # 两者互斥。调用方显式传哪个就用哪个；都没传时按配置的 resolution_mode 回落。
        if resolutions:
            params["resolutions"] = str(resolutions)
        elif atleast is not None:
            if atleast and atleast != "auto":
                params["atleast"] = str(atleast)
        else:
            res = self.cfg.get("resolution")
            if res and res != "auto":
                mode = str(self.cfg.get("resolution_mode") or "atleast").strip().lower()
                if mode == "exact":
                    params["resolutions"] = str(res)
                else:
                    params["atleast"] = str(res)

        rat = ratios if ratios is not None else self.cfg.get("ratio")
        if rat:
            params["ratios"] = rat

        params["sorting"] = sorting or self.cfg.get("sorting") or "favorites"
        params["order"] = order or self.cfg.get("order") or "desc"

        col = color if color is not None else self.cfg.get("color")
        if col:
            params["colors"] = str(col).lstrip("#")

        if params["sorting"] == "random":
            if seed:
                params["seed"] = seed

        key = api_key if api_key is not None else self.cfg.get("api_key")
        if key:
            params["apikey"] = str(key).strip()

        payload = self._get_json(params, on_wait=on_wait)
        data = payload.get("data")
        meta = payload.get("meta") or {}
        if not isinstance(data, list):
            raise ParseError("wallhaven 返回的数据结构不符合预期（data 不是列表）",
                             detail=str(payload)[:300])
        return {"items": data, "meta": meta}

    def fetch_json(self, url: str, params: dict[str, Any] | None = None,
                   on_wait: Callable[[float, str], None] | None = None) -> dict[str, Any]:
        return self._get_json(params or {}, url=url, on_wait=on_wait)

    def fetch_detail(self, image_id: str,
                     on_wait: Callable[[float, str], None] | None = None,
                     ) -> dict[str, Any]:
        """按 id 查单张图的详情，返回 data 字典。

        存在的唯一理由：**搜索接口不返回 tags**（实测确认），只有详情接口有。
        所以偏好学习需要的那几个 tag 只能这样单独取一次。

        成本：多一次请求（本地 0.6s 节流 + 实测约 0.3s 往返），配额从"每次随机
        1 次请求"变成 2 次，在 45 次/分钟的限流下仍然安全。**但绝不要对一批
        候选图循环调用**——24 张图就是 24 次请求，必然触发限流。
        """
        iid = str(image_id or "").strip()
        if not iid:
            raise WallpaperError("没有图片 id，无法查询详情")
        payload = self._get_json({}, url=f"{WALLPAPER_API}/{iid}", on_wait=on_wait)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ParseError("wallhaven 返回的数据结构不符合预期（data 不是对象）",
                             detail=str(payload)[:300])
        return data

    # -------------------------------------------------------------- 内部
    def _throttle(self) -> None:
        """令牌桶限流：容量 2（允许「搜索 + 详情」连续发出），0.6s 补 1 个。

        等待在锁外 sleep：锁内只做"预扣令牌"（允许负数表示排队），这样突发
        的两个请求能立刻发出，后续请求各自算出该等多久，不会把锁睡死。
        """
        with self._throttle_lock:
            now = time.monotonic()
            elapsed = max(0.0, now - self._last_refill_at)
            self._tokens = min(self._burst,
                               self._tokens + elapsed / self._min_interval)
            self._last_refill_at = now
            self._tokens -= 1.0
            wait = max(0.0, -self._tokens * self._min_interval)
            if wait <= 0:
                self._last_request_at = now
        if wait > 0:
            time.sleep(wait)
            with self._throttle_lock:
                self._last_request_at = time.monotonic()

    def _get_json(self, params: dict[str, Any], url: str = API_BASE,
                  on_wait: Callable[[float, str], None] | None = None) -> dict[str, Any]:
        proxies = resolve_proxies(self.cfg)
        last_error: WallpaperError | None = None
        # 上一轮是不是**已经自己等过**了（429 会读 Retry-After 并 sleep）。
        # 设了它就不再走循环开头的退避——否则会白多等一个 BACKOFF，
        # 而且 `on_wait` 会连发两次、状态栏上后一条把前一条盖掉（文案还自相矛盾）。
        skip_backoff = False

        for attempt in range(MAX_RETRY + 1):
            if attempt > 0 and not skip_backoff:
                wait = BACKOFF[min(attempt - 1, len(BACKOFF) - 1)]
                if on_wait:
                    on_wait(wait, last_error.message if last_error else "")
                log.info("第 %d 次重试，等待 %ss（上一次：%s）", attempt, wait, last_error)
                time.sleep(wait)
            skip_backoff = False

            self._throttle()
            try:
                with self._session_lock:
                    resp = self.session.get(
                        url, params=params, timeout=REQUEST_TIMEOUT, proxies=proxies,
                    )
                self._last_request_at = time.monotonic()
            except requests.exceptions.ProxyError as exc:
                raise NetworkUnreachable(
                    "代理服务器连接失败。请检查 Clash 等代理软件是否在运行，"
                    "或在「设置 → 网络代理」里改为「不使用代理」。",
                    detail=str(exc),
                ) from exc
            except requests.exceptions.SSLError as exc:
                raise NetworkUnreachable(
                    "HTTPS 证书校验失败，通常是代理软件拦截导致。"
                    "请尝试在「设置 → 网络代理」里切换模式。",
                    detail=str(exc),
                ) from exc
            except (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout) as exc:
                last_error = RequestTimeout(
                    f"连接 wallhaven 超时（建连 {CONNECT_TIMEOUT} 秒 / 读取 {READ_TIMEOUT} 秒无响应）",
                    detail=str(exc),
                )
            except requests.exceptions.ConnectionError as exc:
                last_error = NetworkUnreachable(
                    "无法连接到 wallhaven.cc。可能是网络不通、DNS 解析失败，"
                    "或需要开启代理（wallhaven 在国内通常需要代理才能访问）。",
                    detail=str(exc),
                )
            except requests.exceptions.RequestException as exc:
                raise NetworkUnreachable(f"请求失败：{exc}", detail=str(exc)) from exc
            except OSError as exc:
                # 注意顺序：requests 的 RequestException 本身就是 OSError 的子类，
                # 所以这一支必须放在它后面。这里接的是 certifi 证书缺失之类的裸 OSError。
                raise NetworkUnreachable(
                    "HTTPS 证书校验失败，无法建立安全连接。"
                    "若这是打包版程序，说明打包时漏掉了 certifi 的证书文件，请重新打包。",
                    detail=str(exc),
                ) from exc
            else:
                status = resp.status_code

                if status == 200:
                    try:
                        payload = resp.json()
                    except ValueError as exc:
                        raise ParseError("服务端返回的不是合法 JSON（可能被代理或防火墙劫持）",
                                         detail=resp.text[:300]) from exc
                    if not isinstance(payload, dict):
                        raise ParseError("服务端返回的 JSON 顶层不是对象",
                                         detail=str(payload)[:300])
                    if "error" in payload:
                        raise AuthError(f"wallhaven 拒绝请求：{payload['error']}")
                    return payload

                if status == 404:
                    raise NotFound("请求的资源不存在（HTTP 404）")
                if status in (401, 403):
                    if status == 401:
                        raise AuthError(
                            "API Key 无效或已过期。请到 wallhaven.cc 的账号设置里重新获取。",
                            detail=resp.text[:200],
                        )
                    raise AuthError(
                        "被 wallhaven 拒绝（HTTP 403）。可能是触发了风控或缺少浏览器标识，"
                        "稍后重试；若持续出现请检查代理设置。",
                        detail=resp.text[:200],
                    )
                if status == 429:
                    retry_after = _retry_after_seconds(resp)
                    last_error = RateLimited(
                        f"请求过于频繁被限流（HTTP 429），{retry_after} 秒后自动重试。"
                    )
                    if on_wait:
                        on_wait(retry_after, last_error.message)
                    time.sleep(retry_after)
                    # 已经等过、也通知过了。设上标志让循环开头跳过退避，
                    # 否则会再等一个 BACKOFF，状态栏还会被第二条通知盖掉。
                    skip_backoff = True
                    continue
                if 500 <= status < 600:
                    body = resp.text or ""
                    if _looks_like_upstream_page(body):
                        # 上游整体不可用。**立刻抛出不重试**：这不是"再试一次
                        # 就好了"的抖动，继续退避重试只会把 36 秒的白等拉满。
                        raise ServiceMaintenance(
                            f"wallhaven 官方服务器当前不可用（HTTP {status}，"
                            "返回的是网页错误页而不是 API 数据）。"
                            "这通常是对方在维护或出现故障，与你的网络、代理和设置无关。"
                            f"稍后重试即可，进展见 {STATUS_URL}",
                            detail=_body_snippet(body),
                        )
                    last_error = ServerError(f"wallhaven 服务端错误（HTTP {status}）",
                                             detail=_body_snippet(body))
                else:
                    raise WallpaperError(f"wallhaven 返回了未预期的状态码 HTTP {status}",
                                         detail=_body_snippet(resp.text))

        raise last_error or WallpaperError("请求失败，且没有可用的错误信息")


def _looks_like_upstream_page(text: str) -> bool:
    """响应体像不像上游的 HTML 错误页（而不是 API 的 JSON）。

    两种情况都算：整体以 HTML 开头（`<!DOCTYPE` / `<html`），或正文里出现了
    维护页 / Cloudflare 挑战页的特征串。**宁松勿严**——误判成"上游挂了"只是
    少重试几次并换一句更准的提示；漏判则会让用户对着"503"猜半天。
    """
    if not text:
        return False
    head = text.lstrip()[:120].lower()
    if head.startswith(_HTML_PREFIXES):
        return True
    low = text[:2000].lower()
    return any(marker in low for marker in _UPSTREAM_PAGE_MARKERS)


def _body_snippet(text: str, limit: int = 200) -> str:
    """把响应体压成一行，塞进 detail 里供排查。"""
    return " ".join((text or "").split())[:limit]


def _retry_after_seconds(resp: requests.Response) -> int:
    raw = resp.headers.get("Retry-After")
    if raw:
        try:
            return max(1, min(60, int(float(raw))))
        except (TypeError, ValueError):
            pass
    return RATE_LIMIT_FALLBACK_WAIT
