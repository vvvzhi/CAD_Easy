"""变异注入器：在**子进程**里破坏保存链路，验证 golden 抓得住。

═══ 为什么必须注入到子进程 ═══
`test_golden_save.py` 自己就是独立进程（`_regress.py` 也这么跑）。
在父进程 monkeypatch `save_dxf` 不会影响子进程——第一次写这个工具时
就踩了：两个变异都「漏了」，其实是变异根本没生效。

所以这里用 `python -c` 把「打补丁 + 跑测试」塞进同一个进程，
保证补丁在任何 app 模块被 import 之前装好。

每个变异代表一类真实事故：

  m_wrong_coord   写出的字节里坐标错 1.0
                  → 两个读器读同一份错字节会**一致同意**，
                    只有基准锁能抓。这条演示「双读器交叉不够」。

  m_drop_wrong    删除时 drop 掩码指向错误行
                  → 语义断言直接抓（目标还在、无辜者消失）。

  m_closed_flag   LWPOLYLINE 闭合标志丢失
                  → 几何语义变了，锁的 box 与 closed 字段都会变。

用法：
    python tools/_mutation_check.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")

# 在子进程里执行的引导脚本。`MUTANT` 由外部传入。
BOOT = r"""
import sys
sys.path.insert(0, r'{root}')
mutant = {mutant!r}

import numpy as np
import app.io.fast_write as W
_orig_save = W.save_dxf

if mutant == 'm_wrong_coord':
    def bad(src, dst, dirty=None, patch=None, **kw):
        def bad_patch(block, row):
            real = patch(block, row) if patch is not None else block
            # 找准 10 组码的数值行，整体 +1.0
            tags = real.split(b'\n')
            for i in range(0, len(tags) - 1):
                if tags[i].strip() == b'10':
                    try:
                        tags[i + 1] = ('%r' % (float(tags[i + 1]) + 1.0)).encode()
                    except ValueError:
                        pass
            return b'\n'.join(tags)
        return _orig_save(src, dst, dirty=dirty,
                          patch=(bad_patch if patch is not None else None), **kw)
    W.save_dxf = bad

elif mutant == 'm_drop_wrong':
    def bad(src, dst, dirty=None, patch=None, drop=None, **kw):
        if drop is not None and drop.any():
            drop = drop.copy()
            first = int(np.flatnonzero(drop)[0])
            if first + 1 < drop.size:
                drop[first] = False
                drop[first + 1] = True
        return _orig_save(src, dst, dirty=dirty, patch=patch,
                          drop=drop, **kw)
    W.save_dxf = bad

elif mutant == 'm_closed_flag':
    import ezdxf
    def bad(src, dst, **kw):
        r = _orig_save(src, dst, **kw)
        d = ezdxf.readfile(str(dst))
        hit = False
        for e in d.modelspace().query('LWPOLYLINE'):
            if e.closed:
                e.dxf.flags = int(e.dxf.get('flags', 1)) & ~1
                hit = True
        if hit:
            d.saveas(str(dst), encoding='utf-8')
        return r
    W.save_dxf = bad

import tests.test_golden_save as T
raise SystemExit(T.main())
"""


def run_golden(mutant: str | None = None) -> tuple[int, str]:
    py = sys.executable
    if mutant is None:
        r = subprocess.run([py, str(ROOT / "tests" / "test_golden_save.py")],
                           cwd=str(ROOT), env=ENV, capture_output=True)
    else:
        code = BOOT.format(root=str(ROOT), mutant=mutant)
        r = subprocess.run([py, "-c", code], cwd=str(ROOT), env=ENV,
                           capture_output=True)
    out = (r.stdout + r.stderr).decode("utf-8", "replace")
    return r.returncode, out


def fails_of(out: str) -> list[str]:
    return [ln.strip() for ln in out.splitlines() if "[FAIL]" in ln]


MUTANTS = [
    ("m_wrong_coord", "写出的字节里 X 坐标 +1.0",
     "只有基准锁能抓（两个读器读同一份错字节会一致同意）"),
    ("m_drop_wrong", "删除时 drop 掩码指向相邻行",
     "语义断言直接抓（目标还在 / 无辜者消失）"),
    ("m_closed_flag", "LWPOLYLINE 闭合标志丢失",
     "锁的 closed 字段与包围盒都变"),
]


def main() -> int:
    print("=" * 78)
    print("变异测试：确认 golden 抓得住真缺陷")
    print("=" * 78)

    code, out = run_golden()
    print(f"\n[基况] exit={code}  失败 {len(fails_of(out))} 项")
    if code != 0:
        print("  基准态就不干净，先修好再谈变异。")
        for ln in fails_of(out)[:8]:
            print(f"    {ln[:110]}")
        return 1

    missed = []
    for name, what, expect in MUTANTS:
        print()
        print("-" * 78)
        print(f"{name}  {what}")
        print(f"  预期：{expect}")
        print("-" * 78)
        code, out = run_golden(name)
        f = fails_of(out)
        print(f"  exit={code}  失败 {len(f)} 项")
        for ln in f[:5]:
            print(f"    {ln[:112]}")
        if code == 0:
            missed.append(name)
            print("  → 漏了 ✗")
        else:
            print("  → 已抓住 ✓")

    print()
    print("=" * 78)
    if missed:
        print(f"未被抓住：{missed}")
        return 1
    print("三个变异全部被抓住：golden 在这三类缺陷上都有效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
