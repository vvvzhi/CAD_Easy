"""DXF 读写（UTF-8 强制）。

实测铁律（见 ARCHITECTURE.md §3.1）：
    encoding="cp936" 保存会把中文写成 \\udcb2\\udce2 之类的损坏码位；
    encoding="utf-8" 保存则完好，再转 DWG 也完好。
    因此本项目 DXF 一律 UTF-8，不提供 cp936 选项。
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Callable

import ezdxf
from ezdxf import recover


class DxfError(Exception):
    pass


def load_document(path: Path, progress: Callable[[float, str], None] | None = None) -> "ezdxf.document.Drawing":
    """读取 DXF 文件。优先正常解析，失败则用 recover 模式修复。"""
    if progress:
        progress(0.1, f"读取 {path.name}")
    p = str(path)
    try:
        doc = ezdxf.readfile(p)
    except IOError as e:
        raise DxfError(f"无法读取文件：{e}") from e
    except ezdxf.DXFStructureError:
        if progress:
            progress(0.4, "结构异常，尝试修复")
        try:
            doc, auditor = recover.readfile(p)
            if auditor.has_errors:
                if progress:
                    progress(0.6, f"已修复 {len(auditor.errors)} 处错误")
        except Exception as e:
            raise DxfError(f"文件损坏且无法修复：{e}") from e
    if progress:
        progress(1.0, "完成")
    return doc


def save_document(doc, path: Path, progress: Callable[[float, str], None] | None = None) -> None:
    """保存 DXF（强制 UTF-8，原子写入）。"""
    if progress:
        progress(0.1, f"写入 {path.name}")
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")

    # 保存前审计，尽早发现结构性错误
    try:
        auditor = doc.audit()
        if auditor.has_errors:
            if progress:
                progress(0.3, f"审计发现 {len(auditor.errors)} 处问题，已自动修复")
    except Exception as _exc:
        from .. import log

        log.warn(f"保存前审计失败（继续保存）：{_exc}")

    try:
        doc.saveas(str(tmp), encoding="utf-8")
    except TypeError:
        # 老版本 ezdxf 可能不接受 encoding
        doc.saveas(str(tmp))
    except Exception as e:
        tmp.unlink(missing_ok=True)
        raise DxfError(f"保存失败：{e}") from e

    if not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise DxfError("保存失败：输出文件为空")

    # 原子替换，避免写一半损坏原文件
    tmp.replace(path)
    if progress:
        progress(1.0, "完成")


def document_to_bytes(doc) -> bytes:
    """序列化为 DXF 字节流（用于传递给 ODA 转换器）。"""
    s = io.StringIO()
    doc.write(s)
    return s.getvalue().encode("utf-8")
