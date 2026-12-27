# CAD_Easy

高性能二维 CAD 绘图软件（Python + PySide6 + ezdxf + ODA File Converter），原生读写 DWG。

## 状态

**M0 / G1–G4 / M3 / M3e / M3f（插入块）/ M4 性能硬化 / 图层与侧边面板 / M5 打包发布全部验收通过。 M6（镜像 / 偏移 / 修剪 / 阵列）、M7（统一命令调度器 / 文本命令输入）、属性面板可编辑、TEXTSTYLE 字体解析也已验收通过。
性能指标 11 项全部达标，48 个测试文件全绿（全量回归通过）；冻结版 exe 启动冒烟通过。Phase 0（保存链路数据丢失）、P1-0（新建图纸可编辑）与 P1（DWG 目标版本可选 / 逻辑删除单一真相源）已验收：另存/连续保存/保存后撤销（含文字/颜色/线宽语义属性）/复合实体复制均闭环，新建图纸从第一笔起走命令层编辑且保持空图（演示实体已移除）；保存后不再重扫自己写出的文件（写出时推导布局，200k 零修改保存 85ms、DWG 保存 4.7–6.6s），另存 DWG 可选 R12–R2018（ACAD12–ACAD2018）版本（ACAD9/ACAD10 在 ODA 27.10 上会静默失败或挂起，已移除并回退默认版本）。关闭窗口会拦截未保存改动并清理文档临时文件。图层语义已补齐：隐藏/冻结图层
不参与点选与框选，锁定图层真的拦得住编辑且不能设为当前图层。文字按 STYLE 表字体渲染，SHX 大字体退回最接近的系统字体。命令行与菜单/按钮共用同一套工具，含 INSERT/BLOCKS 与 HATCH（实心 + ANSI/ISO 图案填充）。
DWG 生成内核（Phase 0 基准 + Phase 1 + Phase 2 免费路径部分）已落地：Scene IR + `DwgBackend` 协议 + `ConverterBackend`（ODA 批量目录一次调用、原子落盘、批内失败隔离）+ 无头批量 CLI `python -m app.gen`；100 个千实体 DXF 批量生成由 47.8s 降到 6.3–8.1s。Phase 2 新增 COW 冻结快照（`doc.scene_snapshot(freeze=True)`）、内容寻址结果缓存（CLI `--cache`，命中 0 次 ODA）、R12–R2018 版本矩阵与旧版中文代码页无损（R12 MTEXT 降级为 INSERT+TEXT）、ODA audit 默认关闭（200k 实测约省 24%）。详见 [docs/GEN_ARCH_2026-12.md](docs/GEN_ARCH_2026-12.md)。**

| 指标 | 目标 | 实测 |
|---|---|---|
| P1 打开 200k 实体 | ≤ 8s | **4.4–5.1s**（打开 + 首帧） |
| P2 平移缩放 200k（可见 50k） | ≥ 55 fps | **522–549 fps** |
| **P3 平移缩放 500k（可见 150k）** | ≥ 30 fps | **530 fps 平移 / 72 fps 缩放** |
| P4 首帧 @200k | ≤ 400ms | **26–157ms**（GUI 验收 106–107ms） |
| P6 单实体编辑 | ≤ 30ms | **19.9ms**（最大） |
| P7 撤销/重做 | ≤ 50ms | **15.3ms**（最大） |
| P5 捕捉查询 @200k | ≤ 5ms | **1.35ms**（最大，全模式 1.6ms） |
| P8 常驻内存 @200k | ≤ 1.2GB | **352–393 MB**（500k：787 MB） |
| P10 冷启动到可交互 | ≤ 1.5s | **1.22–1.27s**（热启动全进程；首次运行 8.5s） |
| P9 保存 200k 为 DWG | ≤ 10s | **3.55–6.6s**（Phase 2 audit 默认关闭后本次 3.55s；此前 4.7–6.6s） |
| P9' 保存 200k 为 DXF | ≤ 2s | **85ms**（`save()` 端到端；`save_dxf()` 写字节 38ms） |

