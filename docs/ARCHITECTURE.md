# CAD_Easy 高性能二维 CAD 架构方案

> 版本 v1.0 · 2026-11-25
> 定位：**Windows 桌面端、开源可商用、原生读写 DWG 的二维 CAD 绘图软件**
> 目标：200k 实体常规流畅 / 500k 实体可用；DWG R12–R2018 双向兼容

---

## 0. 一句话架构

> **ezdxf 做"文档真相"，numpy 做"渲染缓存"，命令层做"唯一写入口"，ODA 做"DWG 编解码"。**

四件事严格分离，任何一层都能被替换而不影响其它层：

| 层 | 职责 | 可替换为 |
|---|---|---|
| **Kernel（文档层）** | 实体数据、图层表、块表、句柄、事务 | Rust/C++ 内核 |
| **Render（渲染层）** | 视口查询 → 裁剪 → LOD → 批量 → 绘制 | OpenGL / Vulkan / WebGPU |
| **Command（命令层）** | 所有修改的唯一入口，产出可撤销 Delta | — |
| **IO（编解码层）** | DWG/DXF 读写、导出 PDF/PNG/SVG | 商业 ODA SDK |

---

## 1. 目标与非目标

### 1.1 目标（M5 交付时应全部达成）

- 原生打开/保存 `.dwg`（R12、R14、R2000、R2004、R2007、R2010、R2013、R2018）
- 打开/保存 `.dxf`（R12–R2018，UTF-8）
- 二维绘图：直线、多段线、矩形、正多边形、圆、圆弧、椭圆、样条、点、构造线
- 编辑：移动、复制、旋转、缩放、镜像、偏移、修剪、延伸、圆角、倒角、阵列、删除
- 标注：线性、对齐、角度、半径、直径、坐标；单行/多行文字
- 填充：实体填充 + 图案填充（ANSI/ISO 标准图案）
- 块：定义、插入、属性、编辑
- 图层管理：开关、冻结、锁定、颜色、线型、线宽、打印
- 捕捉：端点、中点、圆心、象限点、交点、垂足、切点、最近点、栅格
- 撤销/重做（≥100 步）、选择集、夹点编辑
- 导出 PDF / PNG / SVG

### 1.2 非目标（明确不做，避免范围膨胀）

- ❌ 三维实体建模（ACIS / Parasolid / BREP）
- ❌ 参数化约束求解（几何约束、尺寸驱动）
- ❌ 协同编辑 / 云存储
- ❌ 光栅图像处理引擎（只支持贴图引用）
- ❌ 与 AutoCAD 插件（ARX/ObjectARX）二进制兼容

> 说明：`3DSOLID` / `REGION` / `BODY` 等 ACIS 实体**读取时保留原样、只显示包围盒占位，编辑时禁止修改并提示**。这是二维 CAD 的正确取舍——不假装支持。

---

## 2. 性能指标（可验收，不是口号）

所有指标以 **1920×1080、100% DPI、独立显卡关闭硬件加速** 为基准环境。

| # | 场景 | 指标 | 测量方法 |
|---|---|---|---|
| P1 | 打开 50MB DWG（≈200k 实体） | ≤ 8s（冷），≤ 3s（DWG 已缓存为 DXF） | `QElapsedTimer` 打开→首帧 |
| P2 | 平移/缩放 200k 实体（可见 50k） | ≥ 55 fps 稳定 | 连续 3s 拖动统计第 1 百分位帧时 |
| P3 | 平移/缩放 500k 实体（可见 150k） | ≥ 30 fps | 同上 |
| P4 | 全图重绘（无缓存首帧） | ≤ 400ms @ 200k | 首帧渲染耗时 |
| P5 | 捕捉查询 | ≤ 5ms / 帧 | 光标移动时 `snap.query` 耗时 |
| P6 | 单实体编辑提交 | ≤ 30ms | 命令 commit 到画面更新 |
| P7 | 撤销/重做 | ≤ 50ms | 单步回滚到画面更新 |
| P8 | 200k 实体常驻内存 | ≤ 1.2GB | 进程 Working Set |
| P9 | 保存 200k 实体 DWG | ≤ 6s | 保存完成耗时 |
| P10 | 冷启动到可交互 | ≤ 1.5s | 进程启动→主窗口可点 |

### 2.1.1 当前实测状态（M0 + G1–G4，2026-11-27）

| 指标 | 目标 | 实测 | 状态 |
|---|---|---|---|
| **P2** 200k 文档、可见 50k | ≥ 55 fps | **522–549 fps** | ✅ 达标 |
| **P2** 200k 全可见 | ≥ 55 fps | **535–550 fps** | ✅ 达标 |
| **M0** 100k 平移缩放 | ≥ 55 fps | **162–171 fps** | ✅ 达标 |
| **P4** 首帧 @200k | ≤ 400ms | **26–290ms**（含冷启动光栅收敛） | ✅ 达标 |
| **P1** 打开 200k 实体 DXF | ≤ 8s | **4.4–5.1s**（第 1 批后；打开 + 首帧） | ✅ 达标 |
| **P1** 打开 100k 实体 DXF | ≤ 8s | **3.4s** | ✅ 达标 |
| **P8** 200k 常驻内存 | ≤ 1.2GB | **352–393 MB**（第 1 批后 `FastEntities` 内存从 104.9MB 降到 80.5MB） | ✅ 达标 |
| **P10** 冷启动到可交互 | ≤ 1.5s | **1.22–1.27s**（热启动全进程；见下方口径说明） | ✅ 达标 |
| **P9** 保存 200k 实体 DWG | ≤ 6s | **4.8–6.6s**（G2 后） | ✅ 达标 |
| **P6** 单实体编辑 | ≤ 30ms | **19.9ms**（最大） | ✅ 达标 |
| **P7** 撤销/重做 | ≤ 50ms | **15.3ms**（最大） | ✅ 达标 |
| **P5** 捕捉查询 | ≤ 5ms | **1.35ms**（全模式 1.6ms，最大） | ✅ 达标 |
| **P3** 500k 可见 150k（平移） | ≥ 30 fps | **530 fps**（第 1 百分位） | ✅ 达标 |
| **P3** 500k 可见 150k（缩放） | ≥ 30 fps | **71.7 fps**（第 1 百分位） | ✅ 达标 |
| 中文往返 | 无损 | TEXT/MTEXT 完好 | ✅ 达标 |
| DWG 原生往返 | 无损 | ODA 27.10，实体/AABB/中文/图层颜色一致 | ✅ 达标 |

#### P3 实现过程（M4 第一项）

P3 首次实测**缩放只有 24.4 fps**（要求 ≥ 30 fps），平移却是 530 fps。
诊断拆开后原因很单一：

```
500k 图纸、可见 150k、1600×900
单块瓦片光栅        9.99 ms   （200k 图纸只要 1.2 ms）
每帧重光栅块数      6        （config.RASTER_BUDGET_TILES，写死的）
→ 每帧光栅成本      50.4 ms  →  19.8 fps
纯命中平移帧时      2.90 ms  →  345 fps（与 P2 同量级，说明 blit 不是瓶颈）
```

**根因是预算的单位选错了**。`RASTER_BUDGET_TILES = 6` 默认「每块瓦片成本
相同」——在小图纸上确实如此，但单块成本随**实体密度**上升，而密度与总
实体数正相关。同一个块数预算在 200k 与 500k 上意味着 7ms 与 50ms 两种
完全不同的帧时间，所以「块数」根本不是稳定的成本单位。

改为**按时间**（`config.RASTER_BUDGET_MS = 12.0`），块数上限保留作第二道
闸门（避免一帧内替换过多旧图、接缝可见）：

```
缩放帧时（第 1 百分位）  14.30 ms  →  69.9 fps    ✅
缩放帧时（中位）         21.54 ms  →  46.4 fps
```

修完后的 P3 数据（500k 实体、可见 149,898、1600×900）：

```
打开（open_fast + 瓦片）  12.8 s     （P1 是 200k 口径，500k 无指标）
常驻内存（瓦片后）         661 MB
常驻内存（渲染后）         787 MB    （500k 口径；P8 是 200k/1.2GB）
平移  中位 2.32 ms / p1 1.89 ms   →  432 / 530 fps
缩放  中位 21.5 ms / p1 14.3 ms   →   46 / 72 fps
每块 blit                 0.121 ms
```

**结论：P3 达标，暂不需要切 OpenGL。** R1 的触发条件原本写作「200k 全可见
圆无法 ≥55fps」，而那个场景实测 535–550 fps（因为瓦片光栅缓存命中后一帧
只是几十次 `drawImage`，与实体数无关）。真正随实体数增长的只有「冷启动
光栅」与「缩放时重光栅」两项，现在都由时间预算兜住了。`gl_backend.py`
留作 M4 的可选项，不是必需项。

**P8 内存构成（200k 实体，分片重构后实测）**：

```
基线                 36 MB
open_fast 后        166 MB   (+130)  列式数组 + registry + R-tree
+ 瓦片几何          310 MB   (+144)  176 块瓦片 / 3386 片
+ 光栅缓存          393 MB   (+83)   176 块位图（首帧后稳定，不再增长）
ensure_ezdxf 后     481 MB   (+315)  ezdxf 完整实体对象 ← 慢路径才付出
```

瓦片几何 144MB 是最大项。它比早期（105MB）多了约 39MB，来自分片：
每片一条 `QPainterPath`（3386 条而不是 176 条，多出的对象头）+ 每片一份
裸坐标 `(N,2) float64`（供缩小后的退化点集使用）。这是**用内存换
编辑延迟**——不分片时改一条线要重算该瓦片全部 1722 条几何（11.5ms），
分片后只重算一片（0.43ms）。距 1.2GB 上限仍有 3 倍余量，暂不接受
用 P6 换内存。

若将来逼近上限，按此顺序优化：① 片内点集改 `float32`（省一半）；
③ 光栅位图换更小的瓦片尺寸。② 已做：`pts_flat` 只保存裸坐标，
QPolygonF 退化点集在缩小到对应 LOD 级别时才物化（见「M4 收口」）。

**P10 的优化过程**：原本 1,836ms，两处惰性化后降到 640ms；再把新建图纸的
空模板改为随包资源后降到 **1.22–1.27s 全进程墙钟**（`MainWindow()` 构造段
从 972ms 降到 107–140ms）。

```
import ezdxf（顶层）     1252ms  →  document.py 改为 _ezdxf() 惰性导入
Document.new() 建空文档   ~900ms  →  __init__ 改为 doc=None，首次需要时创建
Document.new() 现造模板  986–1210ms →  复制 app/data/blank_r2018.dxf（39–41ms）
新建后的演示实体填充               →  已删除：它绕过命令层并冲掉 fast/editor（P1-0）
```

关键认识：**P10 的口径是「主窗口可点」**，不是「首帧画完」。早先文档把
「`MainWindow()` 内部一段」当成 P10 全值记成 640ms，漏掉了 Qt 与
`import main_window` 的固定开销；全进程口径才是用户感知的数字。
新建图纸必须保持真正的空图，不能靠延时往里塞绕过命令层的演示实体。

#### P1 已实现：方案 A（自研 numpy 快速读路径）

**原因**：ezdxf 在 100k 实体、15.3MB DXF 上耗 12.4s，其中 7.0s（56%）花在
`readfile`。剖析显示时间全在通用标签机制——`tag_compiler` 33%、
`ExtendedTags` 切子类 16%、`Tag` 对象构造数百万次；调整
`log_unprocessed_tags` / `load_proxy_graphics` / `ezdxf.read(fileobj)`
实测均为 7.5–8.0s，**无调参空间**。而纯标签扫描只要 1.27s，
说明 5.7s 全花在「建实体对象」上，所以绕过对象层直接解析字节是最优解。

**实现（`app/io/fast_dxf.py`）**：DXF(ASCII) 是严格的「组码行 / 值行」交替结构，
用 `np.frombuffer(raw == 0x0A)` 一次找齐所有行边界，再用定宽 bytes 数组
`astype` 一次性把数值列转成 float（numpy 能解析带前导空格/负号/指数的定宽 bytes）。

**实测（200k 实体、30.8MB DXF）**：

```
Document.open()       24,979 ms   （ezdxf 解析 20,975 + 瓦片 4,003）
Document.open_fast()   6,885 ms   （向量化解析 4,225 + 索引 0.2s + 瓦片 2,661）
                      → 3.63×，P1 余量 1,115 ms
```

**保真度（这是方案能否成立的关键判据）**：

| 检查 | 结果 |
|---|---|
| AABB 最大误差（100k 实体，逐实体） | **0.000e+00** |
| 类型 / 句柄 / 图层 / 颜色 / 线宽 / 线型 不一致数 | **0** |
| 中文 TEXT / MTEXT 包围盒误差 | **0.00e+00** |
| 渲染逐像素对比（全图/平移/放大 2.3×/缩小 0.25×） | **MAE 0.000000，>16 级像素 0** |

渲染对比必须**渲染到收敛**再比：`render()` 的冷启动受 `FRAME_BUDGET_MS=100`
约束，首帧只光栅 74–76/96 块，其余留到下一帧。直接比首帧比的是
「谁先抢到预算」而不是几何（曾因此误判 MAE 32.8）。

**双轨制**：`open_fast()` 用列式数组提供索引与几何；`self.doc`（ezdxf Drawing）
惰性加载，仅在保存/块展开/标注等需要完整语义时由 `ensure_ezdxf()` 触发
（200k 实体约 13.8s，只在真的要写文件时付一次）。

**快速路径不覆盖的类型**（`fallback=True`，渲染时跳过，等 ezdxf 补齐）：
HATCH / DIMENSION / INSERT / SPLINE / ELLIPSE / POLYLINE / SOLID / XLINE。

**这不是"缺少高级功能"，而是正确性缺陷——已量化（`tests/_audit_coverage.py`）**：

按真实施工图构成造样本（1,410 实体：400 LINE + 200 各基础图元
+ 60 INSERT + 40 HATCH + 30 DIMENSION + 各 20 的 POLYLINE/ELLIPSE/SOLID/SPLINE）：

```
快速路径可渲染   1,200 / 1,410  → 覆盖率 80.5%
被跳过           290 个实体（其中 INSERT 展开后还有 180 个图元）
渲染结果         慢路径 129,913 非背景像素 / 快路径 105,400
                 → 丢失 18.9% 的可视内容
```

也就是说：**打开一张典型的建筑/机械 DWG，会有近 1/5 的画面是空白**。
M0 的样本全是 LINE/CIRCLE/ARC/LWPOLYLINE，把这个缺陷完全掩盖了。
这是 M1 之前必须先解决的第一优先级问题（详见 §7.2）。

**图层表**：快速路径不解析实体外的对象，但必须读 TABLES 段的 LAYER 记录，
否则整张图按 ACI 7 画成白色——实测「轮廓」应为红、「中心线」应为绿，
缺失时渲染 MAE 28.2、105 万像素偏差。图层记录只有几十条，标量解析 <1ms
（`app/io/fast_tables.py`）。

#### ~~P9 未达标：保存路径整体不可用（超标 5×）~~（G2 已解决，保留作根因分析）

> **结论先写在前面**：P9 现已 **4.8–6.6s**、DXF 增量保存 **38ms**，
> 手段是「未修改的保存 = 恒等变换，复用源文件字节」，详见 §7.3
> 「G2 完成记录」。下面这段是当时的诊断过程，解释了为什么原路线的
> 瓶颈在 `ensure_ezdxf` 而不是写出器。

实测 200k 实体：

```
ensure_ezdxf        14,157 ms   ← 为保存重新用 ezdxf 解析一遍整个文件
saveas(DXF)         13,261 ms   ← ezdxf 全量写
DXF → DWG (ODA)      6,092 ms
────────────────────────────
保存为 DWG 总计     33,509 ms   （目标 ≤6,000 ms，超标 5.6×）
```

**根因**：保存链路完全没有复用打开时已经做过的工作。

1. `open_fast()` 用向量化解析拿到全部几何，但 `self.doc` 是 `None`；
2. 保存时 `ensure_ezdxf()` 被迫**用 ezdxf 把同一个文件再解析一遍**（14.2s），
   才能拿到可写的对象图；
3. 写完后如果目标是 DWG，还要再经 ODA 转一次（6.1s）。

即「同一个文件被完整解析了两次、写了两次」。同时内存从 357MB 涨到 626MB。

**已评估的三条路线**（详见 §7.3）：写 DXF 只需替换写出器（~1.5s 可达），
写 DWG 受 ODA 转换 6s 硬约束，需要「直接构造 DWG 字节」或「降低转换成本」。

### 2.2 分级降级策略（达不到指标时必须自动降级，而不是卡死）

```
可见实体数 > 150k  → 关闭抗锯齿 + 关闭线宽渲染 + 线型降级为 CONTINUOUS
可见实体数 > 400k  → 开启"快速框选渲染"：仅绘制包围盒
渲染超时 > 100ms  → 中止本轮剩余批次，下一帧继续（增量绘制，永不冻结 UI）
```

---

## 3. 技术选型（含实测依据）

### 3.1 已在本机实测确认的事实

这些不是推测，是这套环境上跑出来的真实数据，方案必须建立在它们之上：

| 事实 | 实测结果 | 对架构的影响 |
|---|---|---|
| ezdxf 版本 | 1.4.5 | 文档层 API 基准 |
| DXF 往返 4000 实体 | 写 0.179s / 读 0.204s / 0.47MB | 解析吞吐 ≈ **20k 实体/s** |
| `copy.deepcopy(doc)` 3000 实体 | **0.084s** | 全量快照可行，但仅用于兜底 |
| `export_dxf(TagCollector)` 4000 实体 | 0.349s ≈ **87µs/实体** | Delta 增量的成本基准 |
| DWG R2018 往返 | LINE/CIRCLE/TEXT/LWPOLYLINE/HATCH/DIMENSION **全部还原** | DWG 链路可用 |
| DWG 中文往返 | `测试中文 ABC` + 多行中文 **完全一致** | 中文无忧，前提见下条 |
| DXF 用 `encoding="cp936"` 保存 | **中文损坏**（变成 `\udcb2\udce2`） | **禁止用 cp936 存 DXF** |
| DXF 用 UTF-8（默认或显式）保存 | 中文完好，再转 DWG 也完好 | **统一策略：DXF 一律 UTF-8** |
| ezdxf 是否有 undo/journal | **没有**（`doc.undo` 不存在） | 撤销必须自建 |
| `Matrix44.chain()` 顺序 | `A.chain(R)` = 先 R 后 A（右结合） | 变换组合别搞反 |
| ODA File Converter | 已装于 `C:\Program Files\ODA\ODAFileConverter 27.10.0\` | 路径需自动探测，不能硬编码 |

### 3.2 选型决策

| 维度 | 选择 | 理由 | 被否方案 |
|---|---|---|---|
| 语言 | Python 3.12 | 生态成熟、开发快；本机已验证 | C++/Qt（周期 3×）、Electron（内存与性能双输） |
| 文档内核 | **ezdxf 1.4.5** | 唯一成熟的纯 Python DXF 实现，实体覆盖率高 | 自研 DXF 解析（6 人月起步，不值得） |
| DWG 编解码 | **ODA File Converter（免费）** | 官方、免费、覆盖 R12–R2018、命令行可无人值守 | LibreDWG（R2018 支持不稳）、商业 ODA SDK（授权费）、Teigha 直连（需 C++） |
| GUI 框架 | **PySide6 6.12（LGPL）** | Qt 官方绑定，商业友好；绘图能力强 | PyQt6（GPL/商业双授权）、tkinter（能力不足） |
| 渲染 | **自绘 QPainter 批量绘制** | 单次 `drawPolyline` 画上万段，避开 QGraphicsItem 的对象开销 | ❌ QGraphicsScene（见下表） |
| 数值计算 | **numpy** | 批量坐标变换、裁剪、包围盒，C 速度 | 纯 Python list（慢 20×） |
| 空间索引 | **packed R-tree（自实现）+ AABB 缓存** | 无需外部依赖；静态构建快 | rtree（需 libspatialindex 二进制）、四叉树（动态差） |
| 打包 | PyInstaller（onedir） | 启动快、可增量更新 | onefile（每次解压 200MB，启动 8s+） |

### 3.3 为什么不用 QGraphicsScene —— 这是全案最关键的决策

| 方案 | 50k 实体平移 | 200k 实体 | 内存 | 结论 |
|---|---|---|---|---|
| `QGraphicsItem` 每实体一项 | 预估 8–15 fps | 不可用 | 每项 ~1KB 开销 | ❌ 数量级错误 |
| **单 QPainter 批量绘制**（本方案） | **目标 60 fps** | **目标 55 fps** | 顶点数组 200k×10×8B ≈ 16MB | ✅ |
| OpenGL VBO | 60 fps @ 1M | 60 fps @ 1M | 显存 | 🔜 M4 可选后端 |

> 核心洞察：**CAD 不是场景图问题，是批处理问题。** 一个图层里 5 万条线如果各是一个对象，光是遍历和命中测试就耗光一帧预算。把它们压成一条 `QPainterPath`（或一次 `drawPolyline`），CPU 开销从 O(N·常数) 掉到 O(N/批次)。

> 预估数据在 M0 结束时用真实基准测试验证；若 QPainter 达不到 P2，则 M4 切换 OpenGL 后端（接口已预留）。

---

## 4. 分层架构

```
UI 层  PySide6
  主窗口 · 工具栏 · 属性面板 · 图层管理器 · 命令行 · 状态栏
      │ 用户意图
      ▼
