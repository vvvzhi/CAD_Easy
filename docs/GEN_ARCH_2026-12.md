# 高性能标准 DWG 生成：Phase 0 基准 + Phase 1 / Phase 2（免费路径）落地记录（2026-12）

> 目标：把「高性能生成标准 DWG」变成一个独立的生成能力，而不是编辑器保存按钮的最后一步。
> 结论先行：**DWG 生成的 97–99% 成本在 ODA 子进程里；单文件大图的免费路径上限就是 ODA 的转换时间。
> 真正的杠杆有两个：批量摊薄进程启动（已落地，100 个小文件 47.8s → 6.3s），以及 ODA Drawings SDK
> 持久 worker（需商业授权样机验证，仍未评估）。** Phase 2 中不依赖商业授权的部分已全部落地并实测：
> COW 冻结快照（`freeze()`）、内容寻址结果缓存（CLI `--cache`）、R12–R2018 版本矩阵与中文无损、
> ODA audit 默认关闭（200k 实测约省 24%）。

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
| `app/gen/scene.py` | `Scene`、`WritePlan`；`from_dxf` / `from_document` / `freeze` / `write_dxf` / `is_clean` / `fingerprint`；Phase 2 COW 冻结 |
| `app/gen/backend.py` | `DwgBackend` 协议、`BackendCapabilities`、`WriteResult` |
| `app/gen/converter.py` | `ConverterBackend`（ODA File Converter 实现；`audit` 开关默认关） |
| `app/gen/cache.py` | Phase 2：`ResultCache`（内容寻址、原子落盘、校验/修剪）、`CachedBackend` |
| `app/gen/orchestrator.py` | `GenerationOrchestrator`、`GenJob`、`JobOutcome` |
| `app/gen/cli.py`、`__main__.py` | 无头批量 CLI：`python -m app.gen ...`（`--cache` / `--cache-dir` / `--audit`） |
| `app/kernel/document.py` | `scene_snapshot(freeze=False)`；`_make_patch` / `_layer_transform` 构造即冻结（COW）；快速保存路径消费 Scene；DWG 写出统一走 `ConverterBackend` |
| `app/io/dwg.py` | Phase 2：R12–R2018 版本表（移除 ACAD9/10）、旧版 `$DWGCODEPAGE` 暂存补丁、`audit` 默认关 |
| `tools/bench_dwg.py` | Phase 0 基准脚本（matrix + batch，输出 JSON / Markdown） |
| `tests/test_gen_backend.py` | Phase 1 验收 63 项断言（含真实 ODA 批量、失败原子性、CLI、DWG 往返） |
| `tests/test_gen_cow_cache.py` | Phase 2 验收 60 项：COW 冻结 / `freeze()` / 缓存语义（假后端）+ 真实 ODA CLI `--cache` |
| `tests/test_gen_versions.py` | Phase 2 验收 93 项：R12–R2018 逐版本魔数、读回、中文无损、旧版降级、代码页、audit |

### 3.3 使用方式

```powershell
# 无头批量生成（默认 R2018；每批 32 个文件、单 worker）
python -m app.gen drawings\ -o dwg_out\ --quiet
python -m app.gen drawings\ -r -o dwg_out\ --workers 2 --batch-size 64 --json report.json
python -m app.gen a.dxf b.dxf -o out\ --version R2013 --skip-existing
python -m app.gen drawings\ -o dwg_out\ --cache --cache-dir D:\cache\dwg --cache-max-entries 500
python -m app.gen drawings\ -o dwg_out\ --audit          # 让 ODA 侧 audit（默认关，200k 约慢 24%）

# 程序化调用
from app.gen import Scene, ConverterBackend, GenerationOrchestrator, GenJob
backend = ConverterBackend(audit=False)
res = backend.write(Scene.from_dxf("a.dxf"), "a.dwg")          # 单文件
result = backend.write_many([Scene.from_dxf(p) for p in srcs], dsts, cancel=token)
orch = GenerationOrchestrator(backend, workers=2, batch_size=64)
outcomes = orch.run([GenJob(Scene.from_dxf(p), Path("out") / (p.stem + ".dwg")) for p in srcs])

# 文档快照（COW 冻结，不触发 ensure_ezdxf）
scene = doc.scene_snapshot()        # 不可增量时返回 None；之后继续编辑不影响快照
frozen = doc.scene_snapshot(freeze=True)   # 物化为独立临时 DXF，可交后台线程
backend.write(frozen, "edited.dwg")
frozen.close()                      # 或 with doc.scene_snapshot(freeze=True) as frozen:

# 结果缓存（库调用方显式包装；CLI 用 --cache）
from app.gen import CachedBackend, ResultCache
cached = CachedBackend(ConverterBackend(), ResultCache("D:\\cache\\dwg"))
cached.write(scene, "edited.dwg")   # 第二次同内容/同版本 → 命中，0 次 ODA
```

