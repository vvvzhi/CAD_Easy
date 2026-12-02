"""注册/注销 Windows 文件关联（.dxf / .dwg → CAD_Easy）。

用法：
    python tools/associate.py            # 注册（用当前目录下的 dist 打包结果）
    python tools/associate.py --exe PATH # 指定 CAD_Easy.exe 路径
    python tools/associate.py --remove   # 注销

只写 HKCU，不需要管理员权限；卸载时把写入的键清干净。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

APP = "CAD_Easy"
VERB = "open"
EXTS = (".dxf", ".dwg")


def _exe_path() -> Path:
    root = Path(__file__).resolve().parent.parent
    exe = root / "dist" / "CAD_Easy" / "CAD_Easy.exe"
    if not exe.is_file():
        raise SystemExit(f"找不到 {exe}，先运行 python tools/build.py，或用 --exe 指定")
    return exe.resolve()


def _run(args: list[str]) -> None:
    subprocess.run(["reg", "add", *args], check=True,
                   stdout=subprocess.DEVNULL)


def register(exe: Path) -> None:
    if os.name != "nt":
        raise SystemExit("文件关联只支持 Windows")
    open_cmd = f'"{exe}" "%1"'
    for ext in EXTS:
        prog = f"{APP}{ext[1:]}file"
        # ProgID → 命令
        _run([f"HKCU\\Software\\Classes\\{prog}\\shell\\{VERB}\\command",
              "/ve", "/t", "REG_SZ", "/d", open_cmd, "/f"])
        _run([f"HKCU\\Software\\Classes\\{prog}", "/ve", "/t", "REG_SZ",
              "/d", f"{APP} 图纸", "/f"])
        # 扩展名 → ProgID
        _run([f"HKCU\\Software\\Classes\\{ext}", "/ve", "/t", "REG_SZ",
              "/d", prog, "/f"])
    # 让 Shell 立即刷新图标缓存
    try:
        subprocess.run(["ie4uinit.exe", "-show"], check=False)
    except OSError:
        pass
    print(f"已注册：{', '.join(EXTS)} → {exe}")


def unregister() -> None:
    if os.name != "nt":
        raise SystemExit("文件关联只支持 Windows")
    for ext in EXTS:
        prog = f"{APP}{ext[1:]}file"
        for key in (f"HKCU\\Software\\Classes\\{prog}",
                    f"HKCU\\Software\\Classes\\{ext}"):
            subprocess.run(["reg", "delete", key, "/f"], check=False,
                           stdout=subprocess.DEVNULL)
    print("已注销文件关联")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", type=Path, help="CAD_Easy.exe 完整路径")
    ap.add_argument("--remove", action="store_true", help="注销文件关联")
    args = ap.parse_args()
    if args.remove:
        unregister()
    else:
        register((args.exe.resolve() if args.exe else _exe_path()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
