"""下载记录：既用于「已下载去重」，也是历史记录面板的数据源。"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import STORE_PATH, ensure_dirs
from .logsetup import get_logger

log = get_logger("store")

STORE_VERSION = 1


class DownloadStore:
    """线程安全的 JSON 记录表，写入用原子替换。"""

    def __init__(self, path: Path = STORE_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._items: dict[str, dict[str, Any]] = {}
        # 读到过一份能用的内容吗。False 时 **save() 一律拒绝写盘**——见 load()。
        self._read_ok = False
        self.load()

    # ------------------------------------------------------------ 读写
    def load(self) -> None:
        """读记录。**读不到时绝不"当成空表继续跑"**。

        这是这个类最容易写错的地方：先 `self._items = {}` 再读，读失败就
        `return`，内存里就是一张空表——之后任何一次 `upsert` / `remove` /
        `prune_missing` 调 `save()`，都会用这张空表把磁盘上那份**覆盖掉**。
        `os.replace` 的原子性救不了这种**语义性**覆盖。

        所以两种失败分开处理：
          · **读的时候出错**（`OSError`，比如同步盘/杀软正占着句柄）——
            文件本身可能是完好的，**绝不覆盖**，本次会话不写盘；
          · **内容确实不是合法 JSON**（`ValueError`）——磁盘那份已经没有
            可解析的数据了，留证（`.bad-<时间戳>`）后照常重建。
        """
        with self._lock:
            self._items = {}
            self._read_ok = False
            if not self.path.exists():
                self._read_ok = True          # 首次运行，没有文件是正常的
                return
            try:
                text = self.path.read_text(encoding="utf-8")
            except OSError as exc:
                log.error("下载记录读取失败（文件可能完好，**本次会话不写盘**，"
                          "免得用空表覆盖掉它）：%s", exc)
                return
            try:
                raw = json.loads(text)
            except ValueError as exc:
                backup = self._backup_bad_file()
                log.error("下载记录内容不是合法 JSON，已%s并重新开始：%s",
                          f"另存为 {backup.name}" if backup else "保留原样", exc)
                self._read_ok = True
                return

            items = raw.get("items") if isinstance(raw, dict) else raw
            if items is None:
                # 结构合法但没有 items：可能是别的东西占了这个文件名，也可能
                # 是别的版本写的。没有数据可丢，但值得记一笔。
                log.warning("下载记录里没有 items 字段，按空表处理：%s", self.path)
                self._read_ok = True
                return
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict) and it.get("id"):
                        self._items[str(it["id"])] = it
            else:
                log.warning("下载记录的 items 不是列表（是 %s），按空表处理",
                            type(items).__name__)
            self._read_ok = True

    def _backup_bad_file(self) -> Path | None:
        """把读不动的那份记录改名留证。改名失败就保持原样（不删、不覆盖）。"""
        try:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = self.path.with_name(f"{self.path.name}.bad-{stamp}")
            os.replace(self.path, backup)
            return backup
        except OSError as exc:
            log.warning("备份损坏的记录文件失败（保持原样）：%s", exc)
            return None

    def save(self) -> None:
        with self._lock:
            if not self._read_ok:
                log.error("下载记录这次没读到一份能用的内容，**拒绝写盘**"
                          "（否则会用空表覆盖磁盘上的原文件）：%s", self.path)
                return
            ensure_dirs()
            payload = {
                "version": STORE_VERSION,
                "items": sorted(
                    self._items.values(),
                    key=lambda x: str(x.get("added_at") or ""),
                    reverse=True,
                ),
            }
            # tmp 名字带 pid：两个实例同时跑时不会互相写坏对方的临时文件。
            tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
            try:
                # flush + fsync 之后再 os.replace：否则断电时 NTFS 可能已经
                # 提交了重命名、数据却还在缓存里，留下一个 0 字节的记录文件。
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(json.dumps(payload, ensure_ascii=False, indent=2,
                                       default=str))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
            except (OSError, TypeError, ValueError) as exc:
                # default=str 之后 TypeError 理论上不会再来，但记录里混进
                # 不可序列化的值时**不能**让每一次 save 都炸在同一个地方。
                log.error("下载记录写入失败：%s", exc)
                try:
                    tmp.unlink()
                except OSError:
                    pass

    # ------------------------------------------------------------ 查询
    def has(self, image_id: str) -> bool:
        with self._lock:
            return str(image_id) in self._items

    def get(self, image_id: str) -> dict[str, Any] | None:
        with self._lock:
            it = self._items.get(str(image_id))
            return dict(it) if it else None

    def all(self) -> list[dict[str, Any]]:
        """按加入时间倒序返回全部记录。"""
        with self._lock:
            return sorted(
                (dict(v) for v in self._items.values()),
                key=lambda x: str(x.get("added_at") or ""),
                reverse=True,
            )

    def existing_file(self, image_id: str) -> Path | None:
        """如果这张图已经下载过且文件还在，返回它的路径。"""
        rec = self.get(image_id)
        if not rec:
            return None
        p = Path(str(rec.get("path") or ""))
        return p if p.is_file() else None

    # ------------------------------------------------------------ 修改
    def upsert(self, record: dict[str, Any]) -> None:
        """写入或更新一条记录。已存在时保留首次加入时间并累加使用次数。"""
        iid = str(record.get("id") or "").strip()
        if not iid:
            return
        with self._lock:
            old = self._items.get(iid) or {}
            merged = dict(old)
            merged.update(record)
            merged["id"] = iid
            merged.setdefault("added_at", datetime.now().isoformat(timespec="seconds"))
            if old:
                merged["added_at"] = old.get("added_at") or merged["added_at"]
                merged["use_count"] = int(old.get("use_count") or 1) + 1
            else:
                merged["use_count"] = 1
            merged["updated_at"] = datetime.now().isoformat(timespec="seconds")
            self._items[iid] = merged
        self.save()

    def remove(self, image_id: str) -> None:
        with self._lock:
            self._items.pop(str(image_id), None)
        self.save()

    def update_fields(self, image_id: str, fields: dict[str, Any],
                      save: bool = True) -> bool:
        """只覆盖指定字段，不动 added_at / use_count。

        「迁移保存目录」「重新下载」这类维护性改动走这里——它们不是一次"使用"，
        不该把 use_count 顶上去，也不该改首次加入时间。
        批量调用时把 save 设为 False，最后统一 save() 一次。
        """
        iid = str(image_id)
        with self._lock:
            rec = self._items.get(iid)
            if not rec:
                return False
            rec.update(fields)
        if save:
            self.save()
        return True

    def prune_missing(self) -> int:
        """剔除文件已被删除的记录，返回剔除条数。"""
        with self._lock:
            gone = [k for k, v in self._items.items()
                    if not Path(str(v.get("path") or "")).is_file()]
            for k in gone:
                self._items.pop(k, None)
        if gone:
            self.save()
        return len(gone)


_store: DownloadStore | None = None
_store_lock = threading.RLock()


def get_store() -> DownloadStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = DownloadStore()
        return _store