CLI 退出码：`0` 全部成功（含跳过）；`1` 有失败文件；`2` 参数/输入/环境错误；`130` 被 Ctrl+C 取消。
同名 DXF 映射到同一输出文件名会直接报冲突（退出码 2），不会静默互相覆盖。
`--cache-dir` 隐含 `--cache`；`--cache` 默认关闭（不写用户缓存目录）；JSON 报告新增
`cache_enabled / cache_dir / cache_stats / audit / inner_backend` 字段。

---

## 4. 验证

| 测试 | 结果 |
|---|---|
| `tests/test_gen_backend.py`（63 项） | 63/63：无 Qt 导入、Scene 字节一致、脏场景经后端落 DWG、批量 1 次 ODA 且墙钟快于逐个调用、失败不覆盖原目标、批内隔离、预取消、多 worker、CLI 全路径、`Document.save(DWG)` 状态闭环 |
| `tests/test_gen_cow_cache.py`（Phase 2，60 项） | 60/60：COW 快照后编辑/撤销/改图层/保存/再保存字节不变；`freeze()` 脱离 Document 与源文件；缓存命中/版本隔离/内容变化失效/损坏修复/混合批/写失败降级/取消/修剪；真实 ODA CLI `--cache` 首跑 stores=2、二跑 hits=2 且 0 次 ODA、产物字节一致 |
| `tests/test_gen_versions.py`（Phase 2，93 项） | 93/93：R12–R2018 九档魔数正确、ODA 读回实体/中文 TEXT/中文图层名/bulge 多段线均无损；R12 MTEXT→INSERT+TEXT；源文件不被改写；西文 cp1252 保留；ACAD9/10 回退；`audit=True` 可用；本机仅 ODA 读回，LibreDWG/AutoCAD/TrueView 未安装如实标注 |
| `tests/test_golden_save.py` | 94/94：15 条保存路径逐字段零变动（Scene 重构对保存字节无影响） |
| `tests/test_save_consistency.py` | 21/21（含 save_dxf 打桩回退护栏） |
| `tests/test_save_fast.py` | 全部通过：P9 保存 200k DWG 3552ms（≤10s；Phase 2 audit 默认关闭后）、未触发 ezdxf、往返实体数 200,100 一致；安全回退与新增实体落盘各节全绿 |
| `tests/test_delete_save.py`、`test_dwg_roundtrip.py`、`test_async_io.py`、`test_new_document.py`、`test_m0_smoke.py` | 全部通过 |
| 全量 `python _regress.py`（Phase 2 后） | 48/48 个测试文件通过，总耗时 593.5s（含 `test_gen_cow_cache` 9.4s、`test_gen_versions` 12.5s、`test_gen_backend` 27.9s、`test_e2e_open` P1=5067ms） |

---

## 5. Phase 2（免费路径部分已完成；SDK 样机待商业授权）

### 5.1 COW 冻结快照（已落地）

原实现（Phase 1）里 `Scene.from_document` 是「调用期内有效」的轻量视图：`patch` 闭包在
写出时才读 `Document._pending_patch` 与 `F.xlat_* / baked_*`；`_layer_transform` 的
`snapshot` 持有文档正在用的可变 `LayerState`。快照后继续编辑、撤销、保存（`_bake_transforms`
会**就地**改写 `baked_*` 列）或改图层，都会改变快照写出的内容。

现在改为**构造即冻结（COW）**：

