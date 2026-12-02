"""生成 golden 语料（确定性、可入库）。

语料不是「测出来的产物」，而是「输入」。它必须逐字节稳定，否则每次
重建语料都会让 `expected/*.json` 里的句柄漂移，基准一天就废了。
所以默认只做「文件不存在才生成」。

    python tests/golden/_make_corpus.py           # 缺哪份补哪份
    python tests/golden/_make_corpus.py --force   # 全部重建（基准需重锁）

四份语料的分工：

  basic    覆盖 fast 读器认得的所有基础类型 + 三类复合实体
           （INSERT / DIMENSION / HATCH）。保存链路的每条分支都要能
           在这份图上走一遍，否则「测过了」只是测了一个角落。
  chinese  中文与 UTF-8：TEXT/MTEXT 里既有中文又有样式引用。
           §3.1 的 UTF-8 铁律如果被破坏，这里第一个炸。
  styles   图层/线型/颜色/线宽的组合。90% 的保存缺陷都出在
           「属性写在实体上还是随层」，必须有一份专门的图。
  empty    只有块定义、ENTITIES 段一条实体都没有。这是历史上
           「画了线保存成功、重开什么都没有」的那条路径。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import ezdxf

HERE = Path(__file__).resolve().parent
CORPUS = HERE / "in"


def _save(doc, name: str) -> Path:
    CORPUS.mkdir(parents=True, exist_ok=True)
    p = CORPUS / f"{name}.dxf"
    doc.saveas(str(p), encoding="utf-8")
    print(f"  {name:8s} {len(list(doc.modelspace())):3d} 实体  "
          f"{p.stat().st_size:6d} 字节")
    return p


def make_basic() -> None:
    d = ezdxf.new("R2018", setup=True)
    msp = d.modelspace()
    blk = d.blocks.new("PART")
    blk.add_line((0, 0), (10, 0))
    blk.add_line((10, 0), (10, 5))
    blk.add_circle((5, 2.5), 1.5)

    msp.add_line((0, 0), (100, 0))
    msp.add_line((0, 50), (100, 50))
    msp.add_circle((50, 25), 12.5)
    msp.add_arc((0, 100), 30, 15, 250)
    msp.add_point((200, 200))
    msp.add_lwpolyline([(0, 10), (20, 10), (20, 30)], format="xy",
                       close=True)
    # xyseb：带 bulge 的多段线，验证顶点池的三列（x/y/bulge）都落盘
    msp.add_lwpolyline([(200, 0, 0.0, 0.0, 0.0),
                        (220, 10, 0.5, 0.0, 0.0),
                        (240, 0, 0.0, 0.0, 0.0)], format="xyseb")
    msp.add_text("PLAIN", height=5, dxfattribs={"insert": (0, 150)})
    msp.add_mtext("MTEXT LINE 1\\P LINE 2",
                  dxfattribs={"insert": (0, 180), "char_height": 4})
    msp.add_blockref("PART", (300, 0))
    msp.add_blockref("PART", (300, 100),
                     dxfattribs={"xscale": 2.0, "yscale": 2.0,
                                 "rotation": 30})
    msp.add_linear_dim(base=(0, -40), p1=(0, 0), p2=(100, 0)).render()
    h = msp.add_hatch(color=3)
    h.paths.add_polyline_path([(400, 0), (450, 0), (450, 40), (400, 40)],
                              is_closed=True)
    _save(d, "basic")


def make_chinese() -> None:
    d = ezdxf.new("R2018", setup=True)
    d.styles.add("SONG", font="simsun.ttc")
    d.styles.add("HEI", font="simhei.ttf")
    msp = d.modelspace()
    msp.add_line((0, 0), (200, 0))
    msp.add_text("中文测试", height=8,
                 dxfattribs={"insert": (10, 20), "style": "SONG"})
    msp.add_text("图层与线型", height=6,
                 dxfattribs={"insert": (10, 40), "style": "HEI"})
    msp.add_mtext("多行中文\\P第二行：标注①",
                  dxfattribs={"insert": (10, 80), "char_height": 5,
                              "style": "SONG"})
    _save(d, "chinese")


def make_styles() -> None:
    d = ezdxf.new("R2018", setup=True)
    msp = d.modelspace()
    d.layers.add("墙体", color=1, linetype="Continuous")
    d.layers.add("门窗", color=4, linetype="DASHED")
    d.layers.add("轴线", color=2, linetype="CENTER")

    # (图层, 实体色号, 线宽)：256/-1 是 BYLAYER，其余是显式值。
    # 三种组合都要有，否则「撤销后应删掉 62/370 组码」测不出来。
    combos = [("墙体", 256, -1), ("门窗", 3, 30),
              ("轴线", 1, 50), ("0", 256, 25)]
    for i, (lay, col, lwt) in enumerate(combos):
        msp.add_line((i * 10, 0), (i * 10 + 5, 20),
                     dxfattribs={"layer": lay, "color": col,
                                 "lineweight": lwt})
    msp.add_circle((100, 100), 5, dxfattribs={"layer": "墙体", "color": 5})
    msp.add_text("样式文本", height=7,
                 dxfattribs={"layer": "轴线", "style": "Standard"})
    _save(d, "styles")


def make_empty() -> None:
    d = ezdxf.new("R2018", setup=True)
    blk = d.blocks.new("STAMP")
    blk.add_circle((0, 0), 10)
    _save(d, "empty")


MAKERS = {
    "basic": make_basic,
    "chinese": make_chinese,
    "styles": make_styles,
    "empty": make_empty,
}


def main(argv: list[str]) -> int:
    force = "--force" in argv
    built: list[str] = []
    for name, fn in MAKERS.items():
        p = CORPUS / f"{name}.dxf"
        if p.exists() and not force:
            print(f"  {name:8s} 已存在，跳过（{p.stat().st_size} 字节）")
            continue
        fn()
        built.append(name)
    print(f"\n生成 {len(built)} 份：{built}" if built else "\n语料齐备，无需生成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
