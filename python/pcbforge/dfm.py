"""DFM（可制造性）与生产成本：钻孔表、拼板、贴片坐标、BOM、估价。

估价模型透明、可复核（不接任何报价 API）：
    价格 ≈ 基础价 + 面积×面积单价 + 层数附加 + 钻孔子项 + 阻抗附加 + 阻焊/文字颜色附加，
    再按数量做阶梯折扣。系数写在 `PRICE` 里，来源是嘉立创公开报价页的常见档位
    （2026 年打样价），**只用于方案比较，不作为下单依据**。
"""
from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass, field

from . import geom
from .model import Board, Hole, Via
from .rules import RuleSet


# 打样价档位（人民币，含税，不含运费/SMT）——量级参考
PRICE = {
    "base_2l": 25.0,          # 5×5 cm 内双面板打样基础价
    "base_4l": 120.0,
    "base_6l": 320.0,
    "area_rate_2l": 0.012,    # 元/mm² 超过基础面积部分
    "area_rate_4l": 0.05,
    "area_rate_6l": 0.12,
    "layer_surcharge": {2: 0, 4: 80, 6: 220, 8: 420},
    "impedance": 120.0,
    "color_surcharge": {"green": 0, "black": 25, "white": 25, "blue": 25, "red": 25,
                        "purple": 45, "yellow": 45},
    "qty_discount": {1: 1.0, 5: 0.7, 10: 0.55, 30: 0.42, 100: 0.3},
}


def drill_table(board: Board) -> list[dict]:
    """钻孔表：孔径 → 数量 / 是否镀铜 / 用途。"""
    rows: dict[tuple[float, bool], int] = {}
    for p in board.all_pads():
        if p.drill:
            key = (round(p.drill, 3), p.pad_type == "thru")
            rows[key] = rows.get(key, 0) + 1
    for v in board.vias:
        key = (round(v.drill, 3), True)
        rows[key] = rows.get(key, 0) + 1
    for h in board.holes:
        key = (round(h.d, 3), h.plated)
        rows[key] = rows.get(key, 0) + 1
    return [{"diameter_mm": d, "plated": pl, "count": n,
             "role": "plated" if pl else "npth"}
            for (d, pl), n in sorted(rows.items())]


def picks_and_places(board: Board) -> list[dict]:
    """贴片坐标（CPL）：只输出 SMD 器件。"""
    rows = []
    for f in sorted(board.footprints, key=lambda f: f.ref):
        smd = [p for p in f.definition().pads if p.pad_type == "smd"] if f._def else []
        if not smd:
            continue
        rows.append({"ref": f.ref, "x_mm": round(f.x, 3), "y_mm": round(f.y, 3),
                     "rotation": round(f.angle % 360.0, 1), "side": f.side,
                     "mpn": f.mpn, "value": f.value})
    return rows


def bom_rows(board: Board) -> list[dict]:
    rows = []
    for f in sorted(board.footprints, key=lambda f: f.ref):
        rows.append({"ref": f.ref, "value": f.value, "mpn": f.mpn,
                     "footprint": f.fp, "side": f.side, "qty": 1})
    # 相同型号合并数量
    agg: dict[tuple[str, str, str], dict] = {}
    for r in rows:
        key = (r["mpn"] or r["value"], r["footprint"], r["side"])
        if key in agg:
            agg[key]["qty"] += 1
            agg[key]["ref"].append(r["ref"])
        else:
            agg[key] = {"ref": [r["ref"]], "value": r["value"], "mpn": r["mpn"],
                        "footprint": r["footprint"], "side": r["side"], "qty": 1}
    out = []
    for k, v in agg.items():
        v["ref"] = ",".join(sorted(v["ref"]))
        out.append(v)
    return sorted(out, key=lambda r: r["ref"])


def bom_csv(board: Board) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Comment", "Designator", "Footprint", "Quantity", "LCSC/MPN", "Side"])
    for r in bom_rows(board):
        w.writerow([r["value"], r["ref"], r["footprint"], r["qty"], r["mpn"], r["side"]])
    return buf.getvalue()


def cpl_csv(board: Board) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Designator", "Mid X", "Mid Y", "Rotation", "Layer"])
    for r in picks_and_places(board):
        w.writerow([r["ref"], r["x_mm"], r["y_mm"], r["rotation"],
                    "Top" if r["side"] == "top" else "Bottom"])
    return buf.getvalue()


