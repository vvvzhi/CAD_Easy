"""一键打包 CAD_Easy（PyInstaller onedir）。

用法：
    python tools/build.py             # 干净构建
    python tools/build.py --no-clean  # 增量构建（保留 build/）

产物：
    dist/CAD_Easy/CAD_Easy.exe
    dist/CAD_Easy/                    整个目录发给用户
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--no-clean', action='store_true',
                    help='保留 build/ 与旧 dist/（默认清理）')
    args = ap.parse_args()

    icon = ROOT / 'assets' / 'app.ico'
    if not icon.is_file():
        print(f'缺少图标 {icon}，先运行 python tools/make_icon.py')
        return 2

    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print('缺少 PyInstaller：python -m pip install pyinstaller')
        return 2

    if not args.no_clean:
        for d in (ROOT / 'build', ROOT / 'dist'):
            if d.exists():
                print(f'清理 {d}')
                shutil.rmtree(d)

    spec = ROOT / 'CAD_Easy.spec'
    cmd = [sys.executable, '-m', 'PyInstaller', '--noconfirm',
           '--distpath', str(ROOT / 'dist'),
           '--workpath', str(ROOT / 'build'), str(spec)]
    print(' '.join(cmd))
    t0 = time.perf_counter()
    env = dict(os.environ, PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
    r = subprocess.run(cmd, cwd=str(ROOT), env=env)
    dt = time.perf_counter() - t0
    if r.returncode != 0:
        print(f'打包失败（{dt:.1f}s，exit={r.returncode}）')
        return r.returncode

    exe = ROOT / 'dist' / 'CAD_Easy' / 'CAD_Easy.exe'
    if not exe.is_file():
        print(f'打包完成但找不到 {exe}')
        return 3
    mb = sum(f.stat().st_size for f in (ROOT / 'dist' / 'CAD_Easy').rglob('*')
             if f.is_file()) / 1e6
    print(f'完成（{dt:.1f}s）：{exe}（整包 {mb:.0f} MB）')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
