"""结果缓存（Phase 2）：按内容寻址的 DWG 结果缓存与 `CachedBackend`。

为什么值得缓存：
    ODA File Converter 的每次转换都是全量、无状态的外部进程调用（小文件
    热态 ~0.45s，200k 约 5–6s），对同一份 DXF 重复生成同一个版本/后端的
    DWG 是纯浪费。场景内容不变时，直接把上次校验通过的 DWG 原子拷到目标
    即可（毫秒级，0 次 ODA 调用）。

键（`ResultCache.make_key`）：
    sha256(格式版本 | 后端名 | 规范化目标版本 | 场景内容哈希 | 计划摘要)
        - 干净场景：场景内容哈希 = DXF 文件字节的 sha256（不是 path+mtime）。
        - 文档快照（有增量改动）：内容哈希 = 源文件字节的 sha256；计划摘要
          = `WritePlan.change_summary()`，其中包含 COW 冻结的 patch 值、
          图层快照、drop 下标、append 字节的摘要 —— 同一修订号下的不同
          改动也会得到不同键。
    因此键与路径无关：同一份内容放在不同目录会命中同一条缓存。

存储（内容寻址、原子）：
    <root>/<key[:2]>/<key>.dwg     缓存的 DWG 字节
    <root>/<key[:2]>/<key>.json    元数据（sha256 / size / version / backend / 时间）
    - `put`：先写到同目录临时文件，再 `os.replace` 原子替换；元数据同样原子写。
    - `materialize`：先校验元数据与 DWG 的 sha256（防损坏/半成品），再拷到
      目标目录临时文件、重命名替换目标 —— 失败或损坏自动当作未命中，绝不
      把坏文件放到目标位置。
    - 写入缓存失败（磁盘满/权限）**不会**让生成失败：只记一次 error 统计。

默认不启用写缓存（CLI 需显式 `--cache`）；库调用方用 `CachedBackend(inner,
cache)` 显式包装。默认缓存目录见 `default_cache_dir()`（可用环境变量
`CADEASY_DWG_CACHE` 覆盖）。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from ..io.cancel import Cancelled, check_cancel
from ..io.dwg import DWG_VERSION, normalize_version
from .backend import BackendCapabilities, DwgBackend, WriteResult
from .scene import Scene

CACHE_FORMAT = "v1"
_CHUNK = 1 << 20


def default_cache_dir() -> Path:
    """默认缓存目录：`CADEASY_DWG_CACHE` > 平台缓存目录。"""
    env = os.environ.get("CADEASY_DWG_CACHE")
    if env:
        return Path(env)
    if os.name == "nt":
        base = (os.environ.get("LOCALAPPDATA")
                or os.path.join(os.path.expanduser("~"), "AppData", "Local"))
        return Path(base) / "CAD_Easy" / "dwg_cache"
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(
        os.path.expanduser("~"), ".cache")
    return Path(base) / "cadeasy" / "dwg_cache"


def _sha256_file(path: Path, cancel=None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            check_cancel(cancel)
            chunk = f.read(_CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _is_dwg_bytes(head: bytes, size: int) -> bool:
    """DWG 文件头签名（R12–R2018 均为 `AC10xx`）且非空。"""
    return size > 6 and head[:4] == b"AC10"


def _is_dwg(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            head = f.read(4)
        return _is_dwg_bytes(head, path.stat().st_size)
    except OSError:
        return False


def scene_content_digest(scene: Scene, *, cancel=None) -> str:
    """场景内容哈希（sha256 十六进制）。

    干净场景 = DXF 字节哈希；文档快照 = 源文件字节哈希 + 冻结计划摘要。
    任何文件缺失/读取失败都直接抛出（缓存层调用方会转为未命中）。
    """
    src_digest = _sha256_file(Path(scene.dxf_path), cancel=cancel)
    if scene.source is None or scene.plan is None:
        return src_digest
    return f"{src_digest}|{scene.plan.change_summary()}"


@dataclass
class CacheStats:
    hits: int = 0
    misses: int = 0
    stores: int = 0
    errors: int = 0

    def as_dict(self) -> dict:
        return {"hits": self.hits, "misses": self.misses,
                "stores": self.stores, "errors": self.errors}


class ResultCache:
    """目录式内容寻址缓存（线程安全；多进程并发安全靠原子替换 + 校验）。"""

    def __init__(self, root: str | Path | None = None, *,
                 max_entries: int | None = None,
                 namespace: str = CACHE_FORMAT) -> None:
        self.root = Path(root) if root is not None else default_cache_dir()
        self.max_entries = max_entries
        self.namespace = namespace
        self._lock = threading.Lock()
        self.stats = CacheStats()

    # ------------------------------------------------------------ 计数
    def record_hit(self) -> None:
        with self._lock:
            self.stats.hits += 1

    def record_miss(self) -> None:
        with self._lock:
            self.stats.misses += 1

    def record_error(self) -> None:
        with self._lock:
            self.stats.errors += 1

    # ------------------------------------------------------------ 键与路径
    def make_key(self, scene: Scene, *, version: str | None = None,
                 backend: str = "", cancel=None) -> str:
        ver = normalize_version(version)
        digest = scene_content_digest(scene, cancel=cancel)
        raw = (f"{self.namespace}\0{backend}\0{ver}\0"
               f"{Path(scene.dxf_path).suffix.lower()}\0{digest}")
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def path_for(self, key: str) -> Path:
        return self.root / key[:2] / f"{key}.dwg"

    def meta_path_for(self, key: str) -> Path:
        return self.root / key[:2] / f"{key}.json"

    # ------------------------------------------------------------ 读
    def _verify(self, key: str, *, cancel=None) -> tuple[Path, dict] | None:
        """校验缓存条目；损坏/半成品则清掉并返回 None。"""
        dwg = self.path_for(key)
        meta_p = self.meta_path_for(key)
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            size = dwg.stat().st_size
            if (not isinstance(meta, dict) or meta.get("format") != self.namespace
                    or meta.get("key") != key
                    or int(meta.get("size", -1)) != size
                    or not _is_dwg(dwg)):
                raise ValueError("缓存元数据不匹配")
            sha = _sha256_file(dwg, cancel=cancel)
            if sha != meta.get("sha256"):
                raise ValueError("缓存内容校验失败")
            return dwg, meta
        except Cancelled:
            raise
        except Exception:
            self._discard(key)
            return None

    def _discard(self, key: str) -> None:
        for p in (self.path_for(key), self.meta_path_for(key)):
            try:
                p.unlink()
            except OSError:
                pass

    def get(self, key: str, *, cancel=None) -> Path | None:
        """返回校验通过的缓存 DWG 路径；未命中/损坏返回 None。"""
        hit = self._verify(key, cancel=cancel)
        return hit[0] if hit is not None else None

    def materialize(self, key: str, dst: str | Path, *, cancel=None) -> bool:
        """把缓存 DWG 原子写到 `dst`；未命中或校验失败返回 False。"""
        hit = self._verify(key, cancel=cancel)
        if hit is None:
            return False
        src, meta = hit
        dst = Path(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(dst.parent), prefix=f".{dst.name}.", suffix=".cache.tmp")
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            shutil.copyfile(src, tmp)
            check_cancel(cancel)
            if (tmp.stat().st_size != int(meta["size"])
                    or _sha256_file(tmp, cancel=cancel) != meta.get("sha256")):
                # 拷贝期间缓存条目被并发替换/损坏：按未命中处理（不删 key，
                # 别的进程可能刚写好正确版本；下次会重新校验）。
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return False
            os.replace(tmp, dst)
        except Cancelled:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            self._discard(key)
            return False
        # 命中后刷新 mtime，供 LRU 清理排序
        try:
            os.utime(src, None)
        except OSError:
            pass
        return True

    # ------------------------------------------------------------ 写
    def put(self, key: str, src: str | Path, *,
            meta: dict | None = None, cancel=None) -> Path:
        """把已生成的 DWG 原子存入缓存；返回缓存路径。"""
        src = Path(src)
        if not _is_dwg(src):
            raise ValueError(f"不是有效的 DWG，拒绝入缓存：{src}")
        final = self.path_for(key)
        final.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(final.parent), prefix=f".{key}.", suffix=".tmp")
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            shutil.copyfile(src, tmp)
            size = tmp.stat().st_size
            sha = _sha256_file(tmp, cancel=cancel)
            check_cancel(cancel)
            info = {
                "format": self.namespace, "key": key,
                "sha256": sha, "size": size,
                "created": time.time(),
            }
            if meta:
                for k, v in meta.items():
                    if k not in info:
                        info[k] = v
            meta_p = self.meta_path_for(key)
            mfd, mtmp_name = tempfile.mkstemp(
                dir=str(final.parent), prefix=f".{key}.", suffix=".json.tmp")
            try:
                with os.fdopen(mfd, "w", encoding="utf-8") as f:
                    json.dump(info, f, ensure_ascii=False, indent=2)
                with self._lock:
                    os.replace(tmp, final)
                    os.replace(mtmp_name, meta_p)
                    self.stats.stores += 1
            except BaseException:
                try:
                    os.unlink(mtmp_name)
                except OSError:
                    pass
                raise
            if self.max_entries is not None and self.max_entries > 0:
                self.prune(self.max_entries)
            return final
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    # ------------------------------------------------------------ 维护
    def entries(self) -> list[tuple[Path, float, int]]:
        """列出缓存中的 DWG：`[(path, mtime, size)]`（不含元数据/临时文件）。"""
        out: list[tuple[Path, float, int]] = []
        if not self.root.is_dir():
            return out
        for shard in self.root.iterdir():
            if not shard.is_dir() or len(shard.name) != 2:
                continue
            for p in shard.glob("*.dwg"):
                try:
                    st = p.stat()
                except OSError:
                    continue
                out.append((p, st.st_mtime, st.st_size))
        return out

    def prune(self, max_entries: int) -> int:
        """只保留最近使用的 `max_entries` 条，返回删除条数。"""
        with self._lock:
            items = self.entries()
            if len(items) <= max_entries:
                return 0
            items.sort(key=lambda x: x[1])
            removed = 0
            for p, _mtime, _size in items[:len(items) - max_entries]:
                key = p.stem
                self._discard(key)
                removed += 1
            return removed

    def clear(self) -> int:
        """清空缓存目录，返回删除的 DWG 条数。"""
        with self._lock:
            items = self.entries()
            for p, _mtime, _size in items:
                self._discard(p.stem)
            # 清理孤立的元数据与残留临时文件
            if self.root.is_dir():
                for shard in self.root.iterdir():
                    if shard.is_dir() and len(shard.name) == 2:
                        for p in shard.glob("*.json"):
                            if not p.with_suffix(".dwg").exists():
                                try:
                                    p.unlink()
                                except OSError:
                                    pass
            return len(items)


class CachedBackend:
    """给任意 `DwgBackend` 套一层内容寻址结果缓存。

    命中：直接原子拷贝缓存 DWG 到目标，`oda_calls=0`；
    未命中：把未命中的场景**一次**交给内层后端（保持批量 ODA 调用），
    成功后把产物写入缓存。缓存层自身故障只降级为未命中，不影响生成。
    """

    def __init__(self, inner: DwgBackend, cache: ResultCache | None = None,
                 *, cache_dir: str | Path | None = None,
                 max_entries: int | None = None) -> None:
        self.inner = inner
        self.cache = cache if cache is not None else ResultCache(
            cache_dir, max_entries=max_entries)
        self.name = f"cache+{inner.name}"
        caps = inner.capabilities
        self.capabilities = BackendCapabilities(
            name=self.name,
            batch=caps.batch,
            incremental=caps.incremental,
            commercial=caps.commercial,
            dwg_versions=tuple(caps.dwg_versions),
            notes=(caps.notes + "；外层内容寻址结果缓存").lstrip("；"),
        )

    @property
    def stats(self) -> CacheStats:
        return self.cache.stats

    # ------------------------------------------------------------ 内部
    def _key_for(self, scene: Scene, version: str, cancel=None) -> str:
        return self.cache.make_key(scene, version=version,
                                   backend=self.inner.name, cancel=cancel)

    def _store(self, key: str, dst: Path, *, version: str, scene: Scene,
               cancel=None) -> tuple[bool, str | None]:
        try:
            self.cache.put(key, dst, meta={
                "backend": self.inner.name, "version": version,
                "scene": Path(scene.dxf_path).name,
                "revision": int(scene.revision),
            }, cancel=cancel)
            return True, None
        except Cancelled:
            raise
        except Exception as exc:                       # noqa: BLE001
            self.cache.record_error()
            return False, f"{type(exc).__name__}: {exc}"

    # ------------------------------------------------------------ DwgBackend
    def write(self, scene: Scene, dst: str | Path, *, version: str | None = None,
              progress=None, cancel=None) -> WriteResult:
        return self.write_many([scene], [dst], version=version,
                               progress=progress, cancel=cancel)

    def write_many(self, scenes: Sequence[Scene], dsts: Sequence[str | Path], *,
                   version: str | None = None, progress=None,
                   cancel=None) -> WriteResult:
        scene_list = list(scenes)
        dst_list = [Path(d) for d in dsts]
        if len(scene_list) != len(dst_list):
            raise ValueError(
                f"scenes 与 dsts 数量不一致：{len(scene_list)} vs {len(dst_list)}")
        if not scene_list:
            return WriteResult(paths=[], backend=self.name, elapsed_ms=0.0,
                               stats={"cache": "empty"})
        t0 = time.perf_counter()
        ver = normalize_version(version)
        keys: dict[int, str] = {}
        hits: list[int] = []
        misses: list[int] = []
        key_errors: dict[int, str] = {}
        for i, sc in enumerate(scene_list):
            check_cancel(cancel)
            try:
                key = self._key_for(sc, ver, cancel=cancel)
            except Cancelled:
                raise
            except Exception as exc:                   # noqa: BLE001
                # 源文件读不到等：交给内层后端报出原始错误
                self.cache.record_miss()
                misses.append(i)
                key_errors[i] = f"{type(exc).__name__}: {exc}"
                continue
            keys[i] = key
            if self.cache.materialize(key, dst_list[i], cancel=cancel):
                self.cache.record_hit()
                hits.append(i)
            else:
                self.cache.record_miss()
                misses.append(i)

        total = len(scene_list)
        inner_res: WriteResult | None = None
        store_ms = 0.0
        store_errors: list[str] = []

        if misses:
            check_cancel(cancel)

            def mapped_progress(frac: float, msg: str) -> None:
                if progress is None:
                    return
                if frac < 0:
                    progress(frac, msg)
                else:
                    progress((len(hits) + frac * len(misses)) / total, msg)

            inner_res = self.inner.write_many(
                [scene_list[i] for i in misses],
                [dst_list[i] for i in misses],
                version=version, progress=mapped_progress, cancel=cancel)
            ts = time.perf_counter()
            for i in misses:
                if i in key_errors:
                    continue
                try:
                    _ok, err = self._store(
                        keys[i], dst_list[i], version=ver,
                        scene=scene_list[i], cancel=cancel)
                except Cancelled:
                    raise
                if err:
                    store_errors.append(err)
            store_ms = (time.perf_counter() - ts) * 1000.0

        elapsed = (time.perf_counter() - t0) * 1000.0
        if progress is not None and hits:
            progress(1.0, f"完成（缓存命中 {len(hits)}/{total}）")
        elif progress is not None and misses:
            progress(1.0, "完成")

        output_bytes = 0
        for d in dst_list:
            try:
                output_bytes += d.stat().st_size
            except OSError:
                pass
        cache_state = ("hit" if not misses else
                       "miss" if not hits else "partial")
        stats: dict = {
            "cache": cache_state,
            "cache_hits": len(hits),
            "cache_misses": len(misses),
            "cache_store_ms": round(store_ms, 3),
        }
        if store_errors:
            stats["cache_errors"] = store_errors
        if inner_res is not None:
            stats.update(inner_res.stats)
            stats["cache"] = cache_state
            stats["cache_hits"] = len(hits)
            stats["cache_misses"] = len(misses)
            stats["cache_store_ms"] = round(store_ms, 3)
            if store_errors:
                stats["cache_errors"] = store_errors
            stats["inner_backend"] = inner_res.backend
        return WriteResult(
            paths=dst_list,
            backend=self.name,
            elapsed_ms=elapsed,
            oda_calls=inner_res.oda_calls if inner_res is not None else 0,
            input_bytes=inner_res.input_bytes if inner_res is not None else 0,
            output_bytes=output_bytes,
            stats=stats,
        )