口径说明：
- **P9'** 判的是 `Document.save()` 端到端（含写出时的字节布局推导与保存后行映射），不是 `save_dxf()` 写字节的 38ms——后者只占链条一段，单独引用会把成本低估。保存后不再重扫文件（旧实现那 1.27s 已由写出时的布局推导取代，见 `docs/REVIEW_2026-12.md` §11）。与本文第 8 行「200k 零修改保存 85ms」一致。
- **P10** 判的是**热启动**（第二次及以后）从进程启动到可交互的墙钟时间，含 Qt 与 `main_window` 的 import。首次运行因文件系统冷缓存与字体库扫描要 8.5s，非代码可修，不作为判据。`MainWindow()` 构造段在改为复制随包空白模板后从 640ms 降到约 110ms（`ezdxf` 已完全移出启动路径）。
- **P1** 是「打开 + 首帧」的合计（`open_fast` 解析 + 索引 + 瓦片构建），不是单独的解析耗时。200k 实测拆解：解析 1.75–2.04s、索引 0.30s、瓦片 2.19–2.29s。

已能：快速打开 DXF/DWG（向量化解析，200k 解析 1.8s + 首帧合计 4.4–5.1s）、瓦片光栅缓存渲染、
中文无损往返、DWG 原生读写、惰性 ezdxf 加载、**全部常见实体类型渲染**
（覆盖率 100%，与 ezdxf 路径逐像素一致）、**增量保存**（未修改实体零拷贝，
保存不再触发 ezdxf 全量解析）、**异步 IO**（打开/保存不冻结界面，任意时刻
可取消，取消响应约 100ms）、**完整编辑闭环**（用鼠标画直线/圆/弧/多段线，
点选与窗选/交叉选，夹点拖动，移动/旋转/缩放/复制/删除，Ctrl+Z / Ctrl+Y
撤销重做——**全程不加载 ezdxf**，200k 图纸上单步编辑 20ms）、**对象捕捉**
（端点/交点/中点/圆心/象限点/垂足/切点/最近点/栅格九种模式，按优先级裁决，
捕捉点解析式求值精确到 1e-12，200k 图纸上 ≤1.35ms/帧；F3 开关）、**真实文字渲染**
（TEXT/MTEXT 走 drawText 通道而非路径填充，按样式/字号/转角分组绘制；放大到
100 倍仍稳在 6.4ms/帧——此前瓦片光栅会有 208MB 单图撑爆缓存，每帧重栅 123.8ms）、
**图案填充**（ANSI/ISO 标准图案，自研线生成器，实心填充走独立 path 通道）、
**6 种标注**（线性/对齐/角度/半径/直径/坐标，含界面入口与尺寸文字双击编辑）、
**复合实体编辑**（INSERT/HATCH/DIMENSION 的移动/旋转/缩放/复制，变换以增量
列保存，撤销后归零、保存时为空操作）、**插入块**（菜单动态列出可用块、
连续点击放置、嵌套块递归展开）、**导出 PNG / PDF / SVG**（同一套渲染管线，
逐像素与屏幕一致）、**图层管理**（开关/冻结/锁定/颜色/线型/线宽/新建/删除/
当前图层，字节级写入 TABLES 段，保存重开不丢；ODA 往返验证通过；
隐藏/冻结层不可选、锁定层不可编辑且不能设为当前层）、
**侧边面板**（图层管理器 / 属性 / 命令行，QDockWidget 可停靠）。

各阶段结论（详见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) §7.2–§7.3）：
- ~~**G1 实体覆盖**~~ **已完成**：HATCH/DIMENSION/INSERT/SPLINE/ELLIPSE/
  POLYLINE/SOLID 全部渲染，覆盖率 100%、渲染 MAE 0.0000
- ~~**G2 保存提速**~~ **已完成**：200k DXF `save_dxf()` 写字节 38ms（旧 33.5s），
  `save()` 端到端 85–130ms（旧 1.4s，保存后布局推导取代重扫）；DWG 4.7–6.6s
- ~~**G4 异步 IO**~~ **已完成**：IO 线程 + 不确定进度 + 取消；
  打开 200k 期间最坏卡顿 82ms、取消响应 99ms、无残留进程
