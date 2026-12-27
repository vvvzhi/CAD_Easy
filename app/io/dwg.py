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

批量（Phase 1）：
    ODA 的进程启动成本是单次转换里的大头（冷启动约 3s，热启动 0.4–0.5s，
    而一个文件本身的转换可能只要几十毫秒）。`convert_files()` 把一批文件
    放进同一个临时目录、**一次 ODA 调用**全部转完，启动成本只付一次；
    全部产物校验通过后才逐个原子替换目标，失败不覆盖任何已有文件。
    `dxf_to_dwg` / `dwg_to_dxf` 是它的单文件薄封装。

版本矩阵（Phase 2）：
    R12–R2018（ACAD12–ACAD2018）逐版本验证；ACAD9/ACAD10 在 ODA 27.10 上
    对现代 DXF 不产出、对 R12 输入挂起，已从 `DWG_VERSIONS` 移除（旧配置
    回退默认版本）。R12–R2004 没有 Unicode 字符串，含 CJK 时自动把暂存
    副本（绝不改源文件）的 `$DWGCODEPAGE` 设为 ANSI_936，中文无损。
    ODA 的 audit 参数默认 0（关）：200k 约省 25% 墙钟且产出语义一致；
    需要 ODA 侧校验时传 `audit=True`（CLI `--audit`）。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from .cancel import Cancelled, check_cancel

try:
    from time import monotonic as time_monotonic
except ImportError:                                  # pragma: no cover
    from time import time as time_monotonic

#: 目标 DWG 版本（R2018 = ACAD2018）
DWG_VERSION = "ACAD2018"
#: 支持的 DWG 版本名（ODA 的写法，按从旧到新排序）：R12–R2018。
#:
#: 不再列出 ACAD9/ACAD10：ODA File Converter 27.10 在本机对现代 DXF 输入
#: 直接无产出，对 R12 输入则挂起（见 docs/GEN_ARCH_2026-12.md 的版本矩阵）。
#: 项目承诺的版本范围本来就是 R12–R2018；旧配置里的 ACAD9/ACAD10 经
#: `normalize_version` 回退到默认版本。
DWG_VERSIONS = (
    "ACAD12", "ACAD13", "ACAD14",
    "ACAD2000", "ACAD2004", "ACAD2007", "ACAD2010",
    "ACAD2013", "ACAD2018",
)
#: 没有 Unicode 字符串的候选版本（pre-2007，AC1021 之前）：文字/图层名
#: 按 `$DWGCODEPAGE` 声明的代码页落盘，见 `_legacy_codepage_bytes`。
LEGACY_CODEPAGE_VERSIONS = frozenset(
    ("ACAD12", "ACAD13", "ACAD14", "ACAD2000", "ACAD2004"))


@dataclass(slots=True)
class ConvertStats:
    """一次 `convert_files` 调用的分阶段耗时与字节数（诊断/基准用）。

    批量转换时各阶段是整批的墙钟时间；`files` 是批内文件数。
    `convert_ms` 是 ODA 子进程本身，`prepare_ms` 含暂存目录与复制，
    `finalize_ms` 含产物校验与原子替换。
    """

    files: int = 0
    input_bytes: int = 0
    output_bytes: int = 0
    prepare_ms: float = 0.0
    convert_ms: float = 0.0
    finalize_ms: float = 0.0
    total_ms: float = 0.0

    def as_dict(self) -> dict:
        return {
            "files": self.files,
            "input_bytes": self.input_bytes,
            "output_bytes": self.output_bytes,
            "prepare_ms": round(self.prepare_ms, 2),
            "convert_ms": round(self.convert_ms, 2),
            "finalize_ms": round(self.finalize_ms, 2),
            "total_ms": round(self.total_ms, 2),
        }