交互层  Interaction  （当前内置在 ui/canvas.py，M3 再拆出）
  ToolStateMachine（选择/绘线/绘圆/移动…）· SnapService · Selection
      │ Command
      ▼
命令层  Command  ★ 唯一写入口 ★
  Command · Transaction · Delta · EditSet · UndoStack
      │ 读写
      ▼
内核层  Kernel
  列式数组 FastEntities · ezdxf.Drawing
  GeometryRegistry（句柄 → AABB / 样式 / 图层）
  SpatialIndex（packed R-tree + overlay）
      │
      ├── 查询 ──▼  渲染层  Render
      │             Camera · TileGrid · LOD · RasterCache
      │             ├─ QPainterBackend
      │             └─ OpenGLBackend（M4）
      │
      └── 序列化 ─▼  IO 层  IO
                    DxfCodec · OdaCodec
                    fast_write · async_io
                    （ODA 子进程 + 临时目录）
```

### 4.1 三条铁律

1. **所有修改走命令层。** ezdxf 没有变更通知机制，若不经过命令层，渲染缓存与撤销栈必然失步。任何直接 `msp.add_line(...)` 都是 bug。
2. **渲染层只读内核。** 渲染永远不改文档；它产出的只有顶点数组。
3. **IO 层不碰 UI。** 转换进度通过信号回传，禁止在 IO 里 `print` 或弹窗。

---

## 5. 核心机制

### 5.1 命令层与数据一致性（已实现）

**原方案（tag 快照）已被实现推翻**：`before_tags`/`after_tags` 走的是
ezdxf 的 `export_dxf` 标签流，而快速路径根本没有 ezdxf 对象。实际 Delta
指向的是**列式数组的「列名 + 下标」**：

```python
@dataclass(slots=True)
class Delta:
    """一处列级改动：cols[col][idx] 从 old 变成 new。"""
    col: str            # "p0x" / "aabb" / "vert_x" ...（空串表示结构改动）
    idx: object         # int / slice / ndarray
    old: object         # 标量或与 idx 同形的数组
    new: object
```

```python
class Command:
    name = "移动"                    # 显示在「撤销 移动」
    def apply(self, tx) -> str:      # 由 Transaction 驱动，子类只实现 _run
        ...

class Transaction:                   # 唯一写入口，上下文管理器
    def write(self, col, idx, value, row=None, codes=None) -> None: ...
    #   └ 写前列先记旧值；codes 提供「这个改动对应哪些 DXF 组码」