- ~~**G3 命令层**~~ **已完成**：DrawCommand / DeleteCommand /
  MoveCommand / RotateCommand / ScaleCommand / CopyCommand / GripCommand；
  Delta 列级撤销（200 步 / 300MB 双限）、CSR 反向索引、
  瓦片分片局部重填；P6 19.9ms、P7 15.3ms
- ~~**M3a 捕捉引擎**~~ **已完成**：九种模式按优先级裁决（不是按距离，
  否则「最近点」永远赢）、候选按 AABB 距离自然截止、交点三道预算护栏；
  P5 1.35ms / 全模式 2.18ms（判据 5ms）
- ~~**M3b-1 文字渲染**~~ **已完成**：文字不进 QPainterPath（实测 path 填充
  86–134µs vs drawText 22µs）、`cap_ratio()` 运行时实测换算字高、
  MTEXT 格式码剥离下沉 kernel；顺带修掉高倍放大时单块光栅 208MB 撑爆
  缓存导致每帧重栅 123.8ms 的缺陷（改为瓦片过大时直绘，x100 降到 6.4ms）
- ~~**M3c/d 标注**~~ **已完成**：6 种标注 + 界面状态机入口 + 尺寸文字编辑
  （覆盖文字读本体组码 1 而非 `virtual_entities`；标记必须插三处字节，
  缺 BLOCK_RECORD 时 ODA 静默失败）；MTEXT 按 `width_limit` 折行
- ~~**M3e 复合实体编辑**~~ **已完成**：INSERT/HATCH/DIMENSION 的
  COPY/ROTATE/SCALE，变换合成 `p → k·R(θ)·p + t`（平移量不能简单相加）
- ~~**M3f 插入块**~~ **已完成**：块表解析、INSERT 展开复用
  `Expander._expand_block`、界面连续放置。修掉三个静默丢数据缺陷：
  块基点恒为 (0,0)、空 ENTITIES 段保存后新增实体全丢、INSERT 缺
  `100 AcDbBlockReference` 时 ODA 静默改写块名为 `$TD_AUDIT_GENERATED_(0)`
- ~~**导出 / 日志 / 依赖清单**~~ **已完成**：PNG/PDF/SVG 三种格式共用
  一条渲染管线（SVG 关掉瓦片光栅保证真矢量）、环形日志 + 崩溃转储、
  `requirements.txt`
- ~~**M4 性能硬化**~~ **已完成**：500k 可见 150k，平移 530 fps / 缩放
  72 fps。根因是重光栅预算按**块数**而非**时间**（500k 单块 9.99ms ×
  6 块 = 50.4ms/帧，缩放只有 24 fps）；改为 `RASTER_BUDGET_MS = 12.0`
  后达标。**结论：不需要切 OpenGL** —— 200k 全可见实测 535–550 fps，
  瓦片缓存命中后一帧只是几十次 `drawImage`，与实体数无关。
  LOD 退化点集保持按需物化；分片镜像试过释放省 25MB（500k 65MB），
  但 P6 立刻升到 40.8ms > 30ms，P8 余量充足，因此保留。

- ~~**M5 打包发布**~~ **已完成**：PyInstaller onedir（165–179MB），
  多尺寸图标、文件关联注册/注销脚本、Inno Setup 安装包脚本、用户手册、
  LICENSE 齐备；冻结版 `CAD_Easy.exe` 冒烟启动无崩溃（详见
  `docs/USER_MANUAL.md`）。构建：`python tools/build.py`。
  坑：spec 里排除 `unittest` 会让 numpy/ezdxf 兼容层在冻结环境导入失败，
  启动即弹崩溃框；stdlib 不要随手排。

另可选：`gl_backend.py`（非必需）。

## 环境

| 依赖 | 版本 | 说明 |
|---|---|---|
| Python | 3.12+ | |
| ezdxf | 1.4.5 | DXF 文档内核 |
| PySide6 | 6.12 | GUI 与渲染 |
| numpy | — | 批量坐标/裁剪 |
| ODA File Converter | 27.10 | DWG 编解码引擎（免费） |

