"""自动布局：连通性聚类 → 区域分配 → 力导向细化 → 合法化/交换优化。

算法不是黑箱，每一步都能解释、能复现：
1. **连通性聚类**：把「共享网络」当作边，边权 = Σ 1/(net_pins-1)，电源网络权重降到 5%
   （否则 GND 把一切连成一团）。按权重从大到小做并查集合并，得到 3–8 个簇。
2. **区域分配**：连接器锚到板边中点；最大的非连接器簇放中心（通常是主控）；
   电源簇靠近电源连接器；其余簇按角度均分到中心周围的环上。
3. **力导向**：网络吸引（弹簧）+ 器件外框排斥 + 板框/禁布区边界；步长指数衰减。
4. **合法化**：大件优先，按目标点做方形螺旋搜索第一个不与已放 courtyard 重叠、
   不越板框、不压禁布区的位置；重叠判定用 `geom`，与 DRC 同口径。
5. **方向与交换优化**：两脚元件试 0/90°（贴近走线方向）；成对交换位置只要 HPWL 变好且合法。

输出 `placement.json`：每个器件的坐标/角度、HPWL 前后、重叠数、未摆放清单 —— 这是 P5 门控证据。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable

from . import geom
from .geom import BBox
from .model import Board, Footprint, PlacedPad
from .rules import RuleSet


@dataclass
class PlaceOptions:
    margin: float = 1.0              # 距板边最小距离
    gap: float = 0.35                # 器件之间最小间隙
    clusters: int = 0                # 0=自动
    iterations: int = 240
    seed: int = 7
    optimize_orientation: bool = True
    optimize_swap: bool = True
    power_downweight: float = 0.05
    snap: float = 0.05


# --------------------------------------------------------------------------- #
# 度量
# --------------------------------------------------------------------------- #
def pad_positions(board: Board) -> dict[str, list[PlacedPad]]:
    out: dict[str, list[PlacedPad]] = {}
    for f in board.footprints:
        out[f.ref] = f.place_pads()
    return out


def hpwl(board: Board, nets: dict[str, list[tuple[str, str]]] | None = None) -> float:
    """半周长线长（Half-Perimeter Wire Length），布局质量的经典度量。"""
    pads = pad_positions(board)
    if nets is None:
        nets = {}
        for ref, plist in pads.items():
            for p in plist:
                if p.net and p.net != "NO_NET":
                    nets.setdefault(p.net, []).append((ref, p.num))
    total = 0.0
    for net, nodes in nets.items():
        pts = []
        for (ref, num) in nodes:
            for p in pads.get(ref, []):
                if str(p.num) == str(num):
                    pts.append((p.x, p.y))
                    break
        if len(pts) < 2:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        total += (max(xs) - min(xs)) + (max(ys) - min(ys))
    return total


def net_weights(board: Board, power_downweight: float = 0.05) -> dict[str, float]:
    nets: dict[str, list[tuple[str, str]]] = {}
    for f in board.footprints:
        for p in f.place_pads():
            if p.net and p.net != "NO_NET":
                nets.setdefault(p.net, []).append((f.ref, p.num))
    out = {}
    for net, nodes in nets.items():
        refs = {r for r, _ in nodes}
        if len(refs) < 2:
            continue
        w = 1.0 / max(1, len(refs) - 1)
        if _is_power(net):
            w *= power_downweight
        out[net] = w
    return out


def _is_power(net: str) -> bool:
    import re
    return bool(re.fullmatch(r"(?i)(GND|AGND|PGND|DGND|VSS|VCC|VDD|VBAT|VBUS|VIN|VOUT|3V3|5V|\+?\d+V\d*)", net))


# --------------------------------------------------------------------------- #
# 聚类
# --------------------------------------------------------------------------- #
def _components_board(board: Board) -> list[Footprint]:
    return [f for f in board.footprints]


def cluster_footprints(board: Board, weights: dict[str, float]) -> dict[str, int]:
    refs = [f.ref for f in board.footprints]
    parent = {r: r for r in refs}

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
            return True
        return False

    # 边：共享网络的器件对
    pairs: dict[tuple[str, str], float] = {}
    nets: dict[str, set[str]] = {}
    for f in board.footprints:
        for p in f.place_pads():
            if p.net and p.net != "NO_NET":
                nets.setdefault(p.net, set()).add(f.ref)
    for net, rs in nets.items():
        rs = sorted(rs)
        w = weights.get(net, 0.0)
        if w <= 0:
            continue
        for i in range(len(rs)):
            for j in range(i + 1, len(rs)):
                k = (rs[i], rs[j])
                pairs[k] = pairs.get(k, 0.0) + w
    edges = sorted(pairs.items(), key=lambda kv: (-kv[1], kv[0]))
    # 目标簇数
    n = len(refs)
    k = max(2, min(8, round(math.sqrt(n) / 1.5) + 1)) if n > 4 else 1
    merges = 0
    for (a, b), _w in edges:
        if merges >= n - k:
            break
        if union(a, b):
            merges += 1
    groups: dict[int, list[str]] = {}
    for r in refs:
        groups.setdefault(find(r), []).append(r)
    return {r: i for i, (_, rs) in enumerate(sorted(groups.items(), key=lambda kv: -len(kv[1])))
            for r in rs}


# --------------------------------------------------------------------------- #
# 区域分配
# --------------------------------------------------------------------------- #
def _outline_bbox(board: Board, margin: float) -> BBox:
    w, h, src = board.outline_size()
    b = board.bbox()
    if w <= 1e-6 or h <= 1e-6:
        b = board.footprint_bbox()
        if b.w <= 1e-6 or b.h <= 1e-6:
            raise ValueError("板框 bbox 宽/高为 0，且没有器件可兜底；先检查 board.json.outline.points")
    return BBox(b.x0 + margin, b.y0 + margin, b.x1 - margin, b.y1 - margin)


def _is_connector(f: Footprint) -> bool:
    tags = (f.definition().tags or []) if f._def else []
    return any(t in ("connector", "header", "jst", "usb", "battery") for t in tags) or \
        f.ref.upper().startswith(("J", "USB", "CON", "P", "BAT"))


def _is_big(f: Footprint) -> bool:
    b = f.courtyard_bbox()
    return b.w * b.h >= 25.0


def _anchors(board: Board, clusters: dict[str, int], margin: float) -> dict[int, tuple[float, float]]:
    bb = _outline_bbox(board, margin)
    ids = sorted(set(clusters.values()))
    anchors: dict[int, tuple[float, float]] = {}
    # 连接器 → 四条边中点（按数量轮转）
    edges = [(bb.cx, bb.y0), (bb.x1, bb.cy), (bb.cx, bb.y1), (bb.x0, bb.cy)]
    conn_clusters = []
    for f in board.footprints:
        if _is_connector(f):
            conn_clusters.append(clusters[f.ref])
    conn_clusters = list(dict.fromkeys(conn_clusters))
    for i, cid in enumerate(conn_clusters):
        anchors[cid] = edges[i % 4]
    # 其余按体量排序：最大 → 中心；其余环形
    rest = [c for c in ids if c not in anchors]
    sizes = {c: sum(f.courtyard_bbox().w * f.courtyard_bbox().h
                    for f in board.footprints if clusters[f.ref] == c) for c in rest}
    rest.sort(key=lambda c: -sizes.get(c, 0))
    ring = min(bb.w, bb.h) * 0.28
    for i, cid in enumerate(rest):
        if i == 0:
            anchors[cid] = (bb.cx, bb.cy)
        else:
            ang = 2 * math.pi * (i - 1) / max(1, len(rest) - 1)
            anchors[cid] = (bb.cx + ring * math.cos(ang), bb.cy + ring * math.sin(ang))
    return anchors


# --------------------------------------------------------------------------- #
# 合法化
# --------------------------------------------------------------------------- #
class _Occupancy:
    def __init__(self, outline_bbox: BBox, keepouts: list[BBox], gap: float):
        self.bb = outline_bbox
        self.keepouts = keepouts
        self.rects: list[tuple[str, BBox]] = []
        self.gap = gap

    def free(self, ref: str, b: BBox) -> bool:
        if b.x0 < self.bb.x0 or b.y0 < self.bb.y0 or b.x1 > self.bb.x1 or b.y1 > self.bb.y1:
            return False
        for k in self.keepouts:
            if b.intersects(k):
                return False
        for other, o in self.rects:
            if ref != other and b.intersects(o, self.gap):
                return False
        return True

    def add(self, ref: str, b: BBox) -> None:
        self.rects.append((ref, b))

    def move(self, ref: str, b: BBox) -> None:
        self.rects = [(r, bb) for (r, bb) in self.rects if r != ref]
        self.rects.append((ref, b))


def _courtyard_at(f: Footprint, x: float, y: float, angle: float, side: str) -> BBox:
    old = (f.x, f.y, f.angle, f.side)
    f.x, f.y = x, y
    f.angle = angle % 360.0
    b = f.courtyard_bbox()
    f.x, f.y, f.angle, f.side = old
    return b


def _legalize(board: Board, occ: _Occupancy, ref: str, target: tuple[float, float],
              step: float = 0.5, max_ring: int = 80,
              fallback: tuple[float, float] | None = None) -> tuple[float, float]:
    """从目标点出发做方形螺旋，找第一个合法位置。

    找不到时**回退到 fallback（默认原位置）**，绝不「实在放不下就压在别人身上」——
    重叠是 error，宁可不动。
    """
    f = board.fp(ref)
    assert f is not None
    tx, ty = target
    if fallback is None:
        fallback = (f.x, f.y)
    if occ.free(ref, _courtyard_at(f, tx, ty, f.angle, f.side)):
        return (tx, ty)
    for r in range(1, max_ring + 1):
        d = r * step
        cands = []
        for i in range(-r, r + 1):
            cands.append((tx + i * step, ty + d))
            cands.append((tx + i * step, ty - d))
        for j in range(-r + 1, r):
            cands.append((tx + d, ty + j * step))
            cands.append((tx - d, ty + j * step))
        for (x, y) in cands:
            if occ.free(ref, _courtyard_at(f, x, y, f.angle, f.side)):
                return (x, y)
    return fallback


def _keepouts(board: Board, opts: PlaceOptions) -> list[BBox]:
    out = []
    for h in board.holes:
        r = max(3.0, h.d * 1.6)
        out.append(BBox(h.x - r, h.y - r, h.x + r, h.y + r))
    for z in board.zones:
        if z.kind == "keepout" and z.points:
            out.append(z.bbox())
    return out


# --------------------------------------------------------------------------- #
# 力导向
# --------------------------------------------------------------------------- #
def _net_pairs(board: Board, weights: dict[str, float]) -> list[tuple[str, str, float]]:
    nets: dict[str, set[str]] = {}
    for f in board.footprints:
        for p in f.place_pads():
            if p.net and p.net != "NO_NET":
                nets.setdefault(p.net, set()).add(f.ref)
    out = []
    seen = set()
    for net, rs in nets.items():
        w = weights.get(net, 0.0)
        if w <= 0:
            continue
        rs = sorted(rs)
        for i in range(len(rs)):
            for j in range(i + 1, len(rs)):
                k = (rs[i], rs[j])
                if k in seen:
                    continue
                seen.add(k)
                out.append((rs[i], rs[j], w))
    return out


def _force_refine(board: Board, weights: dict[str, float], occ: _Occupancy,
                  opts: PlaceOptions, anchors: dict[str, tuple[float, float]]) -> None:
    refs = [f.ref for f in board.footprints if not f.locked]
    if not refs:
        return
    pairs = _net_pairs(board, weights)
    mobile = set(refs)
    best = hpwl(board)
    best_pos = {f.ref: (f.x, f.y, f.angle) for f in board.footprints}
    for it in range(opts.iterations):
        fx = {r: 0.0 for r in refs}
        fy = {r: 0.0 for r in refs}
        pos = {f.ref: (f.x, f.y) for f in board.footprints}
        # 1) 网络弹簧（带自然长度：只在超过 rest 时拉，过近时轻微推）
        for a, b, w in pairs:
            ax, ay = pos[a]
            bx, by = pos[b]
            dx, dy = bx - ax, by - ay
            d = math.hypot(dx, dy) or 1e-6
            fa = board.fp(a).courtyard_bbox()
            fb = board.fp(b).courtyard_bbox()
            rest = 2.5 + (max(fa.w, fa.h) + max(fb.w, fb.h)) / 2
            weff = min(1.0, w * 4.0)
            if d > rest:
                f = weff * (d - rest) * 0.16
            else:
                f = -weff * (rest - d) * 0.04
            ux, uy = dx / d, dy / d
            if a in mobile:
                fx[a] += ux * f; fy[a] += uy * f
            if b in mobile:
                fx[b] -= ux * f; fy[b] -= uy * f
        # 2) 外框排斥（强）
        for i, a in enumerate(refs):
            fa = board.fp(a); assert fa
            ba = fa.courtyard_bbox()
            for b in refs[i + 1:]:
                fb = board.fp(b); assert fb
                bb2 = fb.courtyard_bbox()
                # 轴对齐的近似间隙
                gx = max(0.0, abs(bb2.cx - ba.cx) - (ba.w + bb2.w) / 2)
                gy = max(0.0, abs(bb2.cy - ba.cy) - (ba.h + bb2.h) / 2)
                gap = math.hypot(gx, gy)
                if gap < 1.5:
                    dx = bb2.cx - ba.cx
                    dy = bb2.cy - ba.cy
                    d = math.hypot(dx, dy) or 1e-6
                    push = (1.5 - gap) * 1.6
                    ux, uy = dx / d, dy / d
                    fx[a] -= ux * push; fy[a] -= uy * push
                    fx[b] += ux * push; fy[b] += uy * push
        # 3) 锚点弹簧（强：保证布局分区不被推翻，只在局部微调）
        for r in refs:
            ax, ay = anchors.get(r, pos[r])
            fx[r] += (ax - pos[r][0]) * 0.6
            fy[r] += (ay - pos[r][1]) * 0.6
        cur = 1.2 * (1.0 - it / max(1, opts.iterations)) + 0.05
        moved = 0
        for r in refs:
            f = board.fp(r); assert f
            ax, ay = anchors.get(r, (f.x, f.y))
            nx = f.x + max(-cur, min(cur, fx[r] * cur))
            ny = f.y + max(-cur, min(cur, fy[r] * cur))
            # 相对货架位置最多漂移 2 mm：细化只在局部，不许把整块布局推翻
            nx = max(ax - 2.0, min(ax + 2.0, nx))
            ny = max(ay - 2.0, min(ay + 2.0, ny))
            b = _courtyard_at(f, nx, ny, f.angle, f.side)
            if occ.free(r, b):
                f.x, f.y = nx, ny
                occ.move(r, b)
                moved += 1
            else:
                for (mx, my) in ((nx, f.y), (f.x, ny)):
                    b2 = _courtyard_at(f, mx, my, f.angle, f.side)
                    if occ.free(r, b2):
                        f.x, f.y = mx, my
                        occ.move(r, b2)
                        moved += 1
                        break
        if moved == 0 and it > 20:
            break
        val = hpwl(board)
        if val < best - 1e-6:
            best = val
            best_pos = {f.ref: (f.x, f.y, f.angle) for f in board.footprints}
    for f in board.footprints:
        if f.ref in best_pos and not f.locked:
            f.x, f.y, f.angle = best_pos[f.ref]


# --------------------------------------------------------------------------- #
# 方向与交换
# --------------------------------------------------------------------------- #
def _two_pin(f: Footprint) -> bool:
    return f._def is not None and len(f._def.pads) == 2 and \
        all(p.pad_type == "smd" for p in f._def.pads)


def _orient_pass(board: Board, occ: _Occupancy) -> None:
    base = hpwl(board)
    for f in board.footprints:
        if f.locked or not _two_pin(f):
            continue
        best = (base, f.angle)
        for ang in (0.0, 90.0, 270.0):
            b = _courtyard_at(f, f.x, f.y, ang, f.side)
            if not occ.free(f.ref, b):
                continue
            old = f.angle
            f.angle = ang
            occ.move(f.ref, b)
            v = hpwl(board)
            if v < best[0] - 1e-4:
                best = (v, ang)
            f.angle = old
        if best[1] != f.angle:
            f.angle = best[1]
            b = _courtyard_at(f, f.x, f.y, f.angle, f.side)
            occ.move(f.ref, b)
            base = hpwl(board)


def _swap_pass(board: Board, occ: _Occupancy, max_pairs: int = 4000) -> None:
    base = hpwl(board)
    cands = [f for f in board.footprints if not f.locked]
    n = 0
    improved = True
    passes = 0
    while improved and passes < 3:
        improved = False
        passes += 1
        for i in range(len(cands)):
            for j in range(i + 1, len(cands)):
                n += 1
                if n > max_pairs:
                    return
                a, b = cands[i], cands[j]
                ax, ay, aa = a.x, a.y, a.angle
                bx, by, ba = b.x, b.y, b.angle
                if math.hypot(ax - bx, ay - by) > 15.0:
                    continue
                if _courtyard_at(a, bx, by, a.angle, a.side).intersects(
                        _courtyard_at(b, ax, ay, b.angle, b.side), 0.0):
                    continue
                ok_a = occ.free(a.ref, _courtyard_at(a, bx, by, ba, a.side))
                ok_b = occ.free(b.ref, _courtyard_at(b, ax, ay, aa, b.side))
                if not (ok_a and ok_b):
                    continue
                a.x, a.y, a.angle = bx, by, ba
                b.x, b.y, b.angle = ax, ay, aa
                v = hpwl(board)
                if v < base - 1e-4:
                    base = v
                    occ.move(a.ref, _courtyard_at(a, a.x, a.y, a.angle, a.side))
                    occ.move(b.ref, _courtyard_at(b, b.x, b.y, b.angle, b.side))
                    improved = True
                else:
                    a.x, a.y, a.angle = ax, ay, aa
                    b.x, b.y, b.angle = bx, by, ba


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def _treemap(bb: BBox, ws: list[float], out: list[BBox] | None = None) -> list[BBox]:
    """按面积比例递归二分（squarified 的简化版），给每个簇一块与其面积相称的矩形。"""
    if out is None:
        out = []
    if len(ws) == 1:
        out.append(bb)
        return out
    total = sum(ws) or 1.0
    acc, k = 0.0, 1
    for i, w in enumerate(ws):
        acc += w
        if acc >= total / 2:
            k = max(1, min(len(ws) - 1, i + 1))
            break
    a, b = ws[:k], ws[k:]
    frac = sum(a) / total
    if bb.w >= bb.h:
        r1 = BBox(bb.x0, bb.y0, bb.x0 + bb.w * frac, bb.y1)
        r2 = BBox(bb.x0 + bb.w * frac, bb.y0, bb.x1, bb.y1)
    else:
        r1 = BBox(bb.x0, bb.y0, bb.x1, bb.y0 + bb.h * frac)
        r2 = BBox(bb.x0, bb.y0 + bb.h * frac, bb.x1, bb.y1)
    _treemap(r1, a, out)
    _treemap(r2, b, out)
    return out


def _bfs_order(board: Board, refs: list[str], weights: dict[str, float]) -> list[str]:
    """按连通性做 BFS，让「电气上相关」的器件在货架里相邻。"""
    if not refs:
        return []
    adj: dict[str, list[tuple[str, float]]] = {r: [] for r in refs}
    for a, b, w in _net_pairs(board, weights):
        if a in adj and b in adj:
            adj[a].append((b, w))
            adj[b].append((a, w))
    for r in adj:
        adj[r].sort(key=lambda kv: (-kv[1], kv[0]))
    seed = max(refs, key=lambda r: (sum(w for _, w in adj[r]),
                                    board.fp(r).courtyard_bbox().w * board.fp(r).courtyard_bbox().h))
    out, seen = [], set()
    stack = [seed]
    while stack:
        r = stack.pop(0)
        if r in seen:
            continue
        seen.add(r)
        out.append(r)
        for (n, _w) in adj[r]:
            if n not in seen:
                stack.append(n)
    out.extend(r for r in sorted(refs) if r not in seen)
    return out


def _shelf_pack(board: Board, refs: list[str], region: BBox, gap: float,
                order: list[str] | None = None) -> dict[str, tuple[float, float]]:
    """在矩形区域里做货架式摆放，返回 ref → 中心坐标。"""
    out: dict[str, tuple[float, float]] = {}
    pad = 0.2
    x0, y0 = region.x0 + pad, region.y0 + pad
    x1, y1 = region.x1 - pad, region.y1 - pad
    x, y, row_h = x0, y0, 0.0
    if order:
        rank = {r: i for i, r in enumerate(order)}
        ordered = sorted(refs, key=lambda r: (rank.get(r, 10 ** 6),
                                              -board.fp(r).courtyard_bbox().w))
    else:
        ordered = sorted(refs, key=lambda r: (-(board.fp(r).courtyard_bbox().w *
                                                board.fp(r).courtyard_bbox().h), r))
    for r in ordered:
        f = board.fp(r); assert f
        b = f.courtyard_bbox()
        w, h = b.w, b.h
        if x + w > x1 + 1e-6 and x > x0:
            x = x0
            y += row_h + gap
            row_h = 0.0
        cx = min(x + w / 2, x1 - w / 2)
        cy = min(y + h / 2, y1 - h / 2)
        out[r] = (cx, cy)
        x += w + gap
        row_h = max(row_h, h)
    # 整块居中：小板不至于全挤在左下角
    if out:
        xs = [p[0] for p in out.values()]
        ys = [p[1] for p in out.values()]
        half_w = max((max(xs) - min(xs)) / 2.0, 0.0)
        half_h = max((max(ys) - min(ys)) / 2.0, 0.0)
        dcx = (region.cx - (max(xs) + min(xs)) / 2.0) if half_w < region.w / 2 else 0.0
        dcy = (region.cy - (max(ys) + min(ys)) / 2.0) if half_h < region.h / 2 else 0.0
        out = {r: (p[0] + dcx, p[1] + dcy) for r, p in out.items()}
    return out


def _place_decoupling(board: Board, occ: _Occupancy, anchors: dict[str, tuple[float, float]],
                      gap: float) -> int:
    """把去耦电容挪到 IC 电源引脚旁边（手册第 3 章：0.1 μF 距引脚 ≤2 mm）。

    只在「同网络、未被占用」的电容里选最近的一个；移动后同步更新占位与锚点，
    避免后续力导向把它又拉走。
    """
    import re
    power = re.compile(r"(?i)^(VCC|VDD|3V3|5V|VIN|VOUT|AVDD|DVDD|VBAT|VBUS|\+?\d+V\d*)")
    caps = [f for f in board.footprints if f.ref.upper().startswith("C") and not f.locked]
    used: set[str] = set()
    moved = 0
    for ic in board.footprints:
        if not ic.ref.upper().startswith("U") or ic.locked:
            continue
        for p in ic.place_pads():
            if not power.match(p.net or ""):
                continue
            best = None
            for c in caps:
                if c.ref in used:
                    continue
                if not any(pp.net == p.net for pp in c.place_pads()):
                    continue
                d = geom.distance((c.x, c.y), (p.x, p.y))
                if best is None or d < best[0]:
                    best = (d, c)
            if best is None:
                continue
            c = best[1]
            if best[0] <= 3.0:
                used.add(c.ref)
                continue
            # 目标点：从 IC 中心指向引脚的方向再往外 2 mm（贴太近会堵住相邻引脚的出线）
            dx, dy = p.x - ic.x, p.y - ic.y
            n = math.hypot(dx, dy) or 1.0
            tx, ty = p.x + dx / n * 2.0, p.y + dy / n * 2.0
            occ.rects = [(r, bb) for (r, bb) in occ.rects if r != c.ref]
            x, y = _legalize(board, occ, c.ref, (tx, ty))
            c.x, c.y = x, y
            occ.add(c.ref, c.courtyard_bbox())
            anchors[c.ref] = (x, y)
            used.add(c.ref)
            moved += 1
    return moved


def _snap_connectors(board: Board, occ: _Occupancy, anchors: dict[str, tuple[float, float]],
                     margin: float) -> int:
    """把连接器推到最近的板边（手册第 16 章：P0 连接器/结构件先定，插拔与走线需要）。"""
    bb = board.bbox()
    moved = 0
    for f in sorted(board.footprints, key=lambda f: f.ref):
        if f.locked:
            continue
        tags = (f._def.tags if f._def else []) or []
        if not any(t in ("connector", "header", "usb", "jst", "battery") for t in tags):
            continue
        b = f.courtyard_bbox()
        dx = f.x - bb.cx
        dy = f.y - bb.cy
        tx, ty = f.x, f.y
        if abs(dx) >= abs(dy):
            tx = (bb.x1 - margin - b.w / 2) if dx >= 0 else (bb.x0 + margin + b.w / 2)
        else:
            ty = (bb.y1 - margin - b.h / 2) if dy >= 0 else (bb.y0 + margin + b.h / 2)
        occ.rects = [(r, o) for (r, o) in occ.rects if r != f.ref]
        x, y = _legalize(board, occ, f.ref, (tx, ty))
        f.x, f.y = x, y
        occ.add(f.ref, f.courtyard_bbox())
        anchors[f.ref] = (x, y)
        moved += 1
    return moved


def auto_place(board: Board, rules: RuleSet | None = None, opts: PlaceOptions | None = None,
               outline: list[tuple[float, float]] | None = None,
               policy: dict | None = None) -> dict:
    """对 board 上未锁定的器件做自动布局，原地修改并返回证据字典。

    ``policy`` 来自 ``board.json.route.policy.order.place``（电源→高速→模拟→数字→IO）；
    它决定**货架摆放的先后**，也就是先放谁、谁占据靠近板边的第一排。
    """
    from . import policy as policy_mod
    opts = opts or PlaceOptions()
    if outline:
        board.outline = list(outline)
    if not board.outline:
        raise ValueError("自动布局需要先有板框（board.outline）")
    if not board.footprints:
        return {"ok": False, "msg": "板上没有器件", "hpwl_before": 0.0, "hpwl_after": 0.0}
    active_policy = policy_mod.normalize(policy)
    placement = policy_mod.placement_order(board, rules or RuleSet.default(), active_policy)
    place_rank = {ref: i for i, ref in enumerate(placement["order"])}

    margin = opts.margin
    bb = _outline_bbox(board, margin)
    keepouts = _keepouts(board, opts)

    # 1) 聚类
    weights = net_weights(board, opts.power_downweight)
    clusters = cluster_footprints(board, weights)
    # 小板或碎簇合并：小于总面积 6% 的簇并入主簇（否则小电阻/电容被分到边角）
    areas0: dict[int, float] = {}
    for r, c in clusters.items():
        areas0[c] = areas0.get(c, 0.0) + max(1.0, board.fp(r).courtyard_bbox().w *
                                             board.fp(r).courtyard_bbox().h)
    if len(board.footprints) <= 20:
        clusters = {r: 0 for r in clusters}
    elif len(areas0) > 2:
        total = sum(areas0.values()) or 1.0
        main = max(areas0, key=lambda c: areas0[c])
        small = {c for c, a in areas0.items() if a < 0.06 * total and c != main}
        if small and len(areas0) - len(small) >= 1:
            clusters = {r: (main if c in small else c) for r, c in clusters.items()}

    # 2) 分区：按簇面积做 treemap，连接器簇优先拿靠边区域
    cids = sorted(set(clusters.values()))
    areas = {c: sum(max(1.0, board.fp(r).courtyard_bbox().w * board.fp(r).courtyard_bbox().h)
                    for r in clusters if clusters[r] == c) for c in cids}
    conn = {c for c in cids if any(_is_connector(board.fp(r)) for r in clusters if clusters[r] == c)}
    ordered = sorted(cids, key=lambda c: (0 if c in conn else 1, -areas[c], c))
    regions = _treemap(bb, [areas[c] for c in ordered])
    region_of = {c: r for c, r in zip(ordered, regions)}
    cluster_anchor = {c: (region_of[c].cx, region_of[c].cy) for c in cids}

    # 3) 初始落位：簇内货架摆放 + 连接器贴板边
    occ = _Occupancy(bb, keepouts, opts.gap)
    for f in board.footprints:
        if f.locked:
            occ.add(f.ref, f.courtyard_bbox())
    anchors: dict[str, tuple[float, float]] = {}
    for c in ordered:
        refs = [r for r in clusters if clusters[r] == c and not board.fp(r).locked]
        bfs = _bfs_order(board, refs, weights)
        bfs_rank = {r: i for i, r in enumerate(bfs)}
        # 策略顺序优先（电源→高速→模拟→数字→IO），同类别内保持连通性 BFS 顺序。
        # 连接器例外：结构件必须先占住板边，否则后放的小器件会把贴边位置挤掉，
        # 这是手册第 16 章「连接器/结构件先定」的硬约束，优先于策略里的 IO 车道。
        refs_sorted = sorted(refs, key=lambda r: (0 if _is_connector(board.fp(r)) else 1,
                                                  place_rank.get(r, 10 ** 6),
                                                  bfs_rank.get(r, 10 ** 6)))
        targets = _shelf_pack(board, refs_sorted, region_of[c], opts.gap,
                              order=refs_sorted)
        for r, (tx, ty) in targets.items():
            f = board.fp(r); assert f
            x, y = _legalize(board, occ, r, (tx, ty))
            f.x, f.y = x, y
            occ.add(r, f.courtyard_bbox())
            anchors[r] = (x, y)

    hpwl_shelf = hpwl(board)
    # 4) 连接器贴边 + 去耦电容贴电源引脚
    snapped = _snap_connectors(board, occ, anchors, opts.margin)
    decoupled = _place_decoupling(board, occ, anchors, opts.gap)
    # 细化门只对「细化本身」负责：基准取贴边/去耦之后的状态，
    # 否则会把「把电容挪到 IC 旁边」导致的长线也算成布局变差。
    before = hpwl(board)
    snapshot = {f.ref: (f.x, f.y, f.angle) for f in board.footprints}
    # 5) 力导向细化（带锚点弹簧，防止塌缩）
    _force_refine(board, weights, occ, opts, anchors)
    # 6) 方向与交换
    if opts.optimize_orientation:
        _orient_pass(board, occ)
    if opts.optimize_swap:
        _swap_pass(board, occ)

    # 6) 收敛后再合法化一遍，消灭残余重叠
    fixed = 0
    for f in sorted(board.footprints, key=lambda f: (-f.courtyard_bbox().w * f.courtyard_bbox().h, f.ref)):
        if f.locked:
            continue
        b = f.courtyard_bbox()
        others = [(r, bb2) for (r, bb2) in occ.rects if r != f.ref]
        bad = (not occ.bb.contains_point((b.x0, b.y0)) or not occ.bb.contains_point((b.x1, b.y1)))
        for (_r, o) in others:
            if b.intersects(o, opts.gap):
                bad = True
                break
        if bad:
            occ.rects = others
            x, y = _legalize(board, occ, f.ref, (f.x, f.y))
            f.x, f.y = x, y
            occ.add(f.ref, f.courtyard_bbox())
            fixed += 1

    after = hpwl(board)
    overlaps = _count_overlaps(board)
    rolled_back = False
    if overlaps > 0:
        # 合法化仍压不掉残余重叠（板太挤 / 初始就重叠）→ 回滚到细化前的状态，
        # 只有回滚确实更少重叠才接受，避免把已经合法的板越改越差。
        refined = {f.ref: (f.x, f.y, f.angle) for f in board.footprints}
        for f in board.footprints:
            if f.ref in snapshot and not f.locked:
                f.x, f.y, f.angle = snapshot[f.ref]
        back = _count_overlaps(board)
        if back < overlaps:
            after = hpwl(board)
            overlaps = back
            rolled_back = True
        else:
            for f in board.footprints:
                if f.ref in refined and not f.locked:
                    f.x, f.y, f.angle = refined[f.ref]
    unplaced = [f.ref for f in board.footprints if f.courtyard_bbox().w <= 0]
    return {
        "ok": overlaps == 0,
        "hpwl_shelf": round(hpwl_shelf, 3),
        "hpwl_before": round(before, 3),
        "hpwl_after": round(after, 3),
        "delta_pct": round((after - before) / before * 100, 2) if before > 0 else 0.0,
        "overlaps": overlaps,
        "rolled_back": rolled_back,
        "relocated": fixed,
        "decoupled": decoupled,
        "snapped": snapped,
        "unplaced": unplaced,
        "policy": active_policy,
        "placement_order": placement["order"],
        "placement_categories": placement["by_category"],
        "clusters": {str(c): sorted([r for r, cc in clusters.items() if cc == c])
                     for c in sorted(set(clusters.values()))},
        "regions": {str(c): [round(region_of[c].x0, 2), round(region_of[c].y0, 2),
                             round(region_of[c].x1, 2), round(region_of[c].y1, 2)] for c in cids},
        "placements": {f.ref: {"x": round(f.x, 3), "y": round(f.y, 3), "angle": f.angle}
                       for f in sorted(board.footprints, key=lambda f: f.ref)},
    }


def _count_overlaps(board: Board) -> int:
    fps = sorted(board.footprints, key=lambda f: f.ref)
    boxes = [(f.ref, f.courtyard_bbox()) for f in fps]
    n = 0
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            if boxes[i][1].intersects(boxes[j][1], 0.05):
                n += 1
    return n


def suggest_board_size(board: Board, rules: RuleSet | None = None, margin: float = 2.0) -> tuple[float, float]:
    """按器件总面积估算板框尺寸（面积 × 系数，保持 4:3 左右）。"""
    area = sum(f.courtyard_bbox().w * f.courtyard_bbox().h for f in board.footprints)
    area *= 2.2
    w = math.sqrt(area * 1.35) + 2 * margin
    h = w / 1.35
    return (round(max(20.0, w), 1), round(max(15.0, h), 1))
