# 高性能标准 DWG 生成：Phase 0 基准 + Phase 1 落地记录（2026-12）

> 目标：把「高性能生成标准 DWG」变成一个独立的生成能力，而不是编辑器保存按钮的最后一步。
> 结论先行：**DWG 生成的 97–99% 成本在 ODA 子进程里；单文件大图的免费路径上限就是 ODA 的转换时间。
> 真正的杠杆有两个：批量摊薄进程启动（已落地，100 个小文件 47.8s → 6.3s），以及 ODA Drawings SDK
> 持久 worker（Phase 2，需商业授权样机验证）。**

---

## 1. 现状成本结构（为什么优化方向必须是“换生成边界”）

DWG 写出链路（Phase 1 之后仍然如此，只是被封装进 `ConverterBackend`）：

```
场景快照 Scene（干净 DXF 或 增量写出计划）
   → 暂存 DXF（干净场景零拷贝；脏场景 fast_write.save_dxf 200k ≈ 40ms）
   → 一次 ODAFileConverter 调用（可整批）
   → 全部产物校验通过后逐个原子替换
```

- ODA File Converter 是**文件夹对文件夹**的命令行程序：一次调用可以转一整个目录，
  进程启动只付一次。
- 单文件大图的瓶颈是 ODA 内部的全量 DXF→DWG 转换；改 1 条线和改 20 万条线成本相同。
- 小文件的瓶颈是**每次调用的进程启动成本**：空模板/1 条实体也要 0.43–0.47s。

---

## 2. Phase 0：基准矩阵（`tools/bench_dwg.py`）

环境：Windows Server 2022（4 核）、Python 3.12.10、ODA File Converter 27.10.0、目标版本 ACAD2018。
复现：

```powershell
$env:PYTHONIOENCODING="utf-8"
python tools\bench_dwg.py --json bench.json --md bench.md
```

口径：
- 样例：0 = 随包空白模板；1/1k/10k/100k 用 ezdxf 按同一图案生成（line/circle/arc/bulge 多段线循环）；
  200k 复用 `tests/_bench_big.dxf`（200,100 实体，30.55MB）。
- “冷”= 本进程对 ODA 的首次调用（包含 ODA 进程冷启动与文件缓存冷；OS 刚启动后的首次调用
  在一次探针中实测 3.1s，属于同一量级的极端情况）；“热”= 之后重复调用的中位数。
- 耗时拆分为 prepare（暂存 + 拷贝）/ convert（ODA 子进程墙钟）/ finalize（校验 + 原子替换）。

### 2.1 单文件规模曲线（DXF→DWG，每个规模跑 3 次）

| 实体数 | 源 DXF | 冷态首跑总耗时 | 冷态 ODA | 热态中位总耗时 | 热态 ODA | 产物 DWG |
|---:|---:|---:|---:|---:|---:|---:|
| 0（空模板） | 0.02 MB | 2485 ms | 2454 ms | 432 ms | 422 ms | 0.01 MB |
| 1 | 0.07 MB | 521 ms | 500 ms | 432 ms | 422 ms | 0.01 MB |
| 1,000 | 0.21 MB | 466 ms | 437 ms | 466 ms | 469 ms | 0.03 MB |
| 10,000 | 1.57 MB | 725 ms | 688 ms | 738 ms | 718 ms | 0.21 MB |
| 100,000 | 15.34 MB | 3238 ms | 3172 ms | 2973 ms | 2945 ms | 1.92 MB |
| 200,000 | 30.55 MB | 5465 ms | 5360 ms | 6404 ms | 6242 ms | 3.81 MB |

读数：
1. **进程启动 ≈ 0.42–0.5s**：0 / 1 / 1k 实体的热态耗时几乎相同（432–466ms），几乎全部是 ODA 启动。
2. **200k 实体 ≈ 4.8–6.8s**（两次完整运行的热态：4.75s / 4.93s / 5.97s / 6.84s；虚拟机波动明显）：
   ODA 占 >97%，DXF 暂存（prepare）仅 16–94ms。Python 侧没有任何可优化空间能改变这个数字。
3. 产物大小：200k 实体 DWG 仅 3.81MB（DXF 30.55MB），ODA 压缩率高。