- `Document._make_patch()` 在构造时遍历 `_dirty_mask()`，把每个脏源条目的决策冻结成
  `(是否可仿射, 类型名, 组码值, dx, dy, ang, kk)`；`patch(k, block)` 只查表，不再读文档状态。
  有效变换量（当前累计 ∘ 已烘焙的逆）也在此时算好。
- `Document._layer_transform()` 对每个 `LayerState` 做 `dataclasses.replace` 副本，
  `new_layers` 同样复制；`current` 是不可变字符串。
- `WritePlan` 新增 `digest`（16 字节 blake2b）：对冻结的 patch 值、图层快照、drop 下标、
  append 字节/块/表记录、`append_parts` 求摘要；`change_summary()` 带 `-h<digest>`，
  同一修订号下的不同改动指纹也不同。
- `Scene.freeze(dst=None)` / `doc.scene_snapshot(freeze=True)`：把场景物化成独立临时
  DXF（干净场景 = 原子拷贝；脏场景 = `write_dxf` 一次），返回 `source/plan=None`、
  `is_clean=True`、`temporary=True` 的场景；`close()` 或 `with` 清理临时文件。供后台线程
  或脱离 `Document` 生命周期的异步生成使用。
- 仍按引用共享的大数组：`dirty/drop` 掩码与追加字节在构造时已求值，`DxfSource` 引用源
  文件；源文件被外部改写由 `DxfSource.check_fresh` 在写出时拦截（不会静默写错）。

实测（`tests/test_gen_cow_cache.py` 的 A–D 段）：快照之后再做移动/删除/画线/改图层/
新建图层/改属性/撤销/`doc.save`/再保存，快照输出与快照时刻逐字节一致；实时保存产物与
快照不同（测试有区分力）；`freeze()` 后删除原始源文件仍能写出。

### 5.2 内容寻址结果缓存（已落地）

`app/gen/cache.py`：

- **键**：`sha256(格式版本 | 内层后端名 | 规范化目标版本 | 扩展名 | 场景内容)`。
  - 干净场景：内容 = DXF 文件**字节**的 sha256（不是 path+mtime），同一内容不同路径命中同一键。
  - 文档快照（有增量改动）：内容 = 源文件字节 sha256 + `WritePlan.change_summary()`（含冻结摘要）。
    `R2018` 与默认版本规范化为同一键；`freeze()` 后是干净场景，键改为物化 DXF 字节哈希
    （与脏快照键算法不同，但产物内容相同；再次 freeze 同内容命中）。
- **存储**：`<root>/<key[:2]>/<key>.dwg` + `.json`（sha256/size/version/backend/时间）。
  写入先落同目录临时文件再 `os.replace`；元数据同样原子写。
- **命中校验**：每次命中先核对元数据、大小、`AC10` 文件头与 DWG 的 sha256；损坏/缺元数据
  则丢弃当未命中并重建。拷贝到目标先写目标目录临时文件、核对长度后原子替换；失败绝不在
  目标留坏文件。
- **`CachedBackend`**：实现同一 `DwgBackend` 协议。`write_many` 把命中项直接原子拷贝，未命中
  项**一次**交给内层后端（保持批量 ODA 调用），成功后入缓存；命中时 `oda_calls=0`。
  缓存写失败只降级并计 `errors`，不影响生成；预取消立即抛 `Cancelled` 且不产出目标。
  `write_many` 结果 stats 带 `cache`（hit/miss/partial）、`cache_hits/cache_misses/cache_store_ms`。
- **CLI**：`--cache`（默认关闭）、`--cache-dir DIR`（隐含启用；默认
  `%LOCALAPPDATA%\CAD_Easy\dwg_cache`，可用 `CADEASY_DWG_CACHE` 覆盖）、
  `--cache-max-entries N`（默认 0 不限，超出按最近使用时间修剪）。
- **线程/进程安全**：同进程 `put` 的替换+元数据写用锁串行；跨进程竞争最坏导致校验失败回退
  为未命中并重建，不会把不一致的字节交给目标。

实测：假后端 27 项语义断言全过（含损坏修复、混合批、写失败降级、取消、脏快照键区分）；
真实 ODA CLI 首跑 `hits=0 misses=2 stores=2`，二跑 `hits=2 misses=0 stores=0`、0 次 ODA、
产物与首跑逐字节一致。

