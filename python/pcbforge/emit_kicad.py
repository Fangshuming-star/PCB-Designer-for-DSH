"""导出 KiCad 6 格式 `.kicad_pcb`（嘉立创EDA专业版可直接导入 KiCad 工程/PCB）。

为什么选 KiCad 6 语法
----------------------
* 嘉立创EDA 官方文档：「支持导入 KiCad v4.06 及以上；只导 PCB 时把 PCB 文件打 zip 即可」；
* KiCad 6 的 `fp_text` / `tstamp` 语法比 7/8 的 `property` / `uuid` 更被第三方解析器兼容；
* 写完立刻用自带解析器回读，核对「网络数 / 封装数 / 焊盘数 / 线段数 / 过孔数 / 板框包围盒」，
  这是「写完必读回」纪律的落点（不是导出成功就算完）。
"""
from __future__ import annotations

import math
import os
import re
import uuid
from typing import Any, Iterable

from . import geom
from .model import Board, Footprint, Pad, PlacedPad, Stackup, Track, Via, Zone

KICAD_LAYER_ORDER_4 = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]


def _u(name: str) -> str:
    """由名字生成稳定 uuid（同一工程两次导出结果一致，freeze 才能复现）。"""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"pcbforge:{name}"))


def _f(v: float) -> str:
    s = f"{v:.6f}".rstrip("0").rstrip(".")
    return s if s not in ("-0", "") else "0"


def _layer_block(layers: list[str]) -> str:
    out = []
    ordinals = {"F.Cu": 0, "B.Cu": 31}
    inner = [l for l in layers if l.startswith("In")]
    for i, l in enumerate(inner):
        ordinals[l] = 1 + i
    for l in layers:
        out.append(f'    ({ordinals.get(l, 0)} "{l}" signal)')
    tech = [
        (32, "B.Adhes", "B.Adhesive"), (33, "F.Adhes", "F.Adhesive"),
        (34, "B.Paste", None), (35, "F.Paste", None),
        (36, "B.SilkS", "B.Silkscreen"), (37, "F.SilkS", "F.Silkscreen"),
        (38, "B.Mask", None), (39, "F.Mask", None),
        (40, "Dwgs.User", "User.Drawings"), (41, "Cmts.User", "User.Comments"),
        (42, "Eco1.User", "User.Eco1"), (43, "Eco2.User", "User.Eco2"),
        (44, "Edge.Cuts", None), (45, "Margin", None),
        (46, "B.CrtYd", "B.Courtyard"), (47, "F.CrtYd", "F.Courtyard"),
        (48, "B.Fab", None), (49, "F.Fab", None),
    ]
    for num, name, alias in tech:
        out.append(f'    ({num} "{name}" user' + (f' "{alias}"' if alias else "") + ")")
    return "\n".join(out)


def _stackup_block(st: Stackup) -> str:
    rows = []
    num = 0
    for layer in st.layers:
        num += 1
        if layer.kind == "copper":
            rows.append(f'      (layer "{layer.name}" {num} (type "copper") '
                        f'(thickness {_f(layer.thickness)}) (material "Copper"))')
        else:
            rows.append(f'      (layer "dielectric {num}" {num} (type "core") '
                        f'(thickness {_f(layer.thickness)}) (material "{layer.material}") '
                        f'(epsilon_r {layer.er}) (loss_tangent {layer.loss_tangent}))')
    return ("    (stackup\n" + "\n".join(rows) + "\n"
            f'      (copper_finish "HASL")\n      (dielectric_constraints no)\n    )')


def _pad_sexpr(p: Pad, fp: Footprint, net_codes: dict[str, int]) -> str:
    x, y = _f(p.x), _f(p.y)
    w, h = _f(p.w), _f(p.height)
    ang = f" {_f(p.angle)}" if abs(p.angle) > 1e-9 else ""
    layers = [l for l in (fp.side == "top" and ["F.Cu", "F.Paste", "F.Mask"] or
                          ["B.Cu", "B.Paste", "B.Mask"])]
    if p.pad_type == "thru":
        layers = ["*.Cu", "*.Mask"]
    if p.pad_type == "npth":
        return (f'    (pad "{p.num}" npth circle (at {x} {y}{ang}) (size {w} {h}) '
                f'(drill {_f(p.drill)}) (layers "*.Cu" "*.Mask"))')
    shape = p.shape
    if shape == "round" and abs(p.w - p.height) < 1e-6:
        shape = "circle"
    elif shape == "oval" or (shape == "round" and abs(p.w - p.height) > 1e-6):
        shape = "oval"
    elif shape == "roundrect":
        shape = "roundrect"
    elif shape == "rect":
        shape = "rect"
    else:
        shape = "rect"
    pad_type = "thru_hole" if p.pad_type == "thru" else "smd"
    extra = ""
    if shape == "roundrect":
        extra = f" (roundrect_rratio {p.roundrect_ratio})"
    drill = f" (drill {_f(p.drill)})" if p.drill else ""
    lay = " ".join(f'"{l}"' for l in layers)
    net = ""
    if p.num in fp.pads and fp.pads[p.num] and fp.pads[p.num] in net_codes:
        code = net_codes[fp.pads[p.num]]
        net = f' (net {code} "{fp.pads[p.num]}")'
    return (f'    (pad "{p.num}" {pad_type} {shape} (at {x} {y}{ang}) (size {w} {h})'
            f'{drill} (layers {lay}){extra}{net})')


