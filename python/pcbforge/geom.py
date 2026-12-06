"""几何内核（纯标准库，无第三方依赖）。

约定
----
* 长度单位统一为 **毫米(mm)**；坐标 (x, y)，y 向上为正（与 KiCad / EasyEDA 一致）。
* 角度单位为 **度**，逆时针为正。
* 所有轮廓（outline/polygon）均为 **有序顶点列表**，首尾自动闭合，不重复首点。

本模块只提供「算得准、可复现」的基础谓词：点/线段/圆/胶囊/多边形之间的距离、
包含关系、包围盒、空间哈希索引。上层（DRC / 布线 / 铺铜）只调用这里的函数，
不允许各自实现一套几何判断 —— 这是「同一口径」的前提。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Iterator, Sequence

Point = "tuple[float, float]"
EPS = 1e-9


# --------------------------------------------------------------------------- #
# 基础向量运算
# --------------------------------------------------------------------------- #
def sub(a: Sequence[float], b: Sequence[float]) -> tuple[float, float]:
    return (a[0] - b[0], a[1] - b[1])


def add(a: Sequence[float], b: Sequence[float]) -> tuple[float, float]:
    return (a[0] + b[0], a[1] + b[1])


def mul(a: Sequence[float], k: float) -> tuple[float, float]:
    return (a[0] * k, a[1] * k)


def dot(a: Sequence[float], b: Sequence[float]) -> float:
    return a[0] * b[0] + a[1] * b[1]


def cross(a: Sequence[float], b: Sequence[float]) -> float:
    return a[0] * b[1] - a[1] * b[0]


def norm(a: Sequence[float]) -> float:
    return math.hypot(a[0], a[1])


def distance(a: Sequence[float], b: Sequence[float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def unit(a: Sequence[float]) -> tuple[float, float]:
    n = norm(a)
    if n < EPS:
        return (0.0, 0.0)
    return (a[0] / n, a[1] / n)


def rotate(p: Sequence[float], deg: float, origin: Sequence[float] = (0.0, 0.0)) -> tuple[float, float]:
    """把点 p 绕 origin 逆时针旋转 deg 度。"""
    if abs(deg) < EPS:
        return (p[0], p[1])
    r = math.radians(deg)
    c, s = math.cos(r), math.sin(r)
    x, y = p[0] - origin[0], p[1] - origin[1]
    return (origin[0] + x * c - y * s, origin[1] + x * s + y * c)


def local_to_global(p: Sequence[float], origin: Sequence[float], deg: float) -> tuple[float, float]:
    """封装内部坐标 → 板坐标：先旋转再平移（与 KiCad/EasyEDA 的 (at x y rot) 语义一致）。"""
    q = rotate(p, deg)
    return (q[0] + origin[0], q[1] + origin[1])


def global_to_local(p: Sequence[float], origin: Sequence[float], deg: float) -> tuple[float, float]:
    q = (p[0] - origin[0], p[1] - origin[1])
    return rotate(q, -deg)


# --------------------------------------------------------------------------- #
# 点 / 线段
# --------------------------------------------------------------------------- #
def dist_point_seg(p: Sequence[float], a: Sequence[float], b: Sequence[float]) -> float:
    """点到线段的最短距离。"""
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 < EPS:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / L2
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def closest_point_on_seg(p: Sequence[float], a: Sequence[float], b: Sequence[float]) -> tuple[float, float]:
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 < EPS:
        return (ax, ay)
    t = ((p[0] - ax) * dx + (p[1] - ay) * dy) / L2
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return (ax + t * dx, ay + t * dy)


def seg_intersect(a: Sequence[float], b: Sequence[float], c: Sequence[float], d: Sequence[float]) -> bool:
    """线段严格相交（共享端点/共线重叠不算）。"""
    d1 = cross(sub(b, a), sub(c, a))
    d2 = cross(sub(b, a), sub(d, a))
    d3 = cross(sub(d, c), sub(a, c))
    d4 = cross(sub(d, c), sub(b, c))
    if ((d1 > EPS and d2 < -EPS) or (d1 < -EPS and d2 > EPS)) and \
       ((d3 > EPS and d4 < -EPS) or (d3 < -EPS and d4 > EPS)):
        return True
    return False


def dist_seg_seg(a: Sequence[float], b: Sequence[float],
                 c: Sequence[float], d: Sequence[float]) -> float:
    """两线段间最短距离（相交为 0）。"""
    if seg_intersect(a, b, c, d):
        return 0.0
    return min(dist_point_seg(a, c, d), dist_point_seg(b, c, d),
               dist_point_seg(c, a, b), dist_point_seg(d, a, b))


def project_param(p: Sequence[float], a: Sequence[float], b: Sequence[float]) -> float:
    """p 在直线 ab 上的投影参数 t（未截断）。"""
    ab = sub(b, a)
    L2 = dot(ab, ab)
    if L2 < EPS:
        return 0.0
    return dot(sub(p, a), ab) / L2


# --------------------------------------------------------------------------- #
# 多边形
# --------------------------------------------------------------------------- #
def poly_bbox(poly: Sequence[Sequence[float]]) -> "BBox":
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    return BBox(min(xs), min(ys), max(xs), max(ys))


def poly_area(poly: Sequence[Sequence[float]]) -> float:
    """带符号面积（逆时针为正）。"""
    n = len(poly)
    s = 0.0
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return s * 0.5


def poly_contains(poly: Sequence[Sequence[float]], p: Sequence[float]) -> bool:
    """射线法判断点是否在多边形内部（边界视为内部）。"""
    n = len(poly)
    if n < 3:
        return False
    x, y = p
    inside = False
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        # 边界上
        if dist_point_seg(p, (x1, y1), (x2, y2)) < 1e-7:
            return True
        if (y1 > y) != (y2 > y):
            xi = (x2 - x1) * (y - y1) / (y2 - y1 + 1e-15) + x1
            if x < xi:
                inside = not inside
    return inside


def poly_edges(poly: Sequence[Sequence[float]]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    n = len(poly)
    if n < 2:
        return []
    return [(tuple(poly[i]), tuple(poly[(i + 1) % n])) for i in range(n)]


def dist_point_poly(p: Sequence[float], poly: Sequence[Sequence[float]]) -> float:
    """点到多边形边界的最短距离（内部返回 0，语义上是「距离本体」）。"""
    if poly_contains(poly, p):
        return 0.0
    if len(poly) < 2:
        return float("inf")
    return min(dist_point_seg(p, a, b) for a, b in poly_edges(poly))


def dist_point_boundary(p: Sequence[float], poly: Sequence[Sequence[float]]) -> float:
    """点到多边形**边线**的最短距离（内部也返回正数）——查「距板边」必须用这个。"""
    if len(poly) < 2:
        return float("inf")
    return min(dist_point_seg(p, a, b) for a, b in poly_edges(poly))


def dist_bbox_boundary(b: "BBox", poly: Sequence[Sequence[float]]) -> float:
    """包围盒到多边形边线的最短距离（用四角 + 四边中点的最小值近似）。"""
    pts = [(b.x0, b.y0), (b.x1, b.y0), (b.x1, b.y1), (b.x0, b.y1),
           (b.cx, b.y0), (b.cx, b.y1), (b.x0, b.cy), (b.x1, b.cy)]
    return min(dist_point_boundary(p, poly) for p in pts)


def dist_seg_poly(a: Sequence[float], b: Sequence[float],
                  poly: Sequence[Sequence[float]]) -> float:
    """线段到多边形本体距离：相交/端点在内返回 0，否则到边界最短距离。"""
    if poly_contains(poly, a) or poly_contains(poly, b):
        return 0.0
    for e0, e1 in poly_edges(poly):
        if seg_intersect(a, b, e0, e1):
            return 0.0
    return min(dist_seg_seg(a, b, e0, e1) for e0, e1 in poly_edges(poly))


def dist_seg_boundary(a: Sequence[float], b: Sequence[float],
                      poly: Sequence[Sequence[float]]) -> float:
    """线段到多边形**边线**的距离（内部也返回正数）——查「距板边」用。"""
    if len(poly) < 2:
        return float("inf")
    return min(dist_seg_seg(a, b, e0, e1) for e0, e1 in poly_edges(poly))


def dist_poly_poly(p1: Sequence[Sequence[float]], p2: Sequence[Sequence[float]]) -> float:
    """两多边形本体距离：互相包含或边界相交返回 0。"""
    if poly_contains(p1, p2[0]) or poly_contains(p2, p1[0]):
        return 0.0
    for a, b in poly_edges(p1):
        for c, d in poly_edges(p2):
            if seg_intersect(a, b, c, d):
                return 0.0
    best = float("inf")
    for a, b in poly_edges(p1):
        for c, d in poly_edges(p2):
            best = min(best, dist_seg_seg(a, b, c, d))
    return best


def rect_poly(x: float, y: float, w: float, h: float, angle: float = 0.0,
              cx: float | None = None, cy: float | None = None) -> list[tuple[float, float]]:
    """矩形轮廓。默认 (x,y) 为左下角；给定 cx/cy 时为中心点。"""
    if cx is not None and cy is not None:
        x0, y0 = cx - w / 2.0, cy - h / 2.0
    else:
        x0, y0 = x, y
    pts = [(x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)]
    if abs(angle) > EPS:
        c = (x0 + w / 2.0, y0 + h / 2.0)
        pts = [rotate(p, angle, c) for p in pts]
    return pts


def circle_poly(cx: float, cy: float, r: float, n: int = 24) -> list[tuple[float, float]]:
    """圆 → 正 n 边形（仅用于可视化与粗略判据；DRC 用精确 Disk）。"""
    return [(cx + r * math.cos(2 * math.pi * i / n),
             cy + r * math.sin(2 * math.pi * i / n)) for i in range(n)]


def offset_poly(poly: Sequence[Sequence[float]], d: float) -> list[tuple[float, float]]:
    """多边形顶点沿角平分线外扩 d（简单近似，用于铺铜外框；不处理自交）。

    约定：对 **逆时针** 多边形，正的 d 向内收缩（左法线指向内部）。
    要「向外扩」请用 :func:`offset_poly_outward`，它自己判断方向。
    """
    n = len(poly)
    out: list[tuple[float, float]] = []
    for i in range(n):
        p0 = poly[(i - 1) % n]
        p1 = poly[i]
        p2 = poly[(i + 1) % n]
        v1 = unit(sub(p1, p0))
        v2 = unit(sub(p2, p1))
        n1 = (-v1[1], v1[0])
        n2 = (-v2[1], v2[0])
        b = unit(add(n1, n2))
        cosang = max(0.2, math.sqrt(max(0.0, (1 + dot(n1, n2)) / 2)))
        out.append((p1[0] + b[0] * d / cosang, p1[1] + b[1] * d / cosang))
    return out


def offset_poly_outward(poly: Sequence[Sequence[float]], d: float) -> list[tuple[float, float]]:
    """无论顺/逆时针，都把多边形向外扩 d（d<0 则向内缩）。"""
    if len(poly) < 3:
        return list(poly)
    s = 1.0 if poly_area(poly) >= 0 else -1.0
    return offset_poly(poly, -d * s)


def simplify_collinear(pts: Sequence[Sequence[float]], tol: float = 1e-6) -> list[tuple[float, float]]:
    """删除共线中间点（布线后处理用，减少线段数量）。"""
    pts = [(float(p[0]), float(p[1])) for p in pts]
    if len(pts) <= 2:
        return pts
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        a, b, c = out[-1], pts[i], pts[i + 1]
        if abs(cross(sub(b, a), sub(c, b))) > tol * max(1.0, distance(a, b) * distance(b, c)):
            out.append(b)
    out.append(pts[-1])
    return out


def path_length(pts: Sequence[Sequence[float]]) -> float:
    return sum(distance(pts[i], pts[i + 1]) for i in range(len(pts) - 1))


def rects_overlap(a: "BBox", b: "BBox", margin: float = 0.0) -> bool:
    return not (a.x1 + margin <= b.x0 or b.x1 + margin <= a.x0 or
                a.y1 + margin <= b.y0 or b.y1 + margin <= a.y0)


# --------------------------------------------------------------------------- #
# 包围盒
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class BBox:
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def w(self) -> float:
        return self.x1 - self.x0

    @property
    def h(self) -> float:
        return self.y1 - self.y0

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2.0

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2.0

    def inflate(self, d: float) -> "BBox":
        return BBox(self.x0 - d, self.y0 - d, self.x1 + d, self.y1 + d)

    def union(self, o: "BBox") -> "BBox":
        return BBox(min(self.x0, o.x0), min(self.y0, o.y0),
                    max(self.x1, o.x1), max(self.y1, o.y1))

    def contains_point(self, p: Sequence[float], margin: float = 0.0) -> bool:
        return (self.x0 - margin <= p[0] <= self.x1 + margin and
                self.y0 - margin <= p[1] <= self.y1 + margin)

    def intersects(self, o: "BBox", margin: float = 0.0) -> bool:
        return rects_overlap(self, o, margin)

    def as_dict(self) -> dict:
        return {"x0": round(self.x0, 6), "y0": round(self.y0, 6),
                "x1": round(self.x1, 6), "y1": round(self.y1, 6)}

    @staticmethod
    def from_points(pts: Iterable[Sequence[float]]) -> "BBox":
        xs, ys = [], []
        for p in pts:
            xs.append(p[0])
            ys.append(p[1])
        if not xs:
            return BBox(0, 0, 0, 0)
        return BBox(min(xs), min(ys), max(xs), max(ys))


EMPTY_BBOX = BBox(0.0, 0.0, 0.0, 0.0)


# --------------------------------------------------------------------------- #
# 形状（带精确距离）
# --------------------------------------------------------------------------- #
class Shape:
    """铜/几何形体基类。所有 DRC 距离都走 `Shape.distance`。"""

    kind = "shape"

    def bbox(self) -> BBox:  # pragma: no cover - 抽象
        raise NotImplementedError

    def distance(self, other: "Shape") -> float:  # pragma: no cover - 抽象
        raise NotImplementedError

    def contains_point(self, p: Sequence[float]) -> bool:  # pragma: no cover
        raise NotImplementedError


@dataclass(frozen=True)
class Disk(Shape):
    cx: float
    cy: float
    r: float
    kind = "disk"

    def bbox(self) -> BBox:
        return BBox(self.cx - self.r, self.cy - self.r, self.cx + self.r, self.cy + self.r)

    def contains_point(self, p: Sequence[float]) -> bool:
        return distance(p, (self.cx, self.cy)) <= self.r + 1e-9

    def distance(self, other: Shape) -> float:
        if isinstance(other, Disk):
            return max(0.0, distance((self.cx, self.cy), (other.cx, other.cy)) - self.r - other.r)
        if isinstance(other, Capsule):
            return max(0.0, dist_point_seg((self.cx, self.cy), other.a, other.b) - self.r - other.r)
        if isinstance(other, Poly):
            return max(0.0, other.distance(self))
        return 0.0


@dataclass(frozen=True)
class Capsule(Shape):
    """带宽度的线段（走线/圆角矩形边）：圆心轨迹 + 半径。"""
    a: tuple[float, float]
    b: tuple[float, float]
    r: float
    kind = "capsule"

    def bbox(self) -> BBox:
        return BBox(min(self.a[0], self.b[0]) - self.r, min(self.a[1], self.b[1]) - self.r,
                    max(self.a[0], self.b[0]) + self.r, max(self.a[1], self.b[1]) + self.r)

    def contains_point(self, p: Sequence[float]) -> bool:
        return dist_point_seg(p, self.a, self.b) <= self.r + 1e-9

    def distance(self, other: Shape) -> float:
        if isinstance(other, Disk):
            return max(0.0, dist_point_seg((other.cx, other.cy), self.a, self.b) - self.r - other.r)
        if isinstance(other, Capsule):
            return max(0.0, dist_seg_seg(self.a, self.b, other.a, other.b) - self.r - other.r)
        if isinstance(other, Poly):
            return max(0.0, other.distance(self))
        return 0.0


@dataclass(frozen=True)
class Poly(Shape):
    """多边形（可带孔）。points 为外轮廓，holes 为内孔轮廓。"""
    points: tuple
    holes: tuple = ()
    kind = "poly"

    def __post_init__(self):
        object.__setattr__(self, "points", tuple((float(p[0]), float(p[1])) for p in self.points))
        object.__setattr__(self, "holes", tuple(tuple((float(p[0]), float(p[1])) for p in h) for h in self.holes))

    def bbox(self) -> BBox:
        b = poly_bbox(self.points)
        for h in self.holes:
            b = b.union(poly_bbox(h))
        return b

    def contains_point(self, p: Sequence[float]) -> bool:
        if not poly_contains(self.points, p):
            return False
        for h in self.holes:
            if poly_contains(h, p):
                return False
        return True

    def distance(self, other: Shape) -> float:
        if isinstance(other, Disk):
            if self.contains_point((other.cx, other.cy)):
                return 0.0
            d = min(dist_point_seg((other.cx, other.cy), a, b) for a, b in poly_edges(self.points))
            for h in self.holes:
                d = min(d, min(dist_point_seg((other.cx, other.cy), a, b) for a, b in poly_edges(h)))
            return max(0.0, d - other.r)
        if isinstance(other, Capsule):
            if self.contains_point(other.a) or self.contains_point(other.b):
                return 0.0
            d = min(dist_seg_seg(other.a, other.b, a, b) for a, b in poly_edges(self.points))
            for h in self.holes:
                d = min(d, min(dist_seg_seg(other.a, other.b, a, b) for a, b in poly_edges(h)))
            return max(0.0, d - other.r)
        if isinstance(other, Poly):
            d = dist_poly_poly(self.points, other.points)
            # 其中一个完全落在另一个内部，也算 0
            if self.contains_point(other.points[0]) or other.contains_point(self.points[0]):
                return 0.0
            return d
        return 0.0


def poly_and_holes(points: Sequence[Sequence[float]],
                   holes: Sequence[Sequence[Sequence[float]]] = ()) -> Poly:
    return Poly(tuple(points), tuple(tuple(h) for h in holes))


# --------------------------------------------------------------------------- #
# 空间哈希（宽相筛选）
# --------------------------------------------------------------------------- #
class GridIndex:
    """均匀网格空间索引：把 bbox 塞进格子，查询候选对。

    用于把 O(n²) 的间距检查降到接近 O(n)。cell 建议取 2×最小间距量级。
    """

    __slots__ = ("cell", "grid", "_items")

    def __init__(self, cell: float = 2.0):
        self.cell = max(0.05, float(cell))
        self.grid: dict[tuple[int, int], list[int]] = {}
        self._items: list[tuple[int, BBox]] = []

    def _cells(self, b: BBox) -> Iterator[tuple[int, int]]:
        c = self.cell
        i0, i1 = int(math.floor(b.x0 / c)), int(math.floor(b.x1 / c))
        j0, j1 = int(math.floor(b.y0 / c)), int(math.floor(b.y1 / c))
        if (i1 - i0 + 1) * (j1 - j0 + 1) > 4096:  # 超大对象退化为「全部格子」
            i1, j1 = i0 + 63, j0 + 63
        for i in range(i0, i1 + 1):
            for j in range(j0, j1 + 1):
                yield (i, j)

    def insert(self, idx: int, b: BBox) -> None:
        self._items.append((idx, b))
        for key in self._cells(b):
            self.grid.setdefault(key, []).append(idx)

    def query(self, b: BBox) -> set[int]:
        out: set[int] = set()
        for key in self._cells(b):
            out.update(self.grid.get(key, ()))
        return out

    def pairs(self) -> Iterator[tuple[int, int]]:
        """枚举可能相交的对象对（去重，i<j）。"""
        seen: set[tuple[int, int]] = set()
        boxes = dict(self._items)
        for ids in self.grid.values():
            n = len(ids)
            if n < 2:
                continue
            for i in range(n):
                for j in range(i + 1, n):
                    a, b = ids[i], ids[j]
                    if a > b:
                        a, b = b, a
                    if (a, b) in seen:
                        continue
                    seen.add((a, b))
                    if boxes[a].intersects(boxes[b]):
                        yield (a, b)


def rounded_rect(w: float, h: float, radius: float, segments: int = 6) -> list[tuple[float, float]]:
    """返回带圆角的矩形轮廓（CCW，首点不重复）。

    radius <= 0 时退回普通矩形；radius 会被夹到 min(w,h)/2。
    手册第 45 章：板框默认圆角，防崩边/割线/划伤。
    """
    w, h = float(w), float(h)
    r = max(0.0, min(float(radius), min(w, h) / 2.0 - 1e-6))
    if r <= 1e-9:
        return [(0.0, 0.0), (w, 0.0), (w, h), (0.0, h)]
    out: list[tuple[float, float]] = []
    # 左下 -> 右下 -> 右上 -> 左上，逆时针
    for cx, cy, a0, a1 in (
        (r, r, 180.0, 270.0),
        (w - r, r, 270.0, 360.0),
        (w - r, h - r, 0.0, 90.0),
        (r, h - r, 90.0, 180.0),
    ):
        for i in range(segments + 1):
            a = math.radians(a0 + (a1 - a0) * i / segments)
            out.append((round(cx + r * math.cos(a), 6), round(cy + r * math.sin(a), 6)))
    # 去掉相邻重复点
    dedup = []
    for p in out:
        if not dedup or distance(p, dedup[-1]) > 1e-6:
            dedup.append(p)
    if len(dedup) > 1 and distance(dedup[0], dedup[-1]) <= 1e-6:
        dedup.pop()
    return dedup