### 5.3 版本能力矩阵（R12–R2018，实测）

样例：LINE（轮廓层）、CIRCLE、ARC、带 bulge 的闭合 LWPOLYLINE、中文 TEXT、中文 MTEXT、
中文图层 `轮廓`；经 `ConverterBackend` 生成后由 ODA 读回 DXF，再用 ezdxf（独立于快速
解析器）解析比对。全部版本：实体齐全、中文 TEXT/图层名无损、LWPOLYLINE bulge 0.5/-0.25
与闭合标志无损、源文件未被修改。

| 目标 | ODA 版本名 | 文件头 | 样例产物* | MTEXT | 关键事实 |
|---|---|---|---:|---|---|
| R12 | ACAD12 | AC1009 | 16.9 KB | **降级**：匿名块 `*X` INSERT + 2 个 TEXT（中文保留） | pre-Unicode；`DEFPOINTS` 大写；TEXT/图层名靠暂存副本 `$DWGCODEPAGE=ANSI_936` 无损 |
| R13 | ACAD13 | AC1012 | 37.7 KB | 保留 | pre-Unicode，同上代码页处理；图层名无损 |
| R14 | ACAD14 | AC1014 | 37.5 KB | 保留 | 同上 |
| R2000 | ACAD2000 | AC1015 | 112.4 KB | 保留 | 同上；西文重音（Café）保留 cp1252 也无损 |
| R2004 | ACAD2004 | AC1018 | 18.7 KB | 保留 | 同上 |
| R2007 | ACAD2007 | AC1021 | 31.8 KB | 保留 | Unicode 字符串，无需改代码页 |
| R2010 | ACAD2010 | AC1024 | 19.1 KB | 保留 | Unicode |
| R2013 | ACAD2013 | AC1027 | 15.6 KB | 保留 | Unicode |
| R2018 | ACAD2018 | AC1032 | 15.3 KB | 保留 | Unicode，默认目标 |

\* 样例产物大小为单次运行值（ODA 每次写出的字节含易变元数据，字节大小可能略有浮动）。

事实与取舍：

1. **R12–R2004 的中文编码**：这些 DWG 没有 Unicode 字符串，文字/图层名按 `$DWGCODEPAGE`
   落盘。R2007+ 的 DXF 一律 UTF-8 而模板头是 `ANSI_1252`：实测不改头变量时 R12 的 TEXT
   变 `ÖÐÎÄ²âÊÔ`、R13–R2004 的图层名变 `ÂÖÀª`。现在 `convert_files` 在目标为
   pre-2007 且源 DXF 含 CJK（UTF-8 三字节序列）时，**只改暂存副本**的
   `$DWGCODEPAGE=ANSI_936`；源文件字节不变；纯西文图纸（é/ü 等）不触发，仍按 cp1252 编码。
2. **R12 的 MTEXT 降级**：R12 没有 MTEXT 实体，ODA 把它拆成匿名块 INSERT + 若干 TEXT；
   文字内容（中文两行）保留但不再是单个 MTEXT 实体。生成 R12 前如需保留 MTEXT 语义，
   应在调用方先降级或改目标版本。
3. **R9/R10 已移出支持范围**：ODA File Converter 27.10 在本机对现代 DXF 目标 ACAD9/ACAD10
   直接无产出，对 R12 输入则挂起（20s 超时后杀掉；连续 7 个版本、3 种输入都复现）。
   项目承诺范围本来就是 R12–R2018，因此 `DWG_VERSIONS` 移除 `ACAD9/ACAD10`（9 档），
   `normalize_version("ACAD9")` 等旧配置回退默认 R2018，不再存在挂起路径。
4. **读回与跨读器**：本机仅 ODA File Converter 可读 DWG；LibreDWG（dwgread/dwg2dxf）、
   AutoCAD、DWG TrueView 均未安装，**未做这些读回器的交叉验证**，文档不伪造数据。
   ODA 读回后再经 ezdxf 解析，作为独立于快速解析器的第二读回路径。

### 5.4 ODA audit 开关基准（`audit=0/1`）

ODA 命令行最后一个参数是 audit（是否对产物做内部审计）。同一输入各跑 3 次（热态，
`ACAD2018`，本机同一时段）：