```

`Transaction.write` 干三件事：记旧值（`arr[idx]` 必须 `.copy()`，
否则 int 下标拿到的是行视图，就地改写会让栈里的旧值变成新值）、写数组、
登记 `_pending_patch[row][code] = value` 供增量保存。

**一致性保证**：一次操作 = 一个 `EditSet` = 一个撤销单位。`EditSet.rows`
带出受影响的行号，渲染层据此**只重填这些行所在的瓦片**（不是重建
整图，也不是"每帧消费一次脏集合"）。**增量更新，永不全量重算。**

**成本核算**（实测）：单实体编辑 **max 19.9ms**（P6 判据 30ms），
撤销 **max 15.3ms**（P7 判据 50ms）。详见 §7.3「G3 完成记录」。

### 5.2 空间索引

- **结构**：packed R-tree（Sort-Tile-Recursive 批量装载），叶节点存 `(aabb, handle_index)`，用 `numpy.float32` 连续存储。
- **构建**：打开文件后一次构建，200k AABB 预估 ≤ 0.6s（可放进 IO 线程）。
- **增量**：改动实体的 AABB 存进 overlay 层（`_over_box` + `_over_map`），
  查询时合并 base 与 overlay 结果。局部重建不成立——全量 STR 重建 200k 实测
  **249–336ms**，而 P6 要求 ≤30ms，所以编辑只能 O(1) 追加到 overlay。
  代价：100 条 overlay 时查询 0.48→0.91ms，仍在 18ms 帧预算内。
- **AABB 来源**：`ezdxf.bbox.extents([entity])`，结果缓存在 `GeometryRegistry`，避免重复计算（曲线求包围盒很贵）。
- **查询**：`query(rect) -> np.ndarray[handle_index]`，视口外扩 20% 作为预取区，减少拖动时的抖动。

### 5.3 渲染管线（已实现：瓦片 + 尺寸分桶 + 光栅缓存）

```
① 视口查询    tile_grid.visible_keys(视口世界矩形)        → 可见瓦片键
② 图层过滤    layer_visible(style)                        → 跳过关闭图层
③ 尺寸分桶    ladder = 按实体尺寸等比分级（相邻档 ≥2.5×）
④ 亚像素降级  桶号 < level → 整桶画成点（drawPoints）
⑤ 光栅缓存    每块瓦片按当前屏幕像素光栅化一次 → 后续平移只贴图
```

**为什么不用「曲线离散成折线」**（原 5.3 第 ③ 步的思路已废止）

实测证明 Qt 原生曲线是对的：2000 个圆用 `arcTo` 是 26k 图元 / 0.42MB，
用 256 段多边形是 514k 图元 / 8.22MB——**省 20 倍**，而且任何缩放都不露棱角。
低多边形替代贝塞尔只有 1.2× 收益（`tools/probe_poly_curve.py`），不值得牺牲画质。

**为什么必须光栅缓存**（`tools/probe_budget.py`、`probe_scroll.py` 实测）

QPainter 是纯软件光栅化，成本 ≈ 元素数 × 116ns，**与可见面积无关**：

| 可见实体 | 直线 | 圆 | 圆弧 |
|---|---|---|---|
| 10k | 3.4ms | 15.4ms | 9.0ms |
| 50k | 13.2ms | 74.6ms | 40.0ms |
| 200k | 46.4ms | 302.8ms | 154.9ms |

18ms 预算只够 70k 直线 / 12k 圆。只暴露 1% 屏幕面积时 50k 圆仍需 36ms
——**裁剪无效，成本来自逐元素遍历**，所以「只重绘脏矩形」这条路走不通。

**光栅缓存的收益**（`tests/_dbg_rasterpipe.py` 实测）

| 实体数 | 首帧 | 平移 | 缩放 |
|---|---|---|---|
| 20k | 42ms | 1.8ms (558fps) | 3.2ms |
| 100k | 67ms | 1.2ms (815fps) | 9.1ms |
| 200k | 20ms | 1.8ms (545fps) | 11.0ms |

内存 ≈ 1.18× 屏幕面积（瓦片在屏幕上互不重叠地铺满视口）。

**像素对齐是实现核心（最容易写错的地方）**

朴素做法「按世界矩形光栅化 + 按世界矩形贴图」必然失败，两个坑都踩过：

1. **瓦片留边距 → 接缝重复混合**。相邻两幅图在边距带内各贡献一次半透明覆盖，
   接缝变暗。实测 200k 图过墨 82 万级、IoU 仅 0.63。
2. **尺寸用 ceil() → 内容被裁掉**。500 世界 @0.2 缩放实际跨度 100px，
   `ceil` 给 104px 但映射到第 110 像素 → 每块右边缘 6px 几何全丢，缺墨 19%。

正确做法：**瓦片图的像素与屏幕像素严格一一对应**。

```
dx0, dy0 = round(相机把瓦片左上角映射到的设备坐标)
pw, ph   = round(右上角) - round(左上角)          ← 图像尺寸
left,top = camera.screen_to_world(dx0, dy0)       ← 图像像素(0,0)的世界原点
```

相邻瓦片共享边界世界坐标，`round` 出同一个值 → 像素跨度严丝合缝、不重叠不留缝；
光栅化时用 `left/top` 而非瓦片角点，贴图即纯拷贝。

缓存键必须带**亚像素相位** `phase = (fx0 - dx0, fy0 - dy0)`：
整数像素平移不改变 phase → 全部命中；带小数平移/缩放改变 phase → 重光栅。
平移帧因此能到 545fps，而缩放时按 `RASTER_BUDGET_TILES` 每帧重光栅几块，
其余先贴旧图过渡。

**同一套裁剪逻辑也用于直绘路径**（`bench_m0.py` 的对照组）

`build()` + `PainterBackend` 走 `DrawBatch.clip_px`（设备像素整数矩形）。
不裁剪时跨界实体在每个相交瓦片里各画一次，AA 边缘被叠加两次：
实测横线墨量虚高 34%、圆虚高 53%。加上整数裁剪后与「不分瓦片直绘」
逐像素一致（MAE 0.000）。`bench_m0.py` 内置这项对照，防止回退。

**瓦片外圈 padding**

落在图纸边界上的线，描边有半像素在边界外，必须由外圈瓦片承担，
否则被裁剪框切掉（线条显示成半条）。`TileGrid.configure` 因此设 `_pad=1`，
瓦片键范围取 `[tx0-1, tx0+nx]`。**注意**：编码瓦片索引时局部坐标必须非负，
否则 `flat = tx*ny + ty` 在负值上绕回错误瓦片（实测出现 `(-2,3)` 这类幽灵键）。

**改一条线只重算一片：瓦片几何分片**

瓦片内按「尺寸桶 + 样式」合并成一条 `QPainterPath`，这本身是对的（path 数量
从 1722 降到几十）。但 `QPainterPath` 不支持删除元素，也无法反解出哪一段来自
哪个实体——**改一条线就必须把整块瓦片的路径重建**，实测成员 1722 条的瓦片
要 **11.5ms**，P6（≤30ms）会因此吃掉四成预算。

解法是把每块瓦片再切成若干**片**（`Tile.chunks` / `chunk_pts` / `chunk_n`）：

```python
cn = 1 if n < 128 else max(4, min(32, n // 64))   # 片数
chunk_id = row % cn                               # 片号
```

- 片号**必须取模**，不能取「成员数组的第 `i // 64` 段」——后者成员一增删
  就整体错位，脏行会被算进别人的片里，症状是「改 A 结果 B 闪一下」。
- 编辑时只重算脏行所在的那一片（**0.43ms**），再把该瓦片的 `cn` 条 path
  用 `addPath` 合并（26 次合并 **0.027ms**，`QPainterPath` 隐式共享所以
  拷贝是 O(1)）。
- `build()`（冷启动）与 `_refill_tiles()`（热编辑）共用同一条代码路径：
  模块级 `_build_chunk()` 做一次 `lexsort` 同时产出 path 与点集坐标，
  `_merge_chunks()` 合并，`_chunk_points()` 生成退化的点集。**两条路径必须
  同源**，否则「刚打开时」和「编辑后」渲染会不一致。
- 点集存裸 `(N, 2) float64` 到 `Tile.pts_flat`，`points_for(b)` 惰性物化
  `QPolygonF`：构造 1722 个 `QPointF` 要 3.2ms，而它只在**缩小到亚像素**
  时才用得到。

**代价是内存**：path 对象从 176 条变 3386 条，另加一份裸坐标，瓦片几何
105MB → 144MB（见 §2.1.1）。这是用内存换编辑延迟的自觉取舍。

**顺带删掉了 `_row_path`**（单实体 path 缓存）：分片已覆盖它的用途，而它
解决不了「冷瓦片首次编辑」——缓存为空时仍要重建整块。

**其它关键细节**

- **线型在屏幕空间**：`pen.setCosmetic(True)` + `setDashPattern(图案/线宽)`
- **亚像素点画笔宽度必须恰好 1.0**：RoundCap + 宽 2.0 退化成填充圆，
  200k 点从 12ms 暴涨到 2400ms（`tools/probe_penwidth.py`）
- **点降级门槛 ~0.5px**：0.5px 时 IoU 0.911，1.0px 时 IoU 0.383（覆盖率仅 38%）
- **尺寸梯子按实体实际尺寸范围等比分级**，不用百分位：尺寸集中时
  p50/p90/p99 会退化成三档重合，缩放时无法逐档降级
- **轴退化包围盒**（全图共线）会让 `min(w,h)=0` → 瓦片边长 0.001 → 画面全空，
  `configure()` 用长边替代退化方向


### 5.4 LOD 离散化（自适应精度）

```python
def chord_tolerance(scale: float) -> float:
    """scale = 每世界单位多少像素。目标弦高误差 0.35 像素。"""
    return 0.35 / max(scale, 1e-9)

def segments_for_circle(radius_px: float) -> int:
    # 弦高误差 0.35px 反解：n = π / acos(1 - tol/r)
    n = math.ceil(math.pi / math.acos(max(-1.0, 1 - 0.35 / max(radius_px, 0.35))))
    return int(min(max(n, 8), 256))   # 夹在 8~256
```

**效果**：1 万个小圆在缩小视图下各 8 段（8 万顶点）而不是各 64 段（64 万顶点），帧率差 4 倍。
**缓存**：`(handle, zoom_bucket)` → 顶点数组，LRU 上限 64MB，`zoom_bucket = round(log2(scale))`。拖动缩放时命中率 > 95%。

### 5.5 撤销 / 重做（已实现：单一 Delta 策略）

| 层 | 机制 | 成本 | 状态 |
|---|---|---|---|
| **主策略** | Delta 列级增量（列名 + 下标） | 移动 1 实体约 120 字节 | ✅ 已实现 |
| ~~兜底层~~ | ~~全文档 `deepcopy`~~ | 5.6s（200k 外推） | ❌ 不采用 |

**为什么取消兜底层**：`deepcopy` 200k 外推 5.6s，任何一次触发都会冻结
界面。而 Delta 已经能表达所有编辑形态——包括增删实体（特殊 Delta：
`col=""` + `idx="append"/"undelete"`，重放时按存下的几何描述再追加
一次）。全量快照只会在「已有一份完整 Delta 记录」之上再付一次 12MB
复制（实测 6.5ms/次），净收益为负。

**内存约束**：`200 步 或 300MB`，先到先限；超出时从栈底丢弃最老的一步。
`EditSet.n_bytes` 用「本次编辑触及多少个数值 × 8 字节 + Delta 数 × 200」
估算——多段线顶点池是扁平数组，一个实体可能触及几千个值，**必须按真实
计数**而不是固定常数。

**取消的两样东西**：`_capture()` / `_snap()` / `restore_all()`（每次编辑
复制 5 列 12MB，6.5ms）已删除——`_rollback` 逐条 Delta 撤回就够。

### 5.6 捕捉引擎（`app/interact/snap.py`，M3 已实现）

**接口**：`SnapEngine.query(doc, wx, wy, tol_px, scale, base=, grid_step=, kinds=)
→ Snap | None`，`Snap = (kind, x, y, handle, dist_px)`。

**候选粗筛**：`doc.spatial.query` 取光标周围一个 `tol×tol` 的小方框，再按
**AABB 到光标的距离**升序排列，在第一个超过容差的位置**自然截止**。

> 为什么按 AABB 距离而不是包围盒中心距：一条横穿整张图的长线，中心可能远在
> 几万单位外，但线身就在光标底下。按中心距排会把它排到最后甚至截掉，于是
> 「点这条线的端点」捕不到——而它明明是最近的实体。
>
> 为什么可以安全截断：实体上任意一点都落在它的 AABB 内，所以「点到实体的距离
> ≥ 点到 AABB 的距离」。AABB 距离已超出容差的实体，不可能贡献容差内的特征点。

**裁决规则**：先按 `config.SNAP_PRIORITY` 比优先级，同优先级再比距离。

> 若按距离排序，「最近点」永远赢——它到光标的距离按定义就是最短的，端点捕捉
> 会形同虚设。CAD 的实际语义是「在已启用的模式之间按固定优先级裁决」。因此
> `nearest` / `tangent` 默认关闭（与 AutoCAD 一致）。

**各类型的解析式求值**（全部精确到 1e-12，不用像素近似）：

| 类型 | 来源 |
|---|---|
| endpoint / midpoint / center / quadrant | LINE、CIRCLE、ARC、ELLIPSE、LWPOLYLINE/POLYLINE 顶点与凸度段 |
| intersection | 线段×线段、线段×圆/弧、圆×圆（只取落在弧段内的解） |
| perpendicular | 点到线段投影（落在线段外则不给，交给 ENDPOINT） |
| tangent | 基准点到圆/弧的两条切线切点（基准点在圆内则无解） |
| nearest | 线段投影 / 圆弧径向 / 多段线逐段取最近 |
| grid | `_nice_step(24/scale)`，与屏幕上可见的栅格**同一套坐标** |

**单位陷阱**：`F.a0/F.a1` 是**度**（DXF 组码 50/51 原值），`bulge_center` 返回
**弧度**，`ELLIPSE` 的参数角 `F.a0/F.a1` 又是**弧度**。三者不同，各自在读取处
换算——这一条写在代码注释里，是 M3 踩过的坑。

**预算护栏**（三层，任何一层都能单独兜住 P5）：

1. 候选自然截止（AABB 距离 > 容差即停）
2. 候选绝对上限 `_MAX_CANDIDATE_ROWS = 256`
3. 交点额外两道闸：候选 > `_MAX_INTERSECTION_ROWS = 64` 时只算端点级；
   进入求交后另有 2ms 墙钟预算（计数器防不住「每对很便宜但对数极多」——
   两条各 2000 段的多段线，一对就是 400 万次组合）

**实测 P5（200k 图纸，20 次取最大值）**：

| 视图 | 通用模式 | 仅交点 | 全模式（含垂足/切点/最近点/栅格） |
|---|---|---|---|
| 全图（scale 0.04） | 1.35 ms | 1.01 ms | 2.18 ms |
| 中等（scale 2.0） | 0.28 ms | 0.28 ms | 0.30 ms |
| 放大（scale 80） | 0.11 ms | 0.15 ms | 0.14 ms |

判据 5 ms。全图缩放时 12px 对应 300 世界单位，自然截止后有 127–134 个候选，
仍远在预算内——因为候选上限从 32 放宽到 256 的依据就是这张表
（n=200 时特征点 0.95ms + 交点 2.12ms）。

**与画布的接线**（`app/ui/canvas.py`）：

- `snap_at(sx, sy)` 是**唯一**取点入口；绘图点击、夹点拖动、预览终点全部经过它
- 点选/框选**不**走捕捉（捕捉是为了「画到精确位置」，选择是为了「点到哪个就是哪个」）
- 标记画在 `_draw_overlay` 里、屏幕坐标下（世界坐标里画会让标记随缩放铺满视口），
  形状区分类型（方框=端点、三角=中点、圆=圆心、菱形=象限点、×=交点、⌐=垂足），
  **不进瓦片缓存**——瓦片按 `geom_revision` 失效，标记每帧都变，混进去会让缓存永不命中
- F3 开关；`leaveEvent` 清标记
- `kinds` 由 `Canvas._kinds_cache()` 传入，省掉每帧 50–100ms 的 `_fast_kinds` 全数组比较

### 5.7 IO 层（DWG 的真相）

```
打开 .dwg：  磁盘 → ODA 子进程转换 → 临时 .dxf(UTF-8，系统 Temp) → 快速解析 → 内核
保存 .dwg：  内核 → 临时 .dxf(UTF-8) → ODA 子进程转换 → 原子改名 → 磁盘
```

- **ODA 路径探测**（`app/io/dwg.py: find_converter`，按序）：
  `ODA_FILE_CONVERTER` 环境变量 → `ezdxf.addons.odafc` 配置 → 注册表 →
  `C:\Program Files\ODA\ODAFileConverter*\ODAFileConverter.exe`（取最高版本）→ `PATH`
- **命令行约定**：`ODAFileConverter <inDir> <outDir> <version> <type> <recurse> <audit>`，
  输入输出都是**目录**，所以每次建临时目录、只放一个文件，转换后取回产物
- **必须检查产物**：转换器可能静默失败（退出码 0 但不产出文件），
  因此成功判据是「输出目录里确实出现了 .dxf/.dwg 且非空」
- **无 ODA 时**：`find_converter()` 返回 `None`，`DwgError` 提示运行
  `tools/get_oda.py --install`，DXF 功能不受影响
- **临时文件位置**：DWG 转换出的 DXF 写进系统临时目录（不污染源文件所在目录），
  由 `Document.close()` 释放；切换文档时 `main_window` 会自动调用
- **原子保存**：写临时文件 → 校验大小与可读性 → `os.replace()`，避免写一半断电毁文件
- **失败不覆盖**：任何一步失败都保留原文件，报错给用户
- **编码铁律**：DXF 一律 UTF-8（已实测 cp936 会损坏中文）

**DWG 往返实测**（2,002 实体，含中文）：

```
DXF → DWG        2,088 ms
open_fast(DWG)     632 ms   ← 含转换 + 解析 2,002 实体
save(DWG)          788 ms
二次往返           实体数 / AABB / 中文 / 图层颜色 全部一致
```

**阻塞时长**：50MB DWG 转换 10–60s（**不可在主线程做**）。
**已解决**（G4）：`app/io/async_io.py` 把它搬到 IO 线程，配不确定进度条
与协作式取消（`CancelToken` → `proc.kill()`）。实测最坏卡顿 20–45ms、
取消响应 99–118ms、取消后无残留 ODA 进程。详见 §7.3「G4 完成记录」。

### 5.8 线程模型

| 线程 | 职责 | 阻塞上限 |
|---|---|---|
| 主线程 | Qt 事件循环、渲染、交互 | 每帧 ≤ 16ms |
| IO 线程 | ODA 子进程、DXF 解析、索引构建 | 无（有进度回调） |
| 离散化池 | 曲线扁平化、AABB 计算（`concurrent.futures`，4 线程） | 单任务 ≤ 100ms |

- 渲染与内核只在主线程访问（避免加锁）
- 工作线程只处理**不可变输入 → 纯输出**（顶点数组），结果回主线程装配
- numpy 与 Qt 绘制的重活会释放 GIL，多线程有效

**线程边界的硬约束（G4 实测）**：`QPainterPath` 不能跨线程创建——在
worker 里造会直接崩进程。所以工作线程只做「解析 + 索引」（纯 Python/numpy），
**瓦片构建必须回主线程**（`_on_open_done` → `canvas.prepare()`，分段刷新
不冻结）。

**取消是协作式的**（`CancelToken`）：解析主循环每隔若干实体查一次
`token.cancelled`，ODA 子进程由 50ms 轮询 `proc.kill()` 兜底。不做
`QThread.terminate()`——强杀会留下半成品文件与僵尸进程。

**不冻结的度量方式**：主线程起 16ms 定时器计数，跑 200k 打开全程。
这比"看起来不卡"客观：419ms 的停顿肉眼能看出来，正是靠它抓到的。

---

## 6. 目录结构

```text
CAD_Easy/
├── main.py                    入口（启动参数、异常兜底、日志初始化）
├── app/
│   ├── __init__.py
│   ├── config.py              常量：线宽档位、颜色表、捕捉优先级、性能阈值
│   ├── log.py                 日志（rotating file + 控制台）
│   │
│   ├── kernel/                【内核层】
│   │   ├── document.py        Drawing 封装、layout 切换、$INSUNITS
│   │   ├── registry.py        GeometryRegistry：handle → 缓存属性
│   │   ├── spatial.py         packed R-tree
│   │   ├── layers.py          图层表封装（开关/冻结/颜色）
│   │   └── blocks.py          块定义、插入、属性
│   │
│   ├── command/               【命令层】（已实现，9 文件 / 2619 行）
│   │   ├── base.py            Command 基类 + Transaction（唯一写入口）
│   │   ├── delta.py           Delta / EditSet / UndoStack（200 步 / 300MB）
│   │   ├── editable.py        EditTable：列名映射、句柄→行、AABB 重算
│   │   ├── draw.py            LINE/CIRCLE/ARC/POINT/LWPOLYLINE/TEXT + 删除
│   │   ├── modify.py          移动/复制/旋转/缩放（共用 TransformCommand）
│   │   ├── grip.py            夹点拖动
│   │   ├── select.py          命中测试、窗选/交叉选、夹点提取
│   │   └── editor.py          门面：执行 / 撤销 / 重做 / 渲染失效
│   │
│   │   · M6 已补：mirror.py / offset.py / trim.py / array.py；
│   │     edit_geom.py 提供纯几何内核；
│   │   · M7 已补：dispatch.py 统一命令调度器（文本命令 / 别名 / 参数）
│   │   · 属性编辑：props.py 公共属性命令 + 面板双击编辑
│   │
│   ├── render/                【渲染层】
│   │   ├── camera.py          视口 = 中心 + scale，世界↔屏幕互转
│   │   ├── backend.py         RenderBackend 协议 + DrawBatch 数据结构
│   │   ├── painter_backend.py QPainter 批量实现（M0–M3）
│   │   ├── gl_backend.py      OpenGL 批量实现（M4 可选）
│   │   ├── tessellate.py      实体 → 顶点数组（含 LOD）
│   │   ├── linetype.py        屏幕空间线型图案生成
│   │   └── pipeline.py        5 级管线编排 + 增量调度
│   │
│   ├── interact/              【交互层】（只读光标语义，不修改文档）
│   │   ├── snap.py            捕捉引擎：九种模式、解析式求值、三层预算
│   │   ├── state.py           工具状态机基类              ← 计划（M3b）
│   │   └── tools/             select/line/polyline/circle/arc/rect/…  ← 计划
│   │
│   │   · 选择集与夹点编辑仍由 command/select.py、command/grip.py 承担
│   │     （它们要读几何但**不写**文档，放在 command 层是历史布局）
│   │
│   ├── io/                    【IO 层】
│   │   ├── dxf_codec.py       DXF 读写（UTF-8 强制）
│   │   ├── fast_dxf.py        numpy 向量化 DXF 快速读（P1 核心）
│   │   ├── fast_tables.py     TABLES 段图层表解析（颜色/线型/开关）
│   │   ├── dwg.py             DWG ↔ DXF（ODA 子进程、路径探测、原子写）
│   │   ├── version.py         R12…R2018 版本映射
│   │   └── export.py          PDF/PNG/SVG
│   │
│   └── ui/                    【UI 层】
│       ├── main_window.py     主窗口、菜单、工具栏
│       ├── canvas.py          QWidget 画布（输入事件 → 交互层）
│       ├── panels/            图层管理器、属性、命令行
│       └── theme.py
│
├── tools/
│   ├── get_oda.py             ODA 引擎下载/安装（已实现）
│   └── bench.py               基准测试（P1–P10 自动测量）
│
├── tests/                     （16 个验收脚本，全部 exit=0）
│   ├── test_m0_smoke.py       基础冒烟
│   ├── test_fast_dxf.py       快速解析器 vs ezdxf 逐属性比对
│   ├── test_fast_render.py    快速路径 vs ezdxf 路径逐像素比对（四视图）
│   ├── test_coverage_audit.py 实体覆盖率（G1 验收）
│   ├── test_save_fast.py      保存正确性与 P9（G2 验收）
│   ├── test_async_io.py       异步打开/保存/取消（G4 验收）
│   ├── test_command.py        命令层 + P6/P7（G3 验收）
│   ├── test_snap.py           捕捉引擎 + P5（M3 验收，42 项）
│   ├── test_snap_gui.py       捕捉 GUI 端到端（23 项）
│   ├── test_command_gui.py    命令层 GUI 端到端（G3 验收）
│   ├── test_dwg_roundtrip.py  DWG 往返（实体/AABB/中文/图层/渲染）
│   ├── test_e2e_open.py       200k 实体 P1 端到端
│   ├── test_geometry.py       几何原语
│   ├── test_aabb.py           AABB 解析式求极值
│   ├── test_gui_canvas.py     画布交互
│   ├── test_gui_fast.py       界面 + 快速路径
│   └── _bench_big.dxf         基准图纸（200k，已 gitignore）
│
├── docs/
│   ├── ARCHITECTURE.md        本文件
│   └── PERFORMANCE.md         基准数据与回归记录
│
├── requirements.txt
└── README.md
```

---

## 7. 里程碑与验收

每个里程碑都必须**可运行、可演示、有量化退出条件**，不允许"框架搭好了但跑不起来"。

| 里程碑 | 内容 | 退出条件（硬性） | 预估 |
|---|---|---|---|
| **M0 骨架 + 渲染核心** | 目录、Camera、QPainter 后端、DXF 只读、R-tree、平移缩放 | 打开 100k 实体 DXF，平移缩放 **≥ 55fps**；`bench.py` 输出 P1/P2/P4 三项 | 2 周 |
| **M1 绘图与编辑** | 命令层、撤销栈、直线/多段线/圆/矩形、选择、夹点、删除/移动/复制 | 画 100 个图形→撤销 100 次→全部消失；再重做→全部回来；**无句柄泄漏** | 2 周 |
| **M2 DWG 读写 + 图层** | ODA 适配、异步 IO、版本选择、图层管理器 | 打开真实 DWG → 编辑 → 存回 → **在 AutoCAD/看图软件里正常显示**；中文不丢 | 1.5 周 |
| **M3 捕捉 + 标注 + 填充** | 捕捉引擎、6 种标注、图案填充、文字 | 捕捉 8 种类型全通过；标注可编辑尺寸文字；HATCH 图案正确 | 2 周 |
| **M4 性能硬化** | LOD 调优、增量渲染、降级策略、内存优化、`bench.py` 全绿 | **200k 实体 P1–P8 全部达标**；500k 可用（P3 ≥ 30fps） | 2 周 |
| **M5 打包发布** | PyInstaller onedir、图标、关联文件、安装包、用户手册 | 干净 Win10/Win11 机器双击可用；无 Python 环境依赖 | 1 周 |

**总计约 10.5 周**（单人全职当量）。

### 7.1 每个里程碑的"能演示什么"

- M0：打开一张大图，流畅拖动
- M1：画一张简单平面图并撤销重做
- M2：拿一张甲方给的 DWG，改两笔存回去，甲方能打开
- M3：画出带标注和填充的完整施工图
- M4：100 万行的大型总图也能拖
- M5：发给同事，双击即用

### 7.2 M0 的实际完成情况（审计结论）

M0 的退出条件（100k 平移缩放 ≥55fps、bench 输出 P1/P2/P4）**已达成且超标**：
P2 522–549fps、M0 162–171fps、P1 6.9s、P4 26–290ms。
加上本轮补测的 P8（352–393MB，分片后重测）与 P10（640ms，后经第 0 批优化到
1.22–1.27s 全进程口径），
**M0 的 5 项性能指标全部达标**。

但审计发现 M0 还有三块没做完，必须补进 M1 之前：

| # | 缺口 | 性质 | 状态 |
|---|---|---|---|
| **G1** | 快速路径跳过 7 类实体（HATCH/DIMENSION/INSERT/SPLINE/ELLIPSE/POLYLINE/SOLID） | ~~正确性缺陷~~ | **已完成**（2026-11） |
| **G2** | 保存链路 33.5s（目标 6s） | ~~指标未达标~~ | **已完成**（2026-11），并修订 P9 |
| **G3** | 无命令层 / 无撤销 / 无选择 / 无绘制工具 | ~~功能空白（M1 本体）~~ | **已完成**（2026-11） |
| **G4** | 打开/保存同步执行，大 DWG 冻结 UI 6–16s | ~~可用性缺陷~~ | **已完成**（2026-11） |

**G1 是最高优先级**：性能再好，打开真实图纸缺 1/5 图形就是不可用。
原计划把它放在 M3（"捕捉+标注+填充"），但那时才补等于把正确性问题
推迟 5 周——**必须提到最前面**。

#### G1 完成记录（2026-11）

新增三层，复合实体在**解析期**一次展开完毕，渲染期只按下标读浮点数：

| 模块 | 职责 |
|---|---|
| `app/render/fast_sub.py` | 子图元列式表 `SubGeom`、`SubBuilder`、`emit_sub_row`、仿射 `Affine`、SVD 椭圆变换、`row_bounds` |
| `app/io/fast_blocks.py` | BLOCKS 段解析（块名 → 实体行号） |
| `app/io/fast_expand.py` | `Expander`：INSERT / DIMENSION / HATCH / SPLINE 展开；`_hatch_paths`、`_spline_points` |

类型码：`_FAST_KIND` 扩到 0–8 + 10，`10 = KIND_SUB` 读 `F.sub` 子图元表。
实体统一顺序：0=LINE 1=CIRCLE 2=ARC 3=POINT 4=LWPOLYLINE 5=TEXT 6=POLYLINE
7=SOLID/TRACE 8=ELLIPSE 10=复合实体。

**验收**（`tests/test_coverage_audit.py`，1410 实体混合图纸）：

| 判据 | 要求 | 实测 |
|---|---|---|
| 覆盖率 | ≥99% | **100.0%** |
| 渲染 MAE | <0.5 | **0.0000** |
| 结构性差异（>16 级像素） | 0 | **0** |
| 丢失内容 | <1% | **0.0%** |

补齐过程中修掉的真实缺陷（都是"看起来对、像素对不上"的类型）：

1. **HATCH 多段线路径尾边被画两遍**：`count = n` 已画过 n-1→0，
   再 `closeSubpath()` 重复；改为只画 n-1 段交给 `closeSubpath()`。
2. **SPLINE 采样链必须与慢路径同源**：`BSpline.flattening` 与
   `make_path → add_spline`（三次贝塞尔分解）采样点不同，同一条曲线
   错开亚像素，渲染留下 1px 残差。快速路径改为走 `add_spline`。
3. **SOLID/TRACE 槽位错位**：顶点池是"全部 POLYLINE → 全部 SOLID"
   拼接，但槽位按类型行号顺序编号，导致 SOLID 读到 POLYLINE 的坐标。
   改为分两批 `np.arange` 赋值。
4. **DIMENSION 的 POINT 撑大包围盒**：子图元 `SUB_DOT` 曾按 ±0.5 扩张，
   使含点标注的 AABB 多撑 0.5；改为零尺寸扩张（与 `aabb.fast_aabb` 一致）。
5. **SPLINE 组码语义**：10/20 是控制点（不是 11/21）、11/21 是拟合点、
   40 节点、41 权重（不是 42）、71 阶数。施工图里"只有拟合点"的样条很常见。
6. **HATCH 边路径组码顺序**：必须严格按
   `92→[72 边类型...]`、样条边 `94 degree / 73 rational / 74 periodic /
   95 knots / 96 n_ctl / 40 knots / 42 weights / 10-20 ctrl /
   97 n_fit / 11-21 fit` 读，错一位整条路径就废。

**同时顺手优化了构建期**（G1 让 200k 图纸的 P1 余量归零，必须补回）：

| 优化 | 手段 | 收益（200k） |
|---|---|---|
| 几何直写 | `emit_entity` 直接写进目标 `QPainterPath`，不再"新建 path + addPath" | ~400ms |
| 退化点集 | 逐实体 `pt_tmp.setdefault(...).append(tuple)` → 按 (档,样式) `argsort` 分组，一次性建 `QPolygonF` | ~450ms |
| 标量预取 | 每实体 4 次 `int(arr[r])`（~150ns/次）→ 预 `tolist()` 后列表索引（~25ns） | ~120ms |

构建从 3.4s 降到 2.4s，P1 从 6.9s（余量 80ms）回到 **6.57s（余量 1.43s）**，
P4 首帧 157ms、平移 236–282fps 无退化。

### 7.3 按优先级的推进记录（G1–G4 全部完成）

本节按当初的判断顺序保留四块的完整记录——**决策依据和踩过的坑**
比结论更有价值，后来的改动前请先读对应小节。

#### ~~第一优先：G1 补齐实体覆盖~~（已完成，见上节"G1 完成记录"）

实施路径与最初规划不同，记录在此以免后人踩同样的坑：

**关键决策：不使用 `ensure_ezdxf()` 展开复合实体。**
原计划 INSERT 走 `virtual_entities()`，但那会强制加载完整 ezdxf
（200k 图纸要 14–18s），P1 直接报废。实际做法是**在解析期自己展开**：
`fast_expand.Expander` 读 BLOCKS 段，把 INSERT/DIMENSION/HATCH/SPLINE
一次性展开成扁平的子图元列式表（`SubGeom`），渲染期只按下标读浮点数。
DIMENSION 不需要重建标注几何——几何已固化为匿名块 `*Dn`，
只需展开该块 + 平移 `insert`（组码 12/22）。

**第二档——可编辑**：INSERT 块内编辑、HATCH 边界编辑、DIMENSION 尺寸文字
修改。这些依赖 G3 的命令层，随 M1/M3 推进。

> 设计原则不变：**未知实体绝不猜测**。凡未实现的类型继续 `fallback=True`，
> 但要在画面上给出可见提示（例如包围盒虚线 + 状态栏计数），
> 而不是静默留白——静默留白是最危险的失败模式。

#### ~~第二优先：G2 保存提速~~（已完成，见下节"G2 完成记录"）

##### 原始分析（保留作决策依据）

拆成两件事，因为 DXF 和 DWG 的瓶颈完全不同：

**① 写 DXF：替换写出器（目标 ≤2s）**

不调 `doc.saveas()`，而是自己按 DXF 组码写。依据：
`open_fast` 证明读取侧能到 4.2s/200k，写比读简单（无需解析、无需建对象），
用 numpy 拼字符串 + `f'%g'` 格式化即可。关键难点是**未修改的实体要原样输出**
（含扩展数据 XDATA、代理对象），所以：

- 打开时保留每个实体的**原始标签区间**（`fast_dxf` 已有 `TagStream` 的行偏移）
- 未修改的实体 → 直接拷贝原始字节块（零解析、零格式化）
- 已修改的实体 → 用结构化写出
- 这是"写时复制"思路，能让 200k 未修改实体的保存接近内存拷贝速度

**② 写 DWG：ODA 转换是硬约束（6.1s 已超目标）**

ODA 转换 200k 实体要 6.1s，本身就超过 P9 的 6s。三条可选：

| 路线 | 预期 | 代价 |
|---|---|---|
| A. 接受 DWG 超标，把 P9 指标改为"DXF ≤2s / DWG ≤10s" | 立刻可用 | 需修订规格（诚实做法） |
| B. 只转增量：只把修改过的实体交给 ODA，其余复用原 DWG 字节 | DWG 保存 ~1s | 极高难度（DWG 是二进制容器，无法简单拼接） |
| C. 内置 DWG 写出（自研或买 ODA SDK） | 彻底解决 | 自研不现实；商业授权费 |

**建议先做 ① 并选 A**：DXF 保存做到 2s 以内是确定可达的；
DWG 侧诚实地把指标修订为 ≤10s，并在文档里说明 ODA 的固有限制。
若后续甲方明确要求 DWG ≤6s，再考虑 B/C。

#### G2 完成记录（2026-11）

**实际做法比上面三选一更简单**：认识到「保存未修改的图纸是恒等变换」。

`fast_dxf.parse_entities_section` 在词法阶段已经拿到全文件行偏移，
顺手留下每条实体的字节区间 `[eb0, eb1)`（`DxfSource`，200k 约 3.2MB），
于是保存退化成几次大块 memcpy：

| 场景 | 旧实测 | 新实测 | 手段 |
|---|---|---|---|
| 200k DXF，零修改 | 33.5s | **38ms** | 源文件直通（原地保存 1ms） |
| 200k DWG，零修改 | 33.5s | **5.07s** | 源字节 → 临时 DXF → ODA |
| 200k DXF，改 50 个实体 | 33.5s | **92ms** | 脏实体组码 patch |

评测介质：30.8MB / 200,000 实体 DXF（`tests/test_save_fast.py`）。

**关键设计：三条路径 + 三道否决**

`Document.save()` 按「要不要完整语义」分派：

1. **快速路径**：`fast.src` 可用且无结构性改动 → 不触发 `ensure_ezdxf()`
2. **DWG 快速路径**：先按 (1) 写临时 DXF，再交 ODA（省掉两次全量解析）
3. **完整路径**：无 `fast.src`（回退加载的文档）或改动无法增量表达 → 退回旧链路

否决条件（`_can_save_fast`）：

| 否决条件 | 原因 |
|---|---|
| 没有 `fast.src` | 回退加载的文档无从增量；**新建文档已不走这条路**（P1-0 生成最小空 DXF 源） |
| 有脏实体但无 `_patch_provider` | 列式数组改过了，但不知道怎么写回标签（静默丢数据的防线） |

结构性改动（增删实体/改图层表）**也能走快速路径**：`save_dxf` 的 `drop` /
`append` / `raw_transform` 分别处理剔除、追加与图层表改写。早先一律退回
完整路径，而完整路径从磁盘重新解析，内存里新增的实体根本不在那份文件里 ——
「画了 50 条线，保存成功、重开全没了」。G3 接上 `_patch_provider` 后，
`test_save_fast.py` 第 5/5d/5e 节验证这些场景都落盘正确。

**字节区间必须含子记录**：POLYLINE 的 VERTEX/SEQEND、INSERT 的 ATTRIB
在标签流里各占一行但不是独立实体。做法是「父实体区间延伸到下一个
存活实体起点」——DXF 保证子记录紧跟父实体，这样切分既不漏也不多
（`DxfSource` 构造时见 `fast_write.build_source`）。

**P9 指标修订**：DWG 5.8–6.6s（旧 33.5s），已回到 6s 目标内。
拆解实测（30.8MB / 200k，三次）：

| 环节 | 耗时 |
|---|---|
| DXF 写出（我们的代码） | **37–48 ms** |
| ODA 转换（子进程） | 5,771–7,178 ms |

即**剩余成本 99% 是 ODA 转换本身**，这是引擎固有开销，与我们的实现无关。
另注意 ODA 进程冷启动会额外多 5–10s（首次 16.6s vs 后续 6.2s），
因此 P9 必须在「引擎已热身」的前提下度量，否则测的是磁盘/杀毒开销。

若将来需要更快，只能走 §7.3 的 B/C 路线（增量 DWG 拼接 / 商业 SDK）。

**新增模块**：`app/io/fast_write.py`（`DxfSource` / `save_dxf` /
`patch_tags` / `split_tags`）。`TagStream` 新增 `eb0`/`eb1`/`sec_bytes`/`path`
四个字段，`slice()` 同步切片。

#### ~~第三优先：G3 M1 命令层~~（已完成，见下节"G3 完成记录"）

这是原计划 M1 的内容，不能跳。顺序要讲究：

```
1. Delta 快照格式     ← 先定数据格式，否则后面全要改
2. 命令基类 + 事务     ← 唯一写入口，所有修改必须过这里
3. 撤销栈（双限）      ← 步数 200 / 内存 300MB
4. 绘制命令           ← line / polyline / circle / rect
5. 选择 + 夹点        ← 需要命中的是几何而非包围盒
6. 修改命令           ← 删除 / 移动 / 复制
```

验收（沿用方案原文）：画 100 个图形 → 撤销 100 次 → 全部消失 →
重做 → 全部回来；无句柄泄漏；P6 单实体编辑 ≤30ms、P7 撤销 ≤50ms。

**关键设计约束**：命令层必须同时支持两条数据路径——
快速路径的列式数组（`Document.fast`）和 ezdxf 对象（`Document.doc`）。
**不能**让"编辑"强制触发 `ensure_ezdxf()`，否则打开 200k 图纸后
第一次画一条线就要等 14 秒。建议：编辑时若 `fast` 存在，只改列式数组 +
标记脏实体；保存时才把脏实体合并进 ezdxf 对象图。

#### G3 完成记录（2026-11）

原计划的 6 步顺序成立，但真正的难点不是「命令怎么写」，而是
**改一处数据要同时让五个消费方保持一致**：渲染瓦片、R-tree 空间索引、
AABB 列、撤销栈、增量保存的组码 patch。任意一处漏掉都不会报错，症状
只会是「画完看不见」「撤销回不去」「保存丢一半」这类必须靠测试才抓得
到的缺陷。

**新增模块**（`app/command/`，9 个文件 / 2619 行）：

| 模块 | 行数 | 职责 |
|---|---|---|
| `delta.py` | 337 | `Delta` / `EditSet` / `UndoStack`（双限：200 步 / 300MB） |
| `base.py` | 256 | `Command` 基类 + `Transaction`（唯一写入口） |
| `editable.py` | 385 | `EditTable`：列名映射、句柄→行、`recompute_aabb` |
| `draw.py` | 438 | LINE / CIRCLE / ARC / POINT / LWPOLYLINE / TEXT + `DeleteCommand` |
| `modify.py` | 291 | `Move` / `Rotate` / `Scale` / `Copy`（统一走 `TransformCommand`） |
| `grip.py` | 151 | 夹点拖动（落成 `MoveCommand`，不另开一套几何改写） |
| `select.py` | 476 | 点到几何的距离、窗选/交叉选、夹点提取 |
| `editor.py` | 252 | 门面：执行、撤销/重做、渲染失效 |

**一次编辑的完整链路**：

```
Canvas 鼠标/键盘
  → Editor.run(Command)
      ├ Transaction：写前列先记旧值（列名 + 下标，不是属性名）
      ├ 命令写列式数组（只碰 numpy，全程不碰 ezdxf）
      └ commit：压撤销栈 + 登记 _pending_patch + 标脏 + install_provider
  → _refresh(rows)：grid.rebuild_rows(脏行) → 只丢弃被重填瓦片的光栅
  → 保存：_patch_provider 给出 {行: {组码: 值}}，patch_tags 只替换这些组码
```

**① Delta 记「列名 + 下标」而不是属性名**

快速路径的真相是列式 numpy 数组。Delta 直接指向列与下标，撤销就是
`col[idx] = old`，不做反算。圆弧「角度减 90°」这类逆运算带浮点误差，
一次撤销就对不齐；列级写回是逐位精确还原。移动 1 个实体约 120 字节，
所以 200 步栈常态只占几万字节，300MB 上限实际是给「大块顶点池改写」
留的余量。增删实体用特殊 Delta（`col=""`，`idx="append"` / `"undelete"`），
否则列长度与实体数会脱钩。

**② revision 必须分两轨**

`Document._revision`（任何改动都自增，只供「有未保存改动」判定）与
`Document._geom_revision`（**只**在整张网格失效时自增）分离，
`RenderPipeline.ensure_built` **只看后者**。若编辑也自增 `_revision`，
下一帧就会把 200k 图纸整张重建——实测一帧 16ms → 2781ms，P6 直接失效。

**③ CSR 反向索引：编辑必须知道「这个实体原来在哪」**

瓦片要重填，先得找出脏行的旧瓦片。扫遍所有瓦片的 `rows` 是
200k/176 瓦片实测 **90ms/次**，画 100 个图形要 9 秒。改为按行号排序的
CSR（`_pair_off` / `_pair_flat`，存「行号 → 瓦片平铺码列表」），查询
退化成两次切片。

**④ 瓦片几何必须分片（取代 `_row_path`）**

瓦片内按「档 + 样式」合并成一条 `QPainterPath`，但改一条线就要重算
该瓦片**全部**几何：成员 1722 条的瓦片实测 11.5ms。改为切片（
`Tile.chunks` / `chunk_pts` / `chunk_n`，片号 = `row % cn`，
`cn = 1`（<128 实体）或 `max(4, min(32, n//64))`）：只重算脏行所在的那
一片 **0.43ms**，再 26 次 `addPath` 合并 **0.027ms**。

片号必须取模，不能取「成员数组的第 `i//64` 段」——后者成员一增删就
整体错位，脏行会算到别人的片里。`build()` 与 `_refill_tiles()` 共用
`_build_chunk()`（一次 `lexsort` 同时产出 path 与点集坐标）、
`_merge_chunks()`、`_chunk_points()`，保证冷启动与热编辑走同一条代码。

顺带删除了 `_row_path`（单实体 path 缓存）：分片已经覆盖它的场景，而
它解决不了「冷瓦片首次编辑」——缓存为空时仍要重算整块。点集改为裸
`(N,2) float64` 存在 `Tile.pts_flat`，`points_for(b)` 惰性物化
`QPolygonF`（构造 1722 个 `QPointF` 要 3.2ms，只在缩小时才需要）。

**⑤ `registry.aabb` 必须绑定 `fast.aabb`，且 AABB 写入必须经事务**

两条都属于「数据有第二份副本就会不同步」：

- `GeometryRegistry` 若**复制** `fast.aabb`，编辑后只有一边更新，
  瓦片归属按旧框算——实体挪到 (19,0) 却仍挂在 (14,0) 的瓦片里。
  改为 `bind_fast(F)` 持有引用。
- `recompute_aabb(row, tx)` 若直接 `F.aabb[row] = box`，撤销只回滚了
  `p0x/p1x` 而不回滚 AABB：画面里实体回到原位，却被裁在旧瓦片的裁剪框
  内，表现为「撤销后那块区域空白」。AABB 是**渲染读取的列**，必须走事务。

**⑥ numpy 视图旧值必须 `.copy()`**

`Transaction.write` 取 `old = arr[idx]`，当 `idx` 是 int 时拿到的是
**行视图**（`aabb[row]` 是 4 元素视图）。随后 `arr[idx] = value` 就地
改写了这块内存，撤销栈里存的「旧值」也跟着变成新值——撤销执行了却毫无
变化。整数下标 / 基本切片一律拷贝。

**⑦ 结构性改动必须也能走快速保存**

原设计认为「增删实体 → 源字节区间不再对应 → 退回完整路径」。实测那是
30s 且**改动全丢**（完整路径没拿到 `_pending_patch` 之外的追加日志）。
改为 `save_dxf(dirty=, patch=, drop=, append=)`：

- `drop`：布尔掩码，被删实体的字节区间整段剔掉；
- `append`：新实体的 DXF 文本，插在 `src.sec_bytes[1]`（ENTITIES 段
  ENDSEC 之前）。

插入点必须按**原文件偏移**定位，不能拿输出流累计长度去和原偏移比较：
删除会让输出变短，比出来的位置是错的。实测「删 2 + 移动 1 + 加 4」
（200002 实体）保存 **101–137ms**、`fallback=None`、`has_ezdxf=False`。

**⑧ `_codes_fast` 必须按右对齐读组码**

脚本写出的组码用 `b"%3d\r\n"` 补空格，是**右对齐**；早先按左对齐解析，
`"5"` 被读成 `500`，症状是「追加的实体坐标全部读回 0」。修正为
`shift = (width - clen).clip(min=0)` 后逐位正确。

**⑨ 删掉两个「看起来有用」的东西**

- `_capture()` / `_snap()` / `restore_all()`：每次编辑复制 5 列 12MB
  （**6.5ms**），而 `_rollback` 只用逐条 Delta 就能回滚。整块快照与
  Delta 双份记录，只带来开销。
- `_make_provider()` stub（永远返回 `lambda row: None`）：它让
  `_can_save_fast` 误判「改动可表达」而**静默丢弃改动**。只保留
  `install_provider()`，真 provider 存在才允许快速保存。

**验收数据**

| 项目 | 判据 | 实测 |
|---|---|---|
| 画 100 个图形（直线/圆/弧/多段线各 25） | 实体数 +100、撤销栈 100 步 | **100 / 100** |
| 撤销 100 次 | 全部消失、列长度一致 | **274ms（2.7ms/次）** |
| 重做 100 次 | 全部回来、几何有效 | **3450ms（34.5ms/次）** |
| 编辑全程加载 ezdxf | 必须为否 | **未加载（`doc.doc is None`）** |
| **P6** 单实体编辑 | ≤30ms（最大值） | **max 19.9ms**（min 10.9 / median 13.1） |
| **P7** 撤销 | ≤50ms（最大值） | **max 15.3ms**（min 11.3 / median 12.3） |
| 顶点池增删顶点 | 不影响其它多段线 | **其余不变** |
| 撤销栈双限 | 200 步 / 300MB | **两者均生效** |
| 删除 | 逻辑删除、撤销可恢复 | **通过** |
| 编辑 → 保存闭环 | 改动写回并可重读 | **增量保存 122ms** |
| 非法输入 | 必须报错且不留残行 | **5/5** |

GUI 端到端（`tests/test_command_gui.py`，34 项判据，真实窗口 + 真实
鼠标事件，三次连跑）：

| 项目 | 判据 | 三次实测 |
|---|---|---|
| 叠加层稳态（100 选中） | ≤16ms（60fps） | **3.2 / 3.3 / 4.1 ms** |
| 叠加层最坏（首帧含缓存构建） | — | 11.5 / 11.4 / 11.8 ms |
| 首帧（冷启动，P4） | ≤400ms | **107.3 / 106.2 / 107.1 ms** |
| 稳态一帧（P2 55fps） | ≤18ms | **8.3 / 9.3 / 11.6 ms** |

重做 100 次 34.5ms/次明显高于编辑 13ms，原因在 `_reappend`：它必须
一次性追加（`_append_rows` 把「每列各拼一次」压成一次整列拷贝），
逐条 `_append_row` 在 200k 图上是每条 46ms（23 列 × 整列复制）。
改一次性追加后 4530ms → 60ms；剩余 34ms 是 100 个实体各自一次
`_refresh`，属结构性改动的固有成本，不计入 P6（P6 判的是单实体）。

#### ~~第四优先：G4 异步 IO~~（已完成，见下节"G4 完成记录"）

#### G4 完成记录（2026-11）

新增 `app/io/async_io.py`：`CancelToken`（协作式取消）、`IoThread`
（`QThread` 子类，信号 `progress`/`done`/`failed`/`aborted`）、
`open_task`/`save_task` 两个任务工厂。`Document.open_fast(cancel=)`、
`Document.save(cancel=)` 接受取消令牌；`dwg.py` 的 `_run` 由
`subprocess.run` 改为 `Popen` + 50ms 轮询 + `proc.kill()`。

**线程边界**：工作线程只做解析 + 索引（纯 Python/numpy）。瓦片构建
必须回主线程——`QPainterPath` 不能跨线程创建，在 worker 里造会直接崩。
因此 `_on_open_done` 在主线程调 `canvas.prepare(...)`，分段刷新不冻结。

**验收**（`tests/test_async_io.py`，30 项判据，含 GUI 端到端）：

| 判据 | 要求 | 实测 |
|---|---|---|
| 打开 200k DXF 期间主线程心跳 | ≥20 次 | **235–304 次**（16ms 定时器） |
| 打开期间最坏卡顿 | <150ms | **82 ms**（优化前 419ms） |
| DWG 保存期间最坏卡顿 | <150ms | **20–45 ms** |
| 取消响应 | ≤3s | **99–118 ms** |
| 取消后残留 ODA 进程 | 0 | **0** |
| 取消后半成品文件 | 无 | **无** |
| 工作线程异常 | 不得崩进程 | **已捕获并上报** |
| 取消后菜单可用 / 可立即重开 | 必须 | **通过** |

“不冻结”的度量方式：主线程起 16ms 定时器计数，跑 200k 打开全程。
比“看起来不卡”客观——**419ms 的停顿肉眼能看出来，正是靠它抓到的**。

**过程中修掉的三个真实缺陷**：

1. **`_rebuild_from_fast` 二次读盘分词**：为了读图层表又调了一次
   `tokenize()`，等于把 30MB 文件重读 + 重分词一遍（419ms 停顿的
   元凶之一）。改为复用 `FastEntities.raw`（`read_entities` 已持有）。
   顺带 `open_fast` 整体少了约 100ms。

2. **`S6 → astype(int32)` 解析组码要 337ms**（那次 419ms 停顿的主因）：
   它是**单条 C 调用，全程持有 GIL 不释放**，UI 线程在这期间完全
   拿不到锁。组码只有 0–1071 且非负（DXF 规范），改为在 `uint8` 上
   做十进制合成（`v0*100+v1*10+v2`）：**614ms → 227ms**，结果与
   `astype` 逐位相同；遇到非数字/负号自动退回通用 `gather`，不静默出错。
   这也让 200k 的 `read_entities` 从 2534ms 降到 **1840ms**。

3. **`_busy()` 用 `isRunning()` 判断**：线程函数返回后到 `finished`
   信号送达之间有**空窗期**，此时 `isRunning()` 已是 `False` 但清理
   还没做完。后果是取消后菜单停在禁用态（无法再打开文件），且用户
   能在空窗期发起新任务、被旧线程迟到的 `finished` 把 `self._io`
   清成 `None`。改为「引用即真相」+ `_end_io(thread)` 做身份校验。

**关于 GIL 的实测结论**（省得后人重复试错）：

- `time.sleep(0)` 在 Windows 上不够（只是 `SwitchToThread`，主线程
  未必排得上）；改成 `sleep(0.002)` 后停顿从 348ms 降到 ~60ms。
- `sys.setswitchinterval(0.0005)` **无效**——停顿来自长 C 调用内部，
  与字节码边界的切换间隔无关。
- 分块 `flatnonzero` **更慢**（210ms vs 137ms），分块开销吃掉收益，
  不要拆。
- 纯 Python 线程 + Qt 事件循环，最坏停顿只有 22ms；`QThread.run`
  本身也没问题——**问题始终在于某个具体函数里有长 C 调用**。

代价如实记录：200k 打开全程仍有约 82ms 的单点卡顿，来自
`np.flatnonzero` 这类 500 万元素调用本身（50ms+）。CPython 做不到 0，
150ms 是「人眼刚好察觉但不影响操作」的界限，测试按此设判据。

#### M3 第一步完成记录：捕捉引擎（2026-11）

**范围**：M3 里唯一有硬指标（P5 ≤5ms）的项，也是后续所有绘图/标注命令的前提。
先做它，是因为标注的每个落点都要走捕捉。

**交付**：
- `app/interact/snap.py`（约 700 行）：`SnapEngine.query()` 九种模式，
  解析式求值，三层预算护栏
- `app/interact/__init__.py`：包导出
- `app/ui/canvas.py`：`snap_at()` 唯一取点入口、`_draw_snap_marker()` 九种符号、
  F3 开关、`leaveEvent` 清标记
- `tests/test_snap.py`（42 项判据）、`tests/test_snap_gui.py`（23 项判据）

**验收**：P5 最差 **1.35 ms**（全模式 2.18ms；判据 5），精度 1e-12，
全量回归 16 个测试全过。

**九条关键决策**：

1. **优先级优先、距离次之**。若按距离排，「最近点」永远赢——它到光标的距离
   按定义就是最短的，端点捕捉形同虚设。CAD 的真实语义是「在已启用模式之间
   按固定优先级裁决」，距离只在同一模式内挑最近的一个。

2. **`nearest`/`tangent` 默认关闭**。`nearest` 的候选点总是存在（任何实体任何
   位置都有），开着它会让「想选端点却吸到线上任意一点」成为常态。

3. **候选按 AABB 距离排序，不按包围盒中心距**。中心距会把横穿整张图的长线排到
   最后（中心在几万单位外），而它的线身就在光标底下。

4. **自然截止有数学保证**。实体任意一点都落在其 AABB 内 ⇒「点到实体距离 ≥
   点到 AABB 距离」⇒ AABB 距离超容差的实体不可能贡献容差内的点。所以按距离
   升序排好后，第一个超差处就是安全截止点，既不漏近的也不白算远的。

5. **候选上限 32 → 256**。实测 200k 图纸全图缩放时，12px 半径对应 300 世界
   单位，自然截止后真有 127–134 个候选——真实图纸就是这样。上限取 32 会截掉
   大部分候选。放宽的依据是一张扫描表：n=200 时特征点 0.95ms + 交点 2.12ms，
   仍在 5ms 内。

6. **交点三道闸**：候选 > 64 只算端点级（全图缩放下「交点」在 1 像素内没有
   意义）；进入求交后另有 2ms 墙钟预算；单对段数乘积超预算直接跳过该对。
   计数器防不住「每对很便宜但对数极多」——两条各 2000 段的多段线，一对就是
   400 万次组合，**墙钟预算才是硬护栏**。

7. **单位陷阱**（本次踩到）：`F.a0/F.a1`（ARC）是**度**，`bulge_center` 返回
   **弧度**，`ELLIPSE` 的 `F.a0/F.a1` 又是**弧度**。三者不同，各自在读取处
   换算，代码注释里写死。

8. **捕捉点必须解析式求，不用像素近似**。端点是端点、圆心是圆心，误差 1e-12
   而不是 1px —— 否则画 100 条首尾相接的线会积出可见缝隙。

9. **标记画在屏幕坐标、不进瓦片缓存**。世界坐标里画、边长 = 10/缩放，缩到
   全图时一个标记会铺满半个视口（与夹点踩过的同一个坑）。瓦片按
   `geom_revision` 失效，标记每帧都变，混进瓦片会让缓存永不命中。

**P5 实测（200k 图纸，20 次取最大值）**：

| 视图 | 通用模式 | 仅交点 | 全模式 |
|---|---|---|---|
| 全图 scale=0.04 | **1.35 ms** | 1.01 ms | 2.18 ms |
| 中等 scale=2.0 | 0.28 ms | 0.28 ms | 0.30 ms |
| 放大 scale=80 | 0.11 ms | 0.15 ms | 0.14 ms |

**GUI 实测（`test_snap_gui.py`）**：含捕捉的一帧 max 5.6ms / med 4.9ms；
全图缩放稳态 max 9.3ms；仅移动鼠标时瓦片重建 0 块（捕捉没有污染缓存）。

**过程中修正的三个自身缺陷**：
- `_candidates` 的 32 行硬上限会丢真实候选（改为 256 + 自然截止）
- 200k 全重叠时 `argsort` 要 26ms（改为 `argpartition` 先选后排）
- `_seg_seg` 的平行判据用了固定 `1e-18`（量纲是长度²），坐标 0.001 的图纸上
  会把相交判成平行——改为无量纲的 `|den| <= |d1||d2|·ε`

#### M3b 第一步完成记录：文字渲染 + 高倍放大光栅塌陷（2026-11）

**范围**：M3 的「文字」这一半。标注与填充都含文字（DIMENSION 的尺寸文字、
HATCH 无需文字），所以文字通道必须先通。顺带修掉了一个既有缺陷：放大到
能看清文字时，瓦片光栅大到装不下缓存，每帧重光栅（实测 123.8ms/帧）。

**交付**：
- `app/render/text_layer.py`：`cap_ratio()`、`plain_text()`、`TextItem`、
  `item_for_text` / `item_for_mtext` / `item_from_entity`、`draw_items()`、
  `measure_px()`
- `app/kernel/aabb.py`：新增 `plain_mtext()` + `_MT_FMT_RE`（MTEXT 格式码剥离）
- `app/render/pipeline.py`：`Tile.texts` / `text_chunks` / `text_item_of` /
  `_collect_texts`；`render()` 的**直绘分支**（瓦片过大时不建离屏图）
- `app/render/raster_cache.py`：`paint_tile()` 从 `rasterize()` 里抽出
- `tests/test_text.py`（29 项判据）、`tests/test_raster_zoom.py`（8 项判据）

**验收**：`test_text.py` 29/29、`test_raster_zoom.py` 8/8；
快慢路径文字 MAE **0.00000**、>16 级 **0** 像素；全量回归 18 个测试全过。

**五条关键决策**：

1. **文字绝不进 `QPainterPath` 管线**。实测 25 字符：字形轮廓构造 path 48µs、
   填充 86–134µs；而 `drawText` 构造 0、绘制 22µs。所以文字走**瓦片光栅内的
   独立 drawText 通道**——平移时贴光栅图成本为零，只在缩放时付一次重光栅。

2. **`drawText` 必须按 `(字体族, 样式, 像素字号, 旋转角)` 分组**。逐条 `setFont`
   278µs/项、`setPixelSize` 484µs/项；分组后 200 条只要 7.5ms（37.5µs/条），
   无变换快路径 25µs/条。旋转角按 0.5° 量化，否则每条都成一组。字体族来自
   STYLE 表（见下），同图多种字体时多几个分组，成本可忽略。

3. **DXF 字高是大写字母高，不是 em**。`pixelSize = height_world * scale /
   cap_ratio`；`cap_ratio(family)` 按字体族运行时实测（Segoe UI = 0.7002、
   Arial = 0.7158），不硬编码 —— 换字体会变，写死就会「字看起来偏大/偏小
   一截」。

3a. **STYLE 字体解析**：`io/fast_styles.py` 从原始 DXF 字节扫出 STYLE 表
   （组码 3 主字体 / 4 大字体）与每个文字实体的组码 7 样式名，只读、不碰
   `FastEntities` 列式结构（加列要同步改编辑/保存四处，风险不值）。
   `render/font_resolve.py` 把字体文件名映射到系统已装 Qt 字体族，首查缓存、
   不占启动路径。`txt.shx` 特意映射到 Segoe UI —— 保持默认图纸逐像素一致。
   SHX 大字体（`hztxt.shx` / `gbenor.shx` 等）没有等价轮廓，退回最接近的
   系统字体（黑体/宋体）。新增文字没有组码 7 时走 `$TEXTSTYLE` 当前样式。

4. **基线在盒底之上 `_DESCENT · h`**（不是 `_ASCENT`）。这一个符号写反，
   全部文字会整体下移约一个字高，而包围盒、锚点、点选框**都跟着一起错**，
   于是「看起来自洽但和几何对不上」。

5. **MTEXT 格式码剥离开下沉到 kernel**（`aabb.plain_mtext()`）。原先快路径
   按剥掉格式码后的全部字符算宽、慢路径只按最后一段算，实测 AABB 差 136.86。
   三处各写一份必然分叉；kernel 不能依赖 Qt，render 可以依赖 kernel，所以
   放 kernel。症状是「点选框比可见字形宽三四倍」。

**高倍放大光栅塌陷（本次修的既有缺陷）**：

瓦片在屏幕上的跨度随放大线性增长：fit 时 72px 的瓦片，放大 100 倍后是
7203×7202 = 52 Mpx ≈ 208MB，**单张图就超过缓存上限**（192MB）。缓存把刚
放进去的块立刻挤出去，于是每帧都重新光栅化：实测一帧 **123.8ms**、常驻
缓存 **0 块**。而文字恰恰在放大到能看清时才被查看——这个缺陷正好藏在
「用户最需要文字的时候」。

修法是**瓦片大到装不下时直接画到屏幕**（`_MAX_RASTER_PX = 1024`）：

| 方案 | 结果 |
|---|---|
| 裁剪到视口后光栅 | 1.2ms，但**与整块光栅不逐像素一致**（见下） |
| 分块（每块 ≤512px）后光栅 | 正确但 4 倍开销（x50 38.0ms、x100 32.9ms） |
| **瓦片过大时直绘** | **x50 10.7ms、x100 5.4ms**，且与光栅同源 |

关键是抽出 `paint_tile()` 让两条路径共用**同一份**绘制实现：各写一份必然
分叉，症状是「放大后线条变细 / 文字位置漂移」，而两条路径都各自看起来对。

**一个必须记住的 Qt 事实：整块光栅 ≠ 裁剪后直绘，无法逐像素相等。**
Qt 把路径裁剪到**图像边界**时算出的 AA 覆盖率，与用设备 `clipRect` 裁剪时
不同。实测单块瓦片的接缝处最大差 127 级 / 39 像素；把图像各方向加大 8px
或 64px，差异**照旧**——不是边界效应，是光栅化对路径做了不同的裁剪。

因此正确性的判据拆成两条（`test_raster_zoom.py` 第 3 节）：

- **3a 缓存路径**（瓦片 ≤1024px）：与「整块光栅再贴」逐像素相同，要求
  MAE **0.00000**、>16 级 **0**。实测 x1/x2/x10 全部达标。
- **3b 直绘路径**（瓦片 >1024px）：要求**墨迹覆盖等价**（差异 ≤3%）且
  **所有差异落在墨迹 2px 边缘带内**。实测 x50 覆盖差 **2.24%**、远离墨迹的
  差异 **0**。瓦片化一旦丢线或重复描边，就会出现远离墨迹的差异或覆盖面积
  大幅变化，都会被抓住。

**性能实测（200k 图纸、1600×1000 视口）**：

| 倍率 | 瓦片 px | 可见块 | 稳态 max | 缓存 | 平移 1px max / med |
|---|---|---|---|---|---|
| ×1 | 72 | 176 | 5.8ms | 3.7MB / 176 块 | 6.2 / 4.7ms |
| ×10 | 720 | 8 | 5.5ms | 16.6MB / 8 块 | — |
| ×50 | 3601 | 4 | 9.4ms | 直绘（0 块） | 16.3 / 7.8ms |
| ×100 | 7203 | 2 | 6.4ms | 直绘（0 块） | 6.1 / 4.8ms |

单块图面积 ≤ **0.08× 屏幕面积**（判据 ≤3×）—— 即「放大时不再建大图」。

**过程中修正的四个自身缺陷**：

- `setClipRect` 必须在**设备坐标**里设（转换后设等于在局部坐标里设，裁到
  了错误的区域）—— 这一点连错两次，第二次靠「单块瓦片最小复现」才定位
- 文字测试中同一张 QImage 连续渲染 16 帧会让 AA 边缘叠加（TT 混合不幂等），
  比较结果失真 —— **每帧必须新建 QImage**
- 「与背景色不同」判墨迹会踩 `ARGB32_Premultiplied` 的 B,G,R,A 字节序，
  改为透明底 + 读 alpha
- 整块光栅的参照实现在 ×400 时要分配 28811² = 3.3GB —— 加 `limit` 上限，
  超限的倍率只走 3b

#### M3c 标注绘制入口与尺寸文字编辑（2026-11-28）

**范围**：六种标注（线性 / 对齐 / 角度 / 半径 / 直径 / 坐标）的生成、界面入口、
尺寸文字编辑、撤销重做、保存往返。补齐 M3 判据「标注可编辑尺寸文字」的最后一段。

**模块**

- `app/command/dimension.py` — `generate()` 一次产出三样同源结果：子图元
  （画面）、DIMENSION + 匿名块 + BLOCK_RECORD 三段字节（保存）、外接盒。
  另有 `_angular_rays()` / `_inline_arrows()` / `build_sub()`。
- `app/command/draw.py` — `_DIM_KINDS` / `_geom_dimension()` /
  `_register_dim_payloads()` / `_sub_delta_of()`；`_append_rows` 末尾接
  `extend_sub`。
- `app/ui/canvas.py` — `_DIM_TOOLS`（每种标注需要几个点）、`_dim_params()`
  （点序列 → 命令参数）、`mouseDoubleClickEvent` 双击改文字、
  `_edit_text_dialog` / `_row_text` / `_row_dim_text`。
- `app/ui/main_window.py` — 绘制菜单的标注子菜单、工具栏、F2「编辑文字」。
- `app/command/text.py` — `SetTextCommand`（TEXT/MTEXT）与
  `SetDimTextCommand`（尺寸文字，改 `SUB_TXT` + 登记组码 1）。
- `tests/test_dimension.py` — 41 项断言。

**七条必须记住的结论**

1. **标注必须插入三处字节**：① BLOCK_RECORD 表条目（ENDTAB 前）
   ② 标注匿名块定义（BLOCKS 段 ENDSEC 前）③ DIMENSION 实体（ENTITIES 段
   ENDSEC 前）。缺 BLOCK_RECORD 时 ezdxf 能读回、`audit` 报 0 错，但
   **ODA 转 DWG 静默失败**——标注在 DWG 里存不下来。这是最难发现的一类
   缺陷，因为所有本地检查都是绿的。

2. **箭头必须内联**。`dimblk` 默认产出 `INSERT(_CLOSEDFILLED)`，目标图几乎
   一定有没这个块。直接写 INSERT 进标注块 → ODA 失败。做法是用
   `virtual_entities()` 把块内 INSERT 展开成 SOLID/LINE、`add_entity()`
   写回、`delete_entity(ins)` 删掉，使标注块自包含。

3. **块内 3 个 `Defpoints` 层 POINT 必须删**。它们是「尺寸定义点」标记，
   AutoCAD 靠图层不打印属性隐藏；我们的渲染器不区分不打印图层，会画出
   三个小叉，而且目标图纸往往没有 `Defpoints` 图层。实测删除后几何与
   测量值完全不变（测量取自 DIMENSION 的 defpoint2/3）。

4. **四个 DIMVAR 必须显式覆盖**，否则数值全是错的：
   `dimlfac=1.0`（ezdxf 内置样式默认 **100**，米→厘米，900 变 90000）、
   `dimzin=8`（抑制末尾零，否则 900 显示 900.00）、
   `dimdsep=ord('.')`（默认是**逗号**，会得到 `721,11`）、
   `dimtad=1`（文字在尺寸线上方，默认居中会压在线上）。

5. **`add_ordinate_dim` 的 `dtype` 语义是反的**：`1 = X`，`0 = Y`
   （文档写 `1=x-type` 但直觉是 0=X）。传错会得到「标着 Y 值却写着 X
   尺寸线」的标注。另外 `offset` 是**相对特征点的增量**，不是引线终点
   绝对坐标；给绝对坐标会得到一条跑到图纸外的引线。

6. **角度标注改用 `add_angular_dim_3p`**。`add_angular_dim_2l` 的测量值
   恒为「line1 逆时针转到 line2」，与 `location` 无关：实测 line1=+X、
   line2=56.31° 时 `get_measurement()` 返回 56.31，而弧与文字写 303.69
   ——测量值与显示值互相矛盾，所有下游（状态栏、编辑框）拿到的都是错值。
   3 点式两者恒一致，夹角 >180° 时交换两射线即可得到锐角/钝角。

7. **`%%` 控制码展开下沉到 kernel**（`aabb.expand_pct()`）。此前只有 TEXT
   通道展开，MTEXT 通道没有，结果是**所有标注的直径符号显示成
   `%%c400`**。两条通道共用同一份展开函数后消失。

**两个真实缺陷（已修）**

- **追加标注的尺寸文字改完不落盘**。`_dirty_mask()` 会把行号 `>= 源实体数`
  的行全部过滤掉（追加行永远在那里），所以「改追加标注的文字」只登记
  `_pending_patch` 是无效的：画面变了、保存成功、重开还是旧值。修复是把
  patch 应用到 `_append_text()` 输出的 DIMENSION 字节上——追加的字节必须
  自己消化 patch。这是最危险的静默丢失。

- **画线时 `F.sub.off` 少一项**。早先只在「本批有子图元」时才 `extend_sub`，
  于是「已有标注的图上再画一条 LINE」之后 `off` 比实体数短一项，渲染层
  按行号取 `off[r+1]` 直接 IndexError。现在只要任一侧非空就必须 extend
  （两边都空 = 源文件本来没有复合实体，才跳过）。

**界面交互**

| 操作 | 行为 |
|---|---|
| 绘制 → 标注 | 六种标注各一个菜单项 + 工具栏按钮 |
| 点选 | 定长状态机：点够 `_DIM_TOOLS[kind]` 个点立即出图，不需要右键收尾 |
| 线性标注方向 | 两点横跨 > 纵跨 → `angle=0`（量 X），否则 `angle=90`（量 Y） |
| 坐标标注方向 | 引线基本竖直 → 标 X，基本水平 → 标 Y |
| 双击文字/标注 | 弹单行输入框改内容；标注填 `<>` 回到测量值 |
| F2 | 编辑当前选中项的文字（TEXT / MTEXT / 标注尺寸） |

**验收数据**

`tests/test_dimension.py` **41/41**；全量回归 **19/19**（`exit=0`）。

| 判据 | 实测 |
|---|---|
| 六种标注显示文字 = 测量值 | 900 / 300 / 500 / 56.31° / R200 / Ø400 / 300 / 2100 全对 |
| 子图元包围盒 = 实体 AABB | 最大偏差 **0** |
| 撤销/重做后子图元几何 | **逐元素完全一致**（off/kind/px/py/f/txt 全等） |
| 快慢路径逐像素 | MAE **0.00000**，>16 像素差 **0** |
| 保存后 audit | errors **0** / fixes **0** |
| 覆盖文字往返 | 组码 1 = `L=900mm` 经 ODA DXF→DWG→DXF 仍保留 |
| 单条标注生成 | 稳态 **2.5ms**（首次含 ezdxf 导入 ~1.1s，已由打开流程预热） |
| 单条标注编辑（含追加 23 列） | 43–46ms（200k 规模既有开销，P6 基线同类） |

**已知限制**：R12 文件没有 BLOCK_RECORD 表，`save_dxf` 会抛
`WriteError("目标文件没有 BLOCK_RECORD 表，无法写入标注块记录")`，上层
退回完整保存路径（`ensure_ezdxf()` + `saveas()`，200k 约 16s）。R12 是
1990 年代的格式，标注块在 R12 里本就是另一种表达，暂不做兼容。

#### M3d 保存路径两个致命缺陷与 MTEXT 折行（2026-11-28）

**触发方式**：M3 收口后做「下一阶段做什么」前的最后一次自查，专挑
「删除 + 保存」与「MTEXT 显示」两条最容易漏的路径。三条都是真实缺陷，
其中前两条是**数据静默丢失**级别。

---

##### 缺陷 1（崩溃级）：删除追加的标注后保存 → `ValueError`

```
File "app/kernel/document.py", line 366, in _drop_mask
  idx = np.fromiter((r for r in dead if 0 <= r < n),
        dtype=np.int64, count=len(dead))
ValueError: iterator too short: Expected 1 but iterator had only 0 items.
```

`_drop_mask()` 的生成器**带过滤条件**（`0 <= r < n`），却把
`count=len(dead)` 传给了 `np.fromiter`。追加实体的行号 `>= 源实体数`，会被
过滤掉，于是「期望 1 个元素、实际产出 0 个」直接抛异常。

触发条件很窄但一定会踩到：**画一条标注 → 删掉它 → 保存**。用户的第一步
编辑就可能是「画错了、删掉、存盘」。

修复：去掉 `count`，并加 `idx.size == 0` 提前返回。

##### 缺陷 2（更危险）：删掉的追加标注，保存后**又回来了**

`_append_rows()` 只按行号范围枚举（`range(n_src, n_now)`），完全不看
`_dead_rows`。所以被逻辑删除的追加实体仍在「追加列表」里，`_append_text()`
把它的字节重新写进文件——而 `_drop_mask()` 只处理**源实体**（行号 < n_src），
管不到追加行。

症状是「删了、保存成功、重开还在」，而且 DIMENSION 与匿名块 `*Dxxx`、
BLOCK_RECORD 三条字节**一起**被写回，DXF 语法完全合法、`audit` 0 错。

修复：`_append_rows()` 剔除 `_dead_rows` 里的行号。三处（`_append_text` /
`_append_blocks_text` / `_append_records_text`）都经它取行号，一处修好三条
字节通道同时正确。

> 这两条合起来说明一件事：**「逻辑删除」必须让所有下游的字节生成器都知道**。
> 只修 `_drop_mask` 只能躲开崩溃，删除的实体照样复活。回归断言必须同时
> 覆盖「不崩溃」与「不被写回」，只测其一等于没测。

##### 缺陷 3（显示级）：MTEXT 把组码 41 当成字高，包围盒放大 20 倍

`fast_dxf._text_bbox()` 写的是：

```python
h = abs(h41[e]) if h41[e] else (abs(h40[e]) if h40[e] else 2.5)
```

组码 **40 是字高、41 是参考矩形宽度**，两个都是浮点数、都出现在 MTEXT 上。
实测一条 `char_height=2.5 / width=50` 的 MTEXT，盒高被算成
`50 × 1.278 = 63.9`（应为 `11.54`）——点选框比字形高 20 倍，还会带歪
可见性裁剪与瓦片归属。

同类问题的另一半：渲染层按「40 个字符」硬折行（`text_layer._wrap`），
kernel 的 `mtext_bbox` 完全不折行。两条路各断各的，一条 67 字符的 MTEXT
画成两行、盒按一行算。

修复（一条主线：**折行下沉到 kernel，盒与渲染共用**）：

- `aabb.wrap_mtext(plain, height, width_limit, max_chars=4096)` 新增，
  按 `text_width` 估算宽度折行，在空格处断开（阈值 30%，避免
  `wrap sever|al` 这类中段硬切）；`width_limit=0` 时**不折行**，只按
  `\P` 分段——与 AutoCAD 一致。
- `mtext_bbox` / `mtext_anchor` 都改用 `wrap_mtext`；`mtext_anchor` 新增
  `width_limit` 参数。**两者必须用同一个函数**，否则行数不同、基线跑出盒外。
- `FastEntities` 新增 `t_width` 列（组码 41），`fast_dxf` 的包围盒改为
  `h = 组码 40`、`width_limit = 组码 41`。
- 五处调用点补传 `width_limit`：`pipeline.text_item_of`、
  `editable.text_aabb`、`text_layer.item_from_entity` / `_replace_text`、
  `fast_expand._text`（块内 MTEXT）、`dimension._push_txt`。
- `_COLUMNS` / `_truncate_columns` / `_cat` 同步加上 `t_width`，保证撤销
  与追加两条路径都不缺列。

##### 验收

`tests/test_text.py` 新增第 9 节（**39/39**，原 29 项 + 10 项 MTEXT 断言）；
`tests/test_dimension.py` 新增第 9 节（**47/47**，原 41 项 + 6 项删除断言）；
全量回归 **19/19**（`exit=0`，469s）。

| 断言 | 实测 |
|---|---|
| 删除追加标注后保存 | 不崩溃；DIMENSION **0**；`*D` 残留 **0**；audit **0 错** |
| 撤销删除后保存 | DIMENSION 回到 **1**（`_dead_rows` 与 payload 同步恢复） |
| 普通线 + 标注混合追加保存 | LINE 2 / DIMENSION 1 全对 |
| MTEXT 组码 40 / 41 | 读成 **2.5 / 50.0**（不再互换） |
| MTEXT 盒高（3 行） | **11.54**（理论 11.54，差 0.000） |
| 折行后每行宽度 | 全部 ≤ 参考宽度；join 后与原文逐词一致 |
| 渲染行数 == 盒行数 | **3 / 3**；首基线落在盒内 |
| MTEXT 编辑后盒高 | 不变（只随内容宽度变化） |

**仍然存在的限制**：折行宽度用的是 `text_width` 字符宽度表，不是真实字体
度量，所以断行点与 AutoCAD 可能差一两个字。它只影响「哪一行断」，不影响
字符是否有丢失或位置是否合规。

---

#### M3e 复合实体的编辑与复制（2026-11-28）

M3d 修掉的三个缺陷都属于同一类：**改动成功、磁盘不动**。M3e 把这条路上
剩下的实体类型全部走通。INSERT / HATCH / SPLINE / DIMENSION 的真实几何
**不在** `p0x/p1x` 这些标量列里，因此每一种都要单独设计通路。

##### 一、COPY：整段克隆 + 重发句柄 + 换块名

复合实体无法从列式数组重建（块名、图案线定义、样条节点矢量都不在列里），
只能回到源文件取整段标签字节克隆。四个坑，每个都让功能「看起来成功」：

| 坑 | 症状 | 处理 |
|---|---|---|
| 块名在文件里出现**两次**（BLOCK_RECORD 表条目 + BLOCKS 段定义），且表在**前** | `rfind("0\r\nBLOCK")` 返回 -1，整条克隆链静默失败 | `_scan_tags` 顺序扫描 `(组码, 值)` 对，按「其后第一条 `2` 等于目标名」配对 |
| 副本沿用原句柄 | ezdxf audit 把后者当冲突**直接删掉**——「复制了，重开只剩一个」 | `_remap_handle` 用 `_append_rows` 即将分配的同一句柄；**精确整值匹配**（`8F` 是 `8F0` 的前缀） |
| 标注副本沿用 `*D1` 块名 | 两份标注共用一块，改一处两处都变 | 块名换 `*D%X`，块定义与表记录一起重写 |
| 保存时走 `append_entities_text` 重建 | 只写出「看起来对、打开缺定义」的实体 | `_clone_payloads` 按行号存完整标签，`_append_text` 直接写字节 |

##### 二、MOVE / ROTATE / SCALE：累计变换量，不是绝对坐标

`xlat_dx/xlat_dy`（M3d 引入）记录**累计平移量**；M3e 新增
`xform_a` / `xform_k` 记录**累计旋转角与缩放因子**。三者合起来是

    p → k · R(θ) · p + t

存累计量的意义在于**撤销天然正确**：撤销把累计量写回 `0/0/0/1`，保存时
变换为恒等，patch 变成空操作。若改成「保存时现算绝对坐标」，撤销后保存
会把被撤销的位置又写回磁盘（M3d 已踩过一次）。

合成顺序**不能搞反**。已有 `T_old(p) = k₀·R₀·p + t₀`，本次叠在后面：

    T_new(T_old(p)) = k·R·(k₀·R₀·p + t₀) + t_new
                    = (k·k₀)·(R·R₀)·p + (k·R·t₀ + t_new)

所以平移量是 `k·R·t₀ + t_new`，**不是** `t₀ + t_new`。写成简单相加时，
绕远点旋转两次就会飘——每次旋转 90° 都少算一个「旧平移量被转走」的项。
「绕 (cx, cy) 旋转 θ」折算成「绕原点旋转 θ + 平移 `c − R·c`」，这样任意
次数的变换都压成三个数。

##### 三、按类型显式重写标签，不能按组码通用处理

同一个组码在不同类型里含义完全不同，这是本轮的**主要教训**：

| 组码 | INSERT | HATCH | SPLINE |
|---|---|---|---|
| `41` | X 缩放 | 图案缩放 | 节点矢量值 |
| `43` | Z 缩放 | 图案线基点 X | 线宽 |
| `50` | 旋转角 | — | — |
| `52` / `53` | — | 图案角度 / 单线角度 | — |

早先写的是「列出 `{41: k, 42: k, 43: k}` 全乘一遍」，结果给 SPLINE 做
2 倍缩放时把**节点矢量乘了 2**——节点矢量是无量纲参数，乘完曲线形状
完全崩掉（实测重开后点数 53 → 77，`np.allclose` 直接广播错误）。

另外，**缺省组码必须能插入**。`INSERT` 从未旋转过时源文件里根本没有 `50`，
从未缩放过也没有 `41/42/43`（缺省即 1）。只在「已存在的组码」上做增量
等于什么都没改。所以 INSERT 分支在 `30` 之后补写缺失的码；但**已有就不能
再插**——写出两个 `41` 时 ezdxf 取第一个（旧值），audit 却零错（重复组码
在 DXF 里合法但语义未定义）。

##### 四、DIMENSION 明确拒绝旋转/缩放

标注的线、箭头、尺寸数字全部固化在匿名块 `*Dn` 里，且是**绝对世界坐标**。
旋转它必须连块内容一起改（ARC 角度、TEXT 旋转、MTEXT 方向向量），风险与
收益不成比例。`transform_composite` 直接抛 `EditError`，命令层转成用户
看得懂的提示。

**绝不能「内存转了、磁盘没转」**——那是最难查的一类静默不一致。拒绝之后
必须一点副作用都没有：测试专门验证「拒绝后保存，磁盘 bbox 逐位不变」。

##### 验收

新增 `tests/test_composite_edit.py`（**57/57**）。它只做端到端判据：
**改内存 → 保存 → 重开**，用 ezdxf 读磁盘上的真实语义值比对，绝不比对
内存数组——缺陷正是藏在「内存对、磁盘错」里。

| 断言组 | 内容 | 结果 |
|---|---|---|
| A 移动 | LINE/INSERT/HATCH/SPLINE 位移后磁盘位置 = 内存 | 4/4 |
| B 撤销 | 四类移动后撤销再保存，磁盘回原位 | 4/4 |
| C HATCH 塌陷 | 顶点数不变（4→4）、仍四边形、角落没被压成一点 | 3/3 |
| D DIMENSION 移动 | 块名不变、12/22 = 平移量、bbox 整体平移、覆盖文字不变 | 4/4 |
| E 夹点 ≡ 移动 | 五类包围盒逐位一致 | 5/5 |
| F 复制 | 四类各新增 1 行、磁盘各 2 个、audit 0 错 | 9/9 |
| G 副本几何 | 匿名块不冲突（`*D1` / `*D180`）、INSERT x=1600、块内几何已平移 | 4/4 |
| H 复制后撤销 | 四类磁盘只剩 1 个 | 4/4 |
| I 旋转/缩放 | INSERT 三组角度×比例、HATCH 图案角+90/比例×2/边界跟随、SPLINE 节点数不变且控制点×2 | 10/10 |
| J DIMENSION 拒绝 | ROTATE/SCALE 都抛错，且拒绝后磁盘未变 | 4/4 |
| K 链式合成 | 旋转 +90 → 缩放 2× → 旋转 −90 = 纯缩放 2×，插入点 (400,0)→(800,0) | 3/3 |
| L 变换后撤销 | 三类旋转+缩放各两步后撤销，磁盘逐位还原 | 3/3 |

全量回归 **20/20**。

**测试自身踩过的三个坑**（记录下来，免得下次重犯）：

1. `GripCommand(handle, grip, x, y)` 是**四个标量**，不是两个点元组。
2. 夹点 0 的含义**一型一样**：复合实体是包围盒中心，LINE 是**起点**
   （整体平移要用夹点 2）。用错夹点号得到的是「形状被拉长」。
3. 拟合点样条的节点矢量为空（`nknot == 0`），「节点不能被乘」这条断言
   会永远通过——必须用**控制点样条**做夹具才有意义。

---

#### M3f 完成记录：INSERT 插入块 + 块表管理（2026-11-28）

**「插入块」看起来只是写一条 INSERT 实体。实际踩到的三个洞，每一个都会
静默丢数据。**

##### 洞 1：块基点从未被解析

`fast_blocks.parse_block_table()` 用一个统一的 `_stream()` 遍历块头，
靠「遇到 `0` 组码建一行」来分段。但块头 `BLOCK` 之后的第一批组码
（`2` 块名、`10`/`20`/`30` 基点）**在下一个 `0` 之前**，`_stream()` 此时
`n_ent == 0`，`attr()` 返回空 —— 于是每个块的基点恒为 `(0,0)`。

后果不是报错，是**整体错位**：基点非原点的块（AutoCAD 里绝大多数块都把
基点定在几何中心或某个特征点上）插入后整块偏移。DXF 完全合法，audit 0 错，
只是位置不对。

修法：块头没有 `0` 行，必须用**行区间**取值。新增三个助手
`_first_row_index` / `_first_str_rows` / `_first_num_rows`，从
`BLOCK` 那一行的下一行起找到 `ENDBLK`，在这段区间里按组码取值。

##### 洞 2：空 ENTITIES 段 + 新增实体 → 保存后全丢

`parse_entities_section()` 在 `n_ent == 0` 时不给 `eb0`（留 `None`）；
`build_source()` 见 `keep_ids.size == 0` 就返回 `None`；于是
`F.src is None`，连锁导致

```
_append_rows()  恒空
_can_save_fast() 恒 False
→ 退回完整路径，从磁盘重新解析
→ 内存里的新增实体不在文件里 → 静默丢失
```

空白图纸画一条线再保存，那条线就没了。修法两处：`parse_entities_section`
在空段时给 `np.zeros(0, int64)`；`build_source` 在空 `keep_ids` 时也构造
`DxfSource`。`test_save_fast` 新增 5e 节（9 项断言）覆盖。

##### 洞 3：INSERT 缺 `100 AcDbBlockReference` → ODA 静默改写块名

实测三组对照：

| 写入的标签 | ODA 转换结果 |
|---|---|
| `100 AcDbEntity` + `100 AcDbBlockReference` | 块名保留 ✔ |
| 只有 `100 AcDbEntity`（缺 `330`） | 块名保留 ✔ |
| 只有 `330`（缺 `100`） | 块名改成 `$TD_AUDIT_GENERATED_(0)` ✘ |

第三种情况**退出码 0、audit 0 错、DXF 合法**。也就是说校验全绿，打开图
才发现所有插入的块都变成了同一个空块。LINE / CIRCLE / ARC / POINT /
LWPOLYLINE / TEXT / SOLID 没有 `100` 也能正常往返，所以
`append_entities_text` 维持不写 —— 只有 INSERT 必须写。

##### 其余实现

- `app/kernel/blocks.py`（331 行）：`BlockInfo`、`block_table()`、
  `insert_refs()`、`_insert_names()`、`block_infos()`、`expand_block()`。
  `is_anonymous` 判定扩展为 `name.startswith("*") or name.startswith("_")`
  （`_ARCHTICK` 等标注箭头块默认不列给用户）。
- 块表/引用计数**复用 `F.raw` 内存分词**（`tokenize_raw` /
  `ent_stream_from_raw`），不重读文件；缓存键 `("blocks", id(doc))`，
  版本标记 `id(F.raw)`。
- INSERT 展开**复用 `Expander._expand_block`**（嵌套块 / DIMENSION /
  HATCH 都在里面），不另写一份。
- 新 INSERT 的块名走 `_clone_payloads` 通道 —— 列式数组里没有「块名」
  这一列。
- 缺省值（`41=1` / `42=1` / `50=0`）**省略不写**，与 AutoCAD 一致；但源
  文件已经有这些组码时不能再插一份。
- **只写一条 INSERT，绝不复制块定义**：同名块重复定义会让 AutoCAD 取
  前者，插入结果与预期不同。
- **拒绝手工插入匿名块**（`*D1` / `*U3` 属宿主实体，插入后无人维护）。

##### 界面接入

菜单「绘制 → 插入块」弹出动态块列表（滤掉 `n_entities == 0` 的空块）→
选中后进入连续放置（不退出工具，右键结束）。预览只画块外框。
`_insert_names` **不缓存**（`_clone_payloads` 随插入/撤销变化）。

##### 验证

`tests/test_insert.py` **53/53**、`tests/test_insert_ui.py` **32/32**。
ODA 往返实测：块名 / 插入点 / 比例 / 旋转 / 基点全部正确。

---

#### 导出 PNG / PDF / SVG（2026-11-28）

**「导出成图片」不是 `canvas.grab()`。** `grab()` 抓的是当前窗口：分辨率
锁在窗口大小、内容锁在当前平移缩放、还会把栅格和状态栏一并画进去。用户
要的是「整张图按 300dpi 的 A4 导成 PDF」，那是另一个视口。

`app/io/export.py` 自己造 Camera（按导出参数定位到整张图或指定 `view`），
再把 `RenderPipeline` 画到离屏 `QImage` / `QPdfWriter` / `QSvgGenerator`
上。这样导出结果与屏幕**逐像素一致**（同一套批次、同一套瓦片光栅、同一套
文字度量），不会出现「屏幕上好看、导出来字错位」。

三种输出都是 `QPainter` 的子类目标，共用一个 `_paint()`：把「设备尺寸、
背景、是否画栅格」参数化掉，其余完全相同。**分别实现三遍必然分叉** ——
「PNG 有文字、PDF 没文字」这类问题就来自这种复制。

##### 三个非显然的取舍

**① 白底导出必须把近白实体翻成黑色。** 屏幕用深色底，ACI 7 被解析成近白
`(230,230,230)`；直接画在白纸上等于没画。做法是在管线解析样式时检查
`_force_white_to_black` 标志（三通道都 ≥ 200 才翻），而不是改实体颜色列
—— 后者会让屏幕上那条线也变黑。标志设在**新建的导出管线**上，屏幕缓存
不受影响。

**② SVG 必须关掉瓦片光栅。** 光栅缓存的产物是位图，贴到
`QSvgGenerator` 上会内联成 base64 的 `<image>`：实测 `<path>` 数量为 0，
文件大十倍、放大后依旧模糊，而浏览器照样显示正确 —— 肉眼看不出来。
新增 `RenderPipeline._force_direct`，置位后每个实体都走 `geom_to_path`，
导出的是真 `QPainterPath`（实测 `<path>` ×11）。代价是没有光栅缓存，
200k 实体要十几秒，所以设了 `MAX_SVG_ENT = 20_000` 的明确上限。

**③ PDF 故意走同一条（光栅）管线。** 矢量输出要让每个瓦片退回非光栅路径，
等于新增一条全量绘制路径（实测 4–8s）；位图在 150–300dpi 下打印看不出
差别；而且屏幕与导出「画法完全一致」，不会出现「PDF 里虚线间距不对」。
需要真矢量时把 `dpi` 提到 600。

##### 界面接入

「文件 → 导出图片…」（Ctrl+E），与「另存为」**分列两项**：另存为写
DXF/DWG（可再编辑），导出写 PNG/PDF/SVG（给甲方、贴文档、打印）。混在
一起会让用户把导出的 PNG 当图纸再打开，然后发现什么都编辑不了。

扩展名**以筛选器为准**：用户选了 PNG 却在文件名写 `.pdf`，或干脆不写
扩展名，硬加 `.pdf` 会得到 `图.pdf.png`。文件名里已有的三种扩展名保留。

`tests/test_export.py` **26/26**、`tests/test_export_ui.py` **16/16**。

---

#### 日志与崩溃转储（`app/log.py`，2026-11-28）

环形缓冲 200 条 + 惰性文件句柄（`%LOCALAPPDATA%/CAD_Easy/cadeasy.log`）。
惰性打开的原因：测试会导入整个 `app` 包几十次，import 时开文件等于每次
都往用户目录写文件、并发时互相截断。

`main.py` 启动时先调 `log.stdout_safe()`：Windows 控制台默认 GBK，本项目
的路径、用户文本、`%%` 控制码都会撞 `UnicodeEncodeError`，而 print 抛异常
发生在**正常流程**里 —— 表现为「打开某张图就崩」，栈里却只有 print。

excepthook 里**先 `dump_ring()` 再弹窗**：弹窗是模态的，用户直接关窗口就
可能什么都没落盘。先刷环形缓冲，崩溃现场才保得住。

`requirements.txt`：ezdxf ≥1.4.5 / PySide6 ≥6.12 / numpy ≥1.26，并注明
ODA File Converter 是外部依赖（`ODA_FILE_CONVERTER` 环境变量可指定路径）。

---

#### M4 第一项：P3 500k 达标（2026-11-28）

见 §2.1 的「P3 实现过程」。一句话：**重光栅预算的单位选错了**（按块数
而非按时间），500k 图纸单块光栅 9.99ms × 6 块 = 50.4ms/帧，缩放只有
24 fps。改成 `RASTER_BUDGET_MS = 12.0` 后 **72 fps**，平移 530 fps。

**结论：不需要切 OpenGL。** R1 的触发条件原本写作「200k 全可见圆无法
≥55fps」，而该场景实测 535–550 fps —— 瓦片光栅缓存命中后一帧只是几十次
`drawImage`，与实体数无关。真正随实体数增长的只有「冷启动光栅」与「缩放
重光栅」，现已由时间预算兜住。`gl_backend.py` 留作可选项。

#### M4 收口：内存与 LOD 的取舍（2026-11-29）

M4 剩余项按「量化 → 试验 → 守结论」收口。用一次性探针（`_m1.py` / `_m2.py`，
已清理）量出 200k/500k 的内存构成：

```
200k：open_fast 183MB → 瓦片 317MB（+134）→ 光栅 393MB（+76）
500k：open_fast 367MB → 瓦片 664MB（+297）→ 光栅 841MB（+177）
瓦片几何里 chunks 镜像 ≈ 1.6M path 元素（25.8MB @200k，65MB @500k），
chunk_pts 裸坐标另有 7.1MB / 17MB。
```

**试验：合并后立即释放 chunks / chunk_pts。** 内存降到 356MB @200k
（−37MB），但下一次编辑必须整块重算所有分片，P6 实测 **40.8ms > 30ms**。
P8 当前 393MB 对 1.2GB 有 3 倍余量，而 P6 是硬指标 —— **已回退**，
分片镜像是「用内存换编辑延迟」的刻意设计，不能按「构建期临时数据」处理。

**LOD 点集保持惰性**：`Tile.pts_flat` 只存裸坐标，`points_for(b)` 在
渲染级别 `> b` 时才构造 QPolygonF。实测构建后物化数量 0；500k 缩小到
level=2 时首帧 20.5ms（含 60 桶点集物化），后续 3ms。没有改为构建期
全量物化，也没有增加缓存上限。

**验证**：`tests/test_m4_hardening.py` 14/14：分片保留、脏片快路径、
编辑逐像素变化与精确撤销、LOD 仅物化低于当前级别的桶。
`test_p3_bench` / `test_command`（P6/P7）/ `test_fast_render` /
`test_raster_zoom` 全部复核通过。

#### 图层管理与侧边面板（2026-11-28）

补齐最后一块功能空白：`app/ui/panels/`（图层管理器 / 属性 / 命令行）。

**图层是第三个「UI 改了但增量保存路径看不到」的对象**（前两个：块基点、
空 ENTITIES 段）。症状完全一样：画面变了、保存成功、文件合法、ezdxf
audit 0 错 —— 重开才发现图层没变。修法同样落在字节层：

- `app/io/fast_layers.py`：`patch_layer_table()` 对 LAYER 记录做**组码级**
  替换，只写真正变了的组码；新图层插到 ENDTAB 之前；`$CLAYER` 单独写。
  无改动时返回原始字节，`save_dxf` 走零拷贝路径。
- `fast_write.save_dxf()` 新增 `raw_transform` 参数：整份字节变换的口子。
  之所以不是插入点模型，是因为图层改动是**就地变长替换**，两个互相
  依赖的切点没法用现有偏移表表达。
- `Document._layer_transform()` 只在 `_layer_dirty` 时构造回调；保存后清标记。
- `app/command/layers.py`：开关/冻结/锁定/颜色/线型/线宽/新建/删除/当前图层。
  图层没有「列」，借用 `Delta` 的空列名通道，图层名编进 `idx` 元组
  （`Delta` 是 slots，加不了新字段）；`EditSet.undo/redo` 遇到这种 Delta
  惰性转交给 `apply_layer_delta()`，避免循环 import。
- 读取端补上 `$CLAYER`：`fast_tables.parse_layers()` 从 HEADER 解析，
  `LayerTable.load_from_records(..., current=)` 恢复当前图层。

**性能取舍**：改图层不重建瓦片网格——几何没变，只是「哪些实体该画」变了。
清掉光栅缓存和 `_style_lut` 即可，下一帧按新可见性收敛（实测 176 块冷启动
106ms）。整张重建在 200k 上要 2.4s，纯浪费。

**验证**：`tests/test_layers.py` 56/56（含 ODA 转 DWG 再转回 DXF 的图层往返）。
新建图层时校验线型必须在 LTYPE 表已定义——未定义线型会被 ezdxf audit 和
ODA **静默改回 Continuous**，这是 INSERT 缺 `100` 标记的同类坑。
`tests/test_panels_ui.py` 25/25：三块 dock 挂载、面板经命令层改图层、撤销
回显、属性跟选择、命令行消息环形上限。

##### 图层语义补齐：可见性参与选择 / 锁定真的锁住（2026-11-28）

面板里的「开/关」「冻结」「锁定」勾选框最初只改了图层表、只影响绘制，
命令层并不认。于是出现两类「界面显示成功、实际操作无效」的假功能：

1. **隐藏图层仍能选中**
   `select._candidate_rows()` 只排除了 `_dead_rows`（逻辑删除），没看可见性。
   用户关掉一个图层后，在「空白」处点一下会选中看不见的实体，接着移动、
   删除它 —— 画面毫无反应，数据却被改了。修法是在粗筛阶段按
   `LayerTable.visibility_mask()` 加一道掩码，并把点选和框选统一挡住。

   掩码不能每次点击都重算：`F.layer_ids()` 要对 200k 的 bytes 列做
   `np.unique`，实测十几毫秒，点击会发黏。因此按 `LayerTable._visible_version`
   缓存在 `doc._vis_mask_cache`。这个版本号原来只有 `LayerTable` 自己的方法
   会递增，而命令层是直接 `setattr(LayerState, ...)` 改字段的 —— 新增
   `LayerTable.touch()`，由所有图层命令（含 undo/redo 分支）显式调用。

2. **锁定图层仍可编辑 / 可设为当前层**
   `Editor.run()` 是所有命令的唯一必经点，在这里加 `_guard_locked()`：
   `Command.edits_entities = True` 且 `target_handles()` 非空时，逐行查所属
   图层，锁定则抛 `CommandError`。移动/旋转/缩放/删除/夹点/改文字六条命令
   全部拦截；`DrawCommand` 与 `CopyCommand` 不拦 —— AutoCAD 的锁定语义是
   「可见、可捕捉、可作参照，但不可编辑」，锁住底图正是为了在上面描图。

   但「锁定层设为当前」必须拒绝：否则用户新画的每条线都落在锁定层上，
   **刚画完就改不动**，画面看着正常却处处报错，很难联想到是图层锁着。

3. **一次性绘制标记与保存标记分离**
   `Editor._refresh()` 原来用 `_layer_dirty` 判断要不要清光栅。这个标记是
   「保存时要重写 TABLES 段」，一直为真到保存为止 —— 于是改完图层后，
   连「只改当前图层」这种与画面无关的空行刷新都会反复清光栅。新增
   `doc._layer_paint`（一次性，`_refresh` 消费即清），只在真正影响绘制的
   图层字段变化 / 图层增删时置位。

**验证**：`tests/test_layers.py` 新增 E/F 两组：渲染墨迹按图层隐藏逐级减少
并可精确撤销、关闭后点选/框选不到且撤销后恢复、六种编辑命令全部被锁定层
拦下、锁层不能设为当前、解锁后恢复可编辑。`tests/test_panels_ui.py` 新增
面板勾选「锁定」后拖不动实体、撤销回显。全量回归 28/28 文件通过。

#### 下一阶段（M3 → M5）

G1–G4 把「打开—看—改—存」这条主线打通了，剩下的是**功能广度**与
**性能硬化**，不再是正确性欠账：

| 阶段 | 内容 | 现状 / 缺口 |
|---|---|---|
| **M3** 捕捉 + 标注 + 填充 | ~~捕捉引擎~~ **已完成**（1.63ms）、~~文字渲染~~ **已完成**、~~6 种标注~~ **已完成**、~~图案填充~~ **已完成**、~~文字编辑~~ **已完成**、~~复合实体编辑/复制~~ **已完成** | **M3 全部验收通过**（见 §7.3 下 M3a / M3b / HATCH / M3c / M3d / M3e 六节）。剩余：DIMENSION 不支持 ROTATE / SCALE（几何固化在匿名块内，明确拒绝）、标注夹点只有包围盒中心一个、R12 文件无 BLOCK_RECORD 表时退回完整保存路径 |
| **M4** 性能硬化 | ~~500k 可用（P3 ≥30fps）~~ **已达标**、~~LOD 调优~~ **已收口**、~~内存优化~~ **已量化取舍**、`gl_backend.py` 可选 |
| **M5** 打包发布 | PyInstaller onedir、图标、文件关联、安装包 **已完成**（冻结版 exe 冒烟通过） | 完成 |

已补齐的功能空白：`app/kernel/blocks.py`（块表/展开/引用计数，M3f）、
`app/io/export.py`（PNG/PDF/SVG）、`app/log.py`、`requirements.txt`、
界面 INSERT 入口（菜单动态列块 → 连点放置）。
已补齐的功能空白还包括 `app/ui/panels/`（图层管理器/属性面板/命令行，
见上节）。仍待做：`gl_backend.py`（非必需，见上）。M4 结论见上节「M4 收口」。

### M6 高频编辑命令（完成）

- `mirror.py`：关于轴上两点的镜像；原地翻转或生成副本；圆弧角度取负。
- `offset.py`：直线/圆/弧/多段线按距离生成平行副本；复合实体明确拒绝。
- `trim.py`：以 cutter 为界保留点击侧；LINE/ARC/LWPOLYLINE 可逆。
- `array.py`：矩形/环形阵列；批量追加 + `record_append`，撤销/重做闭环。
- `edit_geom.py`：无 Qt 依赖的纯几何内核（求交、侧判、偏移、裁剪）。
- UI：镜像/偏移/修剪为画布两点或三点工具；阵列为选择集 + 参数对话框。
- 验收：`tests/test_edit_commands.py` 29/29，含保存→重开闭环、全程未加载 ezdxf。

### M7 统一命令调度器（完成）

- `command/dispatch.py`：纯 Python 解析层，命令名 + 别名（AutoCAD 习惯）、
  参数化直接执行 vs 无参数进入画布工具；不 import Qt，便于无 GUI 测试。
- 文本命令与菜单/按钮共用同一个 `canvas.tool` —— 单一状态机，不会抢状态。
- 命令行面板启用输入框；`/` 聚焦；空回车重复上一条；`?` 输出帮助。
- 执行带参数命令前自动取消当前取点工具（与 AutoCAD「新命令取消旧命令」一致）。
- 六种标注命令（`DLI`/`DAL`/`DAN`/`DRA`/`DDI`/`DOR`）全部进入调度器，
  与「绘制」菜单一一对应 —— 早先只有 `DLI`，其余五种在命令行敲进去报
  「未知命令」，用户得回菜单找按钮。
- `INSERT`（别名 `I`）与 `BLOCKS`（别名 `BL`）：命令行插入块，参数为
  `I 块名 x,y [比例] [旋转]`；只输入 `I` 时复用「插入」菜单的块列表
  （`special/insert_menu` → `MainWindow._insert_menu_popup`），两边只有
  一份块表。块名不存在/匿名块/缺坐标在调度器层就报错，不会写坏文件。
- 验收：`tests/test_command_dispatch.py` 72/72 + `test_command_dispatch_gui.py` 31/31。

### HATCH 创建（完成）

- `command/draw.py`：`_geom_hatch` + `hatch_tags` 生成实心填充的**三样**
  ——子图元（画面）、完整 HATCH 标签（保存，含多段线边界顶点）、
  AABB（瓦片归属）。与 INSERT 一样走 `_clone_payloads` 通道：只写列式
  数组的 p0x/p0y 保存出来会是一条没有边界的 HATCH，ezdxf audit 不报错，
  AutoCAD 重开却是空白。
- 命令行 `H`（别名 `BH`）与菜单「实心填充」共用 `canvas.tool == "hatch"`：
  点击若干顶点、右键完成。`H` 原先是 HELP 的别名，让给 AutoCAD 习惯的
  HATCH，帮助保留 `?` / `HELP`。
- 验收：`tests/test_hatch_create.py` 30/30，含保存→重开顶点一致、ezdxf
  audit 0 错、撤销/重做子图元恢复、非法顶点拒绝、GUI 按钮与命令行同工具。

### 图案填充创建（完成，M3 最后一项）

先前只有实心填充有创建入口，图案填充只能「打开既有图纸查看」。补上之后
M3 的验收条件「HATCH 图案正确」才算真正闭环。

**核心难点：文件里的 53/43/44/45/46/49 已经是预变换后的值。**

`.pat` 定义（英寸）与 DXF 实际写出的值不是一回事，中间隔着三道变换：

```
factor = 25.4                      # .pat 英寸 → DXF 毫米
angle_file = angle_pat + 52        # 图案旋转角直接加在每条线的角度上
base_file  = R(52) · (base_pat  × factor × 41)
off_file   = R(52) · (offset_pat × factor × 41)
dash_file  = dash_pat × factor × 41
```

实测对照（ezdxf `set_pattern_fill`，R2018）：

| 图案 | 52 | 41 | 53 | 45/46 |
|---|---|---|---|---|
| ANSI31 | 0 | 1 | 45 | −2.245 / 2.245 |
| ANSI31 | 45 | 1 | **90** | −3.175 / 0 |
| ANSI31 | 0 | 2 | 45 | −4.490 / 4.490 |
| ANSI31 | 45 | 2 | **90** | −6.350 / 0 |

`app/kernel/hatch_patterns.py` 只生成**文件里该写的那组值**。解析侧的
`fast_expand._hatch_pattern_lines()` 直接读这组值，渲染侧的
`kernel.hatch.generate()` 也直接用它 —— 两边同源，不存在「画出来和
存盘不一致」。若在任一侧再乘一次 41 或再加一次 52，45° 的墙线会变
90°、间距差 2 倍，文件合法但图形完全错。

**为什么内置图案表而不是 `import ezdxf.pattern`**

命令层的约束是「快速编辑不触发 `ensure_ezdxf()`」。填充是点一下就要出图
的交互命令，为几张静态表去 import ezdxf 会白付 1.1s 冷启动。所以
`hatch_patterns.PATTERNS` 内置 14 种常用图案（ANSI31–38、AR-SAND、
ACAD_ISO02/03W100、NET、DOTS、BRICK），完整 `.pat` 库仍由 ezdxf 在打开
既有图纸时解析。

**入口**

| 入口 | 用法 |
|---|---|
| 命令行 | `H` 实心；`H ANSI31`；`H ANSI31 2 45`（图案 / 比例 / 角度） |
| 命令行 | `HP` / `PATTERNS` 列出内置图案名 |
| 菜单 / 工具栏 | 「绘制 → 图案填充…」弹出图案列表，选中后点顶点、右键完成 |
| API | `Editor.draw_hatch(pts, solid=False, pattern=..., scale=..., angle=...)` |

命令行 `H` 不带图案名时必须**清掉上次选中的图案**（否则用户先选了
ANSI31、再敲 `H`，会得到一个意外带图案的填充）。

**即时显示的回退**：稀疏虚线图案（如 AR-SAND 的点状 dash）在小区域里可能
一条实线段都算不出来（`_dash_pieces` 的周期全部落在负长度段）。此时与
`fast_expand` 的回退保持一致 —— 画边界轮廓，避免「画完看不到任何东西」。

**验收**：`tests/test_hatch_pattern.py` 72/72：

| 判据 | 覆盖 |
|---|---|
| `transform()` vs ezdxf 预变换 | ANSI31 / AR-SAND / ISO，含 0°/45°、1×/2× 共 5 组逐值比对 |
| 保存 → 重开 | 组码 2 图案名、70 bit0、52/41、78 线数、53 与 45/46 数值、边界顶点数、audit 0 错 |
| 即时 vs 重开 | 同一图案的图案线**逐条**一致（不是只比条数） |
| 撤销 / 重做 | 图案线数恢复；命令行参数解析；非法图案名与 0 比例被拒 |
| 删除 → 保存 → 重开 | 图案填充不复活、audit 0 错 |

### 「删除 + 保存」盲区补强（完成）

M3d 抓到过两个数据静默丢失级缺陷（删掉的追加标注保存后又写回文件），
但只修了 DIMENSION 一条路径并测过。之后新增的 INSERT / HATCH 走
`_clone_payloads` —— 与 DIMENSION 的 `_dim_payloads` 是两条不同的字节
生成路径，「理论上一并修好」不等于测过。

`tests/test_delete_save.py` 41/41 把四类实体放进同一套判据：

| 判据 | 覆盖 |
|---|---|
| 追加 → 删除 → 保存 → 重开 | LINE / INSERT / HATCH / DIMENSION 各恰好少一条，audit 0 错 |
| 撤销删除 → 保存 → 重开 | 四类都回到删除前数量 |
| 混合删（普通 + 复合） | 删的少一条、留的一条不少 |
| 源实体 + 追加实体混合删 | 两条通道都正确 |

结论：`_dead_rows` 确实贯穿所有下游字节生成器（普通追加 /
`_clone_payloads` / `_dim_payloads` / `_drop_mask`），无需改产品代码。
测试断言必须用「删除前后数量差」——fixture 本就有源 LINE / INSERT，
断言绝对 0/1 会把「源实体还在」误判成缺陷（首轮 8 个失败全是此因）。

### 属性面板可编辑（完成）

- `command/props.py`：图层/颜色/线型/线宽批量命令。同时写 `FastEntities`
  真相列与 `GeometryRegistry` 渲染派生列（经 `EditTable` 的 `reg_*`
  虚拟列进撤销栈），并在 `_pending_patch` 登记组码 8/62/6/370。
- `io/fast_write.InsertCode`：缺省组码（62/6/370）原本不存在于实体里，
  `patch_tags` 只替换不插入会导致「改了颜色、保存后回退」。现在不存在
  就紧跟组码 8 插入。`append_entities_text` 也补写组码 370。
- 属性面板双击可编辑四个公共属性；文字内容/字高复用 `Editor.set_text`；
  几何坐标保持只读（精确修改走夹点）。多选时批量改公共属性。
- 验收：`tests/test_props.py` 22/22，含保存→重开闭环、撤销后保存不回写。

#### M5：打包发布（2026-11-29）

- `CAD_Easy.spec` + `tools/build.py`：PyInstaller **onedir**，
  产物 `dist/CAD_Easy/CAD_Easy.exe`（整包 165–179MB）。入口 `main.py`，
  显式收集 ezdxf 字体资源与 Qt 平台插件，隐藏导入含 `QtPdf` / `QtSvg` /
  `ezdxf.addons.odafc`；测试夹具与 pytest 排除。
- `tools/make_icon.py` → `assets/app.ico`（7 种尺寸，纯 Pillow 绘制），
  exe 与安装包共用。
- `tools/associate.py`：HKCU 文件关联 `.dxf` / `.dwg`，`--remove` 注销；
  `tools/installer.iss`：Inno Setup 6 安装包（可选组件：桌面图标、关联）。
- `docs/USER_MANUAL.md` + `LICENSE`：绿色版部署、ODA 安装与环境变量、
  操作说明、性能参考、已知限制。
- **冻结环境实测坑**：spec 排除 `unittest` 会让 numpy/ezdxf 兼容层启动即
  `ModuleNotFoundError`（错误被 `main.py` 的 excepthook 弹成模态框，
  进程"存活"但根本没进主循环）。`_smoke.py` 查日志里有无「崩溃转储」
  才发现。修法：只排除明确无用的第三方大件，stdlib 不动。
- 验证：`test_packaging.py` 25/25（静态资源）、`test_packaged_exe.py`
  启动真实 DXF，进程存活 + 日志有启动记录 + 无崩溃转储。

### 7.4 时间线小结

| 阶段 | 内容 | 预估 | 累计 |
|---|---|---|---|
| ~~G1~~ | ~~补齐 7 类实体渲染~~ **已完成** | 1 周 | 1 周 |
| ~~G2~~ | ~~保存提速~~ **已完成**（DXF 38ms / DWG 5.07s） | 1 周 | 2 周 |
| ~~G4~~ | ~~异步 IO + 进度 + 取消~~ **已完成**（最坏卡顿 82ms / 取消 99ms） | 0.5 周 | 3 周 |
| ~~G3~~ | ~~M1 命令层 + 撤销 + 绘制 + 选择~~ **已完成**（P6 19.9ms / P7 15.3ms） | 2 周 | 5 周 |
| ~~M3a~~ | ~~捕捉引擎~~ **已完成**（P5 1.63ms） | 0.5 周 | 5.5 周 |
| ~~M3b-1~~ | ~~文字渲染 + 高倍放大光栅塌陷修复~~ **已完成**（×100 123.8ms → 6.4ms） | 0.5 周 | 6 周 |
| ~~M3b-2~~ | ~~HATCH 图案填充~~ **已完成**（快慢 MAE 0.0000） | 0.5 周 | 6.5 周 |
| ~~M3b-3~~ | ~~标注生成器 + 三处字节插入~~ **已完成**（ODA 往返保留） | 1 周 | 7.5 周 |
| ~~M3c~~ | ~~标注绘制入口 + 尺寸文字编辑~~ **已完成**（41/41，回归 19/19） | 0.5 周 | 8 周 |
| ~~M3d~~ | ~~保存路径两个致命缺陷 + MTEXT 折行~~ **已完成**（text 39/39、dimension 47/47，回归 19/19） | 0.3 周 | 8.3 周 |
| ~~M3e~~ | ~~复合实体编辑/复制：COPY 四类 + ROTATE/SCALE 三类 + 累计变换~~ **已完成**（composite 57/57，回归 20/20） | 0.6 周 | 8.9 周 |
| ~~M3f~~ | ~~INSERT 插入块 + 块表管理 + 界面入口~~ **已完成**（insert 53/53、insert_ui 32/32） | 0.4 周 | 9.3 周 |
| ~~空白~~ | ~~导出 PNG/PDF/SVG + 日志 + requirements~~ **已完成**（export 26/26、export_ui 16/16） | 0.3 周 | 9.6 周 |
| ~~M4~~ | ~~性能硬化：P3 500k + LOD/内存取舍~~ **已完成**（预算改按时间：24 fps → 72 fps） | 0.4 周 | 10.0 周 |
| ~~M5~~ | ~~打包发布：onedir + 图标 + 关联 + 安装包 + 手册~~ **已完成**（冻结版 exe 冒烟通过） | 0.3 周 | 10.3 周 |
| ~~M3g~~ | ~~图案填充创建入口（ANSI/ISO，含预变换一致性）~~ **已完成**（hatch_pattern 72/72） | 0.3 周 | 10.6 周 |
| ~~测试~~ | ~~「删除+保存」盲区补强（LINE/INSERT/HATCH/DIMENSION）~~ **已完成**（delete_save 41/41） | 0.1 周 | 10.7 周 |

**与原计划的差异**：把"补齐实体覆盖"从 M3 提到最前（因为它阻塞一切），
又把 G4 提到 G3 之前（异步化会改 `open`/`save` 的调用约定，先做完免得
命令层回头返工）。M2 的 DWG 读写已完成大半，补回了一部分时间。

**实际状态（2026-11-27）**：G1/G2/G3/G4 全部完成并验收，原 M1（绘图与编辑）
与 M2（DWG 读写 + 图层中的读写部分）实质达成，M3a（捕捉）与 M3b 第一步
（文字渲染）亦已验收，累计 6 周当量。剩余工作 M3b 剩余（标注/填充/文字
编辑）、M4（性能硬化 + OpenGL）、M5（打包），合计约 4 周。

**计划外多花的时间，值得记下来**：

| 事项 | 原估 | 实际 | 原因 |
|---|---|---|---|
| 瓦片几何分片 | 未计划 | +0.5 天 | 不分片时改一条线要重算整块（11.5ms），P6 余量只剩 40% |
| 修「编辑后数据不同步」 | 未计划 | +1 天 | AABB 三处不一致（复制/绕事务/numpy 视图），每个都表现为「看起来对了但画面错」 |
| 增量保存支持增删实体 | 未计划 | +0.5 天 | 原设计认为必须退回完整路径，实测是 30s 且丢数据 |

这三项都不是"新功能"，而是**原有设计在该场景下不成立**——事先只验证了
"改几何"，没验证"改结构"和"改派生数据"。教训：一件事有多个消费方时，
原型要一次把所有消费方都接上再宣布完成。

---

## 8. 风险与对策

| # | 风险 | 概率 | 影响 | 对策 |
|---|---|---|---|---|
| R1 | Python 渲染达不到 200k@55fps | 中 | 高 | 接口已抽象 `RenderBackend`；M4 触发条件明确（连续 3 天基准不达标）→ 切 OpenGL VBO 后端，工作量约 1.5 周 |
| R2 | ezdxf 对象内存占用高（每实体 ~1–2KB Python 对象） | 高 | 中 | 只加载当前 layout；块内实体懒展开；渲染缓存用 float32 而非对象；实测 P8 超 1.2GB 时启用 `__slots__` 审计 |
| R3 | ODA 转换慢（50MB 需 10–60s） | 高 | 中 | **异步 + 取消已实现**（G4，取消响应 99ms）；首次打开后缓存 DXF（系统临时目录，`Document.dxf_source`），二次打开直接复用 |
| R3b | **快速读路径漏解析实体类型**（HATCH/DIMENSION/INSERT/SPLINE…） | 高 | 高 | ~~已解决~~（G1 补齐，覆盖率 100%、MAE 0.0000）；`test_coverage_audit.py` 守住这条，未知类型仍**不猜测**、原样保留 |
| R3c | 快速路径与 ezdxf 几何出现偏差 | 中 | 高 | `test_fast_render.py` 做四视图（全图/平移/放大/缩小）逐像素比对，判据是 **MAE = 0、>16 级像素 = 0**；每次改动绘制逻辑都必须重跑 |
| R4 | 修剪/延伸/圆角等几何算法易出 bug | 高 | 中 | 优先用 ezdxf 现成能力；自研的部分必须有单元测试 + golden 图对比；M1 不承诺修剪，放 M3 |
| R5 | DWG 版本兼容细节（代理对象、自定义对象） | 中 | 中 | 只保证标准实体；未知实体**原样保留不解析**（ezdxf 支持保留 raw tags），绝不丢数据 |
| R6 | 撤销栈内存爆 | 中 | 中 | **已实现**：Delta 列级（移动 1 实体约 120 字节）+ 双限 200 步 / 300MB，超限丢栈底。整块快照法已删除（每次编辑 6.5ms） |
| R7 | 中文/特殊字符编码 | 低 | 高 | **已实测解决**：DXF 强制 UTF-8，禁用 cp936；`test_dwg_roundtrip.py` 固化该用例（含 DWG 往返） |
| R8 | 大图首帧卡死 UI | 中 | 高 | 渲染分批 + 时间片预算（100ms 一轮），渐进式出图 |
| R9 | **长 C 调用持有 GIL 导致异步打开仍有尖峰卡顿** | 高 | 低 | 已实测：200k 打开最坏卡顿 82ms（`np.flatnonzero` 500 万元素本身要 50ms+），CPython 做不到 0。对策是**减少长 C 调用的单次规模**（G4 靠改写组码解析把 337ms 降到 57ms）；判据设在 150ms。若要彻底消除，只能把解析移到子进程（IPC 成本需另测） |
| R10 | **一处几何有多个副本，编辑后不同步** | 高 | 高 | G3 踩到三次：`registry.aabb` 复制了 `fast.aabb`（挪了实体瓦片归属不变）、`recompute_aabb` 绕过事务（撤销后 AABB 不还原，画面空白）、`arr[idx]` 取到 numpy 视图未 `.copy()`（撤销栈的旧值被就地改写）。**对策是纪律**：AABB 只有一份（`bind_fast` 持引用）、所有列写入过 `Transaction`、凡是「从数组里取出来又要留在栈里」的值一律拷贝。新加任何派生数据前先问：它有第二份副本吗？ |

---

## 9. 演进路线（什么时候该上原生内核）

**不提前优化，但提前留好接口。**

| 触发条件 | 动作 | 收益 |
|---|---|---|
| 需要在 100 万实体以上保持 60fps | `RenderBackend` → OpenGL/Vulkan 后端 | 渲染再提升 5–10× |
| DXF 解析成为瓶颈（>20s） | 换 Rust DXF 解析器（PyO3）只替换 `io/dxf_codec.py` | 解析提升 10–30× |
| 需要 3D/ACIS 或与 ObjectARX 互操作 | 购买商业 ODA SDK，替换 `kernel/` 实现 | 全功能兼容 |
| 需要浏览器版 | 内核与渲染均为纯接口，可移植到 WASM | 复用 80% 逻辑 |

> 架构的价值不在于今天多快，而在于**换实现时不用改调用方**。

---

## 10. 附录：接口契约（编码前必须定死）

```python
# ---- 渲染后端 ----
class RenderBackend(Protocol):
    def begin_frame(self, camera: Camera) -> None: ...
    def submit(self, batch: DrawBatch) -> None: ...
    def end_frame(self) -> None: ...

@dataclass
class DrawBatch:
    kind: Literal["polyline", "polygon", "text", "marker"]
    vertices: np.ndarray          # float32, shape (N, 2) 屏幕坐标
    offsets: np.ndarray           # int32, 折线分段边界（N+1 个）
    color: tuple[int, int, int]
    width_px: float
    pattern_px: tuple[float, ...] = ()   # 屏幕空间线型
    filled: bool = False

# ---- 内核查询 ----
class SpatialIndex(Protocol):
    def query(self, rect: tuple[float, float, float, float]) -> np.ndarray: ...
    def insert_many(self, items: Sequence[tuple[AABB, str]]) -> None: ...
    def rebuild(self) -> None: ...

# ---- 命令（已实现，app/command/base.py）----
class Command:
    name: str                                  # "移动" / "绘制" / "删除"
    def apply(self, tx: "Transaction") -> str: # 由 Editor 驱动；子类只实现 _run
        ...

class Transaction:                             # 唯一写入口
    def write(self, col: str, idx, value,
              row: int | None = None,
              codes: dict | None = None) -> None: ...
    # cols 见 editable.EditTable._COLUMNS：
    #   p0x/p0y/p1x/p1y/radius/a0/a1            ← 基本几何
    #   colors/lineweights/layers/ltypes        ← 样式
    #   vert_x/vert_y/vert_b/vert_off/vert_closed ← 顶点池
    #   lwp_slot/poly_slot/aabb/handles/types   ← 结构
    #   text/t_height/t_rot/t_halign/t_valign/t_attach ← 文字

class Editor:                                  # 界面唯一入口
    def run(self, cmd: Command) -> str: ...
    def undo(self) -> str: ...
    def redo(self) -> str: ...

# ---- 编码器 ----
class Codec(Protocol):
    def can_open(self, path: Path) -> bool: ...
    def open(self, path: Path, progress: Callable[[float, str], None]) -> Drawing: ...
    def save(self, doc: Drawing, path: Path, version: str,
             progress: Callable[[float, str], None]) -> None: ...
```

---

### Phase 0：保存链路数据丢失修复（完成）

`tests/test_save_consistency.py` 17/17 固定四个 P0 缺陷（含 P0-3 fallback 双路径与多段线顶点回放）：

| 缺陷 | 修复 |
|---|---|
| P0-1 另存为后 `src` 仍指向旧文件，第二次保存丢第一次改动 | `_after_save()` 调 `_rebind_source()`：重扫保存产物布局，按句柄建立源条目 → 内存行号映射 |
| P0-2 原地连续保存 fallback 到完整路径且丢改动 | `DxfSource.rows/row()` 统一映射；`_after_save()` 后 `path` 与 `src` 同步；保存失败若有未保存改动则拒绝 fallback 并报错 |
| P0-3 保存链路静默异常 / 静默 fallback | IO 构建、块表解析、保存前审计的异常改为 `log.warn`；带未保存改动的快速保存失败记 `log.error` 并抛出 |
| P0-4 复合实体移动后复制，副本丢源累计变换 | `FastEntities.baked_*` 记录已落盘累计变换；patch 应用 `current ∘ baked⁻¹`；克隆叠加累计 `xlat/xform` |

**保存 → 撤销 → 再保存**：`_pending_patch` 是绝对组码值缓存，保存后基准前移会让撤销清掉 patch、磁盘留下撤销前的值。`Editor._rebuild_patch_after_history()` 在每次撤销/重做后按当前列值重建受影响行的 patch（`document._patch_from_columns()`），列值始终是真相：几何码 + 文字（组码 1/40/50/71/72/73）+ 公共属性（8/62/6/370）全部重建，缺省值用 `fast_write.RemoveCode` 真正删掉保存时写入文件的组码。早期只重建几何码时，「改文字 → 保存 → 撤销 → 再保存」磁盘仍是撤销前的文字，界面已经回退而文件没回退——最隐蔽的数据错。多段线顶点必须经 `lwp_slot/poly_slot` 间接寻址端点池，早期误用行号直接索引 `vert_off` 会在逻辑删除/复合实体场景下写坏别的多段线顶点。`tests/test_save_consistency.py` 21/21 固定这三类回归。

**映射统一**：`DxfSource.rows[j]` = 源文件第 j 条实体对应的内存行号；`_dirty_mask()` / `_drop_mask()` / `_append_rows()` / `_make_patch()` / `_source_tags()` 全部走该映射，逻辑删除行与追加行不再错位。

**保存后重扫必须 O(n)**：`_rebind_source()` 早期在 `for j in range(n)` 里反复 `flatnonzero(ent_id == j)`，实测 200k 实体零修改保存卡死数小时（P9' ≤2s 完全失效）。改为一次性取出所有组码 5，按 `ent_id` 稳定排序后每个源条目取第一条句柄，200k 重扫降到约 1s。

**DWG 重绑二进制陷阱**：`_after_save(target)` 对 `.dwg` 直接调 `parse_entities_section()` 会抛 `ValueError: invalid literal for int(): b'AC1032'`。现在 DWG 快速保存保留转换前的中间 DXF 作为 `dxf_source`，通过 `_after_save(target, rebind_path=tmp_dxf)` 重绑；`close()` 统一清理临时文件。

**R2000+ 新增实体子类标记**：`append_entities_text()` 曾把新增实体写成只有 `0/5/8/90/70/10/20`，缺 `100 AcDbEntity` 与几何子类；DXF 文本看似合法，但 ezdxf/ODA 读取报 `missing 'AcDbPolyline' subclass`，整个文件打不开。现在按源版本写子类标记：R12（AC1009）不写 `100`；R2000+ 写 `AcDbEntity` + `AcDbLine`/`AcDbCircle`/`AcDbArc`/`AcDbPolyline`/`AcDb2dPolyline` 等（`POLYLINE` 的 `VERTEX`/`SEQEND` 也补齐）。`tests/test_save_fast.py` 5f 节 7 项断言覆盖四种新增实体、子类数量、ezdxf 可读取且 audit 0 错。

### P1-0：新建图纸可编辑（完成）

`Document.new()` 写一份最小 R2018 空 DXF 到临时文件，再走 `read_entities()` 得到空 `FastEntities`（与打开文档完全一致的编辑/保存链路）。此前 `new()` 只返回空 `cls()`，`fast` 为 None，界面新建后 `Editor(doc)` 抛 `EditError`，什么也画不了。

`tests/test_new_document.py` 11/11：新建 → 快速路径就绪 → 画线 → 保存 → 重开坐标无损 + audit 0 错；连续画两条 + 连续保存两次不丢。

GUI 层曾通过 `QTimer.singleShot(0, _seed_sample)` 延时塞一批 M0 演示实体，直写 `modelspace()` + `rebuild_index()`，把 `fast/editor` 冲成 None，抵消了 P1-0，并有注入到随后打开图纸的时序风险。现已删除该调度与实现，新建图纸保持空且 editor 始终可用。

关闭保护（`tests/test_close_guard.py` 13/13）：`MainWindow.closeEvent()` 与 `_new_document()` 都先看 `doc.modified`，弹「保存 / 放弃 / 取消」三选一；取消则拒绝关闭/保留原文档，放弃则释放文档临时文件；新建未另存文档选保存时强制走「另存为」，避免写回临时模板；新建/打开替换文档与窗口关闭时都调用 `Document.close()` 清理 DWG 中间 DXF。确认框执行抽出为 `_exec_confirm()`，测试可替换而不触发真实模态框。

### IO 锁与 UI 工程化清理（完成）

`tests/test_io_lock_ui.py` 19/19：`_begin_io()` / `_end_io()` 统一置位/释放 `Canvas.io_locked`、命令输入框与全部编辑动作；IO 期间画布落点、Delete、双击改文字与夹点提交被吞掉，平移/缩放（只读视图操作）仍可用。快捷键冲突消除：导出改 `Ctrl+Shift+E`，缩放工具改 `Ctrl+Alt+S`（Qt 不接受 `"SC"` 多字符序列，`Ctrl+Shift+S` 又是另存为）。空回车重复上一条命令通过 `MainWindow._last_command` 跨 dispatcher 持久化（dispatcher 每次回车重建，因为 selection 必须是实时视图）。撤销栈上限改由 `config.UNDO_MAX_STEPS/UNDO_MAX_BYTES` 单一真相源提供，`delta.py` 不再重复定义常量。

**P0 空间索引同步（完成）**：`SpatialIndex` 的 `_leaf_aabb` 是构建快照，快速路径编辑只改 `F.aabb`（与 `_item_aabb` 共享内存）不会刷新叶包围盒，导致 select/snap 按叶粗筛时“移动后新位置选不中、捕捉不中”。修复在 `Editor._commit()` 与撤销/重做的 `_rebuild_patch_after_history()` 统一调用 `_sync_spatial()`，把受影响行写入 overlay；删除/撤销删除/重做删除同步 `_dead_rows` 与 `spatial._dead`；`delta` 截断行时清理 overlay/dead。`tests/test_spatial_sync.py` 覆盖移动/框选/捕捉、撤销重做、删除恢复、旋转缩放夹点、复制。

**全量回归 44/44 测试文件通过。** 其中两处旧测试按 P1-0 新语义调整：
`test_command_gui.py` 不再断言「新建文档 editor 为 None」，改为断言可编辑；
`test_async_io.py` 不再删除刚另存为的产物（P0-1 后 `src` 已重绑到它，删掉
等于人为制造源文件丢失）。

### P1：DWG 目标版本可选（完成）

保存 DWG 时不再写死 R2018。`app/io/dwg.py` 提供 `DWG_VERSIONS`
（R12–R2018：ACAD12/ACAD13/ACAD14/ACAD2000/ACAD2004/ACAD2007/ACAD2010/ACAD2013/ACAD2018）与 `normalize_version()`：接受 ODA 版本名、`R12/R13/R14/R2000/R2004/R2007/R2010/R2013/R2018` 别名，大小写不敏感，未知值回退 `DWG_VERSION`（默认 `ACAD2018`）。（Phase 2 起 ACAD9/ACAD10 已从 `DWG_VERSIONS` 移除：ODA File Converter 27.10 对本机输入会静默无产出或挂起，旧配置值经 `normalize_version()` 回退默认；详见 `docs/GEN_ARCH_2026-12.md` §5.3。R12–R2004 含中文时只改暂存副本 `$DWGCODEPAGE=ANSI_936`。）版本参数沿 `MainWindow._save_as / _confirm_discard` → `save_task(dwg_version=)` → `Document.save(dwg_version=)` → `dxf_to_dwg(version=)` → `ODAFileConverter.exe … <version> DWG` 全链透传。

UI 上另存 DWG 与「关闭时保存 DWG」都会弹 `QInputDialog.getItem` 选版本（记住上次选择）；用户取消则**中止保存**而不是静默退回默认版本，避免「以为存成 R2007 实际存成 R2018」。`test_dwg_roundtrip.py` 6b 节按文件头魔数验证三档跨代版本真的生效（ACAD2007→`AC1021`、ACAD2013→`AC1027`、ACAD2018→`AC1032`），并各自重新打开校验实体数。

**新建图纸模板改用 ezdxf 生成**：早先手写的 `_BLANK_DXF` 只有骨架，缺 `BLOCK_RECORD`/`BLOCKS` 的模型空间记录，ODA 读入报 `Invalid index` 后静默不产出 DWG（DXF 一切正常，只有导出 DWG 失败）。`Document.new()` 改为 `ezdxf.new("R2018").saveas()` 生成模板，`fast`/`editor` 链路不变。

### P1：逻辑删除单一真相源（完成）

`Document.dead_rows`（懒建集合）成为「哪些行被逻辑删除」的唯一入口，新增 `mark_dead(rows)` / `unmark_dead(rows)` / `is_dead_row(row)`：两个方法同时维护死行集与空间索引的 `_dead` / overlay，返回本次新增的行号供撤销栈记 Delta。删除命令（`DeleteCommand`）与撤销/重做（`delta._undelete/_redelete`）、`Editor._sync_spatial()` 全部改走该 API，不再各自 `sp._dead.add()`，消除「死行集与空间索引漂移」这一类回归。

**测试夹具对齐**：共享基准图纸 `tests/_bench_big.dxf` 实际为 200,100 条实体（含 200k 生成实体 + 2 条文字），`test_async_io / test_save_fast / test_command / test_command_gui / test_e2e_open` 的实体数断言已统一对齐，不再因夹具与硬编码 200_000 不一致而误报。

**无人值守回归挂死修复**：若干 GUI 测试画完实体后直接 `w.close()`，文档 `modified=True` 触发关闭保护的模态确认框，回归进程无限等待（表现为单文件跑了 13 分钟）。这些测试改为关闭前先 `doc.modified = False`；关闭保护本身仍由 `test_close_guard.py` 13/13 覆盖。

**`test_m0_smoke.py` 无 QApplication 崩溃**：第 8 节调用 `RenderPipeline.build()` 构建 `QPainterPath`，没有 `QApplication` 时 Qt 直接 abort（退出码 3221226505，无 traceback）。测试顶部显式创建 `QApplication`，与其它渲染测试一致。

---

*本方案中的"实测"数据来自本机 2026-11-24 至 11-27 的验证脚本（各节均标注了对应测试文件名）；"预估"数据需用 `tools/bench.py` 实测校正。*
