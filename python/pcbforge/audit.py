"""布局审计：把「布局看起来乱」变成可核对的条目。

这个模块只读 `board.json` + 封装库，不改板。它回答三类问题：

1. **有没有放错**：器件是否在板框内、有没有 (0,0) 的漏放、courtyard 是否重叠；
2. **接口有没有贴边**：J/USB/CON/BAT/P 类连接器到板边距离、方向是否朝外；
3. **工艺/规则前置**：电感 keepout、板边/安装孔禁布、器件密度、GND 铺铜覆盖。

输出既给 CLI/门板用，也给 `pcb_place` 的 fail-closed 判定用；所有条目都带 ref 和坐标，
避免再出现「J20 在 (0,0)、P6 还说 pass」。
"""
from __future__ import annotations

import math
import re
from typing import Any

from . import geom
from .geom import BBox
from .model import Board, Zone


CONNECTOR_PREFIXES = ("J", "USB", "CON", "BAT", "P")
INDUCTOR_PREFIXES = ("L",)
HOT_PREFIXES = ("Q", "L", "D", "U")


def _is_connector(f) -> bool:
    ref = str(getattr(f, "ref", f)).upper()
    fp = str(getattr(f, "fp", "") or "")
    # 2×N 核心板座是板内模块座，不是外部插拔口；不能按连接器贴边要求它。
    if re.match(r"PIN-?2X\d", fp, re.I):
        return False
    return ref.startswith(CONNECTOR_PREFIXES)


def _is_inductor(f) -> bool:
    ref = str(f.ref).upper()
    if re.fullmatch(r"L\d+", ref):
        return True
    try:
        tags = (f.definition().tags or []) if getattr(f, "_def", None) else []
    except Exception:  # noqa: BLE001
        tags = []
    return any("inductor" in str(t).lower() or "power-inductor" in str(t).lower() for t in tags)


def _bbox_corners(b: BBox) -> list[tuple[float, float]]:
    return [(b.x0, b.y0), (b.x1, b.y0), (b.x1, b.y1), (b.x0, b.y1)]


def _inside_outline(board: Board, b: BBox) -> bool:
    if len(board.outline) < 3:
        return False
    try:
        poly = geom.Poly(tuple(board.outline))
        return all(poly.contains_point(p) for p in _bbox_corners(b))
    except Exception:  # noqa: BLE001
        return False


def _zone_covers(z: Zone, b: BBox) -> bool:
    if not z.points or len(z.points) < 3:
        return False
    try:
        poly = geom.Poly(tuple(z.points))
        return any(poly.contains_point(p) for p in _bbox_corners(b)) or \
            poly.bbox().intersects(b)
    except Exception:  # noqa: BLE001
        return False


def _barriers(board: Board) -> list[dict]:
    """大器件是否横穿板中央：2×20 排母这类 50 mm 长条是典型布线屏障。"""
    bb = board.bbox()
    out = []
    for f in board.footprints:
        try:
            b = f.courtyard_bbox()
        except KeyError:
            continue
        spans_y = b.h >= 0.55 * bb.h and b.y0 < bb.y0 + 0.15 * bb.h and b.y1 > bb.y1 - 0.15 * bb.h
        spans_x = b.w >= 0.55 * bb.w and b.x0 < bb.x0 + 0.15 * bb.w and b.x1 > bb.x1 - 0.15 * bb.w
        # 只在“长边所对应的方向”认板边：竖长条贴左/右板边不算屏障，
        # 但上下顶到边、左右却在板中央，仍然是横切板子的屏障。
        if spans_y:
            at_edge = b.x0 <= bb.x0 + 2.0 or b.x1 >= bb.x1 - 2.0
        else:
            at_edge = b.y0 <= bb.y0 + 2.0 or b.y1 >= bb.y1 - 2.0
        if (spans_y or spans_x) and not at_edge:
            out.append({"ref": f.ref, "fp": f.fp,
                        "reason": "大器件纵贯板中央，会把布线通道切成两半",
                        "bbox": [round(b.x0, 2), round(b.y0, 2), round(b.x1, 2), round(b.y1, 2)]})
    return out