| 样例 | audit=1 三次 (ms) | audit=1 中位 | audit=0 三次 (ms) | audit=0 中位 | 降幅 | 产物大小 |
|---|---:|---:|---:|---:|---:|---:|
| 10,000 实体 | 749 / 650 / 625 | 650 ms | 650 / 540 / 567 | 567 ms | −12.8% | 205,915 B（相同） |
| 100,000 实体 | 2762 / 2731 / 2639 | 2731 ms | 2036 / 1980 / 2007 | 2007 ms | −26.5% | 1,916,241 B（相同） |
| 200,000 实体 | 4889 / 4759 / 4791 | 4791 ms | 3738 / 3662 / 3501 | 3662 ms | −23.6% | 3,811,883 B（相同） |

- 字节哈希在**同一 audit 设置下每次运行都不同**（ODA 写入易变元数据），因此不能用字节
  哈希判等价；改为经 ODA 读回后用快速解析器逐列比对 200,100 个实体：坐标/半径/角度最大
  差 0.0、NaN 位置一致、AABB 差 0.0、类型序列与文字字节序列完全一致。
- 取舍：`audit=0` 在 200k 上省约 24% 墙钟（~1.1s），产物语义与 `audit=1` 一致，且我们的
  流水线在转换后仍会校验文件存在/非空、测试里做读回验证；因此**默认 `audit=False`**。
  需要 ODA 侧审计（例如对不受信任的外部 DXF 做最后一道保险）时显式传
  `ConverterBackend(audit=True)` 或 CLI `--audit`。`WriteResult.stats["audit"]` 与 JSON
  报告记录实际取值。

### 5.5 其余结论与验证

- `test_gen_cow_cache.py`：60/60；`test_gen_versions.py`：93/93；`test_gen_backend.py`：63/63；
  `test_golden_save.py`：94/94；`test_save_consistency.py`：21/21；`test_save_fast.py`、
  `test_dwg_roundtrip.py`、`test_delete_save.py`、`test_async_io.py`、`test_new_document.py`、
  `test_m0_smoke.py` 通过；全量 `_regress.py` 48/48 个测试文件通过（593.5s）。
- 免费路径可继续做的微优化已基本榨干：批量摊薄启动（已落地）、audit 关闭（已落地）、
  结果缓存（已落地）、旧版代码页只改暂存副本（已落地，30MB 级老版本输入多一次整文件
  读，耗时 ~20ms，相对 ODA 转换可忽略）。

---

## 6. Phase 2 剩余：ODA Drawings SDK 样机（准入：商业授权 + 本地安装）

- 状态：**未评估（本机无 SDK 授权/安装，仅有 ODAFileConverter.exe）**。
- 目标形态：`OdaSdkBackend` 实现同一份 `DwgBackend` 协议（`capabilities.incremental=True`），
  C++ 独立 worker 进程 + 持久会话（`incremental=True`），避免每文件进程启动与 DXF 文本
  往返；与 Python 主进程用 C ABI / 本地 IPC 通信，隔离 ODA 崩溃。
- 样机检查清单：200k 实体直接建库→写 DWG 耗时；改 1 条实体后整库再写耗时；1 万个小文件
  批量吞吐；常驻 worker 内存与崩溃恢复；许可证对 worker 数/分发方式的限制。只有实测
  证明单文件进入 1–2s 区间且条款允许，才值得引入 C++ worker。
- 接入成本被 Phase 2 前置工作压到最低：`Scene`（含 `freeze()` 完全不可变场景）、
  `CachedBackend`、编排器、CLI、结果统计都只依赖 `DwgBackend` 协议，不需要改。
- Phase 3（可选）Rust 抽核：等 SDK 样机数据证明解析/传输成为瓶颈后再评估；目前 97%+
  成本仍在 ODA 进程内，Rust 不改变这个数字。

## 7. 明确不做

- 不手写 DWG 二进制、不做 DWG 字节级拼接/补丁；不把 LibreDWG 当生产写出后端。
- 不先重写 Rust：它不改变 ODA 转换占 97%+ 的成本。
- 不把 `Document.doc` / ezdxf 留在生成热路径。
- 不为了生成目标继续优化编辑器帧率/凸度指标；这是两套 KPI。
