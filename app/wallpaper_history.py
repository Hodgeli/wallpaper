"""壁纸回退栈：「换回上一张」。

压栈发生在**设置新壁纸之前**，存进去的是"被换掉的那一张"。所以栈里放的是
「曾经的桌面」，不是「下载过的图」——两者不是一回事。

两个设计选择值得说明：

**为什么单独存文件，不塞进 `config.json`。**
它是**状态**不是设置。`config.json` 是给用户手改的、会被打进日志、
会被设置页整份重写；把一串路径混进去既难看，也容易在整份重写时丢掉。
和 `downloaded.json` / `ratings.json` 同类，所以照它们的写法来。

**为什么存路径，而不是下载记录的 id。**
它要能回退到**本程序从没下载过**的壁纸。用户自己右键设了一张照片、
被本程序换掉之后，同样应该能换回去——那种情况下 `DownloadStore` 里
根本没有对应记录，只认 id 就回退不了。

失效路径（文件被删了、盘符没了）在弹出时**自动跳过并丢弃**，不会卡住回退。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path

from .config import WALLPAPER_HISTORY_PATH, ensure_dirs
from .logsetup import get_logger

log = get_logger("wallpaper_history")

HISTORY_VERSION = 1
MAX_ENTRIES = 20        # 上限。回退是"手滑了想撤销"，不是无限撤销栈


def same_path(a: str | os.PathLike, b: str | os.PathLike) -> bool:
    """两个路径是不是同一个文件。

    Windows 上大小写和分隔符都不敏感，所以走 `normcase` + `normpath` 再比。
    任一侧为空一律算"不同"——否则空字符串会和空字符串相等，
    让"当前壁纸读不到"这种情况被误判成"没变过"。
    """
    sa = str(a or "").strip()
    sb = str(b or "").strip()
    if not sa or not sb:
        return False
    return os.path.normcase(os.path.normpath(sa)) == os.path.normcase(os.path.normpath(sb))


class WallpaperHistory:
    """有界栈。**列表末尾是栈顶**，即"最近一次被换掉的那张壁纸"。

    注意：这个类定义了 `__len__`，所以**空栈是 falsy 的**。调用方想表达
    "没传就用全局单例"必须写 `h if h is None else h`，写成 `h or get_history()`
    会在栈刚好为空时把传进来的对象换掉（这个坑真踩到过，见 service.py）。
    """

    def __init__(self, path: Path = WALLPAPER_HISTORY_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._items: list[str] = []
        # 读到过一份能用的内容吗。False 时 save() 拒绝写盘——理由见 load()。
        self._read_ok = False
        self.load()

    # ------------------------------------------------------------ 读写
    def load(self) -> None:
        """读回退栈。**读不到时不当成空栈继续跑**（同 `DownloadStore.load`）。

        先清空再读、读失败就 return，内存里就成了空栈——之后任何一次
        `push` / `pop_existing` 调 `save()` 都会把磁盘上那份覆盖掉。
        这里丢的只是回退历史（不是用户数据），但"不覆盖读不到的东西"
        这条原则和 `downloaded.json` 是一样的。
        """
        with self._lock:
            self._items = []
            self._read_ok = False
            if not self.path.exists():
                self._read_ok = True
                return
            try:
                text = self.path.read_text(encoding="utf-8")
            except OSError as exc:
                log.error("回退栈读取失败（文件可能完好，**本次会话不写盘**）：%s", exc)
                return
            try:
                raw = json.loads(text)
            except ValueError as exc:
                backup = self._backup_bad_file()
                log.error("回退栈内容不是合法 JSON，已%s并重新开始：%s",
                          f"另存为 {backup.name}" if backup else "保留原样", exc)
                self._read_ok = True
                return
            items = raw.get("items") if isinstance(raw, dict) else raw
            if isinstance(items, list):
                self._items = [str(x) for x in items if str(x or "").strip()]
            if len(self._items) > MAX_ENTRIES:
                self._items = self._items[-MAX_ENTRIES:]
            self._read_ok = True

    def _backup_bad_file(self) -> Path | None:
        """把读不动的那份改名留证。改名失败就保持原样（不删、不覆盖）。"""
        try:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = self.path.with_name(f"{self.path.name}.bad-{stamp}")
            os.replace(self.path, backup)
            return backup
        except OSError as exc:
            log.warning("备份损坏的回退栈失败（保持原样）：%s", exc)
            return None

    def save(self) -> None:
        with self._lock:
            if not self._read_ok:
                log.error("回退栈这次没读到一份能用的内容，**拒绝写盘**：%s", self.path)
                return
            ensure_dirs()
            payload = {"version": HISTORY_VERSION, "items": list(self._items)}
            tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(json.dumps(payload, ensure_ascii=False, indent=2))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
            except OSError as exc:
                log.error("回退栈写入失败：%s", exc)
                try:
                    tmp.unlink()
                except OSError:
                    pass

    # ------------------------------------------------------------ 查询
    def as_list(self) -> list[str]:
        """从最老到最新。"""
        with self._lock:
            return list(self._items)

    def peek(self) -> str | None:
        """看一眼下一个能回退的是哪张（不弹出、不改文件）。没有就 None。"""
        with self._lock:
            for p in reversed(self._items):
                if Path(p).is_file():
                    return p
            return None

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    # ------------------------------------------------------------ 修改
    def push(self, path: str | os.PathLike | None) -> bool:
        """把"被换掉的那张壁纸"压栈。返回是否真的入栈。

        空路径、以及和栈顶是同一个文件的，都不入栈——连着换到同一张时
        不该往回退栈里塞重复项。超出上限丢最老的。
        """
        p = str(path or "").strip()
        if not p:
            return False
        with self._lock:
            if self._items and same_path(self._items[-1], p):
                return False
            self._items.append(p)
            if len(self._items) > MAX_ENTRIES:
                del self._items[:-MAX_ENTRIES]
        self.save()
        return True

    def pop_existing(self) -> str | None:
        """弹出栈顶**文件仍然存在**的那一张，失效项顺手丢掉。

        返回 None 表示没有可回退的（栈本来就是空的，或者里面全是已删除的文件）。
        """
        found: str | None = None
        popped = 0
        with self._lock:
            while self._items:
                p = self._items.pop()
                popped += 1
                if Path(p).is_file():
                    found = p
                    break
                log.info("回退栈里的文件已不存在，跳过：%s", p)
        if popped:
            self.save()
        return found

    def clear(self) -> None:
        with self._lock:
            self._items = []
        self.save()


_history: WallpaperHistory | None = None
_history_lock = threading.RLock()


def get_history() -> WallpaperHistory:
    global _history
    with _history_lock:
        if _history is None:
            _history = WallpaperHistory()
        return _history


def reset_history_singleton() -> None:
    """测试用：丢掉单例，下次 `get_history()` 重新读盘。"""
    global _history
    with _history_lock:
        _history = None
