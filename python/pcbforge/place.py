"""自动布局：连接器贴边 → 连通性聚类 → 区域分配 → 货架 → 力导向 → 合法化/交换。

算法不是黑箱，每一步都能解释、能复现：

0. **密度预检**：所有 courtyard 面积 / 可用面积 > ``max_density``（默认 85%）时**不硬塞**，
   直接返回 ``error="board_too_dense"`` + 建议（换大板 / 0402 / 四层）。
1. **连接器先贴边**：J/USB/CON/BAT/P（或 tags 含 connector/header/jst/usb/battery）先按
   接口类型分边——Type-C 优先长边居中，电池/电机/编码器/舵机/IMU/TOF/发车按 ref 顺序
   轮转到还没占满的边，插拔方向不互相堵。贴边放置以 courtyard **完整落在板框内**为前提，
   到板边距离 = ``margin``（默认 1 mm，硬上限 ``edge_max=3.0``，Type-C 目标 0.5–2.0）。
2. **电感 keepout**：ref 以 L 开头或 tags 含 inductor 的器件，自动生成
   ``Zone(net="", layer="*.Cu", kind="keepout", points=矩形)``。矩形由 courtyard 外扩
   ~1 mm 得到，但**在自身焊盘出线窗口处断开**——否则 keepout 会把电感自己的焊盘一起封死，
   布线永远出不来（真实回归，见 docs/LAYOUT.md）。幂等：同一块板重跑不会叠加。
3. **连通性聚类**：把「共享网络」当作边，边权 = Σ 1/(net_pins-1)，电源网络权重降到 5%
   （否则 GND 把一切连成一团）。按权重从大到小做并查集合并，得到 2–8 个簇。
   连接器不参与聚类——它们已经占住板边，再参与分区会把整块板切开。
4. **区域分配**：按簇面积做 treemap；货架摆放按策略顺序（电源→高速→模拟→数字→IO）
   叠加连通性 BFS。
5. **力导向**：网络吸引（弹簧）+ 器件外框排斥 + 板框/禁布区边界；步长指数衰减。
   连接器在细化/交换阶段**保持不动**，否则会被「线长更短」换到板中间。
6. **合法化**：大件优先，按目标点做方形螺旋搜索第一个不与已放 courtyard 重叠、
   不越板框、不压禁布区的位置；螺旋失败时做**全板确定性扫描**（取离目标最近的合法点），
   再失败才返回 ``None``（调用方记为 unplaced），**绝不**回退到板外的原位置。
7. **方向与交换优化**：两脚元件试 0/90°（贴近走线方向）；成对交换位置只要 HPWL 变好且合法。

输出 ``placement.json`` 是 P5/P6 门控证据：坐标/角度、HPWL 前后、重叠数、
**outside / unplaced / connector_edges / density / keepouts**，``ok=False`` 时带 ``error``。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Iterable

from . import geom
from .geom import BBox
from .model import Board, Footprint, PlacedPad, Zone
from .rules import RuleSet

# 连接器到板边的硬上限（与 P6 门控同口径）；Type-C 的设计目标是 0.5–2.0 mm
CONNECTOR_EDGE_MAX = 3.0
USB_EDGE_MIN = 0.5
USB_EDGE_MAX = 2.0
# courtyard 面积 / 可用面积 的硬上限
DENSITY_MAX = 0.85
EDGES = ("bottom", "right", "top", "left")


@dataclass
class PlaceOptions:
    margin: float = 1.0              # 距板边最小距离（也是连接器贴边的目标距离）
    gap: float = 0.35                # 器件之间最小间隙
    clusters: int = 0                # 0=自动
    iterations: int = 240
    seed: int = 7
    optimize_orientation: bool = True
    optimize_swap: bool = True
    power_downweight: float = 0.05
    snap: float = 0.05
    # ---- 严格模式（默认全开；关掉只为兼容旧工程，不建议） ----
    require_inside: bool = True       # courtyard 必须完整落在板框内（含 margin）
    connector_edge: bool = True       # 连接器先贴边，再放其他器件
    add_keepouts: bool = True         # 电感投影区自动生成 keepout zone
    edge_tolerance: float = 1.5       # 距板边 <= 该值即视为「已贴边」，不再挪动
    edge_max: float = CONNECTOR_EDGE_MAX   # 连接器到板边的硬上限
    max_density: float = DENSITY_MAX       # courtyard 面积 / 可用面积 上限
    allow_barrier: bool = False            # 允许 2×20 排母这类长条横穿板中央（默认禁止）


# --------------------------------------------------------------------------- #
# 器件分类
# --------------------------------------------------------------------------- #
_CONNECTOR_TAGS = ("connector", "header", "jst", "usb", "battery", "terminal", "sma", "din")
_CONNECTOR_REF = re.compile(r"^(J|USB|CON|BAT|P)\d")
_INDUCTOR_REF = re.compile(r"^L\d")
_KIND_RANK = {"usb": 0, "battery": 1, "motor": 2, "encoder": 3, "servo": 4, "imu": 5,
              "tof": 6, "fan": 7, "start": 8, "power": 9, "other": 10}


def _tags(f: Footprint) -> list[str]:
    return [str(t).lower() for t in ((f._def.tags if f._def is not None else []) or [])]


def is_connector(f: Footprint) -> bool:
    """连接器判定：ref 前缀（J/USB/CON/BAT/P + 数字）或封装 tags。"""
    tags = _tags(f)
    if any(t in _CONNECTOR_TAGS or t.startswith("jst") or t.startswith("conn") for t in tags):
        return True
    return bool(_CONNECTOR_REF.match(str(f.ref).upper()))


# 兼容旧名字（外部代码/旧报告里出现过 _is_connector）
_is_connector = is_connector

_MODULE_SOCKET_2X = re.compile(r"^PIN-?2X(\d+)", re.I)


def is_module_socket(f: Footprint) -> bool:
    """大尺寸 2×N 排针 / 核心板座：**板内模块座**，不是对外插拔口。

    真实工程里的 J2（PIN-2X40-2.54，courtyard 5.68×51.4）是核心板插座，40×60 板上
    必须纵向放在板内；把它当 Type-C/电池那种「贴边连接器」强行贴边，反而会挤掉
    整块板的布局空间。这类器件只要求「在板内、不重叠、不压 keepout」。
    """
    m = _MODULE_SOCKET_2X.match(str(f.fp))
    if m and int(m.group(1)) >= 8:
        return True
    if "header" in _tags(f):
        try:
            b = f.courtyard_bbox()
            npads = len(f.definition().pads)
        except KeyError:
            return False
        if npads >= 10 and max(b.w, b.h) >= 20.0:
            return True
    return False


def _is_inductor(f: Footprint) -> bool:
    """电感判定：tags 含 inductor，或 ref 形如 L1（LED1 不算）。"""
    tags = _tags(f)
    if any("inductor" in t for t in tags):
        return True
    if any("led" in t for t in tags):
        return False
    return bool(_INDUCTOR_REF.match(str(f.ref).upper()))


def connector_kind(f: Footprint) -> str:
    """接口类型：决定贴哪条边、和谁抢边。"""
    if is_module_socket(f):
        return "module_socket"
    tags = _tags(f)
    ref = str(f.ref).upper()
    fp = str(f.fp).upper()
    nets = {str(n).upper() for n in (f.pads or {}).values() if n}
    if "usb" in tags or ref.startswith("USB") or "USB" in fp or \
            any(n.startswith("USBC") or n in ("CC1", "CC2", "VBUS") for n in nets):
        return "usb"
    # 电池只认封装 tags / ref 前缀：VBAT_SENSE 这类信号线不能把 40P 排针误判成电池座
    if "battery" in tags or ref.startswith("BAT"):
        return "battery"
    for kind, prefixes in (("motor", ("MOT",)), ("encoder", ("ENC",)), ("servo", ("SRV", "SERVO")),
                           ("imu", ("IMU",)), ("tof", ("TOF",)), ("fan", ("FAN",)),
                           ("start", ("START", "STOP"))):
        if any(n.startswith(prefixes) for n in nets):
            return kind
    return "power" if any(_is_power(n) for n in nets) else "other"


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
    return bool(re.fullmatch(r"(?i)(GND|AGND|PGND|DGND|VSS|VCC|VDD|VBAT|VBUS|VIN|VOUT|3V3|5V|\+?\d+V\d*)", net))


# --------------------------------------------------------------------------- #
# 聚类
# --------------------------------------------------------------------------- #
def _components_board(board: Board) -> list[Footprint]:
    return [f for f in board.footprints]


def cluster_footprints(board: Board, weights: dict[str, float],
                       refs: list[str] | None = None) -> dict[str, int]:
    """按共享网络权重做并查集聚类；``refs`` 非空时只对这些器件聚类。"""
    allowed = set(refs) if refs is not None else {f.ref for f in board.footprints}
    refs_all = [f.ref for f in board.footprints if f.ref in allowed]
    parent = {r: r for r in refs_all}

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
        if f.ref not in allowed:
            continue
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
    n = len(refs_all)
    k = max(2, min(8, round(math.sqrt(n) / 1.5) + 1)) if n > 4 else 1
    merges = 0
    for (a, b), _w in edges:
        if merges >= n - k:
            break
        if union(a, b):
            merges += 1
    groups: dict[int, list[str]] = {}
    for r in refs_all:
        groups.setdefault(find(r), []).append(r)
    return {r: i for i, (_, rs) in enumerate(sorted(groups.items(), key=lambda kv: -len(kv[1])))
            for r in rs}


# --------------------------------------------------------------------------- #
# 板框 / courtyard 工具
# --------------------------------------------------------------------------- #
def _outline_bbox(board: Board, margin: float) -> BBox:
    w, h, src = board.outline_size()
    b = board.bbox()
    if w <= 1e-6 or h <= 1e-6:
        b = board.footprint_bbox()
        if b.w <= 1e-6 or b.h <= 1e-6:
            raise ValueError("板框 bbox 宽/高为 0，且没有器件可兜底；先检查 board.json.outline.points")
    return BBox(b.x0 + margin, b.y0 + margin, b.x1 - margin, b.y1 - margin)


def _is_big(f: Footprint) -> bool:
    b = f.courtyard_bbox()
    return b.w * b.h >= 25.0


def _courtyard_shape(f: Footprint, angle: float | None = None,
                     side: str | None = None) -> BBox:
    """器件放在原点时的 courtyard 包围盒（``angle`` 缺省用当前角度）。

    courtyard 的平移性：器件整体平移 (dx,dy)，courtyard 包围盒也整体平移 (dx,dy)，
    所以扫描候选位置时可以只算一次包围盒、其余用平移复用（这是连接器贴边扫描
    几十万次判定仍然很快的原因）。
    """
    old = (f.x, f.y, f.angle, f.side)
    f.x = 0.0
    f.y = 0.0
    if angle is not None:
        f.angle = float(angle) % 360.0
    if side is not None:
        f.side = side
    try:
        return f.courtyard_bbox()
    finally:
        f.x, f.y, f.angle, f.side = old


def _shift(b: BBox, x: float, y: float) -> BBox:
    return BBox(b.x0 + x, b.y0 + y, b.x1 + x, b.y1 + y)


def _courtyard_at(f: Footprint, x: float, y: float, angle: float, side: str | None = None) -> BBox:
    return _shift(_courtyard_shape(f, angle, side), x, y)


def _bbox_corners(b: BBox) -> list[tuple[float, float]]:
    return [(b.x0, b.y0), (b.x1, b.y0), (b.x1, b.y1), (b.x0, b.y1)]


# --------------------------------------------------------------------------- #
# 合法化
# --------------------------------------------------------------------------- #
class _Occupancy:
    """已占 courtyard 集合 + 板框/禁布区约束（与 DRC 同口径）。

    禁布区带 owner：电感自己的 keepout 不挡它自己（否则电感永远「压在自己的禁布区上」，
    合法化会把它判成非法，最后被误记为 unplaced）。
    """

    def __init__(self, outline_bbox: BBox, poly: geom.Poly | None,
                 keepouts: list[tuple[BBox, str | None]], gap: float):
        self.bb = outline_bbox
        self.poly = poly
        self.keepouts = list(keepouts)
        self.rects: list[tuple[str, BBox]] = []
        self.gap = gap

    def inside(self, b: BBox) -> bool:
        if (b.x0 < self.bb.x0 - 1e-9 or b.y0 < self.bb.y0 - 1e-9 or
                b.x1 > self.bb.x1 + 1e-9 or b.y1 > self.bb.y1 + 1e-9):
            return False
        if self.poly is not None and len(self.poly.points) >= 3:
            for c in _bbox_corners(b):
                if not self.poly.contains_point(c):
                    return False
        return True

    def free(self, ref: str, b: BBox) -> bool:
        if not self.inside(b):
            return False
        for k, owner in self.keepouts:
            if owner == ref:
                continue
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

    def drop(self, ref: str) -> None:
        self.rects = [(r, bb) for (r, bb) in self.rects if r != ref]


def _legalize(board: Board, occ: _Occupancy, ref: str, target: tuple[float, float],
              step: float = 0.5, max_ring: int = 24,
              fallback: tuple[float, float] | None = None) -> tuple[float, float] | None:
    """从目标点出发找第一个合法位置。

    搜索顺序：目标点 → 方形螺旋（≤20 mm）→ 全板确定性粗扫（取离目标最近的合法点）。
    三者都失败返回 ``None``，由调用方记为 unplaced —— **绝不**把器件留在板外原位置
    （真实事故：J20 在 (0,0)、courtyard 完全在板外，旧实现 fallback 到原位置）。
    """
    f = board.fp(ref)
    if f is None:
        return None
    base = _courtyard_shape(f)

    def at(x: float, y: float) -> BBox:
        return _shift(base, x, y)

    tx, ty = target
    if occ.free(ref, at(tx, ty)):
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
            if occ.free(ref, at(x, y)):
                return (x, y)
    # 全板确定性扫描：粗网格（2 mm）先兜住，找不到再退 1 mm；只保证「板内合法」
    best: tuple[float, float] | None = None
    best_d = float("inf")
    for grid in (2.0, 1.0):
        y = occ.bb.y0
        while y <= occ.bb.y1 + 1e-9:
            x = occ.bb.x0
            while x <= occ.bb.x1 + 1e-9:
                if occ.free(ref, at(x, y)):
                    d = (x - tx) * (x - tx) + (y - ty) * (y - ty)
                    if d < best_d - 1e-12:
                        best_d, best = d, (x, y)
                x += grid
            y += grid
        if best is not None:
            return best
    # 原位置合法就保留：重跑布局时不要因为「找不到更好的点」把本来合法的板子搞坏。
    # 注意这只在**原位置合法**（板内、不重叠、不压禁布）时才成立——J20 在 (0,0) 的
    # 原位置本来就在板外，走不到这里，必须先找到板内合法点。
    ox, oy = f.x, f.y
    if occ.free(ref, at(ox, oy)):
        return (ox, oy)
    if fallback is not None and occ.free(ref, at(fallback[0], fallback[1])):
        return fallback
    return None


def _keepouts(board: Board, opts: PlaceOptions) -> list[tuple[BBox, str | None]]:
    """禁布区：安装孔 + 板上已有/自动生成的 keepout zone（带 owner 标记）。"""
    out: list[tuple[BBox, str | None]] = []
    for h in board.holes:
        r = max(3.0, h.d * 1.6)
        out.append((BBox(h.x - r, h.y - r, h.x + r, h.y + r), None))
    # 自动生成的电感 keepout：按 board.rules 里的记录认领 owner
    owned: list[tuple[BBox, str]] = []
    reg = board.rules.get(_KEEP_REG_KEY)
    if isinstance(reg, dict):
        for ref, rec in reg.items():
            for r in (rec or {}).get("rects") or []:
                try:
                    owned.append((BBox(float(r[0]), float(r[1]), float(r[2]), float(r[3])),
                                  str(ref)))
                except (TypeError, ValueError, IndexError):
                    continue
    for z in board.zones:
        if z.kind != "keepout" or len(z.points) < 3:
            continue
        zb = BBox.from_points(z.points)
        owner = next((ref for b, ref in owned if _bbox_close(zb, b)), None)
        out.append((zb, owner))
    return out


# --------------------------------------------------------------------------- #
# 电感 keepout
# --------------------------------------------------------------------------- #
_KEEP_REG_KEY = "inductor_keepouts"


def _bbox_close(a: BBox, b: BBox, tol: float = 0.05) -> bool:
    return (abs(a.x0 - b.x0) <= tol and abs(a.y0 - b.y0) <= tol and
            abs(a.x1 - b.x1) <= tol and abs(a.y1 - b.y1) <= tol)


def _inductor_rects(f: Footprint, pad: float = 1.0) -> list[BBox]:
    """电感投影区的矩形集合（courtyard 外扩 ``pad``，焊盘出线窗口处断开）。

    为什么不是一整块矩形：keepout zone 在布线器里是「所有层全禁」，一整块会把电感
    **自己的焊盘**一起封死（实测：布通率直接归零）。所以拆成「上/下条 + 焊盘之间」
    三块矩形，形成一个只留焊盘出线口的方环——别的网络过不去，自己的焊盘还能出线。
    """
    cty = f.courtyard_bbox().inflate(pad)
    try:
        pads = [p.bbox() for p in f.place_pads()]
    except KeyError:
        return [cty]
    if len(pads) < 2:
        return [cty]
    xs0 = min(p.x0 for p in pads)
    xs1 = max(p.x1 for p in pads)
    ys0 = min(p.y0 for p in pads)
    ys1 = max(p.y1 for p in pads)
    span_x, span_y = xs1 - xs0, ys1 - ys0
    m = 0.25                                   # 焊盘外扩（留出焊盘与禁布的间隙）
    rects: list[BBox] = []
    if span_x >= span_y:
        band0, band1 = ys0 - m, ys1 + m        # 焊盘带（出线窗口所在 y 区间）
        mid = (xs0 + xs1) / 2.0
        lefts = [p for p in pads if p.cx < mid]
        rights = [p for p in pads if p.cx >= mid]
        gx0 = (max(p.x1 for p in lefts) - m) if lefts else mid
        gx1 = (min(p.x0 for p in rights) + m) if rights else mid
        if band1 < cty.y1 - 0.05:
            rects.append(BBox(cty.x0, band1, cty.x1, cty.y1))
        if band0 > cty.y0 + 0.05:
            rects.append(BBox(cty.x0, cty.y0, cty.x1, band0))
        if gx1 - gx0 > 0.05:
            rects.append(BBox(gx0, band0, gx1, band1))
    else:
        band0, band1 = xs0 - m, xs1 + m
        mid = (ys0 + ys1) / 2.0
        lows = [p for p in pads if p.cy < mid]
        highs = [p for p in pads if p.cy >= mid]
        gy0 = (max(p.y1 for p in lows) - m) if lows else mid
        gy1 = (min(p.y0 for p in highs) + m) if highs else mid
        if band1 < cty.x1 - 0.05:
            rects.append(BBox(band1, cty.y0, cty.x1, cty.y1))
        if band0 > cty.x0 + 0.05:
            rects.append(BBox(cty.x0, cty.y0, band0, cty.y1))
        if gy1 - gy0 > 0.05:
            rects.append(BBox(band0, gy0, band1, gy1))
    return rects or [cty]


def _purge_inductor_zones(board: Board) -> None:
    """删掉上一次自动生成的 keepout（按 board.rules 里的记录精确匹配）。"""
    reg = board.rules.get(_KEEP_REG_KEY)
    if not isinstance(reg, dict) or not reg:
        return
    old: list[BBox] = []
    for rec in reg.values():
        for r in (rec or {}).get("rects") or []:
            try:
                old.append(BBox(float(r[0]), float(r[1]), float(r[2]), float(r[3])))
            except (TypeError, ValueError, IndexError):
                continue
    if not old:
        return
    kept = []
    for z in board.zones:
        if z.kind == "keepout" and len(z.points) >= 3:
            zb = BBox.from_points(z.points)
            if any(_bbox_close(zb, o) for o in old):
                continue
        kept.append(z)
    board.zones = kept


def _sync_inductor_keepouts(board: Board, opts: PlaceOptions) -> list[dict]:
    """按电感当前位置生成/更新 keepout zone（幂等，不重复叠加），返回报告条目。"""
    if not opts.add_keepouts:
        return []
    _purge_inductor_zones(board)
    existing = [z for z in board.zones if z.kind == "keepout" and len(z.points) >= 3]
    report: list[dict] = []
    reg: dict[str, dict] = {}
    for f in sorted(board.footprints, key=lambda f: f.ref):
        if not _is_inductor(f):
            continue
        try:
            rects = _inductor_rects(f, pad=max(0.8, opts.margin))
        except KeyError:
            continue
        made: list[BBox] = []
        for b in rects:
            if any(_bbox_close(BBox.from_points(z.points), b) for z in existing):
                made.append(b)
                continue
            z = Zone(net="", layer="*.Cu", kind="keepout",
                     points=[(b.x0, b.y0), (b.x1, b.y0), (b.x1, b.y1), (b.x0, b.y1)])
            board.zones.append(z)
            existing.append(z)
            made.append(b)
        reg[f.ref] = {"rects": [[round(b.x0, 4), round(b.y0, 4), round(b.x1, 4), round(b.y1, 4)]
                                for b in made]}
        ub = made[0]
        for b in made[1:]:
            ub = ub.union(b)
        report.append({"ref": f.ref, "zones": len(made),
                       "bbox": [round(ub.x0, 2), round(ub.y0, 2), round(ub.x1, 2), round(ub.y1, 2)]})
    board.rules[_KEEP_REG_KEY] = reg
    return report


def _inductor_keepout_check(board: Board) -> list[str]:
    """按最终坐标校验：每个电感的 courtyard 是否被某个 keepout zone 覆盖。"""
    missing: list[str] = []
    for f in sorted(board.footprints, key=lambda f: f.ref):
        if not _is_inductor(f):
            continue
        try:
            b = f.courtyard_bbox()
        except KeyError:
            continue
        covered = False
        for z in board.zones:
            if z.kind != "keepout" or len(z.points) < 3:
                continue
            if BBox.from_points(z.points).intersects(b, 1e-6):
                covered = True
                break
        if not covered:
            missing.append(f.ref)
    return missing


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
                  opts: PlaceOptions, anchors: dict[str, tuple[float, float]],
                  fixed_refs: set[str] | None = None) -> None:
    fixed = set(fixed_refs or ())
    refs = [f.ref for f in board.footprints if not f.locked and f.ref not in fixed]
    if not refs:
        return
    pairs = _net_pairs(board, weights)
    mobile = set(refs)
    # 细化阶段角度不变 → courtyard 包围盒只算一次，之后全部用平移复用。
    # 115 器件 × 240 轮的重复旋转是旧实现 30 s+ 的主因。
    fps = {f.ref: f for f in board.footprints}
    base = {r: _courtyard_shape(fps[r]) for r in fps}
    size = {r: max(base[r].w, base[r].h) for r in base}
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
            rest = 2.5 + (size[a] + size[b]) / 2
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
            fa = fps[a]
            ba = base[a]
            ax = fa.x + ba.cx
            ay = fa.y + ba.cy
            for b in refs[i + 1:]:
                fb = fps[b]
                bb2 = base[b]
                bx = fb.x + bb2.cx
                by = fb.y + bb2.cy
                # 轴对齐的近似间隙
                gx = max(0.0, abs(bx - ax) - (ba.w + bb2.w) / 2)
                gy = max(0.0, abs(by - ay) - (ba.h + bb2.h) / 2)
                gap = math.hypot(gx, gy)
                if gap < 1.5:
                    dx = bx - ax
                    dy = by - ay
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
            f = fps[r]
            ax, ay = anchors.get(r, (f.x, f.y))
            nx = f.x + max(-cur, min(cur, fx[r] * cur))
            ny = f.y + max(-cur, min(cur, fy[r] * cur))
            # 相对货架位置最多漂移 2 mm：细化只在局部，不许把整块布局推翻
            nx = max(ax - 2.0, min(ax + 2.0, nx))
            ny = max(ay - 2.0, min(ay + 2.0, ny))
            b = _shift(base[r], nx, ny)
            if occ.free(r, b):
                f.x, f.y = nx, ny
                occ.move(r, b)
                moved += 1
            else:
                for (mx, my) in ((nx, f.y), (f.x, ny)):
                    b2 = _shift(base[r], mx, my)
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


def _orient_pass(board: Board, occ: _Occupancy, fixed_refs: set[str] | None = None) -> None:
    fixed = set(fixed_refs or ())
    base = hpwl(board)
    for f in board.footprints:
        if f.locked or f.ref in fixed or not _two_pin(f):
            continue
        cur_angle = f.angle
        cur_bbox = _courtyard_at(f, f.x, f.y, cur_angle, f.side)
        best = (base, cur_angle)
        for ang in (0.0, 90.0, 270.0):
            if abs((ang - cur_angle) % 360.0) < 1e-9:
                continue
            b = _courtyard_at(f, f.x, f.y, ang, f.side)
            if not occ.free(f.ref, b):
                continue
            f.angle = ang
            v = hpwl(board)
            if v < best[0] - 1e-4:
                best = (v, ang)
            f.angle = cur_angle
        if best[1] != cur_angle:
            f.angle = best[1]
            occ.move(f.ref, _courtyard_at(f, f.x, f.y, f.angle, f.side))
            base = hpwl(board)
        else:
            f.angle = cur_angle
            # 试转时 occ 被临时改过，必须按真实角度写回，否则占位表和板面不一致
            occ.move(f.ref, cur_bbox)


def _swap_pass(board: Board, occ: _Occupancy, max_pairs: int = 4000,
               fixed_refs: set[str] | None = None) -> None:
    fixed = set(fixed_refs or ())
    base = hpwl(board)
    cands = [f for f in board.footprints if not f.locked and f.ref not in fixed]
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
# 连接器贴边
# --------------------------------------------------------------------------- #
def _nearest_edge_name(b: BBox, bb: BBox) -> str:
    d = {"left": b.x0 - bb.x0, "right": bb.x1 - b.x1,
         "bottom": b.y0 - bb.y0, "top": bb.y1 - b.y1}
    return min(d, key=lambda k: (round(d[k], 6), EDGES.index(k)))


def _angles_for_edge(f: Footprint, edge: str) -> list[float]:
    """让 courtyard 长边平行于板边：先长边贴边，再退化为当前角度。"""
    cur = f.angle % 360.0
    cands = [cur, (cur + 90.0) % 360.0]
    if edge in ("bottom", "top"):
        best = max(cands, key=lambda a: (round(_courtyard_shape(f, a).w, 6), -a))
    else:
        best = max(cands, key=lambda a: (round(_courtyard_shape(f, a).h, 6), -a))
    return [best, cands[1] if cands[0] == best else cands[0]]


def _scan_edge(f: Footprint, ref: str, edge: str, angle: float, occ: _Occupancy,
               prefer: str = "start", step: float = 0.5) -> tuple[float, float] | None:
    """把 courtyard 贴到某条边，沿边扫描到一个合法位置（courtyard 完整在板内）。"""
    base = _courtyard_shape(f, angle)
    bb = occ.bb
    if edge in ("bottom", "top"):
        fixed = (bb.y0 - base.y0) if edge == "bottom" else (bb.y1 - base.y1)
        lo, hi = bb.x0 - base.x0, bb.x1 - base.x1
    else:
        fixed = (bb.x0 - base.x0) if edge == "left" else (bb.x1 - base.x1)
        lo, hi = bb.y0 - base.y0, bb.y1 - base.y1
    if hi < lo - 1e-9:
        return None
    span = hi - lo
    n = int(span / step) + 1
    if n > 400:                                  # 长边限制扫描点数，别把时间花在无谓的 0.5 mm 上
        step = span / 400.0
        n = 401
    if prefer == "center":
        mid = (lo + hi) / 2.0
        offsets = [0.0]
        for k in range(1, n):
            offsets.extend([k * step, -k * step])
        coords = [mid + o for o in offsets]
    else:
        # 从一端往里排：bottom/left 从左下起，top/right 从右上起，同一块板结果确定
        coords = [lo + k * step for k in range(n)]
        if edge in ("top", "right"):
            coords.reverse()
    for t in coords:
        if t < lo - 1e-9 or t > hi + 1e-9:
            continue
        x, y = (t, fixed) if edge in ("bottom", "top") else (fixed, t)
        if occ.free(ref, _shift(base, x, y)):
            return (x, y)
    return None


def _edge_preference(kind: str, bb: BBox, used: dict[str, int]) -> list[str]:
    """按接口类型选边：Type-C 长边优先，其余分散到用得最少的边。"""
    long_edges = ["left", "right"] if bb.h >= bb.w else ["bottom", "top"]
    short_edges = [e for e in EDGES if e not in long_edges]
    if kind == "usb":
        order = list(long_edges) + short_edges
    elif kind == "battery":
        order = list(reversed(long_edges)) + short_edges
    else:
        order = list(EDGES)
    # 同类连接器先挑「还没怎么用过」的边，避免全挤在一条边上互相堵
    rank = {e: i for i, e in enumerate(order)}
    order.sort(key=lambda e: (used.get(e, 0), rank.get(e, 99)))
    return order


def _nearest_edge_point(f: Footprint, bb: BBox) -> tuple[float, float]:
    b = f.courtyard_bbox()
    d = {"left": b.x0 - bb.x0, "right": bb.x1 - b.x1,
         "bottom": b.y0 - bb.y0, "top": bb.y1 - b.y1}
    edge = min(d, key=lambda k: (round(d[k], 6), EDGES.index(k)))
    if edge == "left":
        return (bb.x0, min(max(b.cy, bb.y0), bb.y1))
    if edge == "right":
        return (bb.x1, min(max(b.cy, bb.y0), bb.y1))
    if edge == "bottom":
        return (min(max(b.cx, bb.x0), bb.x1), bb.y0)
    return (min(max(b.cx, bb.x0), bb.x1), bb.y1)


def _place_connectors(board: Board, occ: _Occupancy, opts: PlaceOptions,
                      poly: geom.Poly | None) -> tuple[int, dict]:
    """连接器先占板边：按接口类型分边、按尺寸沿边排布，返回 (贴边数, 每个连接器的记录)。

    核心板座（``is_module_socket``）不参与：它按普通器件做板内摆放。
    """
    refs = [f for f in board.footprints
            if not f.locked and is_connector(f) and not is_module_socket(f)]
    refs.sort(key=lambda f: (_KIND_RANK.get(connector_kind(f), 99),
                             -round(f.courtyard_bbox().w * f.courtyard_bbox().h, 3),
                             f.ref))
    used = {e: 0 for e in EDGES}
    report: dict[str, dict] = {}
    placed = 0
    for f in refs:
        kind = connector_kind(f)
        prev = (f.x, f.y, f.angle)
        # 已经在板边且合法的连接器不动（避免每次重跑都抖一下）
        cur = f.courtyard_bbox()
        cur_d = geom.dist_bbox_boundary(cur, board.outline)
        if cur_d <= opts.edge_tolerance + 1e-9 and occ.free(f.ref, cur):
            occ.add(f.ref, cur)
            edge = _nearest_edge_name(cur, board.bbox())
            used[edge] = used.get(edge, 0) + 1
            report[f.ref] = {"kind": kind, "edge": edge, "distance": round(cur_d, 3),
                             "ok": cur_d <= opts.edge_max + 1e-9, "kept": True}
            placed += 1
            continue
        spot: tuple[float, float] | None = None
        edge_used = None
        angle_used = None
        for edge in _edge_preference(kind, occ.bb, used):
            prefer = "center" if kind in ("usb", "battery") else "start"
            for angle in _angles_for_edge(f, edge):
                spot = _scan_edge(f, f.ref, edge, angle, occ, prefer=prefer)
                if spot is not None:
                    edge_used, angle_used = edge, angle
                    break
            if spot is not None:
                break
        if spot is not None:
            f.x, f.y, f.angle = spot[0], spot[1], angle_used
            occ.add(f.ref, _courtyard_at(f, f.x, f.y, f.angle, f.side))
            d = geom.dist_bbox_boundary(f.courtyard_bbox(), board.outline)
            used[edge_used] = used.get(edge_used, 0) + 1
            report[f.ref] = {"kind": kind, "edge": edge_used, "distance": round(d, 3),
                             "ok": d <= opts.edge_max + 1e-9}
            placed += 1
            continue
        # 兜底：从最近的板边中点做螺旋/全板搜索，至少保证「在板内、不压别人」
        pos = _legalize(board, occ, f.ref, _nearest_edge_point(f, occ.bb))
        if pos is None:
            f.x, f.y, f.angle = prev
            report[f.ref] = {"kind": kind, "edge": None, "distance": None, "ok": False,
                             "reason": "no_legal_spot"}
            continue
        f.x, f.y = pos
        occ.add(f.ref, _courtyard_at(f, f.x, f.y, f.angle, f.side))
        d = geom.dist_bbox_boundary(f.courtyard_bbox(), board.outline)
        report[f.ref] = {"kind": kind, "edge": _nearest_edge_name(f.courtyard_bbox(), board.bbox()),
                         "distance": round(d, 3), "ok": d <= opts.edge_max + 1e-9,
                         "reason": "edge_slot_unavailable"}
    return placed, report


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
    """把去耦电容挪到 IC 电源引脚旁边（手册第 3 章：0.1 μF 距引脚 ≤2 mm）。"""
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
            occ.drop(c.ref)
            pos = _legalize(board, occ, c.ref, (tx, ty))
            if pos is None:
                occ.add(c.ref, c.courtyard_bbox())
                used.add(c.ref)
                continue
            c.x, c.y = pos
            occ.add(c.ref, c.courtyard_bbox())
            anchors[c.ref] = pos
            used.add(c.ref)
            moved += 1
    return moved


# --------------------------------------------------------------------------- #
# 统计
# --------------------------------------------------------------------------- #
def _density_stats(board: Board, bb: BBox, limit: float) -> dict:
    area = 0.0
    for f in board.footprints:
        b = f.courtyard_bbox()
        area += max(0.0, b.w) * max(0.0, b.h)
    usable = max(1e-9, bb.w * bb.h)
    ratio = area / usable
    return {"courtyard_area": round(area, 2), "usable_area": round(usable, 2),
            "ratio": round(ratio, 4), "max": limit, "ok": ratio <= limit + 1e-9}


def _effective_gap(ratio: float, gap: float) -> float:
    """板子越密，器件间隙逐级收紧（courtyard 重叠仍然是 0，只是贴得更近）。

    间隙只是「留出布线余量」，不是电气规则；密板强行用 0.35 mm 会把本来放得下的
    器件判成放不下。真实工程（sc2027-threadneedle，40×60 / 115 器件 / 密度 63%）
    原布局的最小 courtyard 间距就是 0.2 mm。
    """
    if ratio <= 0.45:
        return float(gap)
    if ratio <= 0.60:
        return min(float(gap), 0.25)
    return min(float(gap), 0.15)


def _dense_hint(board: Board, density: dict) -> str:
    w, h = suggest_board_size(board)
    return (f"courtyard 面积 {density['courtyard_area']} mm² 占可用面积 "
            f"{density['usable_area']} mm² 的 {density['ratio'] * 100:.0f}%"
            f"（上限 {density['max'] * 100:.0f}%）。不要硬塞，建议："
            f"① 加大板框到约 {w:g}×{h:g} mm；② 0805/1206 换 0402/0603；"
            f"③ 改四层板把电源/地移到内层；④ 减少测试点/安装孔/接插件数量。")


def _outside_report(board: Board, bb: BBox, poly: geom.Poly | None) -> list[dict]:
    """按**真实板框**判板外，不用 placement 的 inner margin。

    margin 是布局留白偏好，不是“板外”；J2 核心板座在 0.705 mm 处曾被误判成
    «超出板框（含 margin）»，进而把整块板判失败。板外只看 outline/bbox。
    """
    out: list[dict] = []
    frame = board.bbox()
    for f in sorted(board.footprints, key=lambda f: f.ref):
        try:
            b = f.courtyard_bbox()
        except KeyError:
            out.append({"ref": f.ref, "fp": f.fp, "reason": "courtyard 不可读（缺封装定义）"})
            continue
        bad = not all(frame.contains_point(c, 1e-6) for c in _bbox_corners(b))
        if poly is not None and len(poly.points) >= 3:
            bad = not all(poly.contains_point(c) for c in _bbox_corners(b))
        if bad:
            out.append({"ref": f.ref, "fp": f.fp,
                        "bbox": [round(b.x0, 2), round(b.y0, 2), round(b.x1, 2), round(b.y1, 2)],
                        "reason": "courtyard 超出板框"})
    return out


def _connector_edge_report(board: Board, opts: PlaceOptions) -> dict[str, dict]:
    obb = board.bbox()
    out: dict[str, dict] = {}
    for f in sorted(board.footprints, key=lambda f: f.ref):
        if not is_connector(f):
            continue
        try:
            b = f.courtyard_bbox()
        except KeyError:
            continue
        d = geom.dist_bbox_boundary(b, board.outline) if len(board.outline) >= 3 else float("inf")
        kind = connector_kind(f)
        if kind == "module_socket":
            # 核心板座是板内模块座，不参与「贴边」判定
            out[f.ref] = {"kind": kind, "edge": None,
                          "distance": round(d, 3) if d != float("inf") else None,
                          "target": None, "limit_max": None, "ok": True}
            continue
        target = [USB_EDGE_MIN, USB_EDGE_MAX] if kind == "usb" else [0.0, opts.edge_max]
        out[f.ref] = {"kind": kind, "edge": _nearest_edge_name(b, obb) if len(board.outline) >= 3 else None,
                      "distance": round(d, 3) if d != float("inf") else None,
                      "target": target, "limit_max": opts.edge_max,
                      "ok": bool(d <= opts.edge_max + 1e-9)}
    return out


def _count_overlaps(board: Board) -> int:
    fps = sorted(board.footprints, key=lambda f: f.ref)
    boxes = [(f.ref, f.courtyard_bbox()) for f in fps]
    n = 0
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            if boxes[i][1].intersects(boxes[j][1], 0.05):
                n += 1
    return n


def _rebuild_occupancy(board: Board, occ: "_Occupancy") -> None:
    """按板面真实坐标重建占位表（细化/交换会整体回滚位置，占位表必须跟着对齐）。"""
    occ.rects = []
    for f in board.footprints:
        try:
            occ.add(f.ref, f.courtyard_bbox())
        except KeyError:
            continue


# --------------------------------------------------------------------------- #
# 功能块（blockmap.json）
# --------------------------------------------------------------------------- #
_BLOCK_POWER_KEYS = ("pwr", "power", "usbc", "usb")
_BLOCK_MOTOR_KEYS = ("mot", "motor", "drv")
_BLOCK_ANALOG_KEYS = ("emi", "analog", "afe", "filter")
_BLOCK_MCU_KEYS = ("mcu", "ctrl", "digital", "main")


def _normalize_blockmap(blockmap, board: Board) -> dict[str, list[str]]:
    """宽容解析 blockmap：``{"blocks": {...}}`` / ``{name: [refs]}`` / 逗号或空格分隔字符串。"""
    if not blockmap:
        return {}
    raw = blockmap.get("blocks") if isinstance(blockmap, dict) and "blocks" in blockmap else blockmap
    if not isinstance(raw, dict):
        return {}
    known = {f.ref for f in board.footprints}
    out: dict[str, list[str]] = {}
    used: set[str] = set()
    for name, refs in raw.items():
        if isinstance(refs, str):
            refs = refs.replace(",", " ").split()
        if not isinstance(refs, (list, tuple)):
            continue
        rr: list[str] = []
        for r in refs:
            s = str(r).strip()
            if s in known and s not in used:
                rr.append(s)
                used.add(s)
        if rr:
            out[str(name)] = rr
    return out


def _block_key(name: str, keys) -> bool:
    low = str(name).lower()
    return any(k in low for k in keys)


def _block_anchors(bb: BBox, groups: list[tuple[str, list[str]]],
                   board: Board) -> dict[str, tuple[float, float]]:
    """每个功能块「该往哪放」的锚点：有连接器就跟连接器，没有就按类型给。"""
    conn_pos = {f.ref: (f.x, f.y) for f in board.footprints if is_connector(f)}
    power_pts = [p for r, p in conn_pos.items()
                 if connector_kind(board.fp(r)) in ("usb", "battery", "power")]
    power_pt = ((sum(p[0] for p in power_pts) / len(power_pts),
                 sum(p[1] for p in power_pts) / len(power_pts)) if power_pts else None)
    center = (bb.cx, bb.cy)
    corners = [(bb.x0, bb.y0), (bb.x1, bb.y0), (bb.x1, bb.y1), (bb.x0, bb.y1)]
    out: dict[str, tuple[float, float]] = {}
    for name, refs in groups:
        pts = [conn_pos[r] for r in refs if r in conn_pos]
        if pts:
            out[name] = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
            continue
        if _block_key(name, _BLOCK_MCU_KEYS):
            out[name] = center
        elif power_pt is not None and _block_key(name, _BLOCK_ANALOG_KEYS):
            out[name] = max(corners, key=lambda c: (round(geom.distance(c, power_pt), 6), c))
        elif power_pt is not None and _block_key(name, _BLOCK_POWER_KEYS):
            out[name] = power_pt
        elif power_pt is not None and _block_key(name, _BLOCK_MOTOR_KEYS):
            out[name] = min(corners, key=lambda c: (round(geom.distance(c, power_pt), 6), c))
        else:
            out[name] = center
    return out


def _anchor_partition(bb: BBox, items: list[tuple[str, float, tuple[float, float]]]) -> dict[str, BBox]:
    """按面积比例递归二分，但**按锚点位置切**：让每个功能块落在自己该在的区域。"""
    if not items:
        return {}
    if len(items) == 1:
        return {items[0][0]: bb}
    ws = {name: max(1.0, float(area)) for name, area, _a in items}
    total = sum(ws.values())
    vertical = bb.w >= bb.h
    axis = 0 if vertical else 1
    ordered = sorted(items, key=lambda it: (round(it[2][axis], 6), it[0]))
    acc, k = 0.0, 1
    for i, (name, _a, _p) in enumerate(ordered):
        acc += ws[name]
        if acc >= total / 2.0:
            k = max(1, min(len(ordered) - 1, i + 1))
            break
    g1, g2 = ordered[:k], ordered[k:]
    frac = sum(ws[n] for n, _a, _p in g1) / total
    frac = min(0.95, max(0.05, frac))
    if vertical:
        r1 = BBox(bb.x0, bb.y0, bb.x0 + bb.w * frac, bb.y1)
        r2 = BBox(bb.x0 + bb.w * frac, bb.y0, bb.x1, bb.y1)
    else:
        r1 = BBox(bb.x0, bb.y0, bb.x1, bb.y0 + bb.h * frac)
        r2 = BBox(bb.x0, bb.y0 + bb.h * frac, bb.x1, bb.y1)
    out = _anchor_partition(r1, g1)
    out.update(_anchor_partition(r2, g2))
    return out


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def auto_place(board: Board, rules: RuleSet | None = None, opts: PlaceOptions | None = None,
               outline: list[tuple[float, float]] | None = None,
               policy: dict | None = None, blockmap: dict | None = None) -> dict:
    """对 board 上未锁定的器件做自动布局，原地修改并返回证据字典。

    ``policy`` 来自 ``board.json.route.policy.order.place``（电源→高速→模拟→数字→IO）；
    它决定**货架摆放的先后**，也就是先放谁、谁占据靠近板边的第一排。

    ``blockmap`` 是工程根目录的 ``blockmap.json``（``{"blocks": {"pwr": [...], ...}}``）。
    给了就按功能块分区（pwr/usbc 靠电源边、mot 靠电机边、emi 远离电源、io 贴自己的
    连接器、mcu 居中），块内再 BFS+货架；没给就退回按网络连通性聚类。
    """
    from . import policy as policy_mod
    opts = opts or PlaceOptions()
    if outline:
        board.outline = list(outline)
    if not board.outline:
        raise ValueError("自动布局需要先有板框（board.outline）")
    if not board.footprints:
        return {"ok": False, "msg": "板上没有器件", "hpwl_before": 0.0, "hpwl_after": 0.0,
                "outside": [], "unplaced": [], "connector_edges": {}, "keepouts": [],
                "inductor_missing_keepout": [], "density": {}, "overlaps": 0,
                "error": "empty_board"}
    active_policy = policy_mod.normalize(policy)
    placement = policy_mod.placement_order(board, rules or RuleSet.default(), active_policy)
    place_rank = {ref: i for i, ref in enumerate(placement["order"])}

    margin = opts.margin
    bb = _outline_bbox(board, margin)
    poly = geom.Poly(tuple(board.outline)) if len(board.outline) >= 3 else None

    # 0) 密度预检：太密不硬塞，直接给结论
    density = _density_stats(board, bb, opts.max_density)
    if density["ratio"] > opts.max_density + 1e-9:
        hp = round(hpwl(board), 3)
        return {
            "ok": False, "error": "board_too_dense", "hint": _dense_hint(board, density),
            "hpwl_before": hp, "hpwl_after": hp, "hpwl_shelf": hp, "delta_pct": 0.0,
            "overlaps": _count_overlaps(board), "rolled_back": False, "relocated": 0,
            "decoupled": 0, "snapped": 0, "density": density, "gap": opts.gap,
            "outside": _outside_report(board, bb, poly), "unplaced": [],
            "connector_edges": _connector_edge_report(board, opts), "keepouts": [],
            "inductor_missing_keepout": [],
            "require_inside": opts.require_inside, "connector_edge": opts.connector_edge,
            "policy": active_policy, "placement_order": placement["order"],
            "placement_categories": placement["by_category"],
            "clusters": {}, "blocks": {}, "blockmap": False, "regions": {},
        }

    # 1) 电感 keepout（先按当前坐标建一次，货架阶段就避让；放完再刷新）
    keepout_info = _sync_inductor_keepouts(board, opts)
    keepouts = _keepouts(board, opts)

    # 2) 功能块 / 聚类（连接器不参与：它们已经先占板边）
    weights = net_weights(board, opts.power_downweight)
    conn_refs = [f.ref for f in board.footprints
                 if not f.locked and is_connector(f) and not is_module_socket(f)] \
        if opts.connector_edge else []
    # 核心板座/2×N 排针是「板内模块座」，不参与贴边，但必须先占住自己的长条位置；
    # 否则连接器先贴边、模块座后落位，会像实战里 J2×J20 那样互相压住。
    module_refs = [f.ref for f in board.footprints
                   if not f.locked and is_module_socket(f)] if opts.connector_edge else []
    conn_set = set(conn_refs)
    module_set = set(module_refs)
    other_refs = [f.ref for f in board.footprints
                  if not f.locked and f.ref not in conn_set and f.ref not in module_set]
    blockmap_groups = _normalize_blockmap(blockmap, board)
    blocks_report: dict[str, dict] = {}
    clusters: dict[str, int] = {}
    groups: dict[str, list[str]] = {}
    if blockmap_groups and other_refs:
        # 有 blockmap：先按功能块分（pwr/usbc 靠电源边、mot 靠电机边、emi 远离电源、
        # io 贴自己的连接器、mcu 居中），块内再用 BFS + 货架
        allowed = set(other_refs)
        assigned: set[str] = set()
        pairs: list[tuple[str, list[str]]] = []
        for name, refs in blockmap_groups.items():
            rr = [r for r in refs if r in allowed]
            if rr:
                pairs.append((name, rr))
                assigned.update(rr)
        misc = [r for r in other_refs if r not in assigned]
        if misc:
            pairs.append(("misc", misc))
        for name, refs in pairs:
            groups[name] = refs
        areas = {name: sum(max(1.0, board.fp(r).courtyard_bbox().w *
                               board.fp(r).courtyard_bbox().h) for r in refs)
                 for name, refs in groups.items()}
        order = sorted(groups, key=lambda n: (-areas[n], n))
        anchors_by_block = _block_anchors(bb, list(groups.items()), board)
        regions = _anchor_partition(bb, [(n, areas[n], anchors_by_block[n]) for n in order])
        region_of = {n: regions[n] for n in order}
        for n in order:
            r = region_of[n]
            blocks_report[n] = {"refs": sorted(groups[n]),
                                "region": [round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2)],
                                "anchor": [round(anchors_by_block[n][0], 2),
                                           round(anchors_by_block[n][1], 2)]}
    else:
        cl = cluster_footprints(board, weights, refs=other_refs) if other_refs else {}
        areas0: dict[int, float] = {}
        for r, c in cl.items():
            areas0[c] = areas0.get(c, 0.0) + max(1.0, board.fp(r).courtyard_bbox().w *
                                                 board.fp(r).courtyard_bbox().h)
        if len(cl) <= 20:
            cl = {r: 0 for r in cl}
        elif len(areas0) > 2:
            total = sum(areas0.values()) or 1.0
            main = max(areas0, key=lambda c: areas0[c])
            small = {c for c, a in areas0.items() if a < 0.06 * total and c != main}
            if small and len(areas0) - len(small) >= 1:
                cl = {r: (main if c in small else c) for r, c in cl.items()}
        clusters = {r: c for r, c in cl.items()}
        cids = sorted(set(cl.values()))
        areas = {c: sum(max(1.0, board.fp(r).courtyard_bbox().w * board.fp(r).courtyard_bbox().h)
                        for r in cl if cl[r] == c) for c in cids}
        ordered = sorted(cids, key=lambda c: (-areas[c], c))
        for c in cids:
            groups[str(c)] = [r for r in cl if cl[r] == c]
        treemap_regions = _treemap(bb, [areas[c] for c in ordered]) if ordered else []
        region_of = {str(c): r for c, r in zip(ordered, treemap_regions)}
        order = [str(c) for c in ordered]

    gap = _effective_gap(density["ratio"], opts.gap)
    occ = _Occupancy(bb, poly, keepouts, gap)
    for f in board.footprints:
        if f.locked:
            occ.add(f.ref, f.courtyard_bbox())

    # 2b) 模块座先落位：J2 这类 2×20 核心板座长 51 mm，不能先让连接器把板边占满，
    #     否则后面无论怎么 legalize 都会和它相撞（实战 J2×J20/Q2/U2 重叠）。
    module_failed: list[str] = []
    module_fixed: set[str] = set()
    anchors: dict[str, tuple[float, float]] = {f.ref: (f.x, f.y) for f in board.footprints}
    for r in sorted(module_refs, key=lambda r: (-board.fp(r).courtyard_bbox().w *
                                                board.fp(r).courtyard_bbox().h, r)):
        f = board.fp(r)
        b = f.courtyard_bbox()
        # 2×20 核心板座长 51 mm，放在板中间必然把 40×60 板切成两半，布线
        # 要绕整条排母。把它压到板边（右侧），让出整块连续布线区；其他器件
        # 和接口都在它左侧排布，排母不再成为横穿全板的障碍。
        tx = bb.x1 - b.w / 2 - 0.5
        pos = _legalize(board, occ, r, (tx, bb.cy))
        if pos is None and occ.inside(b) and occ.free(r, b):
            pos = (f.x, f.y)
        if pos is None:
            module_failed.append(r)
            continue
        f.x, f.y = pos
        occ.add(r, f.courtyard_bbox())
        anchors[r] = pos
        module_fixed.add(r)

    # 2c) 大器件屏障：2×20 排母长 51 mm，若被安装孔挤到板中央，它会把整块板
    #     切成两半；这种布局不能靠“0 重叠”放行，直接判机械冲突并让调用方重选方案。
    if module_fixed and not opts.allow_barrier:
        from .audit import _barriers
        barriers = [x for x in _barriers(board) if x.get("ref") in module_fixed]
        if barriers:
            hp = round(hpwl(board), 3)
            return {
                "ok": False, "error": "mechanical_conflict",
                "hint": ("2×20 核心板座长 51.4 mm，在 40×60 板 + 四角 M2 孔位下"
                         "没有合法贴边位；继续摆只会把板切成两半。"
                         "要么删掉 J2 直接集成 STC32G（LQFP64），"
                         "要么改成两排短排母/移安装孔/加大板框。"),
                "barriers": barriers, "hpwl_before": hp, "hpwl_after": hp,
                "overlaps": _count_overlaps(board), "outside": _outside_report(board, bb, poly),
                "unplaced": [x["ref"] for x in barriers], "connector_edges": {},
                "keepouts": [], "inductor_missing_keepout": [], "density": _density_stats(board, bb, opts.max_density),
                "keepout_conflicts": [], "attempts": [],
            }

    # 3) 连接器先贴边
    snapped, conn_report = (0, {})
    if opts.connector_edge:
        snapped, conn_report = _place_connectors(board, occ, opts, poly)

    # 3b) 电感先落位：keepout 必须在其他器件之前进占位表，否则别的器件会压上去，
    #     收敛阶段再挪就是「把已经放好的板子拆了重排」，只会更糟。
    group_of = {r: key for key, refs in groups.items() for r in refs}
    inductors = [r for r in other_refs if _is_inductor(board.fp(r))]
    failed: list[str] = [r for r, rec in conn_report.items() if rec.get("reason") == "no_legal_spot"]
    failed.extend(module_failed)
    for r in sorted(inductors, key=lambda r: (place_rank.get(r, 10 ** 6), r)):
        f = board.fp(r)
        region = region_of.get(group_of.get(r))
        target = (region.cx, region.cy) if region is not None else (f.x, f.y)
        pos = _legalize(board, occ, r, target)
        if pos is None:
            failed.append(r)
            continue
        f.x, f.y = pos
        occ.add(r, f.courtyard_bbox())
        anchors[r] = pos
    if opts.add_keepouts:
        keepout_info = _sync_inductor_keepouts(board, opts)
        occ.keepouts = _keepouts(board, opts)

    # 4) 其余器件：按功能块/簇做货架摆放
    inductor_set = set(inductors)
    for key in order:
        refs = [r for r in groups.get(key, [])
                if not board.fp(r).locked and r not in inductor_set]
        if not refs:
            continue
        bfs = _bfs_order(board, refs, weights)
        bfs_rank = {r: i for i, r in enumerate(bfs)}
        refs_sorted = sorted(refs, key=lambda r: (place_rank.get(r, 10 ** 6),
                                                  bfs_rank.get(r, 10 ** 6)))
        targets = _shelf_pack(board, refs_sorted, region_of[key], gap, order=refs_sorted)
        for r, (tx, ty) in targets.items():
            f = board.fp(r); assert f
            pos = _legalize(board, occ, r, (tx, ty))
            if pos is None:
                failed.append(r)
                continue
            f.x, f.y = pos
            occ.add(r, f.courtyard_bbox())
            anchors[r] = pos

    hpwl_shelf = hpwl(board)
    # 6) 去耦电容贴电源引脚
    decoupled = _place_decoupling(board, occ, anchors, gap)
    # 7) 电感挪完再刷新 keepout（位置变了，旧 zone 必须跟着走）
    if opts.add_keepouts:
        keepout_info = _sync_inductor_keepouts(board, opts)
        occ.keepouts = _keepouts(board, opts)

    # 细化门只对「细化本身」负责：基准取贴边/去耦之后的状态，
    # 否则会把「把电容挪到 IC 旁边」导致的长线也算成布局变差。
    before = hpwl(board)
    snapshot = {f.ref: (f.x, f.y, f.angle) for f in board.footprints}
    fixed_refs = (set(conn_report) | inductor_set | module_fixed) if opts.connector_edge \
        else (inductor_set | module_fixed)
    # 8) 力导向细化（带锚点弹簧，防止塌缩；连接器不动）
    _force_refine(board, weights, occ, opts, anchors, fixed_refs=fixed_refs)
    _rebuild_occupancy(board, occ)
    # 9) 方向与交换（连接器不参与交换，否则会被换到板中间）
    if opts.optimize_orientation:
        _orient_pass(board, occ, fixed_refs=fixed_refs)
    if opts.optimize_swap:
        _swap_pass(board, occ, fixed_refs=fixed_refs)
    _rebuild_occupancy(board, occ)

    # 10) 收敛后再合法化一遍：越界 / 重叠 / 压 keepout 的全部修掉
    fixed = 0
    for f in sorted(board.footprints, key=lambda f: (-f.courtyard_bbox().w * f.courtyard_bbox().h, f.ref)):
        if f.locked:
            continue
        try:
            b = f.courtyard_bbox()
        except KeyError:
            continue
        bad = not occ.inside(b)
        if not bad:
            for k, owner in occ.keepouts:
                if owner != f.ref and b.intersects(k):
                    bad = True
                    break
        if not bad:
            for (r2, o) in occ.rects:
                # 修复只针对「真的挨上了」：0.15 的间隙差 1e-4 不算问题，
                # 否则密板会在边界上来回抖，把大件判成放不下。
                if r2 != f.ref and b.intersects(o, 0.05):
                    bad = True
                    break
        if not bad:
            continue
        occ.drop(f.ref)
        pos = _legalize(board, occ, f.ref, (f.x, f.y))
        if pos is None:
            failed.append(f.ref)
            occ.add(f.ref, f.courtyard_bbox())
            continue
        f.x, f.y = pos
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

    # 11) 所有坐标最终确定后，再把电感 keepout 对齐一次。
    #     合法化/方向/交换/回滚都可能挪过电感，keepout 必须跟到最终位置，
    #     否则会出现「L1 在 (18.7,7.2)、zone 还留在 (23~31,13~20)」这种假 keepout。
    keepout_missing: list[str] = []
    if opts.add_keepouts:
        keepout_info = _sync_inductor_keepouts(board, opts)
        occ.keepouts = _keepouts(board, opts)
        # 新位置可能压到别的器件：把压在电感 keepout 上的器件挪开（电感自己除外）
        for f in sorted(board.footprints,
                        key=lambda f: (f.courtyard_bbox().w * f.courtyard_bbox().h, f.ref)):
            if f.locked or _is_inductor(f):
                continue
            try:
                b = f.courtyard_bbox()
            except KeyError:
                continue
            if not any(owner is not None and owner != f.ref and b.intersects(k)
                       for k, owner in occ.keepouts):
                continue
            occ.drop(f.ref)
            pos = _legalize(board, occ, f.ref, (f.x, f.y))
            if pos is None:
                failed.append(f.ref)
                occ.add(f.ref, f.courtyard_bbox())
                continue
            f.x, f.y = pos
            occ.add(f.ref, f.courtyard_bbox())
            fixed += 1
        # 再做一次（器件挪动不会改电感坐标，这里是幂等保险）
        keepout_info = _sync_inductor_keepouts(board, opts)
        occ.keepouts = _keepouts(board, opts)
        keepout_missing = _inductor_keepout_check(board)

    outside = _outside_report(board, bb, poly)
    # `unplaced` 只统计**最终真的不合法**的器件：板外 / 压 keepout / 参与重叠。
    # 不能把 legalize 过程中的临时失败直接当 unplaced——J2 这类长条模块座曾经
    # 明明已落在合法位置，却因为最终复核的 `_legalize` 返回 None 被误报放不下。
    bad_refs: set[str] = {x["ref"] for x in outside}
    keepout_conflicts: list[dict] = []
    fps_sorted = sorted(board.footprints, key=lambda f: f.ref)
    for f in fps_sorted:
        try:
            b = f.courtyard_bbox()
        except KeyError:
            bad_refs.add(f.ref)
            continue
        hits = [i for i, (k, owner) in enumerate(occ.keepouts)
                if owner != f.ref and b.intersects(k)]
        if hits:
            # 器件压在电感投影禁布区上不一定是“没放下”：J2 核心板座与 L1 keepout
            # 可以相邻甚至少量交叠，真正禁的是**走线**（DRC/route 会管）。这里只
            # 记 warning，不把器件判 unplaced，否则长条模块座会被误报成放不下。
            keepout_conflicts.append({"ref": f.ref, "keepouts": len(hits)})
    for i, a in enumerate(fps_sorted):
        for c in fps_sorted[i + 1:]:
            try:
                if a.courtyard_bbox().intersects(c.courtyard_bbox(), 0.02):
                    bad_refs.add(a.ref)
                    bad_refs.add(c.ref)
            except KeyError:
                continue
    unplaced = sorted(bad_refs)
    connector_edges = _connector_edge_report(board, opts)
    if opts.connector_edge:
        for ref, rec in conn_report.items():
            if ref in connector_edges:
                connector_edges[ref]["edge"] = rec.get("edge")
                connector_edges[ref]["kept"] = bool(rec.get("kept"))
    density = _density_stats(board, bb, opts.max_density)

    edge_bad = [r for r, rec in connector_edges.items() if not rec.get("ok")] \
        if opts.connector_edge else []
    inside_bad = outside if opts.require_inside else []
    ok = overlaps == 0 and not inside_bad and not unplaced and not edge_bad \
        and not keepout_missing
    error = None
    hint = ""
    if not ok:
        if keepout_missing:
            error = "inductor_keepout_missing"
            hint = ("这些电感没有覆盖到 keepout zone：" + "、".join(keepout_missing[:8]) +
                    "；重跑 pcb_place（add_keepouts=True）或手动补 zone")
        elif unplaced:
            error = "board_too_dense"
            if density["ratio"] > opts.max_density - 0.15:
                hint = _dense_hint(board, density)
            else:
                hint = (f"还有 {len(unplaced)} 个器件找不到合法位置（courtyard 面积占比 "
                        f"{density['ratio'] * 100:.0f}%，未到 {density['max'] * 100:.0f}% 上限）："
                        f"安装孔/电感 keepout 占位太大，或封装尺寸偏大；"
                        f"可加大板框、缩小 keepout、或换更小封装")
            hint += f"；放不下的器件：{', '.join(unplaced[:12])}"
        elif density["ratio"] > opts.max_density + 1e-9:
            error = "board_too_dense"
            hint = _dense_hint(board, density)
        elif inside_bad:
            error = "outside_board"
            hint = ("有器件 courtyard 超出板框：" +
                    "、".join(f"{x['ref']}({x['bbox']})" for x in inside_bad[:8]) +
                    "；板框太小或器件被 locked 在板外，重新布局或加大板框")
        elif overlaps:
            error = "overlap"
            hint = f"仍有 {overlaps} 处 courtyard 重叠；板太挤或禁布区过大，考虑加大板框/换小封装"
        elif edge_bad:
            error = "connector_edge_unmet"
            hint = ("连接器没贴到板边：" +
                    "、".join(f"{r}({connector_edges[r]['distance']}mm)" for r in edge_bad[:8]) +
                    "；检查板边总长是否够（连接器沿边长度之和 + 安装孔禁布），"
                    "或改小间距/侧插连接器")
        elif keepout_missing:
            error = "inductor_keepout_missing"
            hint = ("这些电感没有覆盖到 keepout zone：" + "、".join(keepout_missing[:8]) +
                    "；重跑 pcb_place（add_keepouts=True）或手动补 zone")

    return {
        "ok": ok,
        "error": error,
        "hint": hint,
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
        "outside": outside,
        "keepout_conflicts": keepout_conflicts,
        "connector_edges": connector_edges,
        "keepouts": keepout_info,
        "inductor_missing_keepout": keepout_missing,
        "density": density,
        "gap": gap,
        "require_inside": opts.require_inside,
        "connector_edge": opts.connector_edge,
        "policy": active_policy,
        "placement_order": placement["order"],
        "placement_categories": placement["by_category"],
        "clusters": {str(c): sorted([r for r, cc in clusters.items() if cc == c])
                     for c in sorted(set(clusters.values()))},
        "blocks": blocks_report,
        "blockmap": bool(blockmap_groups),
        "regions": {k: [round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2)]
                    for k, r in region_of.items()},
        "placements": {f.ref: {"x": round(f.x, 3), "y": round(f.y, 3), "angle": f.angle}
                       for f in sorted(board.footprints, key=lambda f: f.ref)},
    }


def suggest_board_size(board: Board, rules: RuleSet | None = None, margin: float = 2.0) -> tuple[float, float]:
    """按器件总面积估算板框尺寸（面积 × 系数，保持 4:3 左右）。"""
    area = sum(f.courtyard_bbox().w * f.courtyard_bbox().h for f in board.footprints)
    area *= 2.2
    w = math.sqrt(area * 1.35) + 2 * margin
    h = w / 1.35
    return (round(max(20.0, w), 1), round(max(15.0, h), 1))