def _footprint_sexpr(f: Footprint, net_codes: dict[str, int], index: int) -> str:
    d = f.definition()
    layer = "F.Cu" if f.side == "top" else "B.Cu"
    silk = "F.SilkS" if f.side == "top" else "B.SilkS"
    crt = "F.CrtYd" if f.side == "top" else "B.CrtYd"
    fab = "F.Fab" if f.side == "top" else "B.Fab"
    tx = _f(f.x)
    ty = _f(f.y)
    ang = _f(f.angle % 360.0)
    cy = (d.courtyard or (2.0, 2.0))[1] / 2 - 0.2
    lines = [f'  (footprint "pcbforge:{d.name}" (layer "{layer}")',
             f'    (tstamp {_u("fp:" + f.ref)})',
             f'    (at {tx} {ty} {ang})',
             f'    (attr smd)' if all(p.pad_type == "smd" for p in d.pads) else "    (attr through_hole)",
             f'    (fp_text reference "{f.ref}" (at 0 {_f(-cy)} 0) '
             f'(layer "{silk}") (effects (font (size 1 1) (thickness 0.15))))',
             f'    (fp_text value "{_escape(f.value or d.name)}" (at 0 {_f(cy)} 0) '
             f'(layer "{fab}") hide (effects (font (size 1 1) (thickness 0.15))))']
    for line in d.silk:
        for k in range(len(line) - 1):
            a, b = line[k], line[k + 1]
            lines.append(f'    (fp_line (start {_f(a[0])} {_f(a[1])}) (end {_f(b[0])} {_f(b[1])}) '
                         f'(layer "{silk}") (width 0.12))')
    if d.courtyard:
        w, h = d.courtyard[0] / 2, d.courtyard[1] / 2
        pts = [(-w, -h), (w, -h), (w, h), (-w, h), (-w, -h)]
        for k in range(len(pts) - 1):
            a, b = pts[k], pts[k + 1]
            lines.append(f'    (fp_line (start {_f(a[0])} {_f(a[1])}) (end {_f(b[0])} {_f(b[1])}) '
                         f'(layer "{crt}") (width 0.05))')
    for p in d.pads:
        lines.append(_pad_sexpr(p, f, net_codes))
    lines.append("  )")
    return "\n".join(lines)


def _escape(s: str) -> str:
    return str(s or "").replace("\\", "\\\\").replace('"', '\\"')


def write_kicad(board: Board, path: str, generator: str = "pcbforge") -> str:
    nets = sorted(board.net_names())
    net_codes = {n: i + 1 for i, n in enumerate(nets)}
    out = [f'(kicad_pcb (version 20211014) (generator {generator})',
           '  (general', f'    (thickness {_f(board.stackup.thickness_mm)})', '  )',
           '  (paper "A4")',
           '  (layers', _layer_block(board.layers), '  )',
           '  (setup', '    (pad_to_mask_clearance 0.05)',
           _stackup_block(board.stackup), '  )',
           f'  (net 0 "")']
    for n, code in net_codes.items():
        out.append(f'  (net {code} "{_escape(n)}")')
    for i, f in enumerate(sorted(board.footprints, key=lambda f: f.ref)):
        out.append(_footprint_sexpr(f, net_codes, i))
    # 板框
    outline = board.outline
    for k in range(len(outline)):
        a = outline[k]
        b = outline[(k + 1) % len(outline)]
        out.append(f'  (gr_line (start {_f(a[0])} {_f(a[1])}) (end {_f(b[0])} {_f(b[1])}) '
                   f'(layer "Edge.Cuts") (width 0.1))')
    # 文字
    for t in board.texts:
        lay = t.layer if t.layer in ("F.SilkS", "B.SilkS", "F.Cu", "B.Cu") else "F.SilkS"
        out.append(f'  (gr_text "{_escape(t.text)}" (at {_f(t.x)} {_f(t.y)} {_f(t.angle)}) '
                   f'(layer "{lay}") (effects (font (size {_f(t.size)} {_f(t.size)}) '
                   f'(thickness {_f(t.size * 0.15)}))))')
    # 走线
    for t in board.tracks:
        if t.net not in net_codes:
            continue
        code = net_codes[t.net]
        for (a, b) in t.segments():
            out.append(f'  (segment (start {_f(a[0])} {_f(a[1])}) (end {_f(b[0])} {_f(b[1])}) '
                       f'(width {_f(t.width)}) (layer "{t.layer}") (net {code}))')
    # 过孔
    for v in board.vias:
        if v.net not in net_codes:
            continue
        out.append(f'  (via (at {_f(v.x)} {_f(v.y)}) (size {_f(v.size)}) (drill {_f(v.drill)}) '
                   f'(layers "F.Cu" "B.Cu") (net {net_codes[v.net]}))')
    # 铺铜
    for z in board.zones:
        if z.kind != "pour" or not z.points:
            continue
        code = net_codes.get(z.net, 0)
        pts = " ".join(f'(xy {_f(p[0])} {_f(p[1])})' for p in z.points)
        fill = ""
        if z.filled:
            fp = []
            for ring in z.filled:
                if len(ring) < 3:
                    continue
                fp.append("    (filled_polygon (layer \"%s\") (pts %s))" % (
                    z.layer, " ".join(f'(xy {_f(p[0])} {_f(p[1])})' for p in ring)))
            fill = "\n" + "\n".join(fp)
        out.append(
            f'  (zone (net {code}) (net_name "{_escape(z.net)}") (layer "{z.layer}") '
            f'(tstamp {_u("zone:" + z.net + z.layer)}) (hatch edge 0.5)\n'
            f'    (connect_pads (clearance 0.2))\n    (min_thickness 0.25)\n'
            f'    (fill (thermal_gap 0.5) (thermal_bridge_width 0.5))\n'
            f'    (polygon (pts {pts})){fill}\n  )')
    out.append(")")
    text = "\n".join(out) + "\n"
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return text


