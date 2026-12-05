"""铺铜：GND 铜皮填充、孤岛处理、缝合过孔。

为什么自己做填充
----------------
嘉立创 EDA / KiCad 会在打开工程时自己重算铺铜，但 **Gerber 与 SVG/PNG 预览必须
由我们自己算**（否则别人拿到的 Gerber 里没有铜，或者铜连到别的网络上）。
这里用「栅格化 + 边界跟踪」实现填充：

1. 以 ``res`` 把铺铜外框栅格化，格子中心在框内才算候选；
2. 把所有**异网铜**（焊盘/走线/过孔）按 ``间距 + 安全余量`` 膨胀，落在其中的格子扣掉；
3. 同网焊盘所在的格子保留（直连；热焊盘由 EDA 侧重算，见 docs/dfm.md 说明）；
4. 用边界跟踪（marching-squares 的方格版）把保留格拼成闭合轮廓；
5. 按面积分出外轮廓与孔，用 Douglas-Peucker 简化到 0.05 mm。

孤岛处理：与主地不连通（没有过孔/焊盘落在上面）且面积小于阈值的小岛直接删除，
手册第 41 章（「孤岛必须删除或就近接地」）。缝合过孔：在铜皮内按间距网格打地孔，
落在禁布/其它网络上就跳过。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from . import geom
from .geom import BBox, Capsule, Disk, Poly, Shape
from .model import Board, Via, Zone
from .rules import RuleSet


# --------------------------------------------------------------------------- #
# 栅格与轮廓
# --------------------------------------------------------------------------- #
class Mask:
    def __init__(self, bb: BBox, res: float):
        self.bb = bb
        self.res = res
        self.nx = max(1, int(math.ceil(bb.w / res)) + 2)
        self.ny = max(1, int(math.ceil(bb.h / res)) + 2)
        self.data = bytearray(self.nx * self.ny)

    def set(self, i: int, j: int, v: int = 1) -> None:
        if 0 <= i < self.nx and 0 <= j < self.ny:
            self.data[j * self.nx + i] = v

    def get(self, i: int, j: int) -> int:
        if 0 <= i < self.nx and 0 <= j < self.ny:
            return self.data[j * self.nx + i]
        return 0

    def cell(self, x: float, y: float) -> tuple[int, int]:
        return (int(round((x - self.bb.x0) / self.res)),
                int(round((y - self.bb.y0) / self.res)))

    def xy(self, i: int, j: int) -> tuple[float, float]:
        return (self.bb.x0 + i * self.res, self.bb.y0 + j * self.res)

    def fill_shape(self, shape: Shape, value: int = 1) -> None:
        bb = shape.bbox()
        i0, j0 = self.cell(bb.x0 - self.res, bb.y0 - self.res)
        i1, j1 = self.cell(bb.x1 + self.res, bb.y1 + self.res)
        for j in range(max(0, j0), min(self.ny - 1, j1) + 1):
            y = self.xy(0, j)[1]
            for i in range(max(0, i0), min(self.nx - 1, i1) + 1):
                x = self.xy(i, 0)[0]
                if shape.contains_point((x, y)):
                    self.set(i, j, value)

    def clear_shape(self, shape: Shape, value: int = 0) -> None:
        bb = shape.bbox()
        i0, j0 = self.cell(bb.x0 - self.res, bb.y0 - self.res)
        i1, j1 = self.cell(bb.x1 + self.res, bb.y1 + self.res)
        for j in range(max(0, j0), min(self.ny - 1, j1) + 1):
            y = self.xy(0, j)[1]
            for i in range(max(0, i0), min(self.nx - 1, i1) + 1):
                x = self.xy(i, 0)[0]
                if shape.contains_point((x, y)):
                    self.set(i, j, value)

    def trace_boundaries(self) -> list[list[tuple[float, float]]]:
        """把值为 1 的格子拼成闭合轮廓（整数格坐标拼接，最后换算成 mm）。"""
        edges: dict[tuple[int, int], list[tuple[int, int]]] = {}

        def add(p, q):
            edges.setdefault(p, []).append(q)

        for j in range(self.ny):
            for i in range(self.nx):
                if not self.get(i, j):
                    continue
                x0, y0, x1, y1 = i, j, i + 1, j + 1
                if not self.get(i, j + 1):        # 上边
                    add((x0, y1), (x1, y1))
                if not self.get(i, j - 1):        # 下边
                    add((x1, y0), (x0, y0))
                if not self.get(i - 1, j):        # 左边
                    add((x0, y0), (x0, y1))
                if not self.get(i + 1, j):        # 右边
                    add((x1, y1), (x1, y0))
        loops: list[list[tuple[int, int]]] = []
        while edges:
            start = next(iter(edges))
            loop = [start]
            cur = start
            prev = None
            for _ in range(400000):
                outs = edges.get(cur)
                if not outs:
                    break
                # 在多个候选方向里选「最靠右转」的，保证轮廓不自交
                if len(outs) == 1:
                    nxt = outs.pop()
                else:
                    if prev is not None:
                        dx, dy = cur[0] - prev[0], cur[1] - prev[1]
                    else:
                        dx, dy = 1, 0
                    def turn(q):
                        ex, ey = q[0] - cur[0], q[1] - cur[1]
                        cross = dx * ey - dy * ex
                        dot_ = dx * ex + dy * ey
                        return math.atan2(cross, dot_)
                    outs.sort(key=turn)          # 逆时针转得最少的优先
                    nxt = outs.pop(0)
                if not outs:
                    edges.pop(cur, None)
                prev, cur = cur, nxt
                if cur == start:
                    break
                loop.append(cur)
            if len(loop) >= 4:
                loops.append([(self.bb.x0 + x * self.res, self.bb.y0 + y * self.res)
                              for (x, y) in loop])
        return [_simplify_dp(lp, 0.05) for lp in loops]


def _simplify_dp(pts: list[tuple[float, float]], tol: float) -> list[tuple[float, float]]:
    """Douglas-Peucker 简化闭合折线（保留首尾）。"""
    if len(pts) <= 3:
        return pts

    def rec(a, b, idxs):
        if b - a < 2:
            return
        p, q = pts[a], pts[b]
        best, bi = -1.0, -1
        for k in range(a + 1, b):
            d = geom.dist_point_seg(pts[k], p, q)
            if d > best:
                best, bi = d, k
        if best > tol:
            keep.add(bi)
            rec(a, bi, idxs)
            rec(bi, b, idxs)

    keep: set[int] = set()
    rec(0, len(pts) - 1, None)
    out = [pts[0]] + [pts[i] for i in sorted(keep)] + [pts[-1]]
    # 去共线
    return geom.simplify_collinear(out, tol * 0.3)


# --------------------------------------------------------------------------- #
# 填充单个铺铜
# --------------------------------------------------------------------------- #
def fill_zone(board: Board, zone: Zone, rules: RuleSet, res: float = 0.15,
              thermal_gap: float | None = None) -> list[list[tuple[float, float]]]:
    """计算铺铜的实际铜面轮廓（含孔）。结果同时写回 zone.filled。"""
    if len(zone.points) < 3:
        return []
    poly = Poly(tuple(zone.points))
    bb = poly.bbox().inflate(res * 2)
    mask = Mask(bb, res)
    mask.fill_shape(poly, 1)
    clr = zone.clearance if zone.clearance is not None else \
        max(rules.fab.min_clearance + 0.05, rules.netclasses.get(
            rules.class_of(zone.net).name).clearance)
    # 异网铜 → 扣掉（膨胀 = 用「圆盘膨胀」近似：把形状按 clearance 放大后清格）
    layers = [zone.layer]
    for p in board.pads_of_any() if hasattr(board, "pads_of_any") else board.all_pads():
        if p.net == zone.net:
            continue
        if not p.on_layer(zone.layer):
            continue
        mask.clear_shape(_grow(p.shape_geom(), clr, res), 0)
    for t in board.tracks:
        if t.net == zone.net or t.layer != zone.layer:
            continue
        for sh in t.shapes():
            mask.clear_shape(_grow(sh, clr, res), 0)
    for v in board.vias:
        if v.net == zone.net:
            continue
        mask.clear_shape(_grow(v.shape(), clr, res), 0)
    for h in board.holes:
        mask.clear_shape(Disk(h.x, h.y, h.d / 2 + clr + 0.1), 0)
    # 板边
    outline = Poly(tuple(board.outline)) if len(board.outline) >= 3 else None
    if outline is not None:
        inset = geom.offset_poly_outward(board.outline, -(rules.fab.edge_clearance + 0.05))
        keep = Poly(tuple(inset))
        for j in range(mask.ny):
            for i in range(mask.nx):
                if mask.get(i, j) and not keep.contains_point(mask.xy(i, j)):
                    mask.set(i, j, 0)
    # 同网焊盘区域保留（直连），并对「同网但被扣掉」的焊盘做补偿
    for p in board.pads_of(zone.net):
        if p.on_layer(zone.layer):
            mask.fill_shape(p.shape_geom(), 1)

    loops = mask.trace_boundaries()
    raw = [lp for lp in loops if len(lp) >= 3 and abs(geom.poly_area(lp)) > (zone.min_width ** 2)]
    # 按包含关系分层：偶数层是外轮廓，奇数层是孔；统一方向（外 CCW / 孔 CW）
    classified: list[tuple[list[tuple[float, float]], int, float]] = []
    for i, lp in enumerate(raw):
        depth = sum(1 for j, o in enumerate(raw) if j != i and geom.poly_contains(o, lp[0]))
        area = geom.poly_area(lp)
        if depth % 2 == 0 and area < 0:
            lp = list(reversed(lp))
            area = -area
        elif depth % 2 == 1 and area > 0:
            lp = list(reversed(lp))
            area = -area
        classified.append((lp, depth, area))
    # 小岛删除（手册第 41 章：孤岛必须删除或就近接地）；其内部的孔一并删除
    keep: list[tuple[list[tuple[float, float]], int, float]] = []
    dropped: list[list[tuple[float, float]]] = []
    for (lp, depth, area) in classified:
        if depth % 2 == 0 and not zone.keep_islands and abs(area) < 1.0 and \
                not _island_has_via(board, lp, zone):
            dropped.append(lp)
            continue
        if depth % 2 == 1 and any(geom.poly_contains(d, lp[0]) for d in dropped):
            continue
        keep.append((lp, depth, area))
    out = [lp for (lp, _d, _a) in keep]
    zone.filled = out
    return out


def _grow(shape: Shape, d: float, res: float) -> Shape:
    """把形状按 d 膨胀（圆/胶囊精确，多边形用顶点外扩）。"""
    if isinstance(shape, Disk):
        return Disk(shape.cx, shape.cy, shape.r + d)
    if isinstance(shape, Capsule):
        return Capsule(shape.a, shape.b, shape.r + d)
    if isinstance(shape, Poly):
        return Poly(tuple(geom.offset_poly(shape.points, d)), tuple(
            tuple(geom.offset_poly(h, -d)) for h in shape.holes))
    return shape


def _island_has_via(board: Board, loop: list[tuple[float, float]], zone: Zone) -> bool:
    poly = Poly(tuple(loop))
    for v in board.vias:
        if poly.contains_point((v.x, v.y)):
            return True
    for p in board.pads_of(zone.net):
        if poly.contains_point((p.x, p.y)):
            return True
    return False


# --------------------------------------------------------------------------- #
# 板级：加 GND 铺铜 + 缝合孔
# --------------------------------------------------------------------------- #
def add_gnd_zones(board: Board, rules: RuleSet, layers: list[str] | None = None,
                  margin: float | None = None, fill: bool = True) -> list[Zone]:
    """在外层（或指定层）补 GND 铺铜，并按需填充。"""
    if not board.outline:
        return []
    layers = layers or [l for l in board.layers if l in ("F.Cu", "B.Cu")] or board.layers[:1]
    margin = rules.fab.edge_clearance + 0.1 if margin is None else margin
    inset = geom.offset_poly_outward(board.outline, -margin)
    zones = []
    for layer in layers:
        if any(z.kind == "pour" and z.layer == layer and z.net.upper().startswith("GND")
               for z in board.zones):
            continue
        z = Zone(net="GND", layer=layer, points=list(inset), priority=1, kind="pour",
                 clearance=max(rules.fab.min_clearance + 0.05, 0.2), thermal=True,
                 min_width=0.25)
        board.zones.append(z)
        if fill:
            fill_zone(board, z, rules)
        zones.append(z)
    return zones


def stitch_vias(board: Board, rules: RuleSet, spacing: float = 4.0,
                net: str = "GND", layers: tuple[str, str] = ("F.Cu", "B.Cu")) -> list[Via]:
    """在 GND 铜皮内按网格补缝合过孔（手册第 6 章：λ/20 与「换层补回流孔」）。

    缝合孔是**额外**的，不承担连通性；放不下或与已有孔太近就不放（宁缺毋滥）。
    """
    if not any(t.net == net for t in board.tracks) and not board.pads_of(net):
        return []
    pad_vias: list[Via] = []
    bb = board.bbox()
    drill, size = rules.via_geometry(net)
    x = bb.x0 + spacing / 2
    while x < bb.x1:
        y = bb.y0 + spacing / 2
        while y < bb.y1:
            if _can_place_via(board, rules, net, x, y, size, drill):
                v = Via(net=net, x=round(x, 3), y=round(y, 3), drill=drill, size=size,
                        stitch=True)
                board.vias.append(v)
                pad_vias.append(v)
            y += spacing
        x += spacing
    return pad_vias


def _can_place_via(board: Board, rules: RuleSet, net: str, x: float, y: float,
                   size: float, drill: float) -> bool:
    if board.outline and geom.dist_point_boundary((x, y), board.outline) < \
            rules.fab.edge_clearance + size / 2:
        return False
    probe = Disk(x, y, size / 2)
    for p in board.all_pads():
        if p.net == net:
            continue
        need = rules.clearance(net, p.net or "Default")
        if p.shape_geom().distance(probe) < need - 1e-6:
            return False
    for t in board.tracks:
        if t.net == net:
            continue
        need = rules.clearance(net, t.net or "Default")
        for sh in t.shapes():
            if sh.distance(probe) < need - 1e-6:
                return False
    for v in board.vias:
        if v.net == net:
            continue
        need = rules.clearance(net, v.net or "Default")
        if geom.distance((v.x, v.y), (x, y)) - (v.size + size) / 2 < need - 1e-6:
            return False
    for v in board.vias:
        if geom.distance((v.x, v.y), (x, y)) < (v.drill + drill) / 2 + rules.fab.min_hole_to_hole:
            return False
    for h in board.holes:
        if geom.distance((h.x, h.y), (x, y)) < (h.d + drill) / 2 + 0.5:
            return False
    return True


def pour_all(board: Board, rules: RuleSet, stitch: bool = True,
             spacing: float = 4.0) -> dict:
    """入口：补 GND 铺铜 → 缝合孔 → 重新填充（孔会影响铜面）。"""
    zones = add_gnd_zones(board, rules, fill=False)
    vias = stitch_vias(board, rules, spacing=spacing) if stitch else []
    for z in zones:
        fill_zone(board, z, rules)
    return {"zones": [{"net": z.net, "layer": z.layer, "polygons": len(z.filled),
                       "area_mm2": round(sum(abs(geom.poly_area(p)) for p in z.filled), 2)}
                      for z in zones],
            "vias": len(vias)}