### 2.2 批量摊薄曲线（每文件 1,000 实体，中位数）

| 文件数 | 方式 | ODA 调用 | 总耗时 | 每文件 | 吞吐 | 相对逐个 |
|---:|---|---:|---:|---:|---:|---:|
| 1 | 逐个调用 separate | 1 | 522 ms | 522 ms | 1.9 文件/s | 1.0× |
| 1 | 一次目录 directory | 1 | 529 ms | 529 ms | 1.9 文件/s | 1.0× |
| 1 | pool2 / pool4 | 1 | 509 / 476 ms | 509 / 476 ms | 2.0 / 2.1 文件/s | 1.0× |
| 10 | separate | 10 | 4918 ms | 492 ms | 2.0 文件/s | 1.0× |
| 10 | **directory** | **1** | **1189 ms** | **119 ms** | **8.4 文件/s** | **4.1×** |
| 10 | pool2 | 2 | 1171 ms | 117 ms | 8.5 文件/s | 4.2× |
| 10 | pool4 | 4 | 1402 ms | 140 ms | 7.1 文件/s | 3.5× |
| 100 | separate | 100 | 47835 ms | 478 ms | 2.1 文件/s | 1.0× |
| 100 | **directory** | **1** | **8066 ms** | **81 ms** | **12.4 文件/s** | **5.9×** |
| 100 | **pool2** | **2** | **6267 ms** | **63 ms** | **16.0 文件/s** | **7.6×** |
| 100 | pool4 | 4 | 12317 ms | 123 ms | 8.1 文件/s | 3.9× |

读数：
1. **批量是免费路径的最大杠杆**：100 个小文件从 47.8s 降到 6.3–8.1s。
2. **并发不是越多越好**：这台 4 核机上 `pool4` 明显退化（ODA 多实例互相争抢；10 文件 1402ms、
   100 文件 12.3s，都不如 pool2 / directory）。默认 `workers=1`；批量小文件建议 `workers=2`；
   不要超过 2–3。
3. 1 个文件时 directory 与 separate 无差别（都只起 1 次 ODA）。

### 2.3 决策线（Phase 0 产出）

| 场景 | 免费路径实测 | 结论 |
|---|---|---|
| 单文件 200k DXF→DWG | 4.8–6.8s，ODA 占 ≥97% | 免费路径上限 ≈ ODA 全量转换；要亚秒/1–2s 必须上 SDK 持久 worker |
| 单文件 ≤1k | ~0.43–0.5s | 几乎全是启动成本，无可优化空间 |
| 批量 ≤100 个小文件 | 47.8s → 6.3–8.1s（4–7.6×） | **一次目录调用 / 2 worker 即可，已落地** |
| ODA Drawings SDK | **未评估**：需商业授权 + 本地安装 | Phase 2 的准入门槛；没有样机数据不做承诺 |

> ODA SDK 样机检查清单（Phase 2 开工前）：200k 实体直接建库→写 DWG 耗时；改 1 条实体后整库再写耗时；
> 1 万个小文件批量吞吐；常驻 worker 的内存与崩溃恢复；许可证对 worker 数 / 分发方式的限制。
> 只有实测证明单文件进入 1–2s 区间且条款允许，才值得引入 C++ worker。

---

## 3. Phase 1 架构（已落地）

```
输入：DXF 文件 / 编辑中的 Document / 批量目录
        │
        ▼
   Scene（app/gen/scene.py）
     ├─ Scene.from_dxf(path)        干净场景：零解析；转换时源 DXF 直接进 ODA 暂存
     └─ Scene.from_document(doc)   文档快照：复用 Document 的增量写出计划
                                    （dirty/drop/patch/append/raw_transform）
                                    → 不触发 ensure_ezdxf，200k 约 40ms
        │  write_dxf(dst, out_layout=...) / is_clean / fingerprint()
        ▼
   DwgBackend 协议（app/gen/backend.py）
     write(scene, dst) / write_many(scenes, dsts)
     BackendCapabilities(name, batch, incremental, commercial, dwg_versions)
        │
        ├─ ConverterBackend（app/gen/converter.py，当前唯一实现）
        │    干净场景：源 DXF 直接交给 convert_files
        │    脏场景：  先写暂存 DXF，再交给 convert_files
        │    一批场景 → 一次 ODA 目录调用 → 校验全部产物 → 逐个原子替换
        │    capabilities: batch=True, incremental=False, commercial=False
        │
        └─ OdaSdkBackend（Phase 2，预留）：常驻 worker、持久会话、增量 apply
        │
        ▼
   GenerationOrchestrator（app/gen/orchestrator.py）
     按目标版本分组 → 按 batch_size 切块 → 可选并发（workers 线程）
     批内失败隔离（一批失败时逐个重试，只把坏文件标失败）
     结果按输入顺序返回；目标冲突（大小写不敏感）直接拒绝；预取消立即生效
        │
        ├─ Document.save(path.dwg)：GUI 保存（IoThread 异步 + 取消）走同一个后端
        └─ python -m app.gen（app/gen/cli.py）：无头批量 CLI
```