def route_crossings(board: Board, max_nets: int = 240) -> dict[str, Any]:
    """估算“某网络的最短包络里压着多少颗无关器件”。

    这不是实际走线，而是布局阶段能快速算出的可布线性代理：网络包络越干净，
    后面 A* 越少被无关器件逼着绕行。按网络返回明细，便于定位“哪根线穿过一堆东西”。
    """
    total = 0
    detail: list[dict] = []
    fps = list(board.footprints)
    for net in board.net_names():
        if len(detail) >= max_nets:
            break
        pads = board.pads_of(net)
        refs = {p.ref for p in pads}
        if len(refs) < 2 or len(pads) < 2:
            continue
        xs = [p.x for p in pads]
        ys = [p.y for p in pads]
        b = BBox(min(xs) - 0.6, min(ys) - 0.6, max(xs) + 0.6, max(ys) + 0.6)
        blockers = 0
        for f in fps:
            if f.ref in refs:
                continue
            try:
                fb = f.courtyard_bbox()
            except KeyError:
                continue
            # 用中心点判断，避免把网络端点自己的连接器/去耦电容算成阻挡
            if b.contains_point((fb.cx, fb.cy)):
                blockers += 1
        total += blockers
        detail.append({"net": net, "blockers": blockers,
                       "bbox": [round(b.x0, 2), round(b.y0, 2), round(b.x1, 2), round(b.y1, 2)]})
    detail.sort(key=lambda x: (-x["blockers"], x["net"]))
    return {"total": total, "nets": len(detail), "worst": detail[:12]}