# --------------------------------------------------------------------------- #
# 回读（验证导出没丢东西）
# --------------------------------------------------------------------------- #
def _tokenize(text: str) -> list:
    toks: list = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
            continue
        if c == "(":
            toks.append("(")
            i += 1
        elif c == ")":
            toks.append(")")
            i += 1
        elif c == '"':
            j = i + 1
            buf = []
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                    continue
                if text[j] == '"':
                    break
                buf.append(text[j])
                j += 1
            toks.append(("str", "".join(buf)))
            i = j + 1
        else:
            j = i
            while j < n and text[j] not in " \t\r\n()\"":
                j += 1
            toks.append(("sym", text[i:j]))
            i = j
    return toks


def _parse(tokens: list) -> list:
    stack: list[list] = [[]]
    for tok in tokens:
        if tok == "(":
            new: list = []
            stack[-1].append(new)
            stack.append(new)
        elif tok == ")":
            if len(stack) > 1:
                stack.pop()
        else:
            stack[-1].append(tok[1])
    return stack[0]


def read_kicad(path: str) -> dict:
    """把导出的 .kicad_pcb 读回来，返回结构化统计（用于导出后自检）。"""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    tree = _parse(_tokenize(text))
    if not tree or not isinstance(tree[0], list) or not tree[0] or tree[0][0] != "kicad_pcb":
        raise ValueError("不是合法的 kicad_pcb 文件")
    root = tree[0]
    stats = {"nets": [], "footprints": [], "pads": 0, "segments": 0, "vias": 0,
             "zones": 0, "filled_polygons": 0, "outline_points": 0, "layers": []}
    for node in root[1:]:
        if not isinstance(node, list) or not node:
            continue
        head = node[0]
        if head == "net" and len(node) >= 3:
            stats["nets"].append(node[2])
        elif head == "layers":
            for item in node[1:]:
                if isinstance(item, list) and len(item) >= 3:
                    stats["layers"].append(item[2])
        elif head == "footprint" and len(node) > 1:
            ref = ""
            pads = 0
            for item in node:
                if isinstance(item, list):
                    if item and item[0] == "fp_text" and len(item) > 2 and item[1] == "reference":
                        ref = item[2]
                    elif item and item[0] == "pad":
                        pads += 1
            stats["footprints"].append(ref or "?")
            stats["pads"] += pads
        elif head == "segment":
            stats["segments"] += 1
        elif head == "via":
            stats["vias"] += 1
        elif head == "zone":
            stats["zones"] += 1
            for item in node:
                if isinstance(item, list) and item and item[0] == "filled_polygon":
                    stats["filled_polygons"] += 1
        elif head in ("gr_line",):
            for item in node:
                if isinstance(item, list) and item and item[0] == "layer" and len(item) > 1 \
                        and item[1] == "Edge.Cuts":
                    stats["outline_points"] += 1
    stats["net_count"] = len([n for n in stats["nets"] if n])
    stats["footprint_count"] = len(stats["footprints"])
    return stats


def verify_export(board: Board, path: str) -> dict:
    """导出后自检：文件里的数量必须与模型一致（写完必读回）。"""
    st = read_kicad(path)
    expect_pads = sum(len(f.definition().pads) for f in board.footprints)
    expect_segments = sum(max(0, len(t.points) - 1) for t in board.tracks)
    checks = {
        "nets": (st["net_count"], len(board.net_names())),
        "footprints": (st["footprint_count"], len(board.footprints)),
        "pads": (st["pads"], expect_pads),
        "segments": (st["segments"], expect_segments),
        "vias": (st["vias"], len(board.vias)),
        "zones": (st["zones"], len([z for z in board.zones if z.kind == "pour"])),
        "outline_segments": (st["outline_points"], len(board.outline)),
    }
    bad = {k: v for k, v in checks.items() if v[0] != v[1]}
    return {"ok": not bad, "checks": {k: {"file": v[0], "model": v[1]} for k, v in checks.items()},
            "mismatch": bad, "file_stats": st}