### 3.1 关键设计决定

1. **Scene 是唯一的生成输入，但不是新发明一套几何模型。**
   它包装已有的 `FastEntities` / `DxfSource` / `fast_write.save_dxf`：
   干净 DXF 场景无需解析；文档场景复用最小增量写出。现有 200k 保存链路（38ms 写字节、
   P-1 布局推导与状态闭环）原样保留，`Document.save()` 的快照写出与重构前**逐字节一致**。
2. **后端能力不撒谎。** `ConverterBackend` 明确声明 `incremental=False`：每次 `write_many`
   都是全量转换，没有持久会话。SDK 后端的“增量”也只定义为“内存库增量 apply + 整库写出”，
   不是 DWG 字节级补丁。
3. **批量是一等能力。** `write_many` 一次 ODA 调用转整批；`WriteResult` 回报
   `paths / elapsed_ms / oda_calls / input_bytes / output_bytes / stats`。`oda_calls` 让
   CLI 与基准能直接观察进程启动成本是否被摊薄。
4. **失败不毁已有文件。** `convert_files` 先把整批产物全部校验（存在、非空），全部通过后
   才对每个目标做 `tmp → replace` 原子替换。转换器静默失败（不产出文件）或产出空文件都会
   抛 `DwgError`，此时任何已有目标都不被触碰。
5. **批内失败隔离。** 一整批失败时，编排器自动逐个重试（`isolate_failures=True`），
   把坏文件单独标失败，其余文件照常生成；`--no-isolate` 可关闭。
6. **取消不依赖 Qt。** 新增 `app/io/cancel.py`（纯 Python `Cancelled`/`CancelToken`），
   `async_io` 重新导出旧名字；ODA 转换被取消时杀掉子进程。`import app.gen` 不导入 PySide6
   与 ezdxf（测试有专项断言）。
7. **`Document.save(DWG)` 走同一后端。** 快速路径与完整路径的 DWG 写出都调用
   `ConverterBackend`；`dxf_to_dwg` / `dwg_to_dxf` 退化为 `convert_files` 的单文件薄封装，
   旧调用方与测试不受影响。
8. **`ConvertStats` 分阶段计时。** `prepare_ms / convert_ms / finalize_ms / total_ms`
   直接进 `WriteResult.stats`，Phase 0 与后续回归可以持续监控成本结构。

### 3.2 新增/修改文件

| 文件 | 内容 |
|---|---|
| `app/io/dwg.py` | `ConvertStats`、`convert_files`（批量目录 + 原子替换）、`dxf_many_to_dwg` / `dwg_many_to_dxf`；单文件函数改为薄封装 |
| `app/io/cancel.py` | 纯 Python 取消原语；`async_io` 重新导出 |
| `app/gen/scene.py` | `Scene`、`WritePlan`；`from_dxf` / `from_document` / `write_dxf` / `is_clean` / `fingerprint` |
| `app/gen/backend.py` | `DwgBackend` 协议、`BackendCapabilities`、`WriteResult` |
| `app/gen/converter.py` | `ConverterBackend`（ODA File Converter 实现） |
| `app/gen/orchestrator.py` | `GenerationOrchestrator`、`GenJob`、`JobOutcome` |
| `app/gen/cli.py`、`__main__.py` | 无头批量 CLI：`python -m app.gen ...` |
| `app/kernel/document.py` | 新增 `scene_snapshot()`；快速保存路径消费 Scene；DWG 写出统一走 `ConverterBackend` |
| `tools/bench_dwg.py` | Phase 0 基准脚本（matrix + batch，输出 JSON / Markdown） |
| `tests/test_gen_backend.py` | Phase 1 验收 63 项断言（含真实 ODA 批量、失败原子性、CLI、DWG 往返） |

