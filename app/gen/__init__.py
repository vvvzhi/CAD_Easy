"""无头 DWG 生成内核（Phase 1 + Phase 2：COW 快照 / 结果缓存）。

分层：
    scene.Scene             场景快照（DXF 路径 + 冻结的增量写出计划）
    backend.DwgBackend     生成后端协议（write / write_many）
    converter.ConverterBackend  ODA File Converter 实现（免费、批量）
    cache.CachedBackend + cache.ResultCache  内容寻址结果缓存包装
    orchestrator.GenerationOrchestrator  分批、并发、失败隔离、结果汇总

入口：
    python -m app.gen <DXF...> -o <OUT_DIR> [--workers N] [--batch-size N]
                       [--cache] [--cache-dir DIR] [--audit] [--version R2018]
"""

from .backend import BackendCapabilities, DwgBackend, WriteResult
from .cache import CachedBackend, CacheStats, ResultCache, default_cache_dir
from .converter import ConverterBackend
from .orchestrator import GenerationOrchestrator, GenJob, JobOutcome
from .scene import Scene, WritePlan

__all__ = [
    "BackendCapabilities",
    "CacheStats",
    "CachedBackend",
    "ConverterBackend",
    "DwgBackend",
    "GenJob",
    "GenerationOrchestrator",
    "JobOutcome",
    "ResultCache",
    "Scene",
    "WritePlan",
    "WriteResult",
    "default_cache_dir",
]
