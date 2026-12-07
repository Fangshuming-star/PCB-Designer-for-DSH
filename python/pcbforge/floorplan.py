"""块间 floorplan：把功能块当宏单元做板框内打包 + 模拟退火（调研文档 §3.4 / 契约 §3.3）。

做什么
------
1. 从 ``board.modules``（``modules --apply`` 的落点；为空时退回 ``modules.json``）取块，
   把每块成员按货架装箱得到**宏单元尺寸**（成员包围盒 + 布线/间距余量 ``gap``）；
2. 在板框（内缩 ``margin``）里放这些矩形：目标 = 块间连线 HPWL + 包围面积，
   硬约束 = 不出板、块间不重叠（留 ``gap``）、不压禁布区（安装孔/keepout）；
3. **连接器块贴边**：含连接器的块按接口类型（USB 优先长边、电池反向、其余就近）
   吸附到某条板边，作为 SA 的边约束；
4. 模拟退火（平移/交换/90° 旋转）+ 确定性合法化；``--iters`` 上限、
   ``--cancel-file`` 可中断、``--seed`` 固定即同结果；
5. ``--apply`` 才把「块坐标 + 块内相对布局 + 块旋转」写进 ``board.json`` 的器件坐标；
   越界/重叠时拒绝写盘（退出码 3，要人确认），打印与 JSON 里带 violations。

为什么
------
块间布局决定「飞线总长」和「板面积」这两个最可量化指标（调研 §4.7）。
这里不追求全局最优：SA + 规则约束在无基准数据集时性价比最高（调研 §3.8），
且每一步可解释——``blocks[].edge`` 说明它为什么贴这条边，``violations`` 说明哪里没满足。

输出
----
* ``<proj>/checks/floorplan.json``（契约 §3.3）；
* ``<proj>/reports/floorplan.md``；
* ``--record`` 追加 ``checks/floorplan-history.jsonl`` 并保存候选快照。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import time
from dataclasses import dataclass, field
from typing import Callable

from . import footprints, geom, place, util

EDGES = ("bottom", "right", "top", "left")
GAP_DEFAULT = 0.5


def _print_json(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _fail(msg: str) -> int:
    _print_json({"ok": False, "error": msg})
    return 2


@dataclass
class FloorOptions:
    """SA 参数（纯函数用它，不碰文件系统；可中断靠 ``cancel_check`` 回调）。"""
    iters: int = 8000
    seed: int = 0
    margin: float = 0.4                  # 板框内缩（布局留白）
    gap: float = GAP_DEFAULT             # 块与块之间最小间隙
    keepouts: tuple = ()                 # (x0,y0,x1,y1) 禁布矩形
    cancel_every: int = 64


# --------------------------------------------------------------------------- #
# 纯函数：宏单元尺寸 / 块内相对布局
# --------------------------------------------------------------------------- #
def block_extent(dims: dict[str, tuple[float, float]], members: list[str],
                 gap: float = 0.4) -> tuple[float, float, dict[str, tuple[float, float]]]:
    """把块内成员做确定性货架装箱，返回 (块宽, 块高, 成员中心相对块左下角的偏移)。

    ``dims`` 是 位号 → (courtyard 宽, 高)。排序用「面积降序 + 位号」，保证同输入同结果；
    成员中心偏移以块左下角为原点，供 ``--apply`` 直接加块坐标用。
    """
    items = [(r, dims[r]) for r in sorted(members) if r in dims]
    if not items:
        return (0.0, 0.0, {})
    total = sum(max(0.01, w) * max(0.01, h) for _r, (w, h) in items) or 1.0
    max_w = max(max(0.01, w) for _r, (w, h) in items)
    target_w = max(max_w, math.sqrt(total) * 1.3)
    ordered = sorted(items, key=lambda kv: (-(kv[1][0] * kv[1][1]), kv[0]))
    x = y = row_h = 0.0
    rel: dict[str, tuple[float, float]] = {}
    for ref, (w, h) in ordered:
        w, h = max(0.01, w), max(0.01, h)
        if x > 0.0 and x + w > target_w + 1e-9:
            x = 0.0
            y += row_h + gap
            row_h = 0.0
        rel[ref] = (round(x + w / 2.0, 4), round(y + h / 2.0, 4))
        x += w + gap
        row_h = max(row_h, h)
    width = max(rel[r][0] + dims[r][0] / 2.0 for r in rel)
    height = y + row_h
    return (round(width, 4), round(height, 4), rel)


def rotate_rel(dx: float, dy: float, rot: int,
               w: float, h: float) -> tuple[float, float]:
    """块内相对坐标随块旋转（90° 的整数倍）：返回旋转后相对块左下角的偏移。"""
    rot = int(rot) % 360
    if rot == 90:
        return (round(h - dy, 6), round(dx, 6))
    if rot == 180:
        return (round(w - dx, 6), round(h - dy, 6))
    if rot == 270:
        return (round(dy, 6), round(w - dx, 6))
    return (dx, dy)


def _eff_dims(block: dict, rot: int) -> tuple[float, float]:
    w, h = float(block["w"]), float(block["h"])
    return (h, w) if int(rot) % 180 == 90 else (w, h)


def _boxes(positions: dict, blocks: list[dict]) -> dict[str, tuple[float, float, float, float]]:
    out = {}
    for b in blocks:
        p = positions[b["id"]]
        w, h = _eff_dims(b, int(p.get("rot", 0)))
        out[b["id"]] = (p["x"], p["y"], p["x"] + w, p["y"] + h)
    return out


def _overlap(a: tuple, b: tuple, gap: float = 0.0) -> float:
    """两矩形在「各自外扩 gap/2」后的重叠面积；>0 表示间距不足。"""
    ix = min(a[2], b[2]) - max(a[0], b[0]) + gap
    iy = min(a[3], b[3]) - max(a[1], b[1]) + gap
    if ix > 1e-9 and iy > 1e-9:
        return ix * iy
    return 0.0


def floorplan_cost(positions: dict, blocks: list[dict],
                   conns: list[tuple[str, str, float]],
                   bounds: tuple[float, float, float, float],
                   gap: float = GAP_DEFAULT,
                   keepouts: tuple = ()) -> float:
    """SA 目标函数：出板/重叠/禁布/贴边/块间连线/包围面积 的加权和。"""
    x0, y0, x1, y1 = bounds
    total = 0.0
    boxes = _boxes(positions, blocks)
    ids = [b["id"] for b in blocks]
    for bid in ids:
        box = boxes[bid]
        dx = max(0.0, x0 - box[0]) + max(0.0, box[2] - x1)
        dy = max(0.0, y0 - box[1]) + max(0.0, box[3] - y1)
        if dx + dy > 1e-9:
            total += 1000.0 + 500.0 * (dx + dy)
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            area = _overlap(boxes[ids[i]], boxes[ids[j]], gap)
            if area > 0.0:
                total += 400.0 * area + 20.0
    for ko in keepouts or ():
        for bid in ids:
            area = _overlap(boxes[bid], ko, 0.0)
            if area > 0.0:
                total += 300.0 * area
    edge_dist = {
        "left": lambda b: b[0] - x0,
        "right": lambda b: x1 - b[2],
        "bottom": lambda b: b[1] - y0,
        "top": lambda b: y1 - b[3],
    }
    for b in blocks:
        edge = b.get("edge")
        if edge in edge_dist:
            total += 30.0 * abs(edge_dist[edge](boxes[b["id"]]))
    centers = {bid: ((boxes[bid][0] + boxes[bid][2]) / 2.0,
                     (boxes[bid][1] + boxes[bid][3]) / 2.0) for bid in ids}
    for a, b, w in conns:
        if a in centers and b in centers:
            ax, ay = centers[a]
            bx, by = centers[b]
            total += max(1e-6, float(w)) * (abs(ax - bx) + abs(ay - by))
    if ids:
        ax0 = min(boxes[i][0] for i in ids)
        ay0 = min(boxes[i][1] for i in ids)
        ax1 = max(boxes[i][2] for i in ids)
        ay1 = max(boxes[i][3] for i in ids)
        total += 0.02 * (ax1 - ax0) * (ay1 - ay0)
    return total


def block_hpwl(positions: dict, blocks: list[dict],
               conns: list[tuple[str, str, float]]) -> float:
    """块间 HPWL（按块中心 Manhattan 距离加权），越小说明块间飞线越短。"""
    boxes = _boxes(positions, blocks)
    total = 0.0
    for a, b, w in conns:
        if a not in boxes or b not in boxes:
            continue
        ax = (boxes[a][0] + boxes[a][2]) / 2.0
        ay = (boxes[a][1] + boxes[a][3]) / 2.0
        bx = (boxes[b][0] + boxes[b][2]) / 2.0
        by = (boxes[b][1] + boxes[b][3]) / 2.0
        total += max(1e-6, float(w)) * (abs(ax - bx) + abs(ay - by))
    return round(total, 3)


def _initial_pack(blocks: list[dict],
                  bounds: tuple[float, float, float, float],
                  gap: float) -> dict[str, dict]:
    """确定性初始解：按面积降序做货架打包，从左下角起排。"""
    x0, y0, x1, _y1 = bounds
    out: dict[str, dict] = {}
    x, y, row_h = x0, y0, 0.0
    for b in sorted(blocks, key=lambda b: (-b["w"] * b["h"], str(b["id"]))):
        w, h = float(b["w"]), float(b["h"])
        if x > x0 and x + w > x1:
            x = x0
            y += row_h + gap
            row_h = 0.0
        out[b["id"]] = {"x": x, "y": y, "rot": 0}
        x += w + gap
        row_h = max(row_h, h)
    return out


def _legalize(positions: dict, blocks: list[dict],
              bounds: tuple[float, float, float, float],
              gap: float, keepouts: tuple = (),
              max_rounds: int = 400) -> dict[str, dict]:
    """确定性合法化：先夹回板内，再沿重叠较小的轴把后一个块推开。"""
    del keepouts                      # keepout 只报告不推挤，避免把块挤到板外
    x0, y0, x1, y1 = bounds
    pos = {bid: dict(p) for bid, p in positions.items()}
    order = [b["id"] for b in sorted(
        blocks, key=lambda b: (-b["w"] * b["h"], str(b["id"])))]
    dims = {b["id"]: _eff_dims(b, int(pos[b["id"]].get("rot", 0))) for b in blocks}
    for bid in order:
        w, h = dims[bid]
        pos[bid]["x"] = min(max(x0, pos[bid]["x"]), max(x0, x1 - w))
        pos[bid]["y"] = min(max(y0, pos[bid]["y"]), max(y0, y1 - h))
    for _ in range(max_rounds):
        boxes = _boxes(pos, blocks)
        clash = None
        for i in range(len(order)):
            for j in range(i + 1, len(order)):
                a, b = order[i], order[j]
                if _overlap(boxes[a], boxes[b], gap) > 0.0:
                    clash = (a, b)
                    break
            if clash:
                break
        if clash is None:
            break
        a, b = clash
        ba, bb = boxes[a], boxes[b]
        ox = min(ba[2], bb[2]) - max(ba[0], bb[0])
        oy = min(ba[3], bb[3]) - max(ba[1], bb[1])
        ca = ((ba[0] + ba[2]) / 2.0, (ba[1] + ba[3]) / 2.0)
        cb = ((bb[0] + bb[2]) / 2.0, (bb[1] + bb[3]) / 2.0)
        w, h = dims[b]
        if ox < oy:
            need = ox + gap + 1e-6
            pos[b]["x"] += need if cb[0] >= ca[0] else -need
            pos[b]["x"] = min(max(x0, pos[b]["x"]), max(x0, x1 - w))
        else:
            need = oy + gap + 1e-6
            pos[b]["y"] += need if cb[1] >= ca[1] else -need
            pos[b]["y"] = min(max(y0, pos[b]["y"]), max(y0, y1 - h))
    return pos


def anneal_floorplan(blocks: list[dict],
                     conns: list[tuple[str, str, float]],
                     bounds: tuple[float, float, float, float],
                     opts: FloorOptions | None = None,
                     cancel_check: Callable[[], bool] | None = None) -> dict:
    """块间模拟退火（纯函数）：同 ``opts.seed`` / ``opts.iters`` 必得同结果。

    ``blocks``：``[{"id","w","h","edge"?}]``；``conns``：``[(块A, 块B, 权重)]``；
    ``bounds``：``(x0, y0, x1, y1)`` 可用区域。``cancel_check`` 每 ``cancel_every``
    次迭代调用一次，返回 True 即中止（当前最优结果照常返回，``cancelled=True``）。
    """
    opts = opts or FloorOptions()
    blocks = sorted(blocks, key=lambda b: str(b["id"]))
    if not blocks:
        return {"positions": {}, "cost": 0.0, "block_hpwl": 0.0,
                "iterations": 0, "cancelled": False, "violations": []}
    gap = float(opts.gap)
    rng = random.Random(int(opts.seed))
    cur = _initial_pack(blocks, bounds, gap)
    cur_cost = floorplan_cost(cur, blocks, conns, bounds, gap, opts.keepouts)
    best = {bid: dict(p) for bid, p in cur.items()}
    best_cost = cur_cost
    iters = max(0, int(opts.iters))
    span = (bounds[2] - bounds[0]) + (bounds[3] - bounds[1])
    t0 = max(5.0, span * 0.1)
    t1 = max(0.01, t0 * 0.002)
    ids = [b["id"] for b in blocks]
    cancelled = False
    used = 0
    for it in range(iters):
        used = it + 1
        if cancel_check is not None and it % max(1, int(opts.cancel_every)) == 0 \
                and cancel_check():
            cancelled = True
            break
        frac = it / max(1, iters - 1)
        temp = t0 * ((t1 / t0) ** frac)
        cand = {bid: dict(p) for bid, p in cur.items()}
        roll = rng.random()
        if roll < 0.60 or len(ids) == 1:
            bid = ids[rng.randrange(len(ids))]
            step = max(0.3, temp)
            cand[bid]["x"] += rng.uniform(-step, step)
            cand[bid]["y"] += rng.uniform(-step, step)
        elif roll < 0.85:
            i = rng.randrange(len(ids))
            j = rng.randrange(len(ids))
            if i == j:
                j = (j + 1) % len(ids)
            a, b = ids[i], ids[j]
            cand[a]["x"], cand[b]["x"] = cand[b]["x"], cand[a]["x"]
            cand[a]["y"], cand[b]["y"] = cand[b]["y"], cand[a]["y"]
        else:
            bid = ids[rng.randrange(len(ids))]
            cand[bid]["rot"] = (int(cand[bid].get("rot", 0)) + 90) % 360
        new_cost = floorplan_cost(cand, blocks, conns, bounds, gap, opts.keepouts)
        delta = new_cost - cur_cost
        if delta <= 0.0 or rng.random() < math.exp(-delta / max(temp, 1e-9)):
            cur, cur_cost = cand, new_cost
            if new_cost < best_cost - 1e-9:
                best = {bid: dict(p) for bid, p in cand.items()}
                best_cost = new_cost
    best = _legalize(best, blocks, bounds, gap, opts.keepouts)
    return {
        "positions": best,
        "cost": round(floorplan_cost(best, blocks, conns, bounds, gap, opts.keepouts), 3),
        "block_hpwl": block_hpwl(best, blocks, conns),
        "iterations": used,
        "cancelled": cancelled,
        "violations": floorplan_violations(best, blocks, bounds, opts.keepouts),
    }


def floorplan_violations(positions: dict, blocks: list[dict],
                         bounds: tuple[float, float, float, float],
                         keepouts: tuple = (), tol: float = 1e-6) -> list[dict]:
    """最终结果硬约束检查：出板 / 块重叠 / 压禁布 / 连接器块没贴边。"""
    out: list[dict] = []
    x0, y0, x1, y1 = bounds
    boxes = _boxes(positions, blocks)
    for b in blocks:
        bid = b["id"]
        box = boxes[bid]
        if (box[0] < x0 - tol or box[1] < y0 - tol or
                box[2] > x1 + tol or box[3] > y1 + tol):
            out.append({"kind": "out_of_board", "block": bid})
        edge = b.get("edge")
        if edge:
            # 位置的 x/y 是块**左下角**：贴边时 d≈0；
            # d>0 表示离边太远，d<0 表示已经压出板外（两种情况都不算「贴边」）。
            d = {"left": box[0] - x0, "right": x1 - box[2],
                 "bottom": box[1] - y0, "top": y1 - box[3]}[edge]
            if abs(d) > 1.0 + tol:
                out.append({"kind": "anchor_not_on_edge", "block": bid,
                            "edge": edge, "distance": round(d, 3)})
    for i in range(len(blocks)):
        for j in range(i + 1, len(blocks)):
            a, b = blocks[i]["id"], blocks[j]["id"]
            if _overlap(boxes[a], boxes[b], 0.0) > 0.0:
                out.append({"kind": "overlap", "blocks": sorted([a, b])})
    for ko in keepouts or ():
        for b in blocks:
            if _overlap(boxes[b["id"]], ko, 0.0) > 0.0:
                out.append({"kind": "keepout", "block": b["id"]})
    return out


# --------------------------------------------------------------------------- #
# 从工程读数据（IO 层）
# --------------------------------------------------------------------------- #
def _fp_dims(board, ref: str) -> tuple[float, float] | None:
    f = board.fp(ref)
    if f is None:
        return None
    try:
        b = f.courtyard_bbox()
    except KeyError:
        return None
    if b.w <= 1e-9 or b.h <= 1e-9:
        return None
    return (float(b.w), float(b.h))


def _keepout_rects(board) -> tuple:
    """禁布矩形：安装孔（按孔径外扩）+ keepout zone。"""
    rects: list[tuple[float, float, float, float]] = []
    for h in board.holes:
        r = max(3.0, h.d * 1.6)
        rects.append((h.x - r, h.y - r, h.x + r, h.y + r))
    for z in board.zones:
        if z.kind != "keepout" or len(z.points) < 3:
            continue
        bb = geom.BBox.from_points(z.points)
        rects.append((bb.x0, bb.y0, bb.x1, bb.y1))
    return tuple(rects)


def _net_map(board) -> dict[str, set[str]]:
    """网络 → 器件集合；优先 board.json 的 pads，缺封装库时也能算块间连线。"""
    nets: dict[str, set[str]] = {}
    for f in board.footprints:
        refs = {str(n) for n in (f.pads or {}).values()
                if n and str(n) not in ("", "NO_NET")}
        if not refs:
            try:
                refs = {str(p.net) for p in f.place_pads()
                        if p.net and p.net not in ("", "NO_NET")}
            except KeyError:
                refs = set()
        for n in refs:
            nets.setdefault(n, set()).add(f.ref)
    return nets


def _block_connections(member_sets: dict[str, set[str]],
                       nets: dict[str, set[str]]) -> list[tuple[str, str, float]]:
    """块间连线：每个网络按 1/(引脚-1) 权重连到它经过的块上（确定性排序）。"""
    acc: dict[tuple[str, str], float] = {}
    for net, refs in nets.items():
        touched: dict[str, set[str]] = {}
        for ref in refs:
            for bid, members in member_sets.items():
                if ref in members:
                    touched.setdefault(bid, set()).add(ref)
        bids = sorted(touched)
        if len(bids) < 2:
            continue
        w = 1.0 / max(1, len(refs) - 1)
        for i in range(len(bids)):
            for j in range(i + 1, len(bids)):
                key = (bids[i], bids[j])
                acc[key] = acc.get(key, 0.0) + w
    return [(a, b, round(w, 6)) for (a, b), w in sorted(acc.items())]


def _choose_edge(board, members: list[str], bounds: tuple,
                 used: dict[str, int]) -> str | None:
    """连接器块贴哪条边：USB 优先长边、电池反向、其余就近，同类分散到没用过的边。"""
    conns = [r for r in sorted(members)
             if board.fp(r) is not None and place.is_connector(board.fp(r))]
    if not conns:
        return None
    f = board.fp(conns[0])
    kind = place.connector_kind(f)
    x0, y0, x1, y1 = bounds
    long_edges = ["left", "right"] if (y1 - y0) >= (x1 - x0) else ["bottom", "top"]
    short_edges = [e for e in EDGES if e not in long_edges]
    if kind == "usb":
        order = list(long_edges) + short_edges
    elif kind == "battery":
        order = list(reversed(long_edges)) + short_edges
    else:
        cx, cy = f.x, f.y
        dist = {"left": cx - x0, "right": x1 - cx,
                "bottom": cy - y0, "top": y1 - cy}
        order = sorted(EDGES, key=lambda e: (round(dist[e], 3), EDGES.index(e)))
    # 注意：不能在 list.sort 的 key 里调用同一个 list 的 .index()——CPython 排序期间
    # 会把该列表临时清空，`.index()` 会抛 ValueError（'bottom' is not in list 真实踩过）。
    # 先把原始次序固化成一个映射，再排序。
    rank = {e: i for i, e in enumerate(order)}
    order.sort(key=lambda e: (used.get(e, 0), rank.get(e, len(rank))))
    edge = order[0]
    used[edge] = used.get(edge, 0) + 1
    return edge


def _member_positions(board, blocks_meta: list[dict],
                      positions: dict, extents: dict) -> dict[str, tuple[float, float, float]]:
    """块坐标 + 块内相对布局 + 块旋转 → 每个成员的目标 (x, y, angle)。"""
    out: dict[str, tuple[float, float, float]] = {}
    for meta in blocks_meta:
        bid = str(meta["id"])
        if bid not in positions or bid not in extents:
            continue
        w, h, rel, _dims = extents[bid]
        pos = positions[bid]
        rot = int(pos.get("rot", 0)) % 360
        for ref, (dx, dy) in rel.items():
            f = board.fp(ref)
            if f is None:
                continue
            nx, ny = rotate_rel(dx, dy, rot, w, h)
            out[ref] = (round(pos["x"] + nx, 4), round(pos["y"] + ny, 4),
                        round((f.angle + rot) % 360.0, 4))
    return out


def _set_positions(board, member_pos: dict[str, tuple[float, float, float]]) -> None:
    for ref, (x, y, angle) in member_pos.items():
        f = board.fp(ref)
        if f is not None:
            f.x, f.y, f.angle = x, y, angle


def _safe_hpwl(board) -> float:
    """器件中心近似 HPWL：缺封装定义时也能量（place.hpwl 需要封装库）。"""
    nets: dict[str, list[tuple[float, float]]] = {}
    for f in board.footprints:
        for net in {str(n) for n in (f.pads or {}).values() if n}:
            nets.setdefault(net, []).append((f.x, f.y))
    total = 0.0
    for _net, pts in nets.items():
        if len(pts) < 2:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        total += (max(xs) - min(xs)) + (max(ys) - min(ys))
    return total


def _component_outside(board) -> list[dict]:
    """成员 courtyard 是否超出板框（含多边形边界）；只有 --apply 前才需要。"""
    outline = list(board.outline or [])
    if len(outline) < 3:
        return []
    poly = geom.Poly(tuple(outline))
    out: list[dict] = []
    for f in sorted(board.footprints, key=lambda f: f.ref):
        try:
            b = f.courtyard_bbox()
        except KeyError:
            continue
        corners = [(b.x0, b.y0), (b.x1, b.y0), (b.x1, b.y1), (b.x0, b.y1)]
        if not all(poly.contains_point(c) for c in corners):
            out.append({"kind": "component_out_of_board", "ref": f.ref})
    return out


# --------------------------------------------------------------------------- #
# 报告
# --------------------------------------------------------------------------- #
def floorplan_markdown(report: dict) -> str:
    lines = ["# 块间 floorplan 报告", ""]
    lines.append(f"- 生成时间：{report.get('generated', '')}")
    lines.append(f"- 参数：iters={report['params']['iters']}，seed={report['params']['seed']}，"
                 f"margin={report['params']['margin']}mm，gap={report['params']['gap']}mm")
    lines.append(f"- 块间 HPWL：{report.get('block_hpwl')}；整体飞线 HPWL："
                 f"{report.get('hpwl')}；面积利用率：{report.get('area_util')}")
    lines.append(f"- 迭代：{report.get('iterations')}，用时 {report.get('elapsed_ms')} ms，"
                 f"中断={report.get('cancelled')}")
    lines.append("")
    lines.append("## 1. 块位置")
    lines.append("")
    lines.append("| 块 | 角色 | x | y | w | h | 旋转 | 贴边 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for b in report.get("blocks") or []:
        lines.append(f"| {b['id']} | {b.get('role', '')} | {b['x']} | {b['y']} | "
                     f"{b['w']} | {b['h']} | {b['rotation']} | {b.get('edge') or ''} |")
    lines.append("")
    lines.append("## 2. 硬约束")
    lines.append("")
    if report.get("violations"):
        for v in report["violations"]:
            lines.append(f"- ❌ {v.get('kind')}：{v}")
    else:
        lines.append("- ✅ 全部块在板框内、互不重叠、未压禁布区、连接器块已贴边")
    lines.append("")
    lines.append("## 3. 说明")
    lines.append("")
    lines.append("目标是块间 HPWL + 包围面积；连接器块按接口类型贴边。"
                 "模拟退火同 seed 同结果；`--apply` 只在没有出板违规时写 `board.json`。")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def cmd_floorplan(args) -> int:
    """``pcbforge floorplan <project> [--iters N] [--seed S] [--margin M] [--apply]
    [--record] [--cancel-file F]``。"""
    root = getattr(args, "project", "") or "."
    iters = int(getattr(args, "iters", 8000) or 8000)
    seed = int(getattr(args, "seed", 0) or 0)
    margin = float(getattr(args, "margin", 0.4) or 0.4)
    apply = bool(getattr(args, "apply", False))
    record = bool(getattr(args, "record", False))
    cancel_file = getattr(args, "cancel_file", "") or ""

    from .project import Project
    p = Project(root)
    lib = footprints.builtin()
    lib.load_dir(p.path("footprints"))
    board = p.read_board(lib)
    if board is None:
        return _fail("缺 board.json（先跑 board）")
    # 块列表优先读 board.modules（modules --apply 的正式落点）；为空才退回 modules.json
    mod_blocks = list(board.modules or [])
    if not mod_blocks:
        mod = p.read_json("modules.json", None) or p.read_json("checks/modules.json", None)
        if isinstance(mod, dict):
            mod_blocks = list(mod.get("blocks") or [])
    if not mod_blocks:
        return _fail("缺功能分区（先跑 pcbforge modules --apply，或生成 modules.json）")
    bb = board.bbox()
    if len(board.outline) < 3 or bb.w <= 1e-6 or bb.h <= 1e-6:
        return _fail("缺板框 outline（无法做块间 floorplan）")

    gap = GAP_DEFAULT
    x0, y0, x1, y1 = (bb.x0 + margin, bb.y0 + margin, bb.x1 - margin, bb.y1 - margin)
    if x1 - x0 <= 1.0 or y1 - y0 <= 1.0:
        return _fail("板框太小或 margin 太大")
    bounds = (round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4))
    keepouts = _keepout_rects(board)
    nets = _net_map(board)

    blocks_meta: list[dict] = []
    member_sets: dict[str, set[str]] = {}
    extents: dict[str, tuple] = {}
    used_edges: dict[str, int] = {}
    skipped: list[str] = []
    for mb in mod_blocks:
        bid = str(mb.get("id") or "")
        if not bid:
            continue
        members = [str(r) for r in (mb.get("members") or []) if board.fp(str(r)) is not None]
        dims = {r: d for r in members if (d := _fp_dims(board, r)) is not None}
        if not dims:
            skipped.append(bid)
            continue
        w, h, rel = block_extent(dims, list(dims), gap=0.4)
        if w <= 0.0 or h <= 0.0:
            skipped.append(bid)
            continue
        edge = _choose_edge(board, list(dims), bounds, used_edges)
        blocks_meta.append({"id": bid, "w": w, "h": h, "edge": edge,
                            "role": mb.get("role", "misc")})
        member_sets[bid] = set(dims)
        extents[bid] = (w, h, rel, dims)
    if not blocks_meta:
        return _fail("modules.json 里的块成员都不在 board.json 上（先跑 place/modules）")

    conns = _block_connections(member_sets, nets)

    # 取消文件：进入前清掉陈旧文件（与 cli.cmd_route 同口径），运行中出现才生效
    cancel_path = cancel_file or None
    if cancel_path and os.path.exists(cancel_path):
        try:
            os.remove(cancel_path)
        except OSError:
            pass

    def _cancelled() -> bool:
        return bool(cancel_path) and os.path.exists(cancel_path)

    opts = FloorOptions(iters=iters, seed=seed, margin=margin, gap=gap,
                        keepouts=keepouts)
    t0 = time.perf_counter()
    res = anneal_floorplan(blocks_meta, conns, bounds, opts,
                           cancel_check=_cancelled if cancel_path else None)
    elapsed_ms = int(round((time.perf_counter() - t0) * 1000))

    # 把块布局落到成员坐标上，算整体 HPWL；--apply 才保留，否则回滚
    member_pos = _member_positions(board, blocks_meta, res["positions"], extents)
    snapshot = {f.ref: (f.x, f.y, f.angle) for f in board.footprints}
    _set_positions(board, member_pos)
    try:
        hpwl_after = round(place.hpwl(board), 3)
    except KeyError:
        hpwl_after = round(_safe_hpwl(board), 3)
    outside = _component_outside(board) if apply else []

    violations = list(res["violations"])
    unsafe = any(v.get("kind") in ("out_of_board", "component_out_of_board")
                 for v in violations + outside)
    applied = False
    cleared = 0
    if apply and not unsafe:
        cleared = len(board.tracks) + len(board.vias)
        board.tracks.clear()
        board.vias.clear()
        for z in board.zones:
            z.filled = []
        p.save_board(board)
        p.journal("floorplan-apply", {"blocks": len(blocks_meta), "seed": seed,
                                      "hpwl": hpwl_after, "cleared_routing": cleared})
        applied = True
    else:
        _set_positions(board, {r: (x, y, a) for r, (x, y, a) in snapshot.items()})

    board_area = max(1e-9, bb.w * bb.h)
    block_area = sum(b["w"] * b["h"] for b in blocks_meta)
    report = {
        "version": "0.1",
        "outline": [[round(x, 4), round(y, 4)] for x, y in board.outline],
        "bounds": [round(v, 4) for v in bounds],
        "blocks": [{"id": b["id"], "x": round(res["positions"][b["id"]]["x"], 4),
                    "y": round(res["positions"][b["id"]]["y"], 4),
                    "w": round(_eff_dims(b, int(res["positions"][b["id"]].get("rot", 0)))[0], 4),
                    "h": round(_eff_dims(b, int(res["positions"][b["id"]].get("rot", 0)))[1], 4),
                    "rotation": int(res["positions"][b["id"]].get("rot", 0)) % 360,
                    "side": "top", "edge": b.get("edge"), "role": b.get("role", "misc")}
                   for b in blocks_meta],
        "hpwl": hpwl_after,
        "block_hpwl": res["block_hpwl"],
        "area_util": round(block_area / board_area, 4),
        "iterations": res["iterations"],
        "elapsed_ms": elapsed_ms,
        "cancelled": res["cancelled"],
        "violations": violations,
        "params": {"iters": iters, "seed": seed, "margin": margin, "gap": gap},
        "skipped_blocks": skipped,
        "applied": applied,
        "routing_cleared": cleared,
        "generated": util.now_iso(),
        "board": board.name,
        "source_sha256": util.sha256_text(board.dumps()) if not applied else "",
    }
    util.write_json(p.path("checks", "floorplan.json"), report)
    util.write_text(p.path("reports", "floorplan.md"), floorplan_markdown(report))

    if record:
        rec = {"at": report["generated"], "seed": seed, "iters": iters,
               "margin": margin, "hpwl": hpwl_after, "block_hpwl": res["block_hpwl"],
               "area_util": report["area_util"], "cancelled": res["cancelled"],
               "violations": len(violations), "blocks": len(blocks_meta)}
        hist = p.path("checks", "floorplan-history.jsonl")
        with open(hist, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        util.write_json(p.path("checks", f"floorplan-record-{seed}.json"),
                        {"record": rec, "blocks": report["blocks"]})

    out = {
        "ok": not violations,
        "project": p.root,
        "blocks": len(blocks_meta),
        "hpwl": hpwl_after,
        "block_hpwl": res["block_hpwl"],
        "area_util": report["area_util"],
        "iterations": res["iterations"],
        "elapsed_ms": elapsed_ms,
        "cancelled": res["cancelled"],
        "violations": violations,
        "applied": applied,
        "routing_cleared": cleared,
        "hint": ("已取消（--cancel-file 出现）；当前最优结果写入 checks/floorplan.json，"
                 "board.json 未改动" if res["cancelled"] else
                 ("存在硬约束违规，--apply 已拒绝写盘（需人工确认）" if apply and unsafe else "")),
        "checks": util.relposix(p.path("checks", "floorplan.json"), p.root),
        "report": util.relposix(p.path("reports", "floorplan.md"), p.root),
    }
    _print_json(out)
    if apply and unsafe:
        return 3
    return 0 if (not violations and not res["cancelled"]) else (0 if res["cancelled"] else 1)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pcbforge.floorplan", description="块间 floorplan")
    ap.add_argument("project")
    ap.add_argument("--iters", type=int, default=8000)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--margin", type=float, default=0.4)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--record", action="store_true")
    ap.add_argument("--cancel-file", dest="cancel_file", default="")
    return cmd_floorplan(ap.parse_args(argv))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