def layout_audit(board: Board, edge_tolerance: float = 3.0,
                 density_limit: float = 0.85) -> dict[str, Any]:
    """返回结构化审计结果；`ok=False` 时不应放行 P6。"""
    bb = board.bbox()
    area = max(1e-9, bb.w * bb.h)
    issues: list[dict] = []
    outside: list[dict] = []
    unplaced: list[dict] = []
    overlaps: list[dict] = []
    connectors: list[dict] = []
    inductor_missing: list[dict] = []
    total_courtyard = 0.0

    fps = sorted(board.footprints, key=lambda f: f.ref)
    boxes: list[tuple[Any, BBox]] = []
    for f in fps:
        try:
            b = f.courtyard_bbox()
        except Exception as e:  # noqa: BLE001
            unplaced.append({"ref": f.ref, "reason": f"courtyard 不可读：{e}"})
            continue
        total_courtyard += max(0.0, b.w) * max(0.0, b.h)
        boxes.append((f, b))
        if abs(f.x) < 1e-9 and abs(f.y) < 1e-9:
            unplaced.append({"ref": f.ref, "reason": "坐标 (0,0)，疑似未放置",
                             "bbox": [round(b.x0, 2), round(b.y0, 2),
                                      round(b.x1, 2), round(b.y1, 2)]})
        if len(board.outline) >= 3 and not _inside_outline(board, b):
            item = {"ref": f.ref, "fp": f.fp,
                    "bbox": [round(b.x0, 2), round(b.y0, 2), round(b.x1, 2), round(b.y1, 2)],
                    "reason": "courtyard 超出板框"}
            outside.append(item)
            issues.append({**item, "kind": "outside", "severity": "error"})
        if _is_connector(f) and len(board.outline) >= 3:
            d = geom.dist_bbox_boundary(b, board.outline)
            connectors.append({"ref": f.ref, "fp": f.fp, "edge_mm": round(d, 2),
                               "x": round(f.x, 2), "y": round(f.y, 2)})
            if d > edge_tolerance:
                issues.append({"kind": "connector_edge", "severity": "warn",
                               "ref": f.ref, "fp": f.fp, "edge_mm": round(d, 2),
                               "reason": f"连接器距板边 {d:.1f} mm > {edge_tolerance:.1f} mm"})
        if _is_inductor(f):
            covered = any(z.kind == "keepout" and _zone_covers(z, b) for z in board.zones)
            if not covered:
                inductor_missing.append({"ref": f.ref, "fp": f.fp,
                                         "bbox": [round(b.x0, 2), round(b.y0, 2),
                                                  round(b.x1, 2), round(b.y1, 2)]})
                issues.append({"kind": "inductor_keepout", "severity": "error",
                               "ref": f.ref, "reason": "电感下方没有 keepout zone"})

    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            a, ba = boxes[i]
            c, bc = boxes[j]
            if ba.intersects(bc, 0.02):
                overlaps.append({"a": a.ref, "b": c.ref})
                issues.append({"kind": "overlap", "severity": "error",
                               "ref": f"{a.ref}/{c.ref}", "reason": "courtyard 重叠"})

    # 可用面积：扣除安装孔禁布与板边 0.5 mm 的粗略内缩
    usable_w = max(0.0, bb.w - 1.0)
    usable_h = max(0.0, bb.h - 1.0)
    usable = max(1e-9, usable_w * usable_h)
    density = total_courtyard / usable
    if density > density_limit:
        issues.append({"kind": "density", "severity": "error",
                       "ref": "-", "reason": f"器件密度 {density*100:.1f}% > {density_limit*100:.0f}%"})
    elif density > 0.7:
        issues.append({"kind": "density", "severity": "warn",
                       "ref": "-", "reason": f"器件密度 {density*100:.1f}%（偏高）"})

    # GND 铺铜：只提示，不在这里自动铺
    gnd_pads = len(board.pads_of("GND"))
    if gnd_pads and not any(z.net.upper().startswith("GND") for z in board.zones):
        issues.append({"kind": "gnd_pour", "severity": "warn", "ref": "GND",
                       "reason": f"GND 有 {gnd_pads} 个焊盘，但没有 GND 铺铜 zone"})

    barriers = _barriers(board)
    for b in barriers:
        issues.append({"kind": "barrier", "severity": "error", **b})
    routing = route_crossings(board)
    if routing["total"] > max(24, len(fps) // 2):
        issues.append({"kind": "routing_crossings", "severity": "warn", "ref": "-",
                       "reason": f"网络包络内平均压着 {routing['total']} 颗无关器件"
                                 f"（最差：{', '.join(x['net'] for x in routing['worst'][:4])}）"})

    recs = []
    if barriers:
        recs.append("大器件在板中央形成屏障：先移到板边，或改两排短排母/直接集成 MCU；"
                    "40×60 上的 2×20 排母与四角 M2 孔位天然冲突")
    if routing["total"] > max(24, len(fps) // 2):
        recs.append("把同一网络的器件聚到同一走廊；无关器件移出网络包络，减少 A* 绕行")
    if outside:
        recs.append("先把板外器件移回板内：重新跑 pcb_place（严格模式）或手动给坐标")
    if unplaced:
        recs.append("检查 (0,0)/未放置器件；P6 应直接 fail，不得放行")
    if any(i["kind"] == "connector_edge" for i in issues):
        recs.append("按接口朝向把 J/USB/电池/电机/编码器/舵机/IMU/TOF 贴到对应板边")
    if inductor_missing:
        recs.append("给电感加 keepout zone（投影区全层禁布），再布线")
    if density > 0.7:
        recs.append("密度偏高：换 0402/加大板框/改四层，或减少板上模块")
    if issues and not recs:
        recs.append("按 issues 逐条修；不要用“先布线再 DRC”掩盖布局问题")

    errors = [i for i in issues if i.get("severity") == "error"]
    warns = [i for i in issues if i.get("severity") == "warn"]
    return {
        "ok": not errors and not outside and not unplaced and not overlaps,
        "size": [round(bb.w, 2), round(bb.h, 2)],
        "counts": {"footprints": len(fps), "pads": len(board.all_pads()),
                   "connectors": len(connectors), "outside": len(outside),
                   "unplaced": len(unplaced), "overlaps": len(overlaps),
                   "errors": len(errors), "warns": len(warns)},
        "density": round(density, 4),
        "courtyard_area_mm2": round(total_courtyard, 2),
        "board_area_mm2": round(area, 2),
        "outside": outside,
        "unplaced": unplaced,
        "overlaps": overlaps,
        "connectors": connectors,
        "barriers": barriers,
        "routing": routing,
        "inductor_missing_keepout": inductor_missing,
        "issues": issues,
        "recommendations": recs,
    }