### 3.3 使用方式

```powershell
# 无头批量生成（默认 R2018；每批 32 个文件、单 worker）
python -m app.gen drawings\ -o dwg_out\ --quiet
python -m app.gen drawings\ -r -o dwg_out\ --workers 2 --batch-size 64 --json report.json
python -m app.gen a.dxf b.dxf -o out\ --version R2013 --skip-existing

# 程序化调用
from app.gen import Scene, ConverterBackend, GenerationOrchestrator, GenJob
backend = ConverterBackend()
res = backend.write(Scene.from_dxf("a.dxf"), "a.dwg")          # 单文件
result = backend.write_many([Scene.from_dxf(p) for p in srcs], dsts, cancel=token)
orch = GenerationOrchestrator(backend, workers=2, batch_size=64)
outcomes = orch.run([GenJob(Scene.from_dxf(p), Path("out") / (p.stem + ".dwg")) for p in srcs])

# 文档快照（不触发 ensure_ezdxf）
scene = doc.scene_snapshot()        # 不可增量时返回 None
backend.write(scene, "edited.dwg")
```

CLI 退出码：`0` 全部成功（含跳过）；`1` 有失败文件；`2` 参数/输入/环境错误；`130` 被 Ctrl+C 取消。
同名 DXF 映射到同一输出文件名会直接报冲突（退出码 2），不会静默互相覆盖。

---

## 4. 验证

| 测试 | 结果 |
|---|---|
| `tests/test_gen_backend.py`（新增，63 项） | 63/63：无 Qt 导入、Scene 字节一致、脏场景经后端落 DWG、批量 1 次 ODA 且墙钟快于逐个调用、失败不覆盖原目标、批内隔离、预取消、多 worker、CLI 全路径、`Document.save(DWG)` 状态闭环 |
| `tests/test_golden_save.py` | 94/94：15 条保存路径逐字段零变动（Scene 重构对保存字节无影响） |
| `tests/test_save_consistency.py` | 21/21（含 save_dxf 打桩回退护栏） |
| `tests/test_save_fast.py` | 全部通过：P9 保存 200k DWG 5257ms（≤10s）、未触发 ezdxf、往返实体数 200,100 一致；安全回退与新增实体落盘各节全绿 |
| `tests/test_delete_save.py`、`test_dwg_roundtrip.py`、`test_async_io.py`、`test_new_document.py`、`test_m0_smoke.py` | 全部通过 |

---

## 5. Phase 2（未开始，准入条件是 Phase 0 的 SDK 样机）

1. **ODA Drawings SDK 样机**（C++，独立 worker 进程）：`OdaSdkBackend` 实现同一份
   `DwgBackend` 协议（`capabilities.incremental=True`），通过持久会话避免每文件进程启动与
   DXF 文本往返；先测再决定是否接入。与 Python 主进程用 C ABI / 本地 IPC 通信，隔离 ODA 崩溃。
2. **并发快照（COW）**：`Scene.from_document` 目前是「调用期内有效」的轻量视图；后台/并发
   生成需要冻结列式数组与源字节的快照，避免与编辑线程竞争。
3. **结果缓存**：`Scene.fingerprint()` 已提供轻量键（路径 + 大小 + mtime + 修订号 + 变更摘要）；
   可按「指纹 → DWG」缓存模板化出图结果。
4. **版本能力矩阵与跨读器验证**：R12–R2018 逐版本、AutoCAD/TrueView/LibreDWG（只读）读回交叉校验；
   ODA audit 作为写出后置条件。

## 6. 明确不做

- 不手写 DWG 二进制、不做 DWG 字节级拼接/补丁；不把 LibreDWG 当生产写出后端。
- 不先重写 Rust：它不改变 ODA 转换占 97%+ 的成本。
- 不把 `Document.doc` / ezdxf 留在生成热路径。
- 不为了生成目标继续优化编辑器帧率/凸度指标；这是两套 KPI。
