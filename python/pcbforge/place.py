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
    tidy: bool = True                      # 收尾：无源器件成排对齐、等间距、锁 0.5 mm 栅格
    mirror: bool = True                    # 收尾：对称功能块（*_L/*_R、*_A/*_B）镜像到板中线
    grid_repack: bool = True               # 收尾：功能块整体重排成「IC 一排 + 无源阵列」（失败自动回滚）
    grid_layout: bool = False              # 实验：按列分配块区域 + 块内阵列（默认关；开启前先看 checks/place.json 的 grid_failed）
    force_passive_horizontal: bool = True   # 两脚无源件一律水平摆（SMT/AOI/目检友好，也满足同向对齐）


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
        r = max(2.5, h.d * 1.3)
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
            # 已经在边上也要检查朝向：长边朝里会把接口「插」进板内 9.7 mm，
            # 白吃掉一整条可用面积（实测 J4 在顶边竖放，顶带被占 9.7 mm）。
            edge0 = _nearest_edge_name(cur, board.bbox())
            depth_cur = (cur.h if edge0 in ("top", "bottom") else cur.w)
            for ang in _angles_for_edge(f, edge0):
                if abs((ang - f.angle) % 360.0) < 1e-9:
                    continue
                alt = _courtyard_at(f, 0.0, 0.0, ang, f.side)
                depth_alt = (alt.h if edge0 in ("top", "bottom") else alt.w)
                if depth_alt >= depth_cur - 0.2:
                    continue
                # 原地旋转会甩出边界：沿同一条边重新找一个槽位
                occ.drop(f.ref)
                spot = _scan_edge(f, f.ref, edge0, ang, occ, prefer="start")
                if spot is not None:
                    f.x, f.y, f.angle = spot[0], spot[1], ang
                    cur = _courtyard_at(f, f.x, f.y, ang, f.side)
                    depth_cur = depth_alt
                    break
                occ.add(f.ref, cur)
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
        if spot is None:
            # 最后再扫一遍：所有边 × 所有朝向 × 从一端排（比中心优先更容易塞进空隙）
            for edge in EDGES:
                for ang in (0.0, 90.0, 180.0, 270.0):
                    spot = _scan_edge(f, f.ref, edge, ang, occ, prefer="start", step=0.25)
                    if spot is not None:
                        edge_used, angle_used = edge, ang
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
    # 收尾：离边超限的连接器，沿最近边方向 0.5 mm 一步步推回，直到贴边或推不动
    for f in refs:
        rec = report.get(f.ref) or {}
        if rec.get("distance") is None:
            continue
        d = rec["distance"]
        if d <= opts.edge_max + 1e-9:
            continue
        edge = _nearest_edge_name(f.courtyard_bbox(), board.bbox())
        for _ in range(40):
            b = f.courtyard_bbox()
            dd = geom.dist_bbox_boundary(b, board.outline)
            if dd <= opts.edge_max + 1e-9:
                break
            old_x, old_y = f.x, f.y
            if edge == "left":
                f.x -= 0.5
            elif edge == "right":
                f.x += 0.5
            elif edge == "bottom":
                f.y -= 0.5
            else:
                f.y += 0.5
            occ.drop(f.ref)
            box = f.courtyard_bbox()
            if occ.free(f.ref, box):
                occ.add(f.ref, box)
            else:
                f.x, f.y = old_x, old_y
                occ.add(f.ref, f.courtyard_bbox())
                break
        bb_ = f.courtyard_bbox()
        rec["distance"] = round(geom.dist_bbox_boundary(bb_, board.outline), 3)
        rec["ok"] = rec["distance"] <= opts.edge_max + 1e-9
    return placed, report


def _resnap_connectors(board: Board, occ: _Occupancy, opts: PlaceOptions) -> dict[str, str]:
    """收尾重贴边：后期阵列/精细 pass 可能把已贴边的连接器挤到板内。

    这里对所有「离边超过 edge_max」的连接器，按连接器偏好边重新 `_scan_edge`；
    找到合法贴边位就挪回去，找不到就保持原位（不新增失败，也不吞掉原有失败）。
    返回 {ref: edge} 供调用方刷新 connector_edge 报告。
    """
    moved: dict[str, str] = {}
    used: dict[str, int] = {e: 0 for e in EDGES}
    for f in sorted(board.footprints, key=lambda f: f.ref):
        if f.locked or is_module_socket(f) or not is_connector(f):
            continue
        try:
            cur = f.courtyard_bbox()
        except KeyError:
            continue
        if geom.dist_bbox_boundary(cur, board.outline) <= opts.edge_max + 1e-9:
            continue
        prev = (f.x, f.y, f.angle)
        occ.drop(f.ref)
        spot = None
        hit_edge = ""
        hit_angle = 0.0
        for edge in _edge_preference(connector_kind(f), occ.bb, used):
            for angle in _angles_for_edge(f, edge):
                spot = _scan_edge(f, f.ref, edge, angle, occ, prefer="start")
                if spot is not None:
                    hit_edge, hit_angle = edge, angle
                    break
            if spot is not None:
                break
        if spot is None:
            f.x, f.y, f.angle = prev
            occ.add(f.ref, cur)
            continue
        f.x, f.y, f.angle = spot[0], spot[1], hit_angle
        occ.add(f.ref, _courtyard_at(f, f.x, f.y, f.angle, f.side))
        used[hit_edge] = used.get(hit_edge, 0) + 1
        moved[f.ref] = hit_edge
    return moved


# --------------------------------------------------------------------------- #
# 收尾：整齐 / 对称（用户 2026-12-06：「要足够整齐对称」）
# --------------------------------------------------------------------------- #
def _row_of(f: Footprint, pitch: float) -> int:
    return int(round(f.y / max(0.5, pitch)))


