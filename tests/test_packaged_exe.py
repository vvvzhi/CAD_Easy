"""M5 冻结版冒烟：启动 dist/CAD_Easy/CAD_Easy.exe 打开图纸，不得崩溃。

前置：先跑 `python tools/build.py`。没有产物时跳过（返回 0），
这样静态资源测试 test_packaging.py 可以独立跑。
日志里出现「崩溃转储」即判失败 —— 窗口进程存活不代表正常，
`main.py` 的 excepthook 会弹模态框等用户点击，进程照样在。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding='utf-8')
ROOT = Path(__file__).resolve().parent.parent
EXE = ROOT / 'dist' / 'CAD_Easy' / 'CAD_Easy.exe'
SRC = ROOT / 'tests' / '_probe_layer_probe.dxf'


def main() -> int:
    print("=" * 76)
    print("M5：冻结版 exe 冒烟")
    print("=" * 76)
    if not EXE.is_file() or not SRC.is_file():
        print("  跳过：先运行 python tools/build.py 生成 exe")
        return 0

    base = os.environ.get('LOCALAPPDATA') or os.environ.get('APPDATA')
    log = (Path(base) / 'CAD_Easy' / 'cadeasy.log' if base
           else Path.home() / '.cadeasy' / 'cadeasy.log')
    before = log.stat().st_size if log.is_file() else 0

    p = subprocess.Popen([str(EXE), str(SRC)], cwd=str(EXE.parent))
    try:
        time.sleep(6)
        alive = p.poll() is None
        tail = ''
        after = log.stat().st_size if log.is_file() else 0
        if after > before:
            with log.open('rb') as f:
                f.seek(before)
                tail = f.read().decode('utf-8', 'replace')
        crashed = '崩溃转储' in tail
        started = '启动' in tail
        print(f"  进程存活 {alive}，日志新增 {after - before} 字节")
        print(f"  启动记录 {started}，崩溃转储 {crashed}")
        ok = alive and started and not crashed
    finally:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
    print(f"  {'[OK  ]' if ok else '[FAIL]'} 冻结版启动无异常")
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