## 快速开始

```powershell
pip install -i https://pypi.tuna.tsinghua.edu.cn/simple ezdxf PySide6 numpy
python tools/get_oda.py --install   # 安装 DWG 引擎（可选，仅 DWG 需要）
python main.py                      # 或 python main.py 图纸.dwg
```

### 无头批量生成 DWG（Phase 1 + Phase 2 缓存/版本）

```powershell
python -m app.gen drawings\ -o dwg_out\                          # 目录下全部 DXF → DWG（R2018）
python -m app.gen drawings\ -r -o dwg_out\ --workers 2 --batch-size 64 --json report.json
python -m app.gen a.dxf b.dxf -o out\ --version R2013 --skip-existing
python -m app.gen drawings\ -o dwg_out\ --cache --cache-dir D:\cache\dwg --cache-max-entries 500
python -m app.gen drawings\ -o dwg_out\ --audit                  # ODA 侧 audit（默认关，200k 约慢 24%）
python tools\bench_dwg.py                                        # Phase 0：规模/批量基准矩阵
```

批量生成走 `app/gen/`：一批文件只起一次 ODA File Converter；全部产物校验通过后才逐个原子替换目标，
坏文件不会覆盖已有目标，也不会拖垮同批其他文件。`--cache`（默认关闭；`--cache-dir` 隐含启用）按内容
寻址缓存 DWG：键 = 后端 + 规范化目标版本 + 源文件字节哈希（脏快照再叠加冻结计划摘要），命中时直接
原子拷贝、0 次 ODA，缓存损坏自动回退重建。目标版本支持 R12–R2018，pre-2007 目标含中文时只改暂存
副本的 `$DWGCODEPAGE=ANSI_936`（源文件不动），R12 的 MTEXT 由 ODA 降级为匿名块 INSERT + TEXT。
设计与实测见 [docs/GEN_ARCH_2026-12.md](docs/GEN_ARCH_2026-12.md)。

## 测试

```powershell
$env:PYTHONIOENCODING="utf-8"
python tests\test_m0_smoke.py        # 基础冒烟（10 组）
python tests\test_fast_dxf.py        # 快速解析器 vs ezdxf（8 项）
python tests\test_fast_render.py     # 快速路径 vs ezdxf 逐像素（四视图）
python tests\test_dwg_roundtrip.py   # DWG 往返（含中文 + 目标版本）
python tests\test_gen_backend.py     # 生成内核 Phase 1：Scene / 后端 / 批量 / CLI（63 项，需 ODA）
python tests\test_gen_cow_cache.py   # Phase 2：COW 冻结快照 / freeze() / 结果缓存 / CLI --cache（60 项，F 段需 ODA）
python tests\test_gen_versions.py    # Phase 2：R12–R2018 版本矩阵 / 中文无损 / 旧版降级 / audit（93 项，需 ODA）
python tests\bench_m0.py             # P1/P2/P4 性能基准
python tests\test_coverage_audit.py  # 实体覆盖率（G1 验收）
python tests\test_save_fast.py       # 保存正确性与 P9 性能（G2 验收）
python tests\test_async_io.py        # 异步打开/保存/取消（G4 验收，含 GUI 端到端）
python tests\test_command.py         # 命令层（G3 验收，P6/P7 性能）
python tests\test_command_gui.py     # 命令层 GUI 端到端（G3 验收，真实鼠标事件）
python tests\test_snap.py            # 捕捉引擎 + P5（M3 验收，42 项）
python tests\test_snap_gui.py        # 捕捉 GUI 端到端（23 项）
python tests\test_text.py            # 文字渲染（M3b 验收，39 项）
python tests\test_raster_zoom.py     # 高倍放大光栅不塌陷（8 项）
python tests\test_aabb.py            # AABB 解析式求极值
python tests\test_geometry.py        # 几何原语
python tests\test_e2e_open.py        # 打开端到端
python tests\test_gui_canvas.py      # 画布交互
python tests\test_gui_fast.py        # 界面 + 快速路径
python tests\test_dimension.py       # 6 种标注（47 项）
python tests\test_composite_edit.py  # 复合实体 COPY/ROTATE/SCALE（57 项）
python tests\test_xform_ui.py        # 变换工具界面状态机（40 项）
python tests\test_insert.py          # 插入块 + 块表（53 项）
python tests\test_insert_ui.py       # 插入块界面（32 项）
python tests\test_export.py          # PNG/PDF/SVG 导出（26 项）
python tests\test_export_ui.py       # 导出界面接线（16 项）
python tests\test_p3_bench.py        # P3：500k 可见 150k 帧率
python tests\test_layers.py          # 图层保存/可见性/锁定/撤销/ODA 往返（56 项）
python tests\test_panels_ui.py       # 图层/属性/命令行面板（25 项）
python tests\test_m4_hardening.py    # M4 收口：分片/LOD/编辑/撤销（14 项）
python tests\test_delete_save.py     # 删除+保存回归（四类实体，41 项）
python tests\test_golden_save.py     # golden 保存链路（15 场景/94 项，含基准锁与双读器交叉，7s）
python tests\test_save_consistency.py # Phase 0：另存/连续保存/保存后撤销(含语义属性)/复制/fallback（21 项）
python tests\test_new_document.py    # P1-0：新建图纸可编辑（11 项）
python tests\test_close_guard.py     # 关闭保护：关闭/新建未保存改动拦截、另存、释放文档（13 项）
python tests\test_io_lock_ui.py      # IO 锁/快捷键/空回车/撤销配置（19 项）
python tests\test_packaging.py      # M5 打包资源静态验收（25 项）
python tests\test_packaged_exe.py   # M5 冻结版 exe 冒烟（需先 build）
```

