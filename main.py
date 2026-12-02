"""CAD_Easy 启动入口。

用法：
    python main.py               打开空白图纸
    python main.py 图纸.dxf      直接打开文件
"""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

# 允许从任意工作目录启动
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _install_excepthook() -> None:
    """未捕获异常时：写日志转储 + 打印完整栈 + 弹窗，避免静默崩溃。

    ═══ 为什么先 `dump_ring()` 再弹窗 ═══
    弹窗是模态的，用户看到它时进程就卡在那里等点击 —— 如果此时才去
    写文件，用户直接关掉窗口（或点「确定」后进程被强杀）就可能什么都没
    落盘。先把环形缓冲刷进日志，崩溃现场就保住了；弹窗只是给人看的。
    """

    def hook(exc_type, exc, tb):
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        try:
            from app import log as _log

            _log.dump_ring(f"{exc_type.__name__}: {exc}")
        except Exception:
            pass
        sys.stderr.write(text)
        try:
            from PySide6.QtWidgets import QApplication, QMessageBox

            if QApplication.instance() is not None:
                QMessageBox.critical(None, "程序错误",
                                     f"{exc_type.__name__}: {exc}\n\n"
                                     f"{text[-1500:]}")
        except Exception:
            pass

    sys.excepthook = hook


def main() -> int:
    # ═══ stdout 必须先改成「不可编码就替换」 ═══
    # Windows 控制台默认 GBK；本项目的路径、用户文本、`%%` 控制码都会
    # 撞上 `UnicodeEncodeError`，表现为「打开某张图就崩」而栈里只有 print。
    from app import log

    log.stdout_safe()
    _install_excepthook()
    log.info(f"启动 {sys.version.split()[0]} pid={os.getpid()}")

    from PySide6.QtCore import Qt
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import QApplication

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setApplicationName("CAD_Easy")
    app.setOrganizationName("CAD_Easy")
    app.setFont(QFont("Microsoft YaHei UI", 9))

    from app.ui.main_window import MainWindow

    win = MainWindow()
    win.show()

    # 命令行传入文件则直接打开
    if len(sys.argv) > 1:
        target = Path(sys.argv[1])
        if target.exists():
            try:
                from app.kernel.document import Document

                win.document = Document.open_fast(target)
                win.canvas.set_document(win.document)
                win.canvas.prepare()
                win.setWindowTitle(f"{target.name} - CAD_Easy")
            except Exception as e:
                print(f"打开失败: {e}", file=sys.stderr)

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