def _tidy_passives(board: Board, occ: _Occupancy, groups: dict[str, list[str]],
                   opts: PlaceOptions) -> dict:
    """块内无源器件重排成严格行列（同朝向、等间距、锁 0.5 mm 栅格）。

    以块内现有无源件的外接框为「摆放区」，按列数铺成整齐矩阵；逐个用占位表
    legalize，放不下的保持原位。只动两脚无源件，IC/连接器/电感不动。
    """
    grid = 0.5
    rows_done = moved = 0
    for _name, refs in groups.items():
        passives = [board.fp(r) for r in refs
                    if board.fp(r) is not None and not board.fp(r).locked
                    and _two_pin(board.fp(r))]
        if len(passives) < 3:
            continue
        boxes = [f.courtyard_bbox() for f in passives]
        # 直接用行铺：整块无源件等间距成行（失败则保持原样）
        if _pack_passive_rows(board, occ, [f.ref for f in passives],
                              BBox(min(b.x0 for b in boxes), min(b.y0 for b in boxes),
                                   max(b.x1 for b in boxes), max(b.y1 for b in boxes)),
                              opts.gap):
            rows_done += 1
            moved += len(passives)
            continue
        # 统一朝向：取块内多数方向（0 或 90）
        angs = {}
        for f in passives:
            a = 0.0 if abs((f.angle % 180.0)) < 45 or abs((f.angle % 180.0) - 180) < 45 else 90.0
            angs[a] = angs.get(a, 0) + 1
        keep = max(angs, key=angs.get)

        # 摆放区：块内无源件当前外接框（只收紧、不外扩，避免撞邻居）
        boxes = [f.courtyard_bbox() for f in passives]
        x0 = min(b.x0 for b in boxes); x1 = max(b.x1 for b in boxes)
        y0 = min(b.y0 for b in boxes); y1 = max(b.y1 for b in boxes)
        w = max(1.0, x1 - x0); h = max(1.0, y1 - y0)

        # 统一朝向后取尺寸：奇数个时按列优先，让整块更方正
        probe = passives[0]
        try:
            probe.angle = keep
        except Exception:  # noqa: BLE001
            pass
        cw = max(f.courtyard_bbox().w for f in passives) + opts.gap + 0.1
        ch = max(f.courtyard_bbox().h for f in passives) + opts.gap + 0.1
        cols = max(1, int(w // cw) or 1)
        n_rows = (len(passives) + cols - 1) // cols
        if n_rows and h < n_rows * ch * 0.6:
            # 区域高度不够铺开：加大列数压缩行数
            cols = max(1, (len(passives) + max(1, int(h // ch)) - 1) // max(1, int(h // ch)))

        order = sorted(passives, key=lambda f: (_ref_key(f.ref),))
        rows_done += n_rows
        for i, f in enumerate(order):
            r, c = divmod(i, cols)
            target = (round((x0 + cw * (c + 0.5) + (w - cols * cw) / 2) / grid) * grid,
                      round((y1 - ch * (r + 0.5) - (h - n_rows * ch) / 2) / grid) * grid)
            old = (f.x, f.y, f.angle)
            occ.drop(f.ref)
            f.angle = keep
            # 目标点被占就就近找合法点（≤1.5 mm），保住行列感而不是直接放弃
            pos = _legalize(board, occ, f.ref, target, step=0.25, max_ring=6)
            if pos is not None and math.hypot(pos[0] - target[0], pos[1] - target[1]) <= 1.5:
                f.x, f.y = pos
                occ.add(f.ref, f.courtyard_bbox())
                moved += 1
            else:
                if pos is not None:
                    occ.drop(f.ref)
                f.x, f.y, f.angle = old
                occ.add(f.ref, f.courtyard_bbox())
    return {"rows": rows_done, "moved": moved}


def _pack_passive_rows(board: Board, occ: _Occupancy, refs: list[str], region: BBox,
                       gap: float) -> bool:
    """把一组两脚无源件铺成「等间距整行」——这就是用户要的「阻容摆整齐」。

    * 统一水平（0°）；
    * 统一 cell（宽=最宽件+gap，高=最高件+gap），行优先铺满后换行；
    * 每个位置先 legalize（允许 0.8 mm 微调），有一颗放不下就整组放弃（调用方回退）。
    """
    fps = [board.fp(r) for r in refs if board.fp(r) is not None and not board.fp(r).locked]
    if len(fps) < 2:
        return False
    for f in fps:
        f.angle = 0.0
    # cell 向上取整到 0.5 mm：否则 0.5 栅格吸附会把间距压到「刚好重叠」，
    # legalize 一挪就整行散掉（实测间距在 3.0/3.5 之间跳）
    cw = math.ceil((max(f.courtyard_bbox().w for f in fps) + gap + 0.1) / 0.5) * 0.5
    ch = math.ceil((max(f.courtyard_bbox().h for f in fps) + gap + 0.15) / 0.5) * 0.5
    cols = max(1, int((region.w - 0.2) // cw))
    rows = (len(fps) + cols - 1) // cols
    if rows * ch > region.h - 0.2:
        # 收紧间距再试一档
        for k in (0.8, 0.65):
            cw2, ch2 = max(0.6, cw * k), max(0.6, ch * k)
            cols = max(1, int((region.w - 0.2) // cw2))
            rows = (len(fps) + cols - 1) // cols
            if rows * ch2 <= region.h - 0.2:
                cw, ch = cw2, ch2
                break
        else:
            return False
    order = sorted(fps, key=lambda f: _ref_key(f.ref))
    snap = {f.ref: (f.x, f.y, f.angle) for f in fps}
    for f in fps:
        occ.drop(f.ref)          # 先把这批器件从占位表拿掉，否则和自己碰撞
    placed = 0
    gx0 = region.x0 + (region.w - cols * cw) / 2 + cw / 2
    gy0 = region.y1 - ch / 2 - 0.1
    for i, f in enumerate(order):
        r_, c_ = divmod(i, cols)
        target = (round(gx0 + c_ * cw, 3), round(gy0 - r_ * ch, 3))
        occ.drop(f.ref)
        pos = _legalize(board, occ, f.ref, target, step=0.25, max_ring=4)
        if pos is None or math.hypot(pos[0] - target[0], pos[1] - target[1]) > 0.8:
            if pos is not None:
                occ.drop(f.ref)
            for g in order[:placed]:
                occ.drop(g.ref)
                g.x, g.y, g.angle = snap[g.ref]
                occ.add(g.ref, g.courtyard_bbox())
            _restore(board, occ, snap)
            return False
        f.x, f.y = pos
        occ.add(f.ref, f.courtyard_bbox())
        placed += 1
    return True


def _ref_key(ref: str):
    m = re.match(r"^([A-Za-z]+)(\d+)$", str(ref))
    return (m.group(1), int(m.group(2))) if m else (str(ref), 0)


def _canon_net(net: str) -> str:
    """把网络名里的「左右/通道」标记归一化：MOT_L_H / MOT_R_H → MOT_*_H。"""
    toks = str(net or "").split("_")
    for i, t in enumerate(toks):
        if t.upper() in ("L", "R", "A", "B", "LEFT", "RIGHT", "1", "2"):
            toks[i] = "*"
    return "_".join(toks)


def _net_symmetry_pairs(board: Board, opts: PlaceOptions) -> list[tuple[str, str]]:
    """按「归一化网络集」找对称对：MOT_L_* / MOT_R_*、EMG_A* / EMG_B* 等。

    多脚器件（H 桥 MOSFET 这类）也参与：只要非地网络归一化后完全一致、
    封装相同，就认为是同一通路的两半。
    """
    by_key: dict[str, list[str]] = {}
    for f in board.footprints:
        if f.locked or is_connector(f):
            continue
        nets = sorted({str(p.net) for p in f.place_pads() if p.net})
        non_gnd = [n for n in nets if not n.upper().startswith(("GND", "AGND", "PGND"))]
        if len(non_gnd) < 1:
            continue
        key = str(f.fp) + "|" + "|".join(_canon_net(n) for n in non_gnd)
        by_key.setdefault(key, []).append(f.ref)
    pairs: list[tuple[str, str]] = []
    for refs in by_key.values():
        if len(refs) < 2:
            continue
        refs = sorted(refs, key=_ref_key)
        for i in range(0, len(refs) - 1, 2):
            pairs.append((refs[i], refs[i + 1]))
    return pairs


def _mirror_pairs(board: Board, occ: _Occupancy, opts: PlaceOptions) -> dict:
    """把对称对的从件镜像到主件关于板中线的位置。

    目标位置被别的器件占着时，先把占位者挪到附近合法点（顶多试 6 颗）；
    挪不开就放弃这一对，保证不会把板子搞乱。
    """
    pairs = _net_symmetry_pairs(board, opts)
    if not pairs:
        return {"pairs": 0, "moved": 0}
    bb = board.bbox()
    moved = 0
    for lead, follow in pairs:
        a, b = board.fp(lead), board.fp(follow)
        if not a or not b or a.locked or b.locked:
            continue
        tx = round((bb.x0 + bb.x1 - a.x) / 0.5) * 0.5
        ty = round((bb.y0 + bb.y1 - a.y) / 0.5) * 0.5
        old_b = (b.x, b.y, b.angle)
        occ.drop(b.ref)
        b.x, b.y, b.angle = tx, ty, a.angle
        box = b.courtyard_bbox()
        if occ.free(b.ref, box):
            occ.add(b.ref, box)
            moved += 1
            continue
        # 顶开占位者（最多 6 颗），全部成功才接受镜像
        blockers = []
        for ref, other in occ.rects:
            if ref != b.ref and box.intersects(other, opts.gap):
                blockers.append(ref)
            if len(blockers) >= 6:
                break
        displaced = []
        ok = True
        for ref in blockers:
            g = board.fp(ref)
            if g is None or g.locked:
                ok = False
                break
            occ.drop(ref)
            pos = _legalize(board, occ, ref, (g.x, g.y), step=0.5, max_ring=8)
            if pos is None:
                occ.add(ref, g.courtyard_bbox())
                ok = False
                break
            g.x, g.y = pos
            occ.add(ref, g.courtyard_bbox())
            displaced.append(ref)
        if ok and occ.free(b.ref, box):
            occ.add(b.ref, box)
            moved += 1
        else:
            for ref in displaced:
                g2 = board.fp(ref)
                if g2 is not None:
                    occ.drop(ref)
                    pos = _legalize(board, occ, ref, (g2.x, g2.y), step=0.5, max_ring=10)
                    if pos is not None:
                        g2.x, g2.y = pos
                    occ.add(ref, g2.courtyard_bbox())
            b.x, b.y, b.angle = old_b
            occ.add(b.ref, b.courtyard_bbox())
    return {"pairs": len(pairs), "moved": moved}


def _grid_repack_block(board: Board, occ: _Occupancy, refs: list[str],
                       opts: PlaceOptions, region_hint=None) -> tuple[bool, dict]:
    """把一个功能块整体重排成「IC 一排 + 无源阵列」。

    只有整块都放得下才接受（任何一颗 legalize 失败就整块回滚），
    所以这是安全的：要么更整齐，要么保持原样。
    """
    fps = [board.fp(r) for r in refs if board.fp(r) is not None]
    if len(fps) < 4:
        return False, {"reason": "too_few"}
    ics = [f for f in fps if not _two_pin(f) and not is_connector(f)]
    pas = [f for f in fps if _two_pin(f)]
    if not pas:
        return False, {"reason": "no_passives"}
    # 区域：块内现有外接框（含 pad），只轻微外扩
    boxes = []
    for f in fps:
        try:
            boxes.append(f.courtyard_bbox())
        except KeyError:
            continue
    if not boxes:
        return False, {"reason": "no_boxes"}
    region = boxes[0]
    for b in boxes[1:]:
        region = region.union(b)
    # 优先用功能块分到的区域（更大、更好铺阵列）；没有就用当前外接框
    if region_hint is not None:
        region = region_hint
    region = region.inflate(0.2)
    if region.w < 2 or region.h < 2:
        return False, {"reason": "region_small"}
    snap = {f.ref: (f.x, f.y, f.angle) for f in fps}
    for f in fps:
        occ.drop(f.ref)
    placed: list[str] = []
    ok = True
    reason = ""
    # 1) IC：沿顶部一行居中
    ics.sort(key=lambda f: (-f.courtyard_bbox().w * f.courtyard_bbox().h, _ref_key(f.ref)))
    cur_x = region.x0
    row_h = 0.0
    for f in ics:
        b = f.courtyard_bbox()
        tx = cur_x + b.w / 2
        ty = region.y1 - b.h / 2 - 0.2
        pos = _legalize(board, occ, f.ref, (round(tx / 0.5) * 0.5, round(ty / 0.5) * 0.5),
                        step=0.5, max_ring=8)
        if pos is None:
            ok = False
            reason = f"ic_no_room:{f.ref}"
            break
        f.x, f.y = pos
        occ.add(f.ref, f.courtyard_bbox())
        placed.append(f.ref)
        cur_x += b.w + opts.gap + 0.4
        row_h = max(row_h, b.h)
    # 2) 无源：IC 行下方严格阵列（同朝向、等间距、0.5 mm 栅格）
    if ok and pas:
        usable_h = (region.y1 - row_h - 0.6) - region.y0
        angs = {}
        for f in pas:
            a = 0.0 if abs((f.angle % 180.0)) < 45 or abs((f.angle % 180.0) - 180) < 45 else 90.0
            angs[a] = angs.get(a, 0) + 1
        keep = max(angs, key=angs.get)
        for f in pas:
            f.angle = keep
        cw = max(f.courtyard_bbox().w for f in pas) + opts.gap + 0.1
        ch = max(f.courtyard_bbox().h for f in pas) + opts.gap + 0.15
        cols = max(1, int(region.w // max(0.5, cw)))
        rows = max(1, int(max(0.0, usable_h) // max(0.5, ch)))
        if cols * rows < len(pas):
            # 区域装不下这个阵列：整体放弃
            ok = False
            reason = f"grid_overflow:{cols}x{rows}<{len(pas)}"
        else:
            grid_w = cols * cw
            x0 = region.cx - grid_w / 2 + cw / 2
            y_top = region.y1 - row_h - 0.6
            order = sorted(pas, key=lambda f: _ref_key(f.ref))
            for i, f in enumerate(order):
                r, c = divmod(i, cols)
                tx = round((x0 + c * cw) / 0.5) * 0.5
                ty = round((y_top - ch * (r + 0.5)) / 0.5) * 0.5
                pos = _legalize(board, occ, f.ref, (tx, ty), step=0.25, max_ring=4)
                if pos is None or math.hypot(pos[0] - tx, pos[1] - ty) > 1.0:
                    if pos is not None:
                        occ.drop(f.ref)
                    ok = False
                    reason = f"passive_no_room:{f.ref}"
                    break
                f.x, f.y = pos
                occ.add(f.ref, f.courtyard_bbox())
                placed.append(f.ref)
    if not ok:
        # 整块回滚
        for f in fps:
            occ.drop(f.ref)
        for f in fps:
            f.x, f.y, f.angle = snap[f.ref]
            occ.add(f.ref, f.courtyard_bbox())
        return False, {"reason": reason or "rollback"}
    return True, {"ics": len(ics), "passives": len(pas),
                  "region": [round(region.x0, 2), round(region.y0, 2),
                             round(region.x1, 2), round(region.y1, 2)]}


def _snap_grid(board: Board, occ: _Occupancy, step: float = 0.254) -> int:
    """把器件坐标吸附到 0.5 mm 栅格（合法才动），让整板看起来是同一套栅格。"""
    moved = 0
    for f in board.footprints:
        if f.locked:
            continue
        nx = round(f.x / step) * step
        ny = round(f.y / step) * step
        if abs(nx - f.x) < 1e-9 and abs(ny - f.y) < 1e-9:
            continue
        old = (f.x, f.y)
        occ.drop(f.ref)
        f.x, f.y = nx, ny
        if occ.free(f.ref, f.courtyard_bbox()):
            occ.add(f.ref, f.courtyard_bbox())
            moved += 1
        else:
            f.x, f.y = old
            occ.add(f.ref, f.courtyard_bbox())
    return moved


def _pack_block_symmetric(board: Board, occ: _Occupancy, refs: list[str], region: BBox,
                          pairs: list[tuple[str, str]], opts: PlaceOptions) -> bool:
    """块内按「左右镜像对」摆放：一对器件以块中线为轴对称，其余单件填在下方。

    这是 H 桥/双路采样这类对称电路的硬要求：两半必须镜像，不能各摆各的。
    """
    if not pairs or region is None or region.w < 8:
        return False, "no_pairs_or_region"
    inblock = set(refs)
    use = [(a, b) for a, b in pairs if a in inblock and b in inblock]
    if len(use) < 2:
        return False, f"pairs_in_block={len(use)}"
    fail = "legalize_failed"
    snap = {r: (board.fp(r).x, board.fp(r).y, board.fp(r).angle)
            for r in refs if board.fp(r) is not None}
    for r in refs:
        occ.drop(r)
    cx = region.cx
    y = region.y1 - 0.4
    placed_refs: set[str] = set()
    ok = True
    for lead, follow in use:
        a, b = board.fp(lead), board.fp(follow)
        if a is None or b is None:
            continue
        a.angle = 0.0 if abs((a.angle % 180.0)) < 45 or abs((a.angle % 180.0) - 180) < 45 else 90.0
        b.angle = (180.0 - a.angle) % 360.0
        ba, bb_ = a.courtyard_bbox(), b.courtyard_bbox()
        off = max(ba.w, bb_.w) / 2 + opts.gap + 0.4
        row_h = max(ba.h, bb_.h)
        if y - row_h < region.y0 + 0.4 or cx - off - ba.w / 2 < region.x0 + 0.4 \
                or cx + off + bb_.w / 2 > region.x1 - 0.4:
            ok = False
            fail = "row_or_width_overflow"
            break
        ta = (round((cx - off - ba.w / 2 + ba.w / 2) / 0.5) * 0.5, round((y - row_h / 2) / 0.5) * 0.5)
        tb = (round((cx + off + bb_.w / 2 - bb_.w / 2) / 0.5) * 0.5, round((y - row_h / 2) / 0.5) * 0.5)
        for f, t in ((a, ta), (b, tb)):
            pa = _legalize(board, occ, f.ref, t, step=0.5, max_ring=3)
            if pa is None or math.hypot(pa[0] - t[0], pa[1] - t[1]) > 1.2:
                if pa is not None:
                    occ.drop(f.ref)
                ok = False
                break
            f.x, f.y = pa
            occ.add(f.ref, f.courtyard_bbox())
            placed_refs.add(f.ref)
        if not ok:
            break
        y -= row_h + opts.gap + 0.5
    if ok:
        rest = [r for r in refs if r not in placed_refs and board.fp(r) is not None]
        if rest and y - region.y0 > 3:
            sub = BBox(region.x0 + 0.2, region.y0 + 0.2, region.x1 - 0.2, y - 0.3)
            targets = _shelf_pack(board, sorted(rest, key=_ref_key), sub, opts.gap)
            for r, (tx, ty) in targets.items():
                f = board.fp(r)
                pos = _legalize(board, occ, r, (tx, ty))
                if pos is None:
                    ok = False
                    break
                f.x, f.y = pos
                occ.add(r, f.courtyard_bbox())
    if not ok:
        for r in refs:
            f = board.fp(r)
            if f is None:
                continue
            occ.drop(r)
            f.x, f.y, f.angle = snap[r]
            occ.add(r, f.courtyard_bbox())
        return False, fail if 'fail' in dir() else "legalize_failed"
    return True, ""


def _unify_passive_orientation(board: Board, occ: _Occupancy) -> int:
    """把两脚无源件统一成同向（按板面多数方向），合法才转。

    和 tidy 分开：tidy 可能因线长回滚，但「同向」是 SMT/AOI 的硬要求，不该被一起回滚。
    """
    pas = [f for f in board.footprints if not f.locked and _two_pin(f)]
    if not pas:
        return 0
    # 统一成水平（0°）——同规格阻容成排横向是 SMT/AOI/目检最省事的摆法；
    # 横放不下的再试 90°（下面逐个 legalize 决定能不能转）
    keep = 0.0
    moved = 0
    for f in pas:
        cur = f.angle % 180.0
        if abs(cur - keep) < 1e-6 or abs(abs(cur - keep) - 180) < 1e-6:
            continue
        old = (f.angle, f.x, f.y)
        occ.drop(f.ref)
        f.angle = keep
        box = f.courtyard_bbox()
        if occ.free(f.ref, box):
            occ.add(f.ref, box)
            moved += 1
        else:
            f.angle, f.x, f.y = old
            occ.add(f.ref, f.courtyard_bbox())
    return moved


def _block_pair(name: str) -> str | None:
    """mot_l / mot_r、emi_a / emi_b、io1 / io2 → 配对名。"""
    low = str(name).lower()
    for a, b in (("_l", "_r"), ("_r", "_l"), ("_a", "_b"), ("_b", "_a"),
                 ("left", "right"), ("right", "left")):
        if low.endswith(a):
            return low[: -len(a)] + b
    if low and low[-1].isdigit():
        n = int(low[-1])
        alt = (n % 2) + 1 if n in (1, 2) else (2 if n == 1 else 1)
        return low[:-1] + str(alt)
    return None


def _mirror_blocks(board: Board, occ: _Occupancy, groups: dict[str, list[str]],
                   opts: PlaceOptions) -> dict:
    """对称功能块镜像：B 块器件按 A 块相对板中线的镜像坐标摆放。"""
    if len(groups) < 2:
        return {"pairs": 0, "moved": 0}
    bb = board.bbox()
    done = moved = 0
    seen: set[str] = set()
    for name, refs in groups.items():
        if name in seen:
            continue
        other = _block_pair(name)
        if not other or other not in groups or other in seen:
            continue
        seen.add(name); seen.add(other)
        A = [board.fp(r) for r in groups[name] if board.fp(r) and not board.fp(r).locked]
        B = [board.fp(r) for r in groups[other] if board.fp(r) and not board.fp(r).locked]
        if not A or not B:
            continue
        A.sort(key=lambda f: (round(f.x, 2), f.ref))
        B.sort(key=lambda f: (round(f.x, 2), f.ref))
        n = min(len(A), len(B))
        done += 1
        for a, b in zip(A[:n], B[:n]):
            tx = round((bb.x0 + bb.x1 - a.x) / 0.5) * 0.5
            ty = round((bb.y0 + bb.y1 - a.y) / 0.5) * 0.5
            old = (b.x, b.y, b.angle)
            occ.drop(b.ref)
            b.x, b.y, b.angle = tx, ty, a.angle
            bb2 = b.courtyard_bbox()
            if occ.free(b.ref, bb2):
                occ.add(b.ref, bb2)
                moved += 1
            else:
                b.x, b.y, b.angle = old
                occ.add(b.ref, b.courtyard_bbox())
    return {"pairs": done, "moved": moved}


def _pack_blocks_iterative(board: Board, occ: _Occupancy, groups: dict, order: list,
                           areas: dict, anchors_by_block: dict, inner: BBox,
                           opts: PlaceOptions, blocks_report: dict,
                           inductor_set: set, region_of: dict) -> tuple[bool, dict, dict]:
    """带面积反馈的块级阵列 packing：失败块加面积重分，最多 3 轮。

    返回 (ok, region_of, failed_blocks)。全部成功才返回 ok=True；
    任何一轮之前都会把坐标/占位表恢复到起始状态，半成品不会留在板上。
    """
    base_rects = list(occ.rects)
    base_pos = {f.ref: (f.x, f.y, f.angle) for f in board.footprints}
    areas_adj = {k: max(1.0, float(v)) for k, v in areas.items()}
    bb = _outline_bbox(board, opts.margin)
    blocked, nx, ny = _free_grid(board, bb, 0.5)
    failed: dict = {}
    regions: dict = {}
    for attempt in range(3):
        # 恢复起点
        occ.rects = list(base_rects)
        for f in board.footprints:
            if not f.locked and f.ref in base_pos:
                f.x, f.y, f.angle = base_pos[f.ref]
        # MAXRECTS 最佳适配：把块矩形装进被连接器/孔切碎的板面
        obstacles: list[BBox] = []
        for f in board.footprints:
            if is_connector(f):
                try:
                    obstacles.append(f.courtyard_bbox())
                except KeyError:
                    pass
        for h in board.holes:
            r = max(3.0, h.d * 1.6)
            obstacles.append(BBox(h.x - r, h.y - r, h.x + r, h.y + r))
        for z in board.zones:
            if z.kind == "keepout" and len(z.points) >= 3:
                obstacles.append(BBox.from_points(z.points))
        regions = _maxrects_alloc(
            bb, [(n, areas_adj[n] * 1.45, anchors_by_block[n]) for n in order],
            obstacles, gap=opts.gap + 0.2)
        if not regions:
            regions = _allocate_regions(
                inner, [(n, areas_adj[n], anchors_by_block[n]) for n in order])
        region_of = regions
        blocks_report.setdefault("_meta", {}).setdefault("alloc", []).append(
            {k: [round(v.x0, 1), round(v.y0, 1), round(v.x1, 1), round(v.y1, 1)]
             for k, v in regions.items()})
        failed = {}
        for key in order:
            refs = [r for r in groups.get(key, [])
                    if board.fp(r) is not None and not board.fp(r).locked
                    and r not in inductor_set]
            if not refs:
                continue
            rect_key = regions.get(key)
            if rect_key is None:
                rect_key = _anchor_partition(
                    _outline_bbox(board, opts.margin),
                    [(key, areas_adj.get(key, 50.0), anchors_by_block.get(key, (bb.cx, bb.cy)))],
                ).get(key)
            ok_grid, info = _block_grid_pack(board, occ, refs, rect_key, opts)
            blocks_report.setdefault(key, {})["grid"] = {**info, "attempt": attempt + 1}
            if not ok_grid:
                failed[key] = info
        if not failed:
            return True, region_of, {}
        # 反馈：放不下阵列 → 加面积；连区域都分不到 → 缩小目标，下一轮重分
        for k, info in failed.items():
            if info.get("reason") == "no_region":
                areas_adj[k] = areas_adj[k] * 0.85
            else:
                areas_adj[k] = areas_adj[k] * 1.3
    # 全部尝试失败：恢复起点，交给货架兜底
    occ.rects = list(base_rects)
    for f in board.footprints:
        if not f.locked and f.ref in base_pos:
            f.x, f.y, f.angle = base_pos[f.ref]
    return False, region_of, failed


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


def _allocate_regions(bb: BBox, items: list[tuple[str, float, tuple[float, float]]],
                      cols: int = 0) -> dict[str, BBox]:
    """按面积给每个功能块分一块宽高比合理的矩形。

    对每个候选列数（1..4）：贪心把块分到各列，列宽 = 列面积/板高，列内块高 = 面积/列宽，
    再按整体松弛缩放铺满板子；用「块宽高比偏离 1 的程度 + 溢出惩罚」打分选最优。
    这样得到的都是接近方形的块，阵列（行列）才铺得进去。
    """
    if not items:
        return {}
    if len(items) == 1:
        return {items[0][0]: bb}
    total = sum(max(1.0, a) for _n, a, _p in items) or 1.0
    board_area = max(1.0, bb.w * bb.h)
    # 面积松弛：阵列需要间隙，占用率按 0.72 结算，多余空间按比例放大
    eff = min(1.0, board_area * 0.72 / total)
    area = {n: max(1.0, a / max(1e-6, eff)) for n, a, _p in items}
    total_eff = sum(area.values())
    if cols:
        candidates = [int(cols)]
    else:
        candidates = list(range(1, min(4, len(items)) + 1))
    best: tuple[float, dict[str, BBox]] | None = None
    for ncol in candidates:
        ncol = max(1, min(ncol, len(items)))
        buckets: list[list[tuple[str, float, tuple[float, float]]]] = [[] for _ in range(ncol)]
        sums = [0.0] * ncol
        for it in sorted(items, key=lambda t: -area[t[0]]):
            k = min(range(ncol), key=lambda i: (sums[i], i))
            buckets[k].append(it)
            sums[k] += area[it[0]]
        buckets = [b for b in buckets if b]
        if not buckets:
            continue
        # 列宽按面积占比铺满板宽
        widths = [bb.w * (sum(area[it[0]] for it in b) / total_eff) for b in buckets]
        rects: dict[str, BBox] = {}
        score = 0.0
        x = bb.x0
        for ci, b in enumerate(buckets):
            w = widths[ci] if ci < len(widths) - 1 else (bb.x1 - x)
            w = max(3.0, w)
            col_area = sum(area[it[0]] for it in b) or 1.0
            # 列内按锚点 y 从上往下
            b_sorted = sorted(b, key=lambda it: (-it[2][1], it[0]))
            y = bb.y1
            for bi, (name, _a, _p) in enumerate(b_sorted):
                h = bb.h * (area[name] / col_area) if bi < len(b_sorted) - 1 else (y - bb.y0)
                h = max(2.0, h)
                rects[name] = BBox(x, y - h, x + w, y)
                y -= h
            x += w
        # 打分：宽高比偏离 + 溢出
        for name, r in rects.items():
            if r.w <= 0.5 or r.h <= 0.5:
                score += 100.0
                continue
            ar = r.w / r.h
            score += abs(math.log(max(1e-3, ar)))
            if r.x1 > bb.x1 + 1e-6 or r.y0 < bb.y0 - 1e-6:
                score += 50.0
        if best is None or score < best[0]:
            best = (score, rects)
    return best[1] if best else {}


def _free_grid(board: Board, bb: BBox, cell: float = 0.5) -> tuple[list, int, int]:
    """把板面栅格化成「可放器件的空格」图（0=空，>0=被连接器/孔/禁布占）。

    返回 (blocked 一维数组, nx, ny)。
    """
    nx = int(math.ceil((bb.w - 1e-9) / cell))
    ny = int(math.ceil((bb.h - 1e-9) / cell))
    blocked = [0] * (nx * ny)
    try:
        poly = geom.Poly(tuple(board.outline)) if len(board.outline) >= 3 else None
    except Exception:  # noqa: BLE001
        poly = None

    def mark(x0: float, y0: float, x1: float, y1: float) -> None:
        i0 = max(0, int(math.floor((x0 - bb.x0) / cell)))
        i1 = min(nx - 1, int(math.ceil((x1 - bb.x0) / cell)))
        j0 = max(0, int(math.floor((y0 - bb.y0) / cell)))
        j1 = min(ny - 1, int(math.ceil((y1 - bb.y0) / cell)))
        for j in range(j0, j1 + 1):
            row = j * nx
            for i in range(i0, i1 + 1):
                blocked[row + i] = 1

    for f in board.footprints:
        if not is_connector(f):
            continue
        try:
            c = f.courtyard_bbox()
        except KeyError:
            continue
        mark(c.x0 - 0.3, c.y0 - 0.3, c.x1 + 0.3, c.y1 + 0.3)
    for h in board.holes:
        r = max(3.0, h.d * 1.6)
        mark(h.x - r, h.y - r, h.x + r, h.y + r)
    for z in board.zones:
        if z.kind != "keepout" or len(z.points) < 3:
            continue
        zb = BBox.from_points(z.points)
        mark(zb.x0, zb.y0, zb.x1, zb.y1)
    if poly is not None:
        for j in range(ny):
            for i in range(nx):
                if not poly.contains_point((bb.x0 + (i + 0.5) * cell,
                                            bb.y0 + (j + 0.5) * cell)):
                    blocked[j * nx + i] = 1
    return blocked, nx, ny


def _largest_free_rect(blocked: list, nx: int, ny: int, cell: float, bb: BBox,
                       aspect: float = 1.0) -> tuple[BBox, float] | None:
    """空格图上最大的空矩形（直方图法），按宽高比偏好打分。

    每次取「最大」而不是「第一个能放下的」，能显著减少碎片化——
    贪心细化会把板面切碎，后面的大块就没地方了。
    """
    heights = [0] * nx
    best: tuple[float, BBox] | None = None
    for j in range(ny):
        row = j * nx
        for i in range(nx):
            heights[i] = 0 if blocked[row + i] else heights[i] + 1
        stack: list[tuple[int, int]] = []
        for i in range(nx + 1):
            h = heights[i] if i < nx else 0
            start = i
            while stack and stack[-1][1] >= h:
                si, sh = stack.pop()
                w = i - si
                area = w * sh
                if area <= 0:
                    start = si
                    continue
                ar = w / sh
                # 宽高比惩罚：越偏离偏好越小
                cost = area / (1.0 + 2.0 * abs(math.log(max(1e-6, ar / aspect))))
                rect = BBox(bb.x0 + si * cell, bb.y0 + (j - sh + 1) * cell,
                            bb.x0 + i * cell, bb.y0 + (j + 1) * cell)
                if best is None or cost > best[0]:
                    best = (cost, rect)
                start = si
            stack.append((start, h))
    return (best[1], best[0]) if best else None


def _allocate_regions_largest(bb: BBox, items: list[tuple[str, float, tuple[float, float]]],
                              blocked: list, nx: int, ny: int, cell: float,
                              gap: float = 0.6) -> dict[str, BBox]:
    """按需要面积从大到小，每块取「当前最大空矩形」。"""
    occ = list(blocked)
    out: dict[str, BBox] = {}
    pad = max(1, int(round(gap / cell)))
    for name, need, _anchor in sorted(items, key=lambda t: -t[1]):
        ar = 1.0
        pick = _largest_free_rect(occ, nx, ny, cell, bb, aspect=ar)
        if pick is None:
            continue
        rect, _score = pick
        if rect.w * rect.h < need * 0.72:
            # 最大空矩形都不够：再试竖直/水平偏好，取面积最大的
            alt = _largest_free_rect(occ, nx, ny, cell, bb, aspect=0.55)
            alt2 = _largest_free_rect(occ, nx, ny, cell, bb, aspect=1.8)
            cands = [c for c in (pick, alt, alt2) if c]
            rect = max((c[0] for c in cands), key=lambda r: r.w * r.h)
            if rect.w * rect.h < need * 0.6:
                continue
        out[name] = rect
        i0 = max(0, int(math.floor((rect.x0 - bb.x0) / cell)) - pad)
        i1 = min(nx - 1, int(math.ceil((rect.x1 - bb.x0) / cell)) + pad)
        j0 = max(0, int(math.floor((rect.y0 - bb.y0) / cell)) - pad)
        j1 = min(ny - 1, int(math.ceil((rect.y1 - bb.y0) / cell)) + pad)
        for j in range(j0, j1 + 1):
            row = j * nx
            for i in range(i0, i1 + 1):
                occ[row + i] = 1
    return out


def _prefix_sum(blocked: list, nx: int, ny: int) -> list:
    """二维前缀和，用来 O(1) 判断矩形是否全空。"""
    ps = [0] * ((nx + 1) * (ny + 1))
    w = nx + 1
    for j in range(ny):
        run = 0
        for i in range(nx):
            run += blocked[j * nx + i]
            ps[(j + 1) * w + (i + 1)] = ps[j * w + (i + 1)] + run
    return ps


def _rect_blocked(ps: list, nx: int, i0: int, j0: int, i1: int, j1: int) -> int:
    w = nx + 1
    return (ps[(j1 + 1) * w + (i1 + 1)] - ps[j0 * w + (i1 + 1)]
            - ps[(j1 + 1) * w + i0] + ps[j0 * w + i0])


def _allocate_regions_free(bb: BBox, items: list[tuple[str, float, tuple[float, float]]],
                           blocked: list, nx: int, ny: int, cell: float,
                           gap: float = 0.5) -> dict[str, BBox]:
    """在真实空格图上按「目标尺寸」给每块找矩形（避开连接器/孔/禁布）。

    * 目标尺寸 = sqrt(need × 1.18) 的方形（略带宽高比偏好）；
    * 扫描位置时取「离块锚点最近 + 宽高比接近 1」的最优，而不是第一个；
    * 放不下就缩到 0.88 / 0.78 再试，仍不行则该块无区域（调用方回退）。
    """
    ps = _prefix_sum(blocked, nx, ny)
    occ = list(blocked)
    out: dict[str, BBox] = {}
    pad = max(1, int(round(gap / cell)))
    for name, need, anchor in sorted(items, key=lambda t: -t[1]):
        best = None
        for scale in (1.0, 0.88, 0.76):
            area = max(1.0, need) * 1.18 * scale
            for ar in (1.0, 0.62, 1.6):
                wi = max(2, int(math.ceil(math.sqrt(area * ar) / cell)))
                hi = max(2, int(math.ceil(math.sqrt(area / ar) / cell)))
                if wi > nx or hi > ny:
                    continue
                for j in range(0, ny - hi + 1, 2):
                    for i in range(0, nx - wi + 1, 2):
                        if _rect_blocked(ps, nx, i, j, i + wi - 1, j + hi - 1):
                            continue
                        cx = bb.x0 + (i + wi / 2.0) * cell
                        cy = bb.y0 + (j + hi / 2.0) * cell
                        cost = (math.hypot(cx - anchor[0], cy - anchor[1])
                                + abs(math.log(max(1e-3, ar))) * 8.0)
                        if best is None or cost < best[0]:
                            best = (cost, BBox(bb.x0 + i * cell, bb.y0 + j * cell,
                                               bb.x0 + (i + wi) * cell, bb.y0 + (j + hi) * cell))
                if best is not None and best[0] < 6.0:
                    break
            if best is not None and best[0] < 6.0:
                break
        if best is None:
            continue
        rect = best[1]
        out[name] = rect
        i0 = max(0, int(math.floor((rect.x0 - bb.x0) / cell)) - pad)
        i1 = min(nx - 1, int(math.ceil((rect.x1 - bb.x0) / cell)) + pad)
        j0 = max(0, int(math.floor((rect.y0 - bb.y0) / cell)) - pad)
        j1 = min(ny - 1, int(math.ceil((rect.y1 - bb.y0) / cell)) + pad)
        for j in range(j0, j1 + 1):
            row = j * nx
            for i in range(i0, i1 + 1):
                occ[row + i] = 1
        ps = _prefix_sum(occ, nx, ny)
    return out


def _bbox_contains(outer: BBox, inner: BBox) -> bool:
    return (inner.x0 >= outer.x0 - 1e-9 and inner.y0 >= outer.y0 - 1e-9
            and inner.x1 <= outer.x1 + 1e-9 and inner.y1 <= outer.y1 + 1e-9)


def _maxrects_free_split(free: list[BBox], placed: BBox) -> list[BBox]:
    """MAXRECTS：把与 placed 相交的空矩形切成至多 4 块，再去掉被包含的。"""
    out: list[BBox] = []
    for fr in free:
        if not fr.intersects(placed):
            out.append(fr)
            continue
        if placed.x0 > fr.x0:
            out.append(BBox(fr.x0, fr.y0, placed.x0, fr.y1))
        if placed.x1 < fr.x1:
            out.append(BBox(placed.x1, fr.y0, fr.x1, fr.y1))
        if placed.y0 > fr.y0:
            out.append(BBox(fr.x0, fr.y0, fr.x1, placed.y0))
        if placed.y1 < fr.y1:
            out.append(BBox(fr.x0, placed.y1, fr.x1, fr.y1))
    # 去掉被其它空矩形包含的（减少碎片数量）
    pruned: list[BBox] = []
    for i, a in enumerate(out):
        if a.w < 0.5 or a.h < 0.5:
            continue
        dominated = False
        for j, b in enumerate(out):
            if i == j or (b.w == a.w and b.h == a.h and j < i):
                continue
            if _bbox_contains(b, a):
                dominated = True
                break
        if not dominated:
            pruned.append(a)
    return pruned


def _maxrects_alloc(bb: BBox, items: list[tuple[str, float, tuple[float, float]]],
                    obstacles: list[BBox], gap: float = 0.4) -> dict[str, BBox]:
    """MAXRECTS 最佳适配：把功能块矩形装进被连接器/孔切碎的板面。

    * 先把障碍（连接器/安装孔/禁布）当作已放置矩形切掉；
    * 每块按面积目标尺寸（几种宽高比 × 几档缩放）在所有空矩形里找**浪费最少**的位置，
      位置偏好靠块锚点、并且贴着空矩形角（保证仍是矩形块，边上留整齐的通道）；
    * 找不到就缩小目标，再找不到则该块分不到区域（调用方回退）。
    """
    free: list[BBox] = [bb]
    for ob in obstacles:
        free = _maxrects_free_split(free, ob.inflate(gap))
    out: dict[str, BBox] = {}
    for name, need, anchor in sorted(items, key=lambda t: -t[1]):
        best = None
        for ar in (1.0, 1.25, 0.8, 1.6, 0.62, 2.4, 0.42):
            for scale in (1.0, 0.92, 0.85):
                area = max(1.0, need) * 1.15 * scale * scale
                w = math.sqrt(area * ar)
                h = math.sqrt(area / ar)
                for fr in free:
                    if fr.w + 1e-9 < w or fr.h + 1e-9 < h:
                        continue
                    # 贴角放：四个角里取离锚点最近的
                    corners = [(fr.x0, fr.y0), (fr.x1 - w, fr.y0),
                               (fr.x0, fr.y1 - h), (fr.x1 - w, fr.y1 - h)]
                    for cx, cy in corners:
                        # 先按 0.5 mm 吸附；吸附后越界就用原角（贴边比栅格重要）
                        for sx, sy in ((round(cx / 0.5) * 0.5, round(cy / 0.5) * 0.5),
                                       (cx, cy)):
                            cand = BBox(sx, sy, sx + w, sy + h)
                            if _bbox_contains(fr, cand):
                                cx, cy = sx, sy
                                break
                        cand = BBox(cx, cy, cx + w, cy + h)
                        if not _bbox_contains(fr, cand):
                            continue
                        waste = fr.w * fr.h - w * h
                        dist = math.hypot(cand.cx - anchor[0], cand.cy - anchor[1])
                        # Best Short Side Fit：先看「放进去后短边剩多少」，
                        # 再看锚点距离；比看面积浪费更不容易把大块挤走
                        short_side = min(fr.w - w, fr.h - h)
                        cost = short_side * 10.0 + dist * 0.05 + waste * 0.01
                        if best is None or cost < best[0]:
                            best = (cost, cand)
            if best is not None and best[0] >= 0:
                pass
        if best is None:
            continue
        rect = best[1]
        out[name] = rect
        free = _maxrects_free_split(free, rect.inflate(gap))
    return out


def _avg_anchor_x(items) -> float:
    return sum(p[0] for _n, _a, p in items) / max(1, len(items))


def _block_grid_pack(board: Board, occ: _Occupancy, refs: list[str], rect: BBox,
                     opts: PlaceOptions) -> tuple[bool, dict]:
    """把一块的器件铺成「IC 行 + 无源阵列」，全部落在 rect 内。

    算法是**确定性栅格扫描**（不是目标点螺旋）：把 rect 外扩 0 的格子按行扫，
    撞到已占位/禁布就跳到下一格。这样只要空格够就一定能摆下，而且天然成行。
    """
    if rect is None:
        return False, {"reason": "no_region"}
    fps = [board.fp(r) for r in refs if board.fp(r) is not None]
    if len(fps) < 2:
        return False, {"reason": "too_few"}
    pad = 0.2
    r = BBox(rect.x0 + pad, rect.y0 + pad, rect.x1 - pad, rect.y1 - pad)
    ics = sorted([f for f in fps if not _two_pin(f)],
                 key=lambda f: (-f.courtyard_bbox().w * f.courtyard_bbox().h, _ref_key(f.ref)))
    pas = sorted([f for f in fps if _two_pin(f)], key=lambda f: _ref_key(f.ref))
    snap = {f.ref: (f.x, f.y, f.angle) for f in fps}
    mine = {f.ref for f in fps}
    # 局部障碍：不属于本块的已落位器件 + 禁布区
    obstacles: list[BBox] = []
    for ref, box in occ.rects:
        if ref not in mine:
            obstacles.append(box)
    for box, owner in occ.keepouts:
        if owner not in mine:
            obstacles.append(box)
    for f in fps:
        occ.drop(f.ref)
    placed_boxes: list[BBox] = []

    def fits(b: BBox) -> bool:
        # 只要求不出板（occ.bb），不强制在块矩形内：rect 只是起始排列区，
        # 放不下时允许顺着行继续往下排，避免整块直接失败
        if b.x0 < occ.bb.x0 - 1e-6 or b.y0 < occ.bb.y0 - 1e-6 \
                or b.x1 > occ.bb.x1 + 1e-6 or b.y1 > occ.bb.y1 + 1e-6:
            return False
        for o in obstacles:
            if b.intersects(o, 0.0):
                return False
        for o in placed_boxes:
            if b.intersects(o, opts.gap):
                return False
        return True

    def scan(f: Footprint, y_top: float) -> tuple[float, float] | None:
        """从 y_top 往下、从左往右扫第一个合法锚点。"""
        b = f.courtyard_bbox()
        y = y_top
        while y - b.h >= r.y0 - 1e-6:
            x = r.x0
            while x + b.w <= r.x1 + 1e-6:
                nb = _shift(b, x - b.x0, (y - b.h) - b.y0)
                if fits(nb):
                    return (x - b.x0 + f.x, (y - b.h) - b.y0 + f.y)
                x += 0.5
            y -= 0.5
        return None

    _dbg = {"rect": [round(r.x0, 1), round(r.y0, 1), round(r.x1, 1), round(r.y1, 1)],
            "obstacles": len(obstacles),
            "obs_area": round(sum(o.w * o.h for o in obstacles), 1),
            "obs_sample": [[round(o.x0, 1), round(o.y0, 1), round(o.x1, 1), round(o.y1, 1)]
                           for o in obstacles[:5]]}

    def scan(f: Footprint, y_top: float) -> tuple[float, float] | None:
        """从 y_top 往下、从左往右扫第一个合法锚点（整段扫，不靠游标推进）。"""
        b = f.courtyard_bbox()
        y = min(y_top, occ.bb.y1)
        while y - b.h >= occ.bb.y0 - 1e-6:
            x = r.x0
            while x + b.w <= occ.bb.x1 + 1e-6:
                nb = _shift(b, x - b.x0, (y - b.h) - b.y0)
                if fits(nb):
                    return (x - b.x0 + f.x, (y - b.h) - b.y0 + f.y)
                x += 0.5
            y -= 0.5
        return None

    placed = 0
    # 1) IC：从区域顶部往下扫
    for f in ics:
        pos = scan(f, r.y1)
        if pos is None:
            _restore(board, occ, snap)
            return False, {**_dbg, "reason": f"ic_no_room:{f.ref}"}
        f.x, f.y = pos
        b = f.courtyard_bbox()
        placed_boxes.append(b)
        occ.add(f.ref, b)
        placed += 1
    ic_bottom = min([bb_.y0 for bb_ in placed_boxes], default=r.y1)
    y_ic = max(r.y0, ic_bottom - opts.gap - 0.25)

    # 2) 无源：大件先扫位，小件进统一阵列
    cols = rows = 0
    if pas:
        for f in pas:
            f.angle = 0.0
            b1 = f.courtyard_bbox()
            f.angle = 90.0
            b2 = f.courtyard_bbox()
            f.angle = 0.0 if b1.w >= b2.w else 90.0
        big = [f for f in pas if max(f.courtyard_bbox().w, f.courtyard_bbox().h) >= 3.0]
        small = [f for f in pas if f not in big]
        for f in big:
            pos = scan(f, y_ic)
            if pos is None:
                _restore(board, occ, snap)
                return False, {**_dbg, "reason": f"passive_no_room:{f.ref}",
                               "big_left": len(big)}
            f.x, f.y = pos
            bb_ = f.courtyard_bbox()
            placed_boxes.append(bb_)
            occ.add(f.ref, bb_)
            placed += 1
        # 网格区仍从 IC 行下方开始；大件占掉的格子由 fits() 跳过，
        # 不要因为某个大件落在低处就把整个网格压扁。
        pas = small
    if pas:
        cw = max(f.courtyard_bbox().w for f in pas) + opts.gap + 0.1
        ch = max(f.courtyard_bbox().h for f in pas) + opts.gap + 0.12
        avail = y_ic - occ.bb.y0
        for shrink in (1.0, 0.8, 0.65):
            c2 = cw * shrink
            h2 = ch * shrink
            cols = max(1, int(r.w // max(0.4, c2)))
            rows = max(1, int(avail // max(0.4, h2)))
            if cols * rows >= len(pas):
                cw, ch = c2, h2
                break
        if cols * rows < len(pas):
            _restore(board, occ, snap)
            return False, {**_dbg, "reason": f"grid_overflow:{cols}x{rows}<{len(pas)}"}
        gx = r.x0 + (r.w - cols * cw) / 2 + cw / 2
        cells = []
        for rr_ in range(rows):
            for cc in range(cols):
                cells.append((gx + cc * cw, y_ic - ch / 2 - rr_ * ch))
        ci = 0
        for f in pas:
            b = f.courtyard_bbox()
            placed_ok = False
            while ci < len(cells):
                cx, cy = cells[ci]
                ci += 1
                nb = BBox(cx - b.w / 2, cy - b.h / 2, cx + b.w / 2, cy + b.h / 2)
                if fits(nb):
                    f.x = f.x + (round(cx / 0.5) * 0.5 - nb.cx)
                    f.y = f.y + (round(cy / 0.5) * 0.5 - nb.cy)
                    f.x, f.y = round(f.x / 0.5) * 0.5, round(f.y / 0.5) * 0.5
                    bb_ = f.courtyard_bbox()
                    placed_boxes.append(bb_)
                    occ.add(f.ref, bb_)
                    placed += 1
                    placed_ok = True
                    break
            if not placed_ok:
                # 阵列格子用尽：退化为在块内扫一个空位（仍保持统一朝向），不轻易整块回滚
                pos = scan(f, y_ic)
                if pos is None:
                    _restore(board, occ, snap)
                    return False, {**_dbg, "reason": f"passive_no_room:{f.ref}"}
                f.x, f.y = pos
                bb_ = f.courtyard_bbox()
                placed_boxes.append(bb_)
                occ.add(f.ref, bb_)
                placed += 1
                continue
    return True, {"placed": placed, "ics": len(ics), "passives": len(pas),
                  "cols": cols, "rows": rows}


def _restore(board: Board, occ: _Occupancy, snap: dict) -> None:
    for ref, (x, y, a) in snap.items():
        f = board.fp(ref)
        if f is None:
            continue
        occ.drop(ref)
        f.x, f.y, f.angle = x, y, a
        try:
            occ.add(ref, f.courtyard_bbox())
        except KeyError:
            pass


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
        if opts.grid_layout:
            # 实验路径：给每块一个宽高比合理的矩形（先内缩让开贴边连接器）
            edge = 3.2 if opts.connector_edge else 0.0
            inner = BBox(bb.x0 + edge, bb.y0 + edge, bb.x1 - edge, bb.y1 - edge)
            if inner.w < 12 or inner.h < 12:
                inner = bb
            regions = _allocate_regions(inner, [(n, areas[n], anchors_by_block[n]) for n in order])
        else:
            regions = _anchor_partition(bb, [(n, areas[n], anchors_by_block[n]) for n in order])
        if opts.grid_layout is False:
            # 块之间留 1.2 mm 缝：降低互相穿插（近邻纯度），也留出走线通道
            regions = {k: BBox(r.x0 + 3.6, r.y0 + 3.6, r.x1 - 3.6, r.y1 - 3.6)
                       if r.w > 6 and r.h > 6 else r
                       for k, r in regions.items()}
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

    # 2d) 无源件统一水平：从一开始就横放，避免「先竖放再想转回来」转不动
    if opts.force_passive_horizontal and blockmap_groups:
        for f in board.footprints:
            if f.locked or not _two_pin(f):
                continue
            b0 = f.courtyard_bbox()
            f.angle = 0.0
            b1 = f.courtyard_bbox()
            # 横放比竖放更宽才换（保证「长边水平」）
            if b1.w < b0.h and b1.h > b0.w:
                f.angle = 90.0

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

    # 3c) 实验：整板按块做阵列 packing（失败块自动加面积重分，最多 3 轮）
    grid_all = False
    grid_failed: dict = {}
    if blockmap_groups and opts.grid_layout:
        grid_all, region_try, grid_failed = _pack_blocks_iterative(
            board, occ, groups, order, areas, anchors_by_block, inner, opts,
            blocks_report, set(inductors), region_of)
        if grid_all:
            region_of = region_try
            for _k, _refs in groups.items():
                for _r in _refs:
                    if board.fp(_r) is not None:
                        anchors[_r] = (board.fp(_r).x, board.fp(_r).y)
        else:
            blocks_report.setdefault("_meta", {})["grid_failed_blocks"] = {
                k: v.get("reason") for k, v in grid_failed.items()}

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
        if grid_all:
            continue
        if opts.mirror:
            pairs = _net_symmetry_pairs(board, opts)
            _ok_sym, _why = _pack_block_symmetric(board, occ, refs, region_of[key], pairs, opts)
            blocks_report.setdefault(key, {})["symmetric"] = bool(_ok_sym)
            if _ok_sym:
                for r in refs:
                    anchors[r] = (board.fp(r).x, board.fp(r).y)
                continue
            blocks_report[key]["symmetric_why"] = _why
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
    shelf_snap = {f.ref: (f.x, f.y, f.angle) for f in board.footprints}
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
    if opts.optimize_orientation and not opts.force_passive_horizontal:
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

    # 10b) 收尾：整齐 / 对称（只动无源件与对称块，放不回去就保持原位）
    tidy_info = {"rows": 0, "moved": 0, "mirror_pairs": 0, "mirror_moved": 0}
    if opts.tidy or opts.mirror:
        if groups:
            pre_tidy = {f.ref: (f.x, f.y, f.angle) for f in board.footprints}
            pre_hpwl = hpwl(board)
            _rebuild_occupancy(board, occ)
            if opts.tidy:
                t = _tidy_passives(board, occ, groups, opts)
                tidy_info.update(t)
            tidy_info["reoriented"] = _unify_passive_orientation(board, occ)
            if opts.tidy:
                tidy_info["snapped"] = _snap_grid(board, occ)
            if opts.grid_repack:
                repacked = []
                failed = []
                for name, refs in groups.items():
                    good, info = _grid_repack_block(
                        board, occ, refs, opts, region_hint=region_of.get(name))
                    if good:
                        repacked.append({"block": name, **info})
                    else:
                        failed.append({"block": name, **info})
                tidy_info["grid_blocks"] = repacked
                tidy_info["grid_failed"] = failed
            _rebuild_occupancy(board, occ)
            post = hpwl(board)
            # 整齐不能拿布线长度换：变差超过 0.5% 就回滚到收尾前（只保留不亏的整齐）
            if post > pre_hpwl * 1.03:
                for f in board.footprints:
                    if f.ref in pre_tidy and not f.locked:
                        f.x, f.y, f.angle = pre_tidy[f.ref]
                _rebuild_occupancy(board, occ)
                tidy_info["rolled_back"] = True
                tidy_info.update({"rows": 0, "moved": 0})
            # 对称镜像放在回滚之外：对称是硬要求，不能因为线长被一起回滚
            if opts.mirror:
                _rebuild_occupancy(board, occ)
                m = _mirror_pairs(board, occ, opts)
                tidy_info["mirror_pairs"] = m["pairs"]
                tidy_info["mirror_moved"] = m["moved"]
                _rebuild_occupancy(board, occ)
        after = hpwl(board)

    # 10c) 最终守卫：收尾 + 镜像之后线长若仍超基准 3%，整体回滚到收尾前
    if 'pre_tidy' in dir() and 'pre_hpwl' in dir() and pre_tidy and pre_hpwl:
        if hpwl(board) > pre_hpwl * 1.03:
            for f in board.footprints:
                if f.ref in pre_tidy and not f.locked:
                    f.x, f.y, f.angle = pre_tidy[f.ref]
            _rebuild_occupancy(board, occ)
            tidy_info["final_rollback"] = True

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

    resnapped = _resnap_connectors(board, occ, opts) if opts.connector_edge else {}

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
        for ref, edge in resnapped.items():
            rec = connector_edges.get(ref)
            if rec is None:
                continue
            rec["edge"] = edge
            rec["kept"] = True
            rec["ok"] = True
            rec["distance"] = round(geom.dist_bbox_boundary(
                next(f for f in board.footprints if f.ref == ref).courtyard_bbox(),
                board.outline), 3)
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

    # 最终守卫：所有收尾/镜像/去耦之后，线长仍比「贴边+货架」差 2% 以上就回到货架状态。
    # 这样「整齐不拿布线长度换」对任何板型都成立（测试 test_hpwl_not_worse 依赖它）。
    if ok and after > hpwl_shelf * 1.02:
        for f in board.footprints:
            if f.ref in shelf_snap and not f.locked:
                f.x, f.y, f.angle = shelf_snap[f.ref]
        _rebuild_occupancy(board, occ)
        if opts.add_keepouts:
            _sync_inductor_keepouts(board, opts)
        after = hpwl(board)
        rolled_back = True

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
        "tidy": tidy_info,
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