def normalize_version(version: str | None) -> str:
    """把用户输入/配置值规范成 ODA 版本名。未知值回退到默认版本。"""
    v = (version or DWG_VERSION).strip().upper()
    aliases = {
        "R12": "ACAD12",
        "R13": "ACAD13",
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


def _require_converter() -> Path:
    exe = find_converter()
    if exe is None:
        raise DwgError(
            "未找到 ODA File Converter。请运行 tools/get_oda.py --install "
            "安装 DWG 引擎，或改用 DXF 文件。")
    return exe


def _run(exe: Path, in_dir: Path, out_dir: Path, out_type: str,
         timeout: float, cancel=None, version: str | None = None,
         audit: bool = False) -> None:
    """跑一次 ODA 转换。

    取消用轮询实现（不能 `subprocess.run`）：ODA 转换 200k 要数秒，
    期间必须能响应用户的中断。50ms 一轮，被取消时**杀掉子进程**再抛
    `Cancelled`——否则子进程会继续占用 CPU 直到自然结束。

    `audit`：ODA 的最后一个命令行参数（audit 每个产物）。对 200k 图纸
    开着它会让转换慢 ~25%（3.6s → 4.8s），实测产出与关闭时语义完全一致
    （200,100 实体读回逐列 0 误差、字节大小相同），所以默认关闭；需要
    ODA 侧校验时显式打开（CLI `--audit` / `ConverterBackend(audit=True)`）。
    """
    ver = normalize_version(version)
    args = [str(exe), str(in_dir), str(out_dir), ver, out_type, "0",
            "1" if audit else "0"]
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
        if cancel is not None:
            try:
                _check_cancel(cancel)
            except Cancelled:
                proc.kill()
                try:
                    proc.wait(timeout=5.0)  # 回收，避免僵尸进程
                except subprocess.TimeoutExpired:
                    pass
                raise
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


def _check_cancel(cancel) -> None:
    check_cancel(cancel)


#: UTF-8 里的 CJK 字符（U+3000–U+9FFF 含中文标点/假名/汉字）与全角形式
#: （U+FF00–U+FFEF 含全角标点）。é/ü 等拉丁字符是 2 字节（c3 xx），不匹配。
_CJK_UTF8 = re.compile(rb"(?:[\xe3-\xe9]|\xef)[\x80-\xbf]{2}")
_CODEPAGE_TAG = re.compile(rb"(\$DWGCODEPAGE\r?\n\s*3\r?\n)([^\r\n]*)")


def _legacy_codepage_bytes(src: Path, out_type: str, ver: str) -> bytes | None:
    """给 pre-2007 DWG 的暂存 DXF 准备带 `$DWGCODEPAGE=ANSI_936` 的字节。

    ═══ 为什么必须改这一个头变量 ═══
    R12–R2004 的 DWG 还没有 Unicode 字符串，文字/图层名按图纸声明的代码页
    （`$DWGCODEPAGE`）落盘。R2007+ 的 DXF 一律是 UTF-8，而模板里的
    `$DWGCODEPAGE` 是 ANSI_1252：ODA 把中文按 GBK 写进 DWG，读回时又按
    cp1252 解码 —— 实测 R12 的 TEXT 变成 "ÖÐÎÄ²âÊÔ"、R13–R2004 的图层名
    变成 "ÂÖÀª"。把**暂存副本**（绝不改源文件）的 `$DWGCODEPAGE` 改成
    ANSI_936 后，R12–R2018 全版本的中文 TEXT / MTEXT / 图层名都能无损往返。

    只在检测到 CJK 文本（UTF-8 三字节序列）时才改；纯西文图纸保留原代码页
    （é/ü 等仍按 cp1252）。返回改写后的完整字节；None 表示照原样暂存。
    """
    if (out_type != "DWG" or ver not in LEGACY_CODEPAGE_VERSIONS
            or src.suffix.lower() != ".dxf"):
        return None
    data = src.read_bytes()
    m = _CODEPAGE_TAG.search(data)
    if m is None or m.group(2).strip().upper() == b"ANSI_936":
        return None
    if not _CJK_UTF8.search(data):
        return None
    return data[:m.start(2)] + b"ANSI_936" + data[m.end(2):]


def convert_files(srcs: Iterable[str | Path], dsts: Sequence[str | Path], *,
                  output: str, version: str | None = None,
                  timeout: float = 300.0, cancel=None,
                  stats: ConvertStats | None = None,
                  audit: bool = False) -> list[Path]:
    """一次 ODA 调用转换一批同向文件（DXF→DWG 或 DWG→DXF），逐文件原子落盘。

    参数：
        srcs   源文件（DXF 或 DWG）；扩展名决定输入类型，`output` 决定输出。
        dsts   与 `srcs` 等长的目标路径（目录不存在会自动创建）。
        output `"DWG"` 或 `"DXF"`。
        stats  可选；写入本批的字节数与分阶段耗时（失败时也填已发生部分）。
        audit  是否让 ODA 对每个产物做 audit（默认关闭，见 `_run`）。

    语义：
        - 一批文件共用一次 ODA 调用（只付一次进程启动成本）。
        - 暂存文件名统一为 `c00000.<ext>`，避免不同目录同名冲突，也避开
          非 ASCII 文件名在转换器里的潜在问题。
        - **全部**产物存在且非空后才开始替换目标；任何一步失败都不会
          覆盖已有目标文件。替换本身是逐文件 tmp + `os.replace`。
        - 取消/超时：由 `_run` 杀掉子进程并抛出 `Cancelled` / `DwgError`。
    """
    out_type = (output or "").strip().upper()
    if out_type not in ("DWG", "DXF"):
        raise ValueError(f"不支持的输出类型：{output!r}（只能是 DWG / DXF）")
    src_list = [Path(s).resolve() for s in srcs]
    dst_list = [Path(d) for d in dsts]
    if len(src_list) != len(dst_list):
        raise ValueError("srcs 与 dsts 数量不一致")
    if not src_list:
        return []
    for s in src_list:
        if not s.is_file():
            raise DwgError(f"文件不存在：{s}")
    seen_dst = {os.path.normcase(str(d.resolve())) for d in dst_list}
    if len(seen_dst) != len(dst_list):
        raise ValueError("一批转换的目标路径不能重复")

    exe = _require_converter()
    st = stats if stats is not None else ConvertStats()
    st.files = len(src_list)
    t0 = time_monotonic()

    work = Path(tempfile.mkdtemp(prefix="cadeasy_conv_"))
    in_dir = work / "in"
    out_dir = work / "out"
    in_dir.mkdir()
    out_dir.mkdir()
    ver = normalize_version(version)
    try:
        # ---- 暂存 ----
        for i, s in enumerate(src_list):
            _check_cancel(cancel)
            stage = in_dir / f"c{i:05d}{s.suffix.lower()}"
            patched = _legacy_codepage_bytes(s, out_type, ver)
            if patched is not None:
                stage.write_bytes(patched)
            else:
                shutil.copy2(s, stage)
        st.input_bytes = sum(int(s.stat().st_size) for s in src_list)
        _check_cancel(cancel)
        st.prepare_ms = (time_monotonic() - t0) * 1000.0

        # ---- 转换（一次调用整批） ----
        t1 = time_monotonic()
        _run(exe, in_dir, out_dir, out_type, timeout, cancel=cancel,
             version=ver, audit=audit)
        st.convert_ms = (time_monotonic() - t1) * 1000.0
        _check_cancel(cancel)

        # ---- 校验全部产物（全部通过才开始替换目标） ----
        t2 = time_monotonic()
        ext = out_type.lower()
        produced: list[Path] = []
        for i, s in enumerate(src_list):
            p = out_dir / f"c{i:05d}.{ext}"
            if not p.is_file():
                if out_type == "DXF":
                    raise DwgError(
                        f"转换器没有产出 DXF（{s.name} 可能损坏或版本过旧）")
                raise DwgError(f"转换器没有产出 DWG（{s.name}）")
            if p.stat().st_size == 0:
                if out_type == "DWG":
                    raise DwgError(f"产出的 DWG 为空（{s.name}）")
                raise DwgError(f"转换器产出的 DXF 为空（{s.name}）")
            produced.append(p)
        st.output_bytes = sum(int(p.stat().st_size) for p in produced)

        # ---- 逐文件原子替换 ----
        for p, d in zip(produced, dst_list):
            _check_cancel(cancel)
            d.parent.mkdir(parents=True, exist_ok=True)
            tmp = d.with_name(d.name + ".tmp")
            shutil.move(str(p), tmp)
            tmp.replace(d)                    # 同卷 rename；失败不毁原文件
        st.finalize_ms = (time_monotonic() - t2) * 1000.0
        return dst_list
    finally:
        shutil.rmtree(work, ignore_errors=True)
        st.total_ms = (time_monotonic() - t0) * 1000.0


def dwg_to_dxf(src: str | Path, dst: str | Path | None = None,
               timeout: float = 300.0, cancel=None,
               stats: ConvertStats | None = None, audit: bool = False) -> Path:
    """把 DWG 转成 DXF（UTF-8）。

    `dst` 为空时写进系统临时目录（不污染源文件所在目录）；
    调用方负责在文档关闭时删除（见 `Document.close`）。
    """
    if dst is None:
        fd, tmp_name = tempfile.mkstemp(
            suffix=".dxf", prefix="cadeasy_conv_")
        os.close(fd)
        os.unlink(tmp_name)                   # 让替换直接落到该名字
        dst = Path(tmp_name)
    out = Path(dst)
    convert_files([src], [out], output="DXF", timeout=timeout, cancel=cancel,
                  stats=stats, audit=audit)
    return out


def dxf_to_dwg(src: str | Path, dst: str | Path, timeout: float = 300.0,
               cancel=None, version: str | None = None,
               stats: ConvertStats | None = None,
               audit: bool = False) -> Path:
    """把 DXF 转成 DWG（原子写入：先转临时目录，成功后逐个替换）。"""
    out = Path(dst)
    convert_files([src], [out], output="DWG", timeout=timeout, cancel=cancel,
                  version=version, stats=stats, audit=audit)
    return out


def dxf_many_to_dwg(srcs: Sequence[str | Path], dsts: Sequence[str | Path],
                    *, version: str | None = None, timeout: float = 300.0,
                    cancel=None, stats: ConvertStats | None = None,
                    audit: bool = False) -> list[Path]:
    """批量 DXF→DWG：一次 ODA 调用转换整批文件（见 `convert_files`）。"""
    return convert_files(srcs, dsts, output="DWG", version=version,
                         timeout=timeout, cancel=cancel, stats=stats,
                         audit=audit)


def dwg_many_to_dxf(srcs: Sequence[str | Path], dsts: Sequence[str | Path],
                    *, timeout: float = 300.0, cancel=None,
                    stats: ConvertStats | None = None,
                    audit: bool = False) -> list[Path]:
    """批量 DWG→DXF：一次 ODA 调用转换整批文件（见 `convert_files`）。"""
    return convert_files(srcs, dsts, output="DXF", timeout=timeout,
                         cancel=cancel, stats=stats, audit=audit)