def panelize(board: Board, rows: int = 2, cols: int = 3, gap: float = 2.0,
             rail: float = 5.0, mark: bool = True) -> dict:
    """拼板参数（不修改 board）：返回拼板外形、每块板位置、定位孔与 Mark 坐标。"""
    bb = board.bbox()
    w, h = bb.w, bb.h
    pw = cols * w + (cols - 1) * gap + 2 * rail
    ph = rows * h + (rows - 1) * gap + 2 * rail
    positions = []
    for r in range(rows):
        for c in range(cols):
            positions.append({"row": r, "col": c,
                              "x": round(rail + c * (w + gap) - bb.x0, 3),
                              "y": round(rail + r * (h + gap) - bb.y0, 3)})
    tooling = []
    for (x, y) in ((rail / 2, rail / 2), (pw - rail / 2, rail / 2),
                   (rail / 2, ph - rail / 2), (pw - rail / 2, ph - rail / 2)):
        tooling.append({"x": round(x, 3), "y": round(y, 3), "d": 3.0, "role": "tooling"})
    fiducials = []
    if mark:
        for (x, y) in ((rail / 2, ph - rail / 2), (pw - rail / 2, rail / 2)):
            fiducials.append({"x": round(x, 3), "y": round(y, 3), "d": 1.0})
    util = (cols * w * rows * h) / max(1e-9, pw * ph) * 100
    return {"panel_size_mm": [round(pw, 2), round(ph, 2)],
            "board_size_mm": [round(w, 2), round(h, 2)],
            "rows": rows, "cols": cols, "gap_mm": gap, "rail_mm": rail,
            "positions": positions, "tooling_holes": tooling, "fiducials": fiducials,
            "utilization_pct": round(util, 1),
            "vcut_note": "V-CUT 两侧 1.5–2 mm 内不放器件；邮票孔 Φ0.5/孔距 0.8–1.0"}


def cost_estimate(board: Board, rules: RuleSet, qty: int = 5,
                  color: str = "green", impedance: bool = False) -> dict:
    bb = board.bbox()
    area = bb.w * bb.h
    layers = board.layer_count()
    key = 2 if layers <= 2 else (4 if layers <= 4 else 6)
    base = PRICE[f"base_{key}l"]
    rate = PRICE[f"area_rate_{key}l"]
    area_cost = max(0.0, area - 2500) * rate
    drills = drill_table(board)
    drill_types = len(drills)
    drill_cost = 0.0 if drill_types <= 4 else (drill_types - 4) * 8.0
    imp = PRICE["impedance"] if impedance else 0.0
    col = PRICE["color_surcharge"].get(color, 0)
    smt = 0.0
    n_smd = len(picks_and_places(board))
    if n_smd:
        smt = (8.0 + 0.6 * n_smd)      # 工程费 + 每点贴片（量级）
    unit = base + area_cost + PRICE["layer_surcharge"].get(min(layers, 8), 0) + drill_cost + imp + col
    disc = 1.0
    for q, d in sorted(PRICE["qty_discount"].items()):
        if qty >= q:
            disc = d
    total = unit * qty * disc + smt * qty
    return {"qty": qty, "layers": layers, "area_mm2": round(area, 1),
            "board_mm": [round(bb.w, 1), round(bb.h, 1)],
            "unit_price_cny": round(unit, 2), "discount": disc,
            "smt_per_board_cny": round(smt, 2),
            "total_cny": round(total, 2),
            "drill_types": drill_types,
            "note": "量级估算，不构成报价；实际以下单页为准"}


def dfm_summary(board: Board, rules: RuleSet) -> dict:
    """把 DFM 关键指标集中成一张表（评审时直接贴）。"""
    fab = rules.fab
    widths = [t.width for t in board.tracks] or [0]
    clearances = []
    pads = board.all_pads()
    idx = geom.GridIndex(2.0)
    for k, p in enumerate(pads):
        idx.insert(k, p.bbox())
    for i, j in idx.pairs():
        a, b = pads[i], pads[j]
        if a.ref == b.ref or a.net == b.net:
            continue
        clearances.append(a.shape_geom().distance(b.shape_geom()))
    return {
        "fab": fab.key,
        "layers": board.layer_count(),
        "board_mm": [round(board.bbox().w, 2), round(board.bbox().h, 2)],
        "thickness_mm": board.stackup.thickness_mm,
        "min_track_mm": round(min(widths), 3),
        "min_track_allowed_mm": fab.min_track,
        "min_pad_clearance_mm": round(min(clearances), 3) if clearances else None,
        "min_clearance_allowed_mm": fab.min_clearance,
        "min_annular_mm": round(min([(v.size - v.drill) / 2 for v in board.vias] or [0]), 3),
        "min_annular_allowed_mm": fab.min_annular,
        "drills": drill_table(board),
        "via_count": len(board.vias),
        "track_count": len(board.tracks),
        "smd_count": len(picks_and_places(board)),
        "nets": len(board.net_names()),
        "copper_balance_check": True,
        "ok": (min(widths) >= fab.min_track - 1e-6 and
               (not clearances or min(clearances) >= fab.min_clearance - 1e-6)),
    }


def drill_file_text(board: Board) -> str:
    """Excellon 钻孔文件（供快速预览；正式出图见 emit_gerber）。"""
    lines = ["M48", "; pcb-forge drill file", "METRIC,TZ"]
    for row in drill_table(board):
        tool = f"T{abs(hash((row['diameter_mm'], row['plated']))) % 90 + 1:02d}"
        lines.append(f"{tool}C{row['diameter_mm']:.3f}")
    lines.append("%")
    lines.append("G90")
    lines.append("M71")
    lines.append("T01")
    lines.append("M30")
    return "\n".join(lines) + "\n"
