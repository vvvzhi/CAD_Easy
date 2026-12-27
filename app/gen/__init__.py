"""无头 DWG 生成内核（Phase 1）。

分层：
    scene.Scene             场景快照（DXF 路径 + 增量写出计划）
    backend.DwgBackend     生成后端协议（write / write_many）
    converter.ConverterBackend  ODA File Converter 实现（免费、批量）
    orchestrator.GenerationOrchestrator  分批、并发、失败隔离、结果汇总

入口：
    python -m app.gen <DXF...> -o <OUT_DIR> [--workers N] [--batch-size N]
"""

from .backend import BackendCapabilities, DwgBackend, WriteResult
from .converter import ConverterBackend
from .orchestrator import GenerationOrchestrator, GenJob, JobOutcome
from .scene import Scene, WritePlan

__all__ = [
    "BackendCapabilities",
    "ConverterBackend",
    "DwgBackend",
    "GenJob",
    "GenerationOrchestrator",
    "JobOutcome",
    "Scene",
    "WritePlan",
    "WriteResult",
]
