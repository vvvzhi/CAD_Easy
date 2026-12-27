"""Scene IR（场景快照）—— 生成内核与编辑内核之间的契约。

定位：
    生成后端（`DwgBackend`）既不认 ezdxf 对象，也不认 `Document` 的内部
    状态，只认 `Scene`：一个 DXF 场景路径 + 可选的增量写出计划。

两种来源：
    - `Scene.from_dxf(path)`：磁盘上已有的干净 DXF（批量生成最常见的输入）。
      转换时直接把它交给 ODA 暂存，零额外序列化。
    - `Scene.from_document(doc)`：GUI/编辑中的文档。复用 Document 的快速保存
      计划（dirty / drop / patch / append / raw_transform），`write_dxf()`
      调用 `fast_write.save_dxf` 写出——不触发 `ensure_ezdxf()`，200k 约 40ms。

快照语义（Phase 2：COW 冻结）：
    `from_document` 在**构造时**就把所有会变的东西冻结下来：
        - 脏实体的组码值与有效变换量（由 `Document._make_patch()` 在构造
          时逐条求值并冻结，之后写出不再读 `_pending_patch` / `F.xlat_*` /
          `F.baked_*`）；
        - drop 掩码、append 字节（`_append_parts()` 在构造时已序列化）；
        - 图层表副本（`_layer_transform()` 深拷贝每个 `LayerState`）。
    因此快照之后继续编辑文档、撤销、甚至保存（`_bake_transforms()` 会就地
    改写 `baked_*` 列）都不会改变这个快照写出的内容。列式数组本身仍按
    引用共享（不复制 200k 行，~1ms 构造）；被原位修改的只有 `baked_*` 列，
    而 patch 已不读它们。

    需要把快照交给后台线程或脱离 Document 生命周期时，用 `freeze()`（或
    `from_document(doc, freeze=True)` / `doc.scene_snapshot(freeze=True)`）：
    把 DXF 物化成独立临时文件，得到一个完全干净、不可变的场景。用完
    `close()` 或 `with` 清理临时文件。

    源文件被外部改写时仍由 `DxfSource.check_fresh` 在写出时拦下。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from ..io import fast_write
from ..io.fast_write import DxfSource


@dataclass(slots=True)
class WritePlan:
    """增量 DXF 写出计划（与 `fast_write.save_dxf` 的参数一一对应）。"""

    dirty: np.ndarray | None = None
    patch: Callable | None = None
    drop: np.ndarray | None = None
    append: bytes | None = None
    append_blocks: bytes | None = None
    append_records: bytes | None = None
    raw_transform: Callable | None = None
    #: 冻结内容摘要（patch 值 / 图层快照 / append 字节 / drop 下标），由
    #: `Scene.from_document` 构造时计算；同一修订号的不同改动摘要不同。
    digest: str = ""

    def has_changes(self) -> bool:
        """是否有任何相对源文件字节的改动（与 `save_dxf` 的路径判定一致）。"""
        if self.dirty is not None and bool(self.dirty.any()):
            return True
        if self.drop is not None and bool(self.drop.any()):
            return True
        if self.append or self.append_blocks or self.append_records:
            return True
        if self.raw_transform is not None:
            return True
        return False

    def change_summary(self) -> str:
        """变更摘要（用于 `Scene.fingerprint`）。"""
        dirty = int(self.dirty.sum()) if self.dirty is not None else 0
        drop = int(self.drop.sum()) if self.drop is not None else 0
        return (f"d{dirty}-x{drop}-a{len(self.append or b'')}"
                f"-b{len(self.append_blocks or b'')}"
                f"-r{len(self.append_records or b'')}"
                f"-t{1 if self.raw_transform is not None else 0}"
                + (f"-h{self.digest}" if self.digest else ""))


def _plan_digest(plan: WritePlan, append_parts: list | None) -> str:
    """把计划的冻结内容压成 16 位十六进制摘要（不读文件内容）。"""
    h = hashlib.blake2b(digest_size=16)

    def feed(tag: bytes, data: bytes | None) -> None:
        h.update(tag)
        if data is None:
            h.update(b"\xff")
        else:
            h.update(len(data).to_bytes(8, "little"))
            h.update(data)

    feed(b"patch", str(getattr(plan.patch, "digest", "")).encode("ascii"))
    feed(b"layers", str(getattr(plan.raw_transform, "digest", ""))
         .encode("ascii"))
    if plan.drop is not None:
        feed(b"drop", np.flatnonzero(plan.drop).astype("<i8").tobytes())
    else:
        feed(b"drop", None)
    feed(b"append", plan.append)
    feed(b"blocks", plan.append_blocks)
    feed(b"records", plan.append_records)
    feed(b"parts", repr(append_parts or []).encode("ascii"))
    return h.hexdigest()


def _atomic_copy(src: Path, dst: Path) -> Path:
    """干净场景的写出 = 原子文件拷贝（零解析、零格式化）。"""
    dst = Path(dst)
    try:
        if dst.exists() and dst.samefile(src):
            return dst
    except OSError:
        pass
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    shutil.copyfile(src, tmp)
    tmp.replace(dst)
    return dst


def _new_temp_dxf() -> Path:
    fd, name = tempfile.mkstemp(prefix="cadeasy_scene_", suffix=".dxf")
    os.close(fd)
    os.unlink(name)                 # 让 write_dxf 的原子替换直接落到该名字
    return Path(name)


@dataclass(slots=True)
class Scene:
    """生成内核的只读场景：DXF 路径 + 可选的源字节布局与增量写出计划。"""

    dxf_path: Path
    source: DxfSource | None = None
    plan: WritePlan | None = None
    append_parts: list[tuple[int, int]] | None = None
    entity_count: int | None = None
    revision: int = 0
    #: 是否为 `freeze()` 自建的临时文件（`close()` / `__del__` 负责删除）。
    temporary: bool = False

    # ------------------------------------------------------------ 构造
    @classmethod
    def from_dxf(cls, path: str | Path, *, revision: int = 0) -> "Scene":
        """磁盘上的干净 DXF 场景（不解析、不校验内容）。"""
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"DXF 场景不存在：{p}")
        return cls(dxf_path=p, revision=revision)

    @classmethod
    def from_document(cls, doc, *, freeze: bool = False) -> "Scene":
        """把 Document 的快速保存状态冻结成场景快照（COW）。

        需要 `doc._can_save_fast()` 为真（有 `fast.src` 且脏行有 patch）；
        否则抛 ValueError —— 调用方应退回完整路径（`ensure_ezdxf`）。
        大数组（dirty/drop 掩码、append 字节）在构造时求值；脏实体的
        patch 值与图层表副本也在构造时冻结，之后对文档的编辑不影响快照。
        `freeze=True` 时进一步把 DXF 物化为独立临时文件（见 `freeze()`）。
        """
        if not doc._can_save_fast():
            raise ValueError("文档没有可用的快速写出布局")
        append_text, append_parts = doc._append_parts()
        plan = WritePlan(
            dirty=doc._dirty_mask(),
            patch=doc._make_patch(),
            drop=doc._drop_mask(),
            append=append_text,
            append_blocks=doc._append_blocks_text(),
            append_records=doc._append_records_text(),
            raw_transform=doc._layer_transform(),
        )
        plan.digest = _plan_digest(plan, append_parts)
        scene = cls(
            dxf_path=Path(doc.dxf_path),
            source=doc._fast_src(),
            plan=plan,
            append_parts=append_parts,
            entity_count=len(doc.fast),
            revision=int(getattr(doc, "_revision", 0)),
        )
        if freeze:
            return scene.freeze()
        return scene

    # ------------------------------------------------------------ 生命周期
    def freeze(self, dst: str | Path | None = None) -> "Scene":
        """把场景物化成独立的 DXF 文件，返回不再依赖 Document 的新场景。

        `dst` 为空时写到自建临时文件（返回的场景 `temporary=True`，用完
        `close()` 或 `with` 清理）；给出 `dst` 时写到该路径，调用方负责。
        干净场景 = 原子拷贝；文档快照 = 走一次 `write_dxf` 落盘。
        """
        target = _new_temp_dxf() if dst is None else Path(dst)
        owned = dst is None
        try:
            if self.source is None or self.plan is None:
                _atomic_copy(self.dxf_path, target)
            else:
                self.write_dxf(target)
        except BaseException:
            if owned:
                try:
                    target.unlink()
                except OSError:
                    pass
            raise
        return Scene(dxf_path=target, entity_count=self.entity_count,
                     revision=self.revision, temporary=owned)

    def close(self) -> None:
        """释放 `freeze()` 自建的临时 DXF（非临时场景为空操作）。"""
        if self.temporary:
            self.temporary = False
            try:
                self.dxf_path.unlink()
            except OSError:
                pass

    def __enter__(self) -> "Scene":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:                       # pragma: no cover
        try:
            self.close()
        except Exception:
            pass

    # ------------------------------------------------------------ 属性
    @property
    def is_clean(self) -> bool:
        """是否可直接把 `dxf_path` 原样交给转换器（无待写出的增量改动）。"""
        if self.source is None or self.plan is None:
            return True
        return not self.plan.has_changes()

    def fingerprint(self) -> str:
        """轻量缓存键：路径 + 大小 + mtime + 修订号 + 变更摘要（不读文件内容）。"""
        try:
            st = self.dxf_path.stat()
            stamp = f"{st.st_size}:{st.st_mtime_ns}"
        except OSError:
            stamp = "missing"
        plan = ""
        if self.plan is not None and self.plan.has_changes():
            plan = "|" + self.plan.change_summary()
        raw = (f"{self.dxf_path.resolve()}|{stamp}|{self.revision}{plan}")
        return hashlib.blake2b(raw.encode("utf-8"), digest_size=8).hexdigest()

    # ------------------------------------------------------------ 写出
    def write_dxf(self, dst: str | Path, *,
                  out_layout: dict | None = None) -> Path:
        """把场景写成 DXF（原子落盘）。

        - 来自磁盘的干净场景（无 source/plan）：一次原子文件拷贝，不解析。
          `out_layout` 被清空（没有布局可推导，调用方按需重扫——与 `save_dxf`
          在不可推导路径上的约定一致）。
        - 文档快照（有 source/plan，无论是否真的有改动）：总是走
          `fast_write.save_dxf`——零改动时由它内部的零拷贝路径处理。这样
          `Document.save` 的每条路径（含失败回退的护栏与测试里的
          `save_dxf` 打桩）都与重构前完全一致。`out_layout` 收到新文件布局。
        """
        dst = Path(dst)
        if self.source is None or self.plan is None:
            if out_layout is not None:
                out_layout.clear()
            return _atomic_copy(self.dxf_path, dst)
        plan = self.plan
        # 通过模块属性调用，便于测试打桩 `app.io.fast_write.save_dxf`。
        return fast_write.save_dxf(
            self.source, dst,
            dirty=plan.dirty, patch=plan.patch, drop=plan.drop,
            append=plan.append, append_blocks=plan.append_blocks,
            append_records=plan.append_records,
            raw_transform=plan.raw_transform,
            out_layout=out_layout,
        )
