"""DWG ↔ DXF 转换（ODA File Converter 子进程）。

设计要点（ARCHITECTURE.md §5.7）：
    打开 .dwg：磁盘 → ODA 转换 → 临时 .dxf(UTF-8) → 快速解析
    保存 .dwg：内核 → 临时 .dxf(UTF-8) → ODA 转换 → 原子改名

ODA 转换器是 GUI 程序但支持命令行无人值守，参数是「文件夹对文件夹」：
    ODAFileConverter.exe <inDir> <outDir> <version> <type> <recurse> <audit> [filter]

注意：
    - 输入输出都是目录，因此每次都建临时目录、只放一个文件
    - 必须等待进程结束并检查输出文件是否真的产生（它会静默失败）
    - 转换耗时随文件大小线性增长（50MB ≈ 10–60s），**不可在主线程调用**
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

try:
    from time import monotonic as time_monotonic
except ImportError:                                  # pragma: no cover
    from time import time as time_monotonic

#: 目标 DWG 版本（R2018 = ACAD2018）
DWG_VERSION = "ACAD2018"
#: 支持的 DWG 版本名（ODA 的写法，按从旧到新排序）
DWG_VERSIONS = (
    "ACAD9", "ACAD10", "ACAD12", "ACAD13", "ACAD14",
    "ACAD2000", "ACAD2004", "ACAD2007", "ACAD2010",
    "ACAD2013", "ACAD2018",
)


def normalize_version(version: str | None) -> str:
    """把用户输入/配置值规范成 ODA 版本名。未知值回退到默认版本。"""
    v = (version or DWG_VERSION).strip().upper()
    aliases = {
        "R12": "ACAD12",
        "R14": "ACAD14",
        "R2000": "ACAD2000",
        "R2004": "ACAD2004",
        "R2007": "ACAD2007",
        "R2010": "ACAD2010",
        "R2013": "ACAD2013",
        "R2018": "ACAD2018",
    }
    v = aliases.get(v, v)
    return v if v in DWG_VERSIONS else DWG_VERSION


class DwgError(Exception):
    pass


def find_converter() -> Path | None:
    """按序探测 ODA File Converter 可执行文件。"""
    env = os.environ.get("ODA_FILE_CONVERTER")
    if env and Path(env).is_file():
        return Path(env)

    # 1) ezdxf 的 odafc 配置（用户可能已在 ezdxf 里设置过）
    try:
        from ezdxf.addons import odafc

        p = odafc.win_exec_path
        if p and Path(p).is_file():
            return Path(p)
    except Exception as _exc:
        from .. import log

        log.debug(f"ezdxf odafc 未配置：{_exc}")

    # 2) 注册表（仅 Windows）
    if os.name == "nt":
        try:
            import winreg

            for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                for sub in (r"SOFTWARE\ODA\ODAFileConverter",
                            r"SOFTWARE\WOW6432Node\ODA\ODAFileConverter"):
                    try:
                        with winreg.OpenKey(root, sub) as k:
                            for name in ("ExePath", "InstallPath", ""):
                                try:
                                    val, _ = winreg.QueryValueEx(k, name)
                                except OSError:
                                    continue
                                p = Path(val)
                                if p.is_dir():
                                    p = p / "ODAFileConverter.exe"
                                if p.is_file():
                                    return p
                    except OSError:
                        continue
        except Exception:
            pass

    # 3) 默认安装目录（版本号不固定，取最高版本）
    if os.name == "nt":
        base = Path(r"C:\Program Files\ODA")
        if base.is_dir():
            cands = sorted(base.glob("ODAFileConverter*/ODAFileConverter.exe"),
                           reverse=True)
            if cands:
                return cands[0]

    # 4) PATH
    exe = shutil.which("ODAFileConverter")
    return Path(exe) if exe else None


def available() -> bool:
    return find_converter() is not None


def _run(exe: Path, in_dir: Path, out_dir: Path, out_type: str,
         timeout: float, cancel=None, version: str | None = None) -> None:
    """跑一次 ODA 转换。

    取消用轮询实现（不能 `subprocess.run`）：ODA 转换 200k 要 6s，
    期间必须能响应用户的中断。50ms 一轮，被取消时**杀掉子进程**再抛
    `Cancelled`——否则子进程会继续占用 CPU 直到自然结束。
    """
    ver = normalize_version(version)
    args = [str(exe), str(in_dir), str(out_dir), ver, out_type, "0", "1"]
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=flags,
        )
    except OSError as e:
        raise DwgError(f"无法启动转换器：{e}") from e

    deadline = time_monotonic() + timeout
    while True:
        try:
            code = proc.wait(timeout=0.05)
            break
        except subprocess.TimeoutExpired:
            pass
        if cancel is not None and getattr(cancel, "cancelled", False):
            proc.kill()
            try:
                proc.wait(timeout=5.0)      # 回收，避免僵尸进程
            except subprocess.TimeoutExpired:
                pass
            from .async_io import Cancelled

            raise Cancelled()
        if time_monotonic() > deadline:
            proc.kill()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
            raise DwgError(f"转换超时（{timeout:.0f}s）")

    out, err = proc.communicate()
    if code != 0:
        msg = (err or out or b"").decode("utf-8", "replace")
        raise DwgError(f"转换失败（退出码 {code}）：{msg[:300]}")


def dwg_to_dxf(src: str | Path, dst: str | Path | None = None,
               timeout: float = 300.0, cancel=None) -> Path:
    """把 DWG 转成 DXF（UTF-8）。

    `dst` 为空时写进系统临时目录（不污染源文件所在目录）；
    调用方负责在文档关闭时删除（见 `Document.close`）。
    """
    src = Path(src).resolve()
    if not src.is_file():
        raise DwgError(f"文件不存在：{src}")
    exe = find_converter()
    if exe is None:
        raise DwgError(
            "未找到 ODA File Converter。请运行 tools/get_oda.py --install "
            "安装 DWG 引擎，或改用 DXF 文件。")

    out_dir = Path(tempfile.mkdtemp(prefix="cadeasy_dwg_"))
    in_dir = out_dir / "in"
    in_dir.mkdir()
    work = out_dir / "out"
    work.mkdir()
    try:
        # 转换器按扩展名过滤，必须保持原文件名
        shutil.copy2(src, in_dir / src.name)
        _run(exe, in_dir, work, "DXF", timeout, cancel=cancel)
        produced = list(work.glob("*.dxf")) + list(work.glob("*.DXF"))
        if not produced:
            raise DwgError("转换器没有产出 DXF（文件可能损坏或版本过旧）")
        if dst is None:
            fd, tmp_name = tempfile.mkstemp(
                suffix=".dxf", prefix="cadeasy_conv_")
            os.close(fd)
            os.unlink(tmp_name)               # 让 shutil.move 直接落到该名字
            dst = Path(tmp_name)
        dst = Path(dst)
        shutil.move(str(produced[0]), dst)
        return dst
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def dxf_to_dwg(src: str | Path, dst: str | Path, timeout: float = 300.0,
               cancel=None, version: str | None = None) -> Path:
    """把 DXF 转成 DWG（原子写入：先转临时目录，成功后替换）。"""
    src = Path(src).resolve()
    if not src.is_file():
        raise DwgError(f"文件不存在：{src}")
    exe = find_converter()
    if exe is None:
        raise DwgError(
            "未找到 ODA File Converter。请运行 tools/get_oda.py --install "
            "安装 DWG 引擎，或另存为 DXF。")

    dst = Path(dst)
    out_dir = Path(tempfile.mkdtemp(prefix="cadeasy_dxf_"))
    in_dir = out_dir / "in"
    in_dir.mkdir()
    work = out_dir / "out"
    work.mkdir()
    try:
        shutil.copy2(src, in_dir / src.name)
        _run(exe, in_dir, work, "DWG", timeout, cancel=cancel, version=version)
        produced = list(work.glob("*.dwg")) + list(work.glob("*.DWG"))
        if not produced:
            raise DwgError("转换器没有产出 DWG")
        if produced[0].stat().st_size == 0:
            raise DwgError("产出的 DWG 为空")
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + ".tmp")
        shutil.move(str(produced[0]), tmp)
        tmp.replace(dst)                      # 原子替换，失败不毁原文件
        return dst
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)
