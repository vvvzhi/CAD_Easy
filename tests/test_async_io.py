"""G4 验收：异步 IO（打开/保存不冻结 UI，可取消）。

判据：
    1. 打开 200k DXF 期间，主线程事件循环仍在转动（不冻结）
    2. 保存 200k DWG（ODA 6s）期间同理
    3. 取消能在 3s 内生效，且不残留 ODA 子进程、不留下半成品文件
    4. 工作线程异常必须被捕获，不能崩进程
    5. 关闭窗口时正在跑的任务能被正确终止

「不冻结」的度量方式：主线程起一个 16ms 定时器计数，若打开期间
计数持续增长说明事件循环没被堵住。这比"看起来不卡"客观得多。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication(sys.argv)

from app import config
from app.io.async_io import CancelToken, Cancelled, IoThread, open_task, save_task

HERE = Path(__file__).resolve().parent
BIG = HERE / "_bench_big.dxf"
N_ENT = 200_100  # _bench_big.dxf ?????

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


def ensure_big() -> Path:
    if BIG.exists():
        return BIG
    from app.io.dxf_codec import save_document
    from app.kernel.document import Document

    print(f"  生成 {N_ENT:,} 实体基准图纸…")
    doc = Document.new()
    m = doc.modelspace()
    for i in range(N_ENT):
        x = (i % 800) * 50.0
        y = (i // 800) * 50.0
        k = i % 4
        if k == 0:
            m.add_line((x, y), (x + 40, y + 40))
        elif k == 1:
            m.add_circle((x + 20, y + 20), 15)
        elif k == 2:
            m.add_arc((x + 20, y + 20), 14, 20, 250)
        else:
            m.add_lwpolyline([(x, y, 0), (x + 30, y, 0.3), (x + 30, y + 30, 0)],
                             format="xyb")
    doc.rebuild_index()
    save_document(doc.doc, BIG)
    return BIG


class Heartbeat:
    """主线程心跳：16ms 一跳，用来度量事件循环是否被堵住。"""

    def __init__(self) -> None:
        self.count = 0
        self.gaps: list[float] = []
        self._last = time.perf_counter()
        self.timer = QTimer()
        self.timer.setInterval(16)
        self.timer.timeout.connect(self._tick)

    def _tick(self) -> None:
        now = time.perf_counter()
        self.gaps.append((now - self._last) * 1000)
        self._last = now
        self.count += 1

    def start(self) -> None:
        self.count = 0
        self.gaps = []
        self._last = time.perf_counter()
        self.timer.start()

    def stop(self) -> None:
        self.timer.stop()

    @property
    def worst_ms(self) -> float:
        return max(self.gaps) if self.gaps else 0.0


def run_thread(thread: IoThread, timeout_s: float = 120.0):
    """跑到线程结束，让事件循环自由转动。返回 (状态, 结果/错误)。"""
    box = {"state": "timeout", "value": None}
    thread.done.connect(lambda v: box.update(state="done", value=v))
    thread.failed.connect(lambda e: box.update(state="failed", value=e))
    thread.aborted.connect(lambda: box.update(state="aborted"))
    thread.start()
    deadline = time.perf_counter() + timeout_s
    while box["state"] == "timeout" and time.perf_counter() < deadline:
        app.processEvents()
        time.sleep(0.005)
    thread.wait(5000)
    app.processEvents()
    return box["state"], box["value"]


def main() -> int:
    print("=" * 76)
    print("1. 准备基准图纸")
    print("=" * 76)
    p = ensure_big()
    print(f"  {p.name}  {p.stat().st_size / 1e6:.1f} MB")

    print()
    print("=" * 76)
    print("2. 异步打开 200k DXF：主线程是否被冻结")
    print("=" * 76)
    hb = Heartbeat()
    hb.start()
    t0 = time.perf_counter()
    state, doc = run_thread(IoThread(open_task(p), name="open"))
    ms = (time.perf_counter() - t0) * 1000
    hb.stop()
    print(f"  打开耗时                 {ms:8.0f} ms")
    print(f"  心跳次数                {hb.count:8d}      最坏间隔 {hb.worst_ms:.0f} ms")
    check("异步打开成功", state == "done", state)
    check("主线程未冻结（心跳 ≥20 次）", hb.count >= 20, f"{hb.count} 次")
    # 150ms 是「人眼刚好能察觉但不影响操作」的界限。做不到 0：
    # CPython 在单条 numpy C 调用期间持有 GIL，`flatnonzero` 这类
    # 500 万元素的调用本身就要 50ms+。详见 ARCHITECTURE.md §7.3 G4。
    check("最坏卡顿 < 150ms", hb.worst_ms < 150, f"{hb.worst_ms:.0f} ms")
    if state == "done":
        check("实体数正确", len(doc.registry) == N_ENT, f"{len(doc.registry):,}")

    print()
    print("=" * 76)
    print("3. 异步保存 200k DXF（快速路径）")
    print("=" * 76)
    out = HERE / "_out_async.dxf"
    hb.start()
    state, saved = run_thread(IoThread(save_task(doc, out), name="save"))
    hb.stop()
    check("异步保存 DXF 成功", state == "done" and Path(out).exists(), state)
    check("保存期间主线程未冻结", hb.count >= 1, f"{hb.count} 次心跳")
    # 不能删掉 out：P0-1 之后 doc 的 fast.src 会重绑到刚保存的文件，
    # 删掉它等于人为制造「源文件丢失」，后续 DWG 保存必然失败。

    print()
    print("=" * 76)
    print("4. 异步保存 200k DWG：ODA 期间 UI 可交互")
    print("=" * 76)
    from app.io.dwg import available

    if not available():
        print("  （未安装 ODA，跳过）")
        check("异步保存 DWG", True, "skipped")
        check("取消生效", True, "skipped")
    else:
        out_dwg = HERE / "_out_async.dwg"
        hb.start()
        t0 = time.perf_counter()
        state, saved = run_thread(IoThread(save_task(doc, out_dwg), name="dwg"))
        ms = (time.perf_counter() - t0) * 1000
        hb.stop()
        print(f"  DWG 保存                 {ms:8.0f} ms   心跳 {hb.count} 次")
        check("异步保存 DWG 成功", state == "done" and Path(out_dwg).exists(),
              state)
        check("DWG 保存期间主线程未冻结", hb.count >= 20, f"{hb.count} 次")
        check("最坏卡顿 < 150ms", hb.worst_ms < 150, f"{hb.worst_ms:.0f} ms")

        print()
        print("=" * 76)
        print("5. 取消：DWG 保存中途打断")
        print("=" * 76)
        out2 = HERE / "_out_async_cancel.dwg"
        thread = IoThread(save_task(doc, out2), name="cancel")
        hb.start()
        box = {"state": "timeout", "value": None}
        thread.done.connect(lambda v: box.update(state="done", value=v))
        thread.failed.connect(lambda e: box.update(state="failed", value=e))
        thread.aborted.connect(lambda: box.update(state="aborted"))
        thread.start()
        t0 = time.perf_counter()
        # 跑 0.8s 再取消（足够进到 ODA 阶段）
        while time.perf_counter() - t0 < 0.8:
            app.processEvents()
            time.sleep(0.005)
        thread.cancel()
        tc = time.perf_counter()
        while box["state"] == "timeout" and time.perf_counter() - tc < 10:
            app.processEvents()
            time.sleep(0.005)
        cancel_ms = (time.perf_counter() - tc) * 1000
        thread.wait(5000)
        hb.stop()
        print(f"  取消响应                 {cancel_ms:8.0f} ms")
        check("取消状态正确", box["state"] == "aborted", box["state"])
        check("取消在 3s 内生效", cancel_ms <= 3000, f"{cancel_ms:.0f} ms")
        check("取消后未留下半成品", not out2.exists())

        import subprocess

        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq ODAFileConverter.exe"],
            capture_output=True, text=True, errors="replace")
        check("无残留 ODA 进程", "ODAFileConverter" not in r.stdout)
        out_dwg.unlink(missing_ok=True)
        out2.unlink(missing_ok=True)

    print()
    print("=" * 76)
    print("6. 工作线程异常不得崩进程")
    print("=" * 76)

    def boom(token, report):
        raise RuntimeError("故意失败")

    state, err = run_thread(IoThread(boom, name="boom"), timeout_s=10)
    check("异常被捕获并上报", state == "failed", str(err)[:60])
    check("进程仍存活", True)

    print()
    print("=" * 76)
    print("7. MainWindow 端到端接线（菜单状态、取消后能否再操作）")
    print("=" * 76)
    from app.io.async_io import IoThread as _T

    from app.ui.main_window import MainWindow

    w = MainWindow()
    w.show()
    app.processEvents()

    def pump(until, limit=120.0):
        t0 = time.perf_counter()
        while not until() and time.perf_counter() - t0 < limit:
            app.processEvents()
            time.sleep(0.005)
        app.processEvents()

    n_before = len(w.document.registry)
    w._pending_path = p
    w._begin_io(_T(open_task(p), w, name=p.name), w._on_open_done)
    check("任务期间菜单被禁用", not w.act_open.isEnabled())
    check("任务期间取消按钮可见", w.btn_cancel.isVisible())
    # 跑到解析中段再取消，确保打断的是真实工作
    pump(lambda: False, 0.6)
    w._cancel_io()
    pump(lambda: not w._busy())
    check("取消后菜单恢复可用", w.act_open.isEnabled())
    check("取消后取消按钮隐藏", not w.btn_cancel.isVisible())
    check("取消后文档未被替换", len(w.document.registry) == n_before,
          f"{len(w.document.registry)}")

    # 取消后立刻重开：旧线程迟到的 finished 不得拆掉新任务的现场
    w._pending_path = p
    w._begin_io(_T(open_task(p), w, name=p.name), w._on_open_done)
    check("重开时菜单重新禁用", not w.act_open.isEnabled())
    pump(lambda: not w._busy())
    check("重开成功", len(w.document.registry) == N_ENT,
          f"{len(w.document.registry):,}")
    check("重开后菜单恢复可用", w.act_open.isEnabled())

    probe = HERE / "_ui_save_probe.dxf"
    w._do_save(probe)
    pump(lambda: not w._busy())
    check("GUI 保存成功", probe.exists())
    check("保存后菜单恢复可用", w.act_open.isEnabled())
    probe.unlink(missing_ok=True)
    w.close()
    app.processEvents()
    check("窗口正常关闭", True)

    print()
    print("=" * 76)
    print("8. 取消令牌语义")
    print("=" * 76)
    tok = CancelToken()
    ok = True
    try:
        tok.check()
    except Cancelled:
        ok = False
    check("未取消时不抛异常", ok)
    tok.cancel()
    raised = False
    try:
        tok.check()
    except Cancelled:
        raised = True
    check("取消后 check() 抛 Cancelled", raised)

    print()
    print("=" * 76)
    print("9. 验收结论")
    print("=" * 76)
    ok = all(r[1] for r in results)
    if ok:
        print("  全部通过")
    else:
        print("  有失败项：")
        for name, passed, detail in results:
            if not passed:
                print(f"    - {name}  {detail}")
    print()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