或一次跑完全部 48 个：`python _regress.py`（约 10 分钟；可按名字过滤，
例如 `python _regress.py insert snap`）。无 pytest，直接 `python tests\xxx.py`，
以 `exit=0` 为准。

> 计时类测试（P5/P6/P7）**必须串行跑**：并发会让帧时失真。
> golden 基准锁在语义断言之外额外锁历史产物；误改基准后重锁用
> `GOLDEN_UPDATE=1 python tests\test_golden_save.py`（**必须先确认语义断言全绿**），
> 有效性用 `python tools\_mutation_check.py` 复核（注入缺陷应被抓出）。

## 目录

```text
CAD_Easy/
├── docs/ARCHITECTURE.md   架构方案（性能指标、分层、里程碑、审计结论）
├── docs/GEN_ARCH_2026-12.md  DWG 生成内核：Phase 0 基准 + Phase 1/2 落地记录
├── tools/get_oda.py       DWG 引擎下载/安装工具
├── tools/bench_dwg.py     DWG 生成基准（单文件规模曲线 + 批量摊薄曲线）
├── app/
│   ├── kernel/            文档内核（列式数组 + R-tree + AABB）
│   ├── command/           命令层（Delta 撤销 + 事务 + 绘制/修改/选择）
│   ├── interact/          交互层（捕捉引擎：读光标语义，不改文档）
│   ├── render/            渲染层（瓦片分片 + 光栅缓存 + LOD + 文字通道）
│   ├── io/                DXF 快速读写、DWG 转换、异步 IO、导出、图层补丁
│   ├── gen/               无头 DWG 生成内核（Scene / 后端 / 缓存 / 编排 / CLI）
│   ├── ui/                PySide6 界面（画布、主窗口、panels 侧边面板）
│   └── log.py             环形日志 + 崩溃转储
└── tests/                 验收测试与基准
    └── golden/            golden 语料(in/) + 基准锁(expected/)，见 docs/REVIEW_2026-12.md §10
```

捕捉引擎在 `app/interact/snap.py`（只读几何、不修改文档），由
`Canvas.snap_at()` 统一接入（**唯一取点入口**）。工具状态机仍在
`app/ui/canvas.py`（`_TOOL_HINT` / `_DIM_TOOLS` / `_XFORM_TOOLS`），
尚未拆到 `app/interact/tools/` —— 纯重构，收益低，暂缓。
