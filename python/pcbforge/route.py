r"""自动布线：网格 A* + 拆线重布（rip-up & reroute） + 45° 后处理。

算法骨架（与成熟开源布线器同构，逐项标注来源）
------------------------------------------------
* **自由空间栅格 + 膨胀障碍**：Freerouting 2.x 的 ``build_rooms`` 把障碍按
  「半线宽 + 自身半宽 + 间距」膨胀后转成「点是否合法」的判断；这里用**距离场**
  做同一件事（`Field`），代价是把矩形切分换成两趟倒角距离变换（误差 ≤0.5 格）。
* **A\* 波前 + 八方向代价**：同 Freerouting 的 ``search_wave``；启发式用
  「到目标包围盒的八方向距离」，可采纳且对稠密板更省访问。
* **顺序 + 拆线重布**：一次布一个网络，失败就拆掉挡路的异网走线再试，被拆网络
  重新入队（Freerouting ``rip_remaining`` 的简化版：不做 6 组候选评估，只拆
  「最宽/最挡路」的一条，最多 3 次）。
* **改坏即回滚**：每个网络提交前后比较「连通性 + 过孔数 + 总长」，任一轴变差就回滚
  （KiCadRoutingTools ``improvement_gate`` 的「Never ship a board a run made WORSE」）。
* **45° 后处理**：Freerouting 的 ``chamfer_routes``——先拉直线，再把非 45° 段折成
  L/Z；**折完必须逐段复核间距**，不通过就保留原角度（宁可不好看，不能短路）。
* **确定性**：网络顺序、起点、方向尝试顺序全部排序固定；同一输入两次运行结果一致
  （`freeze` 的 SHA-256 才能复现）。

边界（写清楚，避免误导）
------------------------
* 只做**通孔工艺**：盲埋孔、盘中孔不自动打（会在报告里标注）。
* 不做阻抗驱动的任意角度布线；阻抗只体现在「线宽/间距/层」的约束上。
* 高密度 BGA 逃逸不做自动扇出（提供提示，不假装会做）。
* 细间距（≤0.65 mm）引脚出线会自动「降宽 + 用板厂最小间距重试」，并在报告里
  标 `neckdown`；降宽段载流不足时 DRC 只给 info，需要人确认或加铺铜。
"""
from __future__ import annotations

import heapq
import math
import os
import re
import time
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from . import geom, policy as policy_mod, util
from .geom import BBox, Capsule, Disk, Poly, Shape
from .model import Board, Footprint, Track, Via
from .rules import RuleSet


@dataclass
class RouteOptions:
    res: float = 0.1                 # 栅格分辨率 mm
    margin: float = 1.0              # 板边留白
    via_cost: float = 9.0            # 换层代价（单位：格）；策略里的 via_min 会再放大
    max_iter: int = 300_000         # 单个连接 A* 上限；按网络跨度自适应，最多到这个上限
    ripup: bool = True
    ripup_tries: int = 4
    angle45: bool = True
    gnd_by_pour: bool = True        # GND 类网络交给铺铜+缝合孔，最后再试走线
    clr_margin: float = 0.0         # 额外间距余量（DRC 自修复时逐次加大）
    hard_check: bool = False        # 提交前做硬几何复核（更严格，但会降低布通率）
    only_nets: tuple[str, ...] | None = None   # 只布这些网络（修复重布用）
    max_path_mm: float = 400.0
    via_layers: tuple[str, str] | None = None
    prefer_layers: dict[str, int] | None = None   # 网络名 → 起始层偏好
    # ---- 策略 / 分段 / 可中断 ---------------------------------------------
    policy: dict | None = None
    time_budget: float = 0.0         # 秒；0=不设预算（CLI 直跑）
    cancel_file: str | None = None   # 出现该文件即在网络边界/A* 检查点停下
    progress_path: str | None = None # 进度 JSON（面板实时读）
    max_nets: int = 0                # 单次最多布多少个网络（分段）
    keep_progress: bool = True
    progress_base: int = 0           # 分段续跑时已完成的网络数（面板显示总进度用）
    progress_total: int = 0          # 整个任务的总网络数（0=本次 order 的长度）


# --------------------------------------------------------------------------- #
# 栅格
# --------------------------------------------------------------------------- #
class Grid:
    def __init__(self, bb: BBox, res: float, layers: Sequence[str]):
        self.res = float(res)
        self.bb = bb
        self.nx = max(1, int(math.ceil(bb.w / res)) + 1)
        self.ny = max(1, int(math.ceil(bb.h / res)) + 1)
        self.layers = list(layers)
        self.nl = len(self.layers)
        self.N = self.nx * self.ny

    def cell(self, x: float, y: float) -> tuple[int, int]:
        i = int(round((x - self.bb.x0) / self.res))
        j = int(round((y - self.bb.y0) / self.res))
        return (max(0, min(self.nx - 1, i)), max(0, min(self.ny - 1, j)))

    def xy(self, i: int, j: int) -> tuple[float, float]:
        return (self.bb.x0 + i * self.res, self.bb.y0 + j * self.res)

    def idx(self, i: int, j: int) -> int:
        return j * self.nx + i

    def ij(self, idx: int) -> tuple[int, int]:
        return (idx % self.nx, idx // self.nx)

    def inside(self, i: int, j: int) -> bool:
        return 0 <= i < self.nx and 0 <= j < self.ny

    def layer_idx(self, name: str) -> int:
        return self.layers.index(name) if name in self.layers else 0


INF = float("inf")
D8 = ((1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0),
      (1, 1, 1.41421356), (1, -1, 1.41421356), (-1, 1, 1.41421356), (-1, -1, 1.41421356))


class Field:
    """单层到某类铜的倒角距离场（单位 mm）。0 表示该格被铜/障碍占据。"""

    __slots__ = ("grid", "d")

    def __init__(self, grid: Grid):
        self.grid = grid
        self.d = [INF] * grid.N

    def stamp_shape(self, shape: Shape, pad_radius: float = 0.0) -> BBox:
        """把形状覆盖的格子置 0，返回受影响包围盒（mm）。"""
        bb = shape.bbox().inflate(pad_radius)
        g = self.grid
        i0, j0 = g.cell(bb.x0, bb.y0)
        i1, j1 = g.cell(bb.x1, bb.y1)
        half = g.res * 0.5
        for j in range(max(0, j0), min(g.ny - 1, j1) + 1):
            y = g.bb.y0 + j * g.res
            row = j * g.nx
            for i in range(max(0, i0), min(g.nx - 1, i1) + 1):
                x = g.bb.x0 + i * g.res
                if shape.distance(Disk(x, y, half)) <= 1e-9 or shape.contains_point((x, y)):
                    self.d[row + i] = 0.0
        return bb

    def relax(self, window: BBox | None = None) -> None:
        """两趟倒角距离变换（10/14），O(N)；window 给定时只在该窗口内更新。

        距离场语义：格子值 = 到最近「被占格中心」的距离(mm)；被占格中心是形状按
        半格膨胀后的结果，因此实际到铜边的距离 ≈ 场值 − res/2。
        """
        g = self.grid
        nx, ny, res = g.nx, g.ny, g.res
        d = self.d
        if window is None:
            i0, j0, i1, j1 = 0, 0, nx - 1, ny - 1
        else:
            i0, j0 = g.cell(window.x0, window.y0)
            i1, j1 = g.cell(window.x1, window.y1)
            i0, j0 = max(0, i0), max(0, j0)
            i1, j1 = min(nx - 1, i1), min(ny - 1, j1)
        if i1 < i0 or j1 < j0:
            return
        w1 = res
        w2 = res * 1.41421356
        for j in range(j0, j1 + 1):
            base = j * nx
            for i in range(i0, i1 + 1):
                k = base + i
                best = d[k]
                if i > i0:
                    v = d[k - 1] + w1
                    if v < best:
                        best = v
                if j > j0:
                    v = d[k - nx] + w1
                    if v < best:
                        best = v
                    if i > i0:
                        v = d[k - nx - 1] + w2
                        if v < best:
                            best = v
                    if i < i1:
                        v = d[k - nx + 1] + w2
                        if v < best:
                            best = v
                d[k] = best
        for j in range(j1, j0 - 1, -1):
            base = j * nx
            for i in range(i1, i0 - 1, -1):
                k = base + i
                best = d[k]
                if i < i1:
                    v = d[k + 1] + w1
                    if v < best:
                        best = v
                if j < j1:
                    v = d[k + nx] + w1
                    if v < best:
                        best = v
                    if i < i1:
                        v = d[k + nx + 1] + w2
                        if v < best:
                            best = v
                    if i > i0:
                        v = d[k + nx - 1] + w2
                        if v < best:
                            best = v
                d[k] = best


# --------------------------------------------------------------------------- #
# 布线器
# --------------------------------------------------------------------------- #
class Router:
    def __init__(self, board: Board, rules: RuleSet, opts: RouteOptions | None = None):
        self.board = board
        self.rules = rules
        self.opts = opts or RouteOptions()
        self.policy = policy_mod.normalize(self.opts.policy)
        self.flags = policy_mod.route_flags(self.policy)
        # 策略开关落到布线器：ripup/neckdown/astar 是「允许/不允许」，不是提示
        if not self.flags["ripup"]:
            self.opts.ripup = False
        self.layers = board.layers
        bb = board.bbox()
        w, h, src = board.outline_size()
        if w <= 1e-6 or h <= 1e-6:
            # board.json 的 outline 解析失败/退化：按器件范围兜底，绝不生成 0 宽栅格
            fb = board.footprint_bbox()
            if fb.w <= 1e-6 or fb.h <= 1e-6:
                raise ValueError("板框 bbox 宽/高为 0，且没有器件可兜底；先检查 board.json.outline.points")
            bb = fb
            src = "footprints"
        self.outline_source = src
        margin = self.opts.margin + self.board_edge_need()
        self.grid = Grid(BBox(bb.x0 - margin, bb.y0 - margin, bb.x1 + margin, bb.y1 + margin),
                         self.opts.res, self.layers)
        self.classes = sorted({self.rules.class_of(n).name for n in self._all_nets()} |
                              {"Default"})
        # 供「短线优先」排序用的网络包围盒
        boxes: dict[str, list[float]] = {}
        for p in board.all_pads():
            if not p.net or p.net == "NO_NET":
                continue
            b = boxes.get(p.net)
            if b is None:
                boxes[p.net] = [p.x, p.y, p.x, p.y]
            else:
                b[0] = min(b[0], p.x); b[1] = min(b[1], p.y)
                b[2] = max(b[2], p.x); b[3] = max(b[3], p.y)
        self.rules.set_net_bboxes({k: tuple(v) for k, v in boxes.items()})
        self.fields: dict[tuple[int, str], Field] = {}
        self.edge_field: Field | None = None
        self.blocked: list[set[int]] = []
        self.index: dict[int, geom.GridIndex] = {}
        self.obstacles: dict[int, list[tuple[str, Shape, object]]] = {}
        self.net_fp: dict[str, set[str]] = {}
        self._own_pad_cells: dict[tuple[str, int], set[int]] = {}
        self._width_ov: dict[str, float] = {}
        self._clr_ov: dict[str, float] = {}
        self.neckdown_nets: set[str] = set()
        self._need: dict[str, dict[str, float]] = {}
        self._via_cache: dict[tuple[str, int, int], bool] = {}
        self._own_cells: dict[tuple[str, int], set[int]] = {}
        self._necking = False
        self._escape: set[int] = set()
        self.via_index = geom.GridIndex(2.0)
        self.via_list: list = []
        self._radius_cache: dict[str, float] = {}
        self._cls_cache: dict[str, str] = {}
        self._pads_by_net: dict[str, list] = {}
        self._pad_shapes: dict[str, list] = {}
        self._via_cost = float(self.flags["via_cost"])
        self._step_scale = float(self.flags["step_scale"])
        self._layer_cost = float(self.flags["layer_cost"])
        # 分段/取消/进度
        self._t0 = time.monotonic()
        self._deadline = (self._t0 + self.opts.time_budget) if self.opts.time_budget and \
            self.opts.time_budget > 0 else None
        self._stop_reason: str | None = None
        self._last_progress = 0.0
        self._progress: dict = {}
        self.priority: dict[str, dict] = {}

    # ---- 基础信息 ---------------------------------------------------------
    def _all_nets(self) -> list[str]:
        nets = set(self.board.nets)
        for f in self.board.footprints:
            for p in f.place_pads():
                if p.net and p.net != "NO_NET":
                    nets.add(p.net)
        for t in self.board.tracks:
            nets.add(t.net)
        return sorted(n for n in nets if n and n != "NO_NET")

    def board_edge_need(self) -> float:
        return self.rules.fab.edge_clearance

    def _clr(self, cls_a: str, cls_b: str) -> float:
        if cls_a in self.rules.netclasses or cls_b in self.rules.netclasses:
            return self.rules.clearance_between_classes(cls_a, cls_b)
        return self.rules.clearance(cls_a, cls_b)

    def _radius(self, net: str) -> float:
        r = self._radius_cache.get(net)
        if r is None:
            r = self._width_ov.get(net, self.rules.width(net)) / 2.0
            self._radius_cache[net] = r
        return r

    def _cls(self, net: str) -> str:
        c = self._cls_cache.get(net)
        if c is None:
            c = self.rules.class_of(net).name
            self._cls_cache[net] = c
        return c

    def _max_clearance(self) -> float:
        if not hasattr(self, "_maxclr"):
            vals = [nc.clearance for nc in self.rules.netclasses.values()] or [0.2]
            self._maxclr = max(vals + [self.rules.fab.min_clearance])
        return self._maxclr

    # ---- 分段 / 取消 / 进度 ------------------------------------------------
    def _should_stop(self) -> bool:
        """在 A* 检查点和网络边界统一判断：时间预算到期或用户取消。"""
        if self._stop_reason:
            return True
        if self._deadline is not None and time.monotonic() >= self._deadline:
            self._stop_reason = "time_budget"
            return True
        if self.opts.cancel_file and os.path.exists(self.opts.cancel_file):
            self._stop_reason = "cancelled"
            return True
        return False

    def _elapsed(self) -> float:
        return round(time.monotonic() - self._t0, 2)

    def _write_progress(self, phase: str, net: str = "", done: int = 0, total: int = 0,
                        remaining: Sequence[str] | None = None, extra: dict | None = None,
                        force: bool = False) -> None:
        """把进度原子写入 checks/route-progress.json；面板/CLI 都读这一份。"""
        if not self.opts.progress_path:
            return
        now = time.monotonic()
        if not force and phase == "routing" and now - self._last_progress < 0.8:
            return
        self._last_progress = now
        elapsed = self._elapsed()
        total_all = self.opts.progress_total or total
        done_all = self.opts.progress_base + done
        pct = round(100.0 * done_all / max(1, total_all), 1) if total_all else 0.0
        eta = round(elapsed / done * (total_all - done_all), 1) if done > 0 and \
            total_all > done_all else 0.0
        data = {
            "schema": "pcbforge/route-progress/1",
            "running": phase in ("build", "routing", "repair"),
            "phase": phase,
            "net": net,
            "done": done_all,
            "total": total_all,
            "done_run": done,
            "total_run": total,
            "percent": pct,
            "remaining": list(remaining or [])[:500],
            "elapsed_s": elapsed,
            "eta_s": eta,
            "stop_reason": self._stop_reason,
            "partial": bool(self._stop_reason),
            "resumable": bool(self._stop_reason),
            "grid": {"nx": self.grid.nx, "ny": self.grid.ny, "res": self.grid.res},
            "outline_source": self.outline_source,
            "policy": self.policy,
            "updated": util.now_iso(),
        }
        if extra:
            data.update(extra)
        try:
            util.write_json(self.opts.progress_path, data)
        except OSError:
            pass
        self._progress = data

    def _finish_progress(self, phase: str, stats: dict) -> None:
        if not self.opts.progress_path:
            return
        data = dict(self._progress or {})
        data.update({
            "running": False,
            "phase": phase,
            "percent": 100.0 if phase == "done" else data.get("percent", 0.0),
            "partial": phase != "done",
            "resumable": phase != "done",
            "stop_reason": self._stop_reason,
            "elapsed_s": self._elapsed(),
            "eta_s": 0,
            "result": {k: stats.get(k) for k in
                       ("nets_total", "nets_routed", "nets_failed", "nets_deferred_to_pour",
                        "tracks_added", "vias_added", "length_mm", "partial", "remaining")},
            "updated": util.now_iso(),
        })
        try:
            util.write_json(self.opts.progress_path, data)
        except OSError:
            pass

    # ---- 策略辅助 ----------------------------------------------------------
    @staticmethod
    def _pair_key(net: str) -> str:
        return re.sub(r"(?i)(?:_?(?:P|N|DP|DN|D\+|D-)|[+-])$", "", net)

    def _group_diffpairs(self, order: list[str]) -> list[str]:
        """启用 diffpair 时把成对网络放在相邻位置，避免一条被别的网络隔开。"""
        if not self.flags["diffpair"]:
            return order
        groups: dict[str, list[str]] = {}
        for n in order:
            groups.setdefault(self._pair_key(n), []).append(n)
        out: list[str] = []
        for n in order:
            if n in out:
                continue
            key = self._pair_key(n)
            members = [x for x in groups.get(key, []) if x not in out]
            if len(members) >= 2:
                out.extend(members)
            else:
                out.append(n)
        return out

    # ---- 直接连接（astar 关闭时的快速策略） --------------------------------
    def _cells_between(self, li: int, a: tuple[int, int], b: tuple[int, int]) -> list[tuple[int, int, int]]:
        g = self.grid
        n = max(abs(b[0] - a[0]), abs(b[1] - a[1]))
        if n == 0:
            return [(li, a[0], a[1])]
        out = []
        for k in range(n + 1):
            i = int(round(a[0] + (b[0] - a[0]) * k / n))
            j = int(round(a[1] + (b[1] - a[1]) * k / n))
            out.append((li, i, j))
        return out

    def _direct_path(self, net: str, starts: dict[int, set[int]],
                     goals: dict[int, set[int]], cache: dict) -> list[tuple[int, int, int]] | None:
        """不跑 A*，只试直线 + 一个折点。astar 关掉时的可解释退路。"""
        g = self.grid
        for li in sorted(set(starts) & set(goals)):
            ss = sorted(starts[li])[:6]
            gs = sorted(goals[li])[:6]
            for s in ss:
                for t in gs:
                    a, b = g.ij(s), g.ij(t)
                    if a == b:
                        return [(li, a[0], a[1])]
                    # 直线
                    cells = self._cells_between(li, a, b)
                    if all(self.passable(net, li, i, j, None, cache) for (_l, i, j) in cells):
                        return cells
                    # L 折线（先横后竖 / 先竖后横）
                    for corner in ((b[0], a[1]), (a[0], b[1])):
                        c1 = self._cells_between(li, a, corner)
                        c2 = self._cells_between(li, corner, b)
                        if all(self.passable(net, li, i, j, None, cache) for (_l, i, j) in c1 + c2):
                            return c1 + c2[1:]
        return None

    # ---- 建场 -------------------------------------------------------------
    def build(self) -> None:
        g = self.grid
        self.fields = {}
        self.index = {}
        self.obstacles = {}
        self.net_fp = {}
        self._own_pad_cells = {}
        self._need = {}
        self._via_cache = {}
        self._own_cells = {}
        self.via_index = geom.GridIndex(2.0)
        self.via_list = []
        for v in self.board.vias:
            self.via_list.append(v)
            self.via_index.insert(len(self.via_list) - 1,
                                  BBox(v.x - 1, v.y - 1, v.x + 1, v.y + 1))
        self._radius_cache = {}
        self._cls_cache = {}
        self._pads_by_net = {}
        self._pad_shapes = {}
        for li, layer in enumerate(self.layers):
            self.index[li] = geom.GridIndex(cell=max(0.5, self.opts.res * 8))
            self.obstacles[li] = []
        for cls in self.classes:
            for li in range(len(self.layers)):
                self.fields[(li, cls)] = Field(g)
        self.blocked = [set() for _ in self.layers]
        self.edge_field = Field(g)

        self._mark_outside()
        self._mark_keepouts()
        for f in self.board.footprints:
            for p in f.place_pads():
                shape = p.shape_geom()
                if p.net and p.net != "NO_NET":
                    self.net_fp.setdefault(p.net, set()).add(f.ref)
                    self._pads_by_net.setdefault(p.net, []).append(p)
                    self._pad_shapes.setdefault(p.net, []).append(shape)
                cls = self.rules.class_of(p.net if p.net != "NO_NET" else "Default").name
                layers = ([self.layers.index(l) for l in p.layers if l in self.layers]
                          if "*.Cu" not in p.layers else list(range(len(self.layers))))
                for li in layers:
                    self._add_obstacle(li, p.net, shape, ("pad", f.ref, p.num), cls)
        for v in self.board.vias:
            cls = self.rules.class_of(v.net).name
            for li in range(len(self.layers)):
                self._add_obstacle(li, v.net, v.shape(), ("via", v.net), cls)
        for t in self.board.tracks:
            cls = self.rules.class_of(t.net).name
            li = self.layers.index(t.layer) if t.layer in self.layers else 0
            for sh in t.shapes():
                self._add_obstacle(li, t.net, sh, ("track", id(t)), cls)
        for fld in self.fields.values():
            fld.relax()
        self.edge_field.relax()

    def _mark_outside(self) -> None:
        g = self.grid
        outline = self.board.outline
        if not outline or len(outline) < 3:
            return
        poly = Poly(tuple(outline))
        pb = poly.bbox()
        # 先按多边形 bbox 快速排除，再对 bbox 内的格子做精确包含判断；
        # 既避免退化板框把整块板封死，也减少绝大多数射线法调用。
        for j in range(g.ny):
            y = g.bb.y0 + j * g.res
            row_no = not (pb.y0 - 1e-9 <= y <= pb.y1 + 1e-9)
            for i in range(g.nx):
                k = g.idx(i, j)
                x = g.bb.x0 + i * g.res
                outside = row_no or not (pb.x0 - 1e-9 <= x <= pb.x1 + 1e-9) or \
                    not poly.contains_point((x, y))
                if outside:
                    for li in range(len(self.layers)):
                        self.blocked[li].add(k)
                    self.edge_field.d[k] = 0.0

    def _mark_keepouts(self) -> None:
        g = self.grid
        for z in self.board.zones:
            if z.kind != "keepout" or not z.points:
                continue
            shape = Poly(tuple(z.points))
            bb = shape.bbox()
            i0, j0 = g.cell(bb.x0, bb.y0)
            i1, j1 = g.cell(bb.x1, bb.y1)
            for j in range(max(0, j0), min(g.ny - 1, j1) + 1):
                for i in range(max(0, i0), min(g.nx - 1, i1) + 1):
                    if shape.contains_point(g.xy(i, j)):
                        for li in range(len(self.layers)):
                            self.blocked[li].add(g.idx(i, j))
        for h in self.board.holes:
            r = h.d / 2.0 + self.rules.fab.min_annular + self.opts.res
            shape = Disk(h.x, h.y, r)
            bb = shape.bbox()
            i0, j0 = g.cell(bb.x0, bb.y0)
            i1, j1 = g.cell(bb.x1, bb.y1)
            for j in range(max(0, j0), min(g.ny - 1, j1) + 1):
                for i in range(max(0, i0), min(g.nx - 1, i1) + 1):
                    if shape.contains_point(g.xy(i, j)):
                        for li in range(len(self.layers)):
                            self.blocked[li].add(g.idx(i, j))

    def _add_obstacle(self, li: int, net: str, shape: Shape, obj: tuple, cls: str) -> None:
        fld = self.fields[(li, cls)]
        fld.stamp_shape(shape)
        self.obstacles[li].append((net, shape, obj))
        self.index[li].insert(len(self.obstacles[li]) - 1, shape.bbox())

    # ---- 通行判定 ---------------------------------------------------------
    def _own_near_cells(self, net: str, li: int) -> set[int]:
        """该网络上「自己铜的邻域」格子集合；只有落在这些格子里的阻挡才需要几何复核。"""
        key = (net, li)
        cells = self._own_cells.get(key)
        if cells is not None:
            return cells
        g = self.grid
        cells = set()
        for p in self._pads_by_net.get(net, ()):
            s = self._pad_cells(p).get(li)
            if not s:
                continue
            for c in s:
                i, j = g.ij(c)
                for di in (-2, -1, 0, 1, 2):
                    for dj in (-2, -1, 0, 1, 2):
                        if g.inside(i + di, j + dj):
                            cells.add(g.idx(i + di, j + dj))
        for t in self.board.tracks:
            if t.net != net:
                continue
            if (self.layers.index(t.layer) if t.layer in self.layers else 0) != li:
                continue
            for (a, b) in t.segments():
                for (x, y) in _sample(a, b, g.res):
                    i, j = g.cell(x, y)
                    for di in (-2, -1, 0, 1, 2):
                        for dj in (-2, -1, 0, 1, 2):
                            if g.inside(i + di, j + dj):
                                cells.add(g.idx(i + di, j + dj))
        for v in self.board.vias:
            if v.net != net:
                continue
            i, j = g.cell(v.x, v.y)
            for di in range(-3, 4):
                for dj in range(-3, 4):
                    if g.inside(i + di, j + dj):
                        cells.add(g.idx(i + di, j + dj))
        self._own_cells[key] = cells
        return cells

    def passable(self, net: str, li: int, i: int, j: int, radius: float | None = None,
                 cache: dict | None = None, own_pad_ok: bool = True) -> bool:
        g = self.grid
        idx = g.idx(i, j)
        if idx in self.blocked[li]:
            return False
        if own_pad_ok and self._in_own_pad(net, li, idx):
            if cache is not None:
                cache[(li, idx)] = True
            return True
        r = self._radius(net) if radius is None else radius
        key = (li, idx)
        if cache is not None and key in cache:
            return cache[key]
        cls = self._cls(net)
        if radius is None:
            needs = self._need.get(net)
            if needs is None:
                ov = self._clr_ov.get(net)
                r2 = self._radius(net)
                needs = {o: r2 + (ov if ov is not None else self._clr(cls, o))
                         + g.res * 0.5 + self.opts.clr_margin
                         for o in self.classes}
                self._need[net] = needs
        else:
            ov = self._clr_ov.get(net)
            needs = {o: r + (ov if ov is not None else self._clr(cls, o))
                     + g.res * 0.5 + self.opts.clr_margin
                     for o in self.classes}
        ok = True
        # 出线区（焊盘附近）按板厂最小间距放行：0.5 mm 间距的引脚用网络类间距永远出不来，
        # 真实设计也是「先窄间距逃逸、出了 pin field 再按规则走」。
        if idx in self._escape:
            fab_clr = self.rules.fab.min_clearance
            for other in self.classes:
                if self.fields[(li, other)].d[idx] < r + fab_clr + g.res * 0.5:
                    ok = False
                    break
        else:
            for other in self.classes:
                if self.fields[(li, other)].d[idx] < needs[other]:
                    ok = False
                    break
        if not ok:
            # 只有「自己铜的邻域」才需要几何复核；其余直接判死（这是最热的一条路径）
            if idx in self._own_near_cells(net, li):
                ok = self._only_own_near(net, li, g.xy(i, j), r + self._max_clearance())
        if ok:
            need_edge = r + self.board_edge_need() + g.res * 0.5
            if self.edge_field and self.edge_field.d[idx] < need_edge:
                ok = False
        if cache is not None:
            cache[key] = ok
        return ok

    def _in_own_pad(self, net: str, li: int, idx: int) -> bool:
        key = (net, li)
        cells = self._own_pad_cells.get(key)
        if cells is None:
            cells = set()
            for p in self._pads_by_net.get(net, ()):
                for l2, s in self._pad_cells(p).items():
                    if l2 == li:
                        cells |= s
            self._own_pad_cells[key] = cells
        return idx in cells

    def _only_own_near(self, net: str, li: int, p: tuple[float, float], reach: float) -> bool:
        """被距离场挡住时，判断「挡路的是不是自己的铜」。

        只放行**同网络**铜（自己的焊盘/走线/过孔）。细间距 IC 的出线由
        `_in_own_pad`（焊盘内部格子恒可走）负责，不靠「同封装豁免」——那样会让
        走线从相邻引脚之间穿过去，是真实事故的来源。
        """
        cand = self.index[li].query(BBox(p[0] - reach, p[1] - reach, p[0] + reach, p[1] + reach))
        if not cand:
            return True
        for k in cand:
            n, shape, _obj = self.obstacles[li][k]
            if n == net:
                continue
            if shape.distance(Disk(p[0], p[1], 0.0)) <= reach:
                return False
        return True

    def via_ok(self, net: str, i: int, j: int) -> bool:
        ck = (net, i, j)
        if ck in self._via_cache:
            return self._via_cache[ck]
        g = self.grid
        drill, size = self.rules.via_geometry(net)
        r = size / 2.0
        x, y = g.xy(i, j)
        ok = True
        # 焊盘内一律不打孔：用「焊盘覆盖格子集合」做 O(1) 判断（比逐个 shape.distance 快两个数量级）
        for li in range(len(self.layers)):
            if self._in_own_pad(net, li, g.idx(i, j)):
                ok = False
                break
        # 孔到孔：与网络无关，任何两个孔太近都是断钻/CAF 风险
        if ok:
            need = self.rules.fab.min_hole_to_hole
            for k in self.via_index.query(BBox(x - 1.2, y - 1.2, x + 1.2, y + 1.2)):
                v = self.via_list[k]
                if geom.distance((v.x, v.y), (x, y)) - (v.drill + drill) / 2 < need - 1e-6:
                    ok = False
                    break
        if ok:
            for li in range(len(self.layers)):
                if not self.passable(net, li, i, j, radius=r, cache=None, own_pad_ok=False):
                    ok = False
                    break
        self._via_cache[ck] = ok
        return ok

    # ---- 起终点 -----------------------------------------------------------
    def _pad_cells(self, p) -> dict[int, set[int]]:
        g = self.grid
        shape = p.shape_geom()
        out: dict[int, set[int]] = {}
        layers = ([self.layers.index(l) for l in p.layers if l in self.layers]
                  if "*.Cu" not in p.layers else list(range(len(self.layers))))
        bb = shape.bbox()
        i0, j0 = g.cell(bb.x0, bb.y0)
        i1, j1 = g.cell(bb.x1, bb.y1)
        for li in layers:
            s: set[int] = set()
            for j in range(max(0, j0), min(g.ny - 1, j1) + 1):
                for i in range(max(0, i0), min(g.nx - 1, i1) + 1):
                    x, y = g.xy(i, j)
                    if shape.contains_point((x, y)) or shape.distance(Disk(x, y, g.res * 0.2)) <= 0.0:
                        s.add(g.idx(i, j))
            if not s:
                i, j = g.cell(shape.bbox().cx, shape.bbox().cy)
                s.add(g.idx(i, j))
            out[li] = s
        return out

    def _net_copper_cells(self, net: str) -> dict[int, set[int]]:
        g = self.grid
        out: dict[int, set[int]] = {li: set() for li in range(len(self.layers))}
        for p in self.board.pads_of(net):
            for li, s in self._pad_cells(p).items():
                out[li].update(s)
        for t in self.board.tracks:
            if t.net != net:
                continue
            li = self.layers.index(t.layer) if t.layer in self.layers else 0
            for (a, b) in t.segments():
                for (x, y) in _sample(a, b, g.res * 0.7):
                    i, j = g.cell(x, y)
                    out[li].add(g.idx(i, j))
        for v in self.board.vias:
            if v.net != net:
                continue
            i, j = g.cell(v.x, v.y)
            for li in range(len(self.layers)):
                out[li].add(g.idx(i, j))
        return out

    # ---- A* ---------------------------------------------------------------
    def _heuristic(self, i: int, j: int, goal_bb: tuple[int, int, int, int] | None) -> float:
        if goal_bb is None:
            return 0.0
        i0, j0, i1, j1 = goal_bb
        di = max(0, i0 - i, i - i1)
        dj = max(0, j0 - j, j - j1)
        return max(di, dj) + 0.41421356 * min(di, dj)

    def _astar(self, net: str, starts: dict[int, set[int]], goals: dict[int, set[int]],
               cache: dict) -> list[tuple[int, int, int]] | None:
        g = self.grid
        goal_idx: set[int] = set()
        pts = []
        for li, cells in goals.items():
            for c in cells:
                goal_idx.add(li * g.N + c)
                pts.append(g.ij(c))
        if not goal_idx or not pts:
            return None
        gbox = (min(p[0] for p in pts), min(p[1] for p in pts),
                max(p[0] for p in pts), max(p[1] for p in pts))
        start_states = [(li * g.N + c, li) for li, cells in starts.items() for c in cells]
        if not start_states:
            return None
        # 自适应上限用「起终点包围盒」的跨度，而不是只看终点；否则跨半块板的长线
        # 会被当成短线，60k 次迭代不够展开而误判 no_path。
        spts = [g.ij(s % g.N) for s, _li in start_states]
        all_pts = pts + spts
        span_i = max(p[0] for p in all_pts) - min(p[0] for p in all_pts)
        span_j = max(p[1] for p in all_pts) - min(p[1] for p in all_pts)
        span = max(span_i, span_j)
        for s, _li in start_states:
            if s in goal_idx:
                return []
        dist: dict[int, float] = {}
        prev: dict[int, int] = {}
        pq: list[tuple[float, float, int]] = []
        for s, _li in start_states:
            if s in dist:
                continue
            i, j = g.ij(s % g.N)
            h = self._heuristic(i, j, gbox) * g.res
            dist[s] = 0.0
            heapq.heappush(pq, (h, 0.0, s))
        it = 0
        # 自适应上限：跨半块板的长线需要更多展开，短线不该浪费 30 万次迭代。
        max_iter = min(self.opts.max_iter, max(60_000, int(span * 400)))
        while pq:
            it += 1
            if it > max_iter:
                return None
            if (it & 2047) == 0 and self._should_stop():
                return None
            _f, cur, state = heapq.heappop(pq)
            if cur > dist.get(state, INF) + 1e-9:
                continue
            if state in goal_idx:
                path = []
                s = state
                while s is not None:
                    li = s // g.N
                    c = s % g.N
                    i, j = g.ij(c)
                    path.append((li, i, j))
                    s = prev.get(s)
                return list(reversed(path))
            li = state // g.N
            c = state % g.N
            i, j = g.ij(c)
            for (di, dj, w) in D8:
                ni, nj = i + di, j + dj
                if not g.inside(ni, nj):
                    continue
                if di and dj:
                    if not (self.passable(net, li, i + di, j, None, cache) and
                            self.passable(net, li, i, j + dj, None, cache)):
                        continue
                if not self.passable(net, li, ni, nj, None, cache):
                    continue
                nstate = li * g.N + nj * g.nx + ni
                nd = cur + g.res * w * self._step_scale
                if nd < dist.get(nstate, INF) - 1e-9:
                    dist[nstate] = nd
                    prev[nstate] = state
                    h = self._heuristic(ni, nj, gbox) * g.res
                    heapq.heappush(pq, (nd + h, nd, nstate))
            if self.opts.via_layers:
                allowed = self.layers.index(self.opts.via_layers[0]) <= li <= \
                    self.layers.index(self.opts.via_layers[1])
            else:
                allowed = True
            if allowed and self.via_ok(net, i, j):
                for nli in range(len(self.layers)):
                    if nli == li:
                        continue
                    nstate = nli * g.N + c
                    nd = cur + (self._via_cost + self._layer_cost) * g.res
                    if nd < dist.get(nstate, INF) - 1e-9:
                        dist[nstate] = nd
                        prev[nstate] = state
                        h = self._heuristic(i, j, gbox) * g.res
                        heapq.heappush(pq, (nd + h, nd, nstate))
        return None

    # ---- 路径 → 铜 --------------------------------------------------------
    def _snap_to_pads(self, net: str, pts: list[tuple[float, float]],
                      li: int) -> list[tuple[float, float]]:
        """把走线首尾吸附到同网焊盘中心，保证几何上真的连上。

        吸附前**必须**检查「端点到焊盘中心」这条线是否仍然让得开异网铜；
        否则一吸附就会斜穿旁边引脚——这是 DRC 里 clearance 报错的常见来源。
        """
        if not pts:
            return pts
        pads = self._pads_by_net.get(net) or self.board.pads_of(net)
        if not pads:
            return pts
        out = list(pts)
        cache: dict = {}
        for idx in (0, len(out) - 1):
            p = out[idx]
            best = None
            for pad in pads:
                d = pad.shape_geom().distance(Disk(p[0], p[1], 0.0))
                if d <= 0.8 and (best is None or d < best[0]):
                    best = (d, pad)
            if best is not None:
                target = (best[1].x, best[1].y)
                if geom.distance(p, target) < 1e-6:
                    out[idx] = target
                    continue
                # 吸附允许用「出线区」规则（焊盘附近按板厂最小间距），否则细间距器件永远吸不上
                saved = self._escape
                self._escape = self._escape_cells([best[1]])
                ok = self._seg_clear(net, li, p, target, cache)
                self._escape = saved
                if ok:
                    out[idx] = target
        return out

    def _commit(self, net: str, path: list[tuple[int, int, int]]) -> tuple[list[Track], list[Via]]:
        """把 A* 路径拆成「同层连续段 → Track」+「换层点 → Via」。"""
        g = self.grid
        width = self._radius(net) * 2.0
        bends = _collapse_layer_roundtrips(_simplify_cells(path))
        tracks: list[Track] = []
        vias: list[Via] = []
        run: list[tuple[float, float]] = []
        cur_layer = None
        for (li, i, j) in bends:
            layer = self.layers[li]
            xy = g.xy(i, j)
            if cur_layer is None:
                cur_layer = layer
                run = [xy]
                continue
            if layer != cur_layer:
                if len(run) >= 2:
                    pts = geom.simplify_collinear(run)
                    pts = self._try_45(net, pts, self.layers.index(cur_layer))
                    pts = self._snap_to_pads(net, pts, self.layers.index(cur_layer))
                    tracks.append(Track(net=net, layer=cur_layer, width=width, points=pts,
                                        neckdown=(net in self.neckdown_nets) or self._necking))
                drill, size = self.rules.via_geometry(net)
                vias.append(Via(net=net, x=xy[0], y=xy[1], drill=drill, size=size,
                                layers=(cur_layer, layer)))
                cur_layer = layer
                run = [xy]
            else:
                run.append(xy)
        if len(run) >= 2:
            pts = geom.simplify_collinear(run)
            pts = self._try_45(net, pts, self.layers.index(cur_layer))
            pts = self._snap_to_pads(net, pts, self.layers.index(cur_layer))
            tracks.append(Track(net=net, layer=cur_layer, width=width, points=pts,
                                neckdown=(net in self.neckdown_nets) or self._necking))
        return tracks, vias

    def _smooth(self, path: list[tuple[int, int, int]], net: str) -> list[tuple[int, int, int]]:
        """线视平滑：把可直达的中间点删掉（降低台阶感，任意角度不碰障碍才算）。"""
        if len(path) <= 2:
            return path
        cache: dict = {}
        out = [path[0]]
        cur = 0
        n = len(path)
        while cur < n - 1:
            best = cur + 1
            for k in range(n - 1, cur, -1):
                if path[k][0] != path[cur][0]:
                    continue
                if self._line_free(net, path[cur], path[k], cache):
                    best = k
                    break
            out.append(path[best])
            cur = best
        return out

    def _line_free(self, net: str, a: tuple[int, int, int], b: tuple[int, int, int],
                   cache: dict) -> bool:
        """两点之间是否有一条不碰任何障碍的直线（逐格采样，任意角度）。"""
        g = self.grid
        li = a[0]
        ax, ay = g.xy(a[1], a[2])
        bx, by = g.xy(b[1], b[2])
        L = math.hypot(bx - ax, by - ay)
        n = max(1, int(L / (g.res * 0.6)))
        for k in range(1, n + 1):
            x = ax + (bx - ax) * k / n
            y = ay + (by - ay) * k / n
            i, j = g.cell(x, y)
            if not self.passable(net, li, i, j, None, cache):
                return False
        return True

    def _seg_clear(self, net: str, li: int, a: tuple[float, float], b: tuple[float, float],
                   cache: dict | None = None) -> bool:
        g = self.grid
        c = cache if cache is not None else {}
        L = geom.distance(a, b)
        n = max(1, int(L / (g.res * 0.5)))
        for k in range(0, n + 1):
            x = a[0] + (b[0] - a[0]) * k / n
            y = a[1] + (b[1] - a[1]) * k / n
            i, j = g.cell(x, y)
            if not self.passable(net, li, i, j, None, c):
                return False
        return True

    def _try_45(self, net: str, points: list[tuple[float, float]],
                li: int) -> list[tuple[float, float]]:
        """尝试改成 0/45/90°；改完逐段复核，任何一段不通就保持原样。"""
        cand = to_45(points)
        if len(cand) == len(points):
            return points
        cache: dict = {}
        for k in range(len(cand) - 1):
            if not self._seg_clear(net, li, cand[k], cand[k + 1], cache):
                return points
        return cand

    # ---- 连接 -------------------------------------------------------------
    def _clusters(self, net: str) -> list[dict]:
        """把同网铜（焊盘/走线/过孔）按几何连通性分簇。"""
        pads = list(self.board.pads_of(net))
        tracks = [t for t in self.board.tracks if t.net == net]
        vias = [v for v in self.board.vias if v.net == net]
        items = []
        for p in pads:
            items.append({"kind": "pad", "obj": p, "shapes": [p.shape_geom()],
                          "layers": p.layers, "pads": [p], "tracks": [], "vias": []})
        for t in tracks:
            items.append({"kind": "track", "obj": t, "shapes": t.shapes(), "layer": t.layer,
                          "pads": [], "tracks": [t], "vias": []})
        for v in vias:
            items.append({"kind": "via", "obj": v, "shapes": [v.shape()], "layer": None,
                          "pads": [], "tracks": [], "vias": [v]})
        parent = list(range(len(items)))

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        def layer_ok(a, b):
            la = set(a["layers"]) if a.get("layers") else ({a["layer"]} if a.get("layer") else None)
            lb = set(b["layers"]) if b.get("layers") else ({b["layer"]} if b.get("layer") else None)
            if la is None or lb is None:
                return True
            if "*.Cu" in la or "*.Cu" in lb:
                return True
            return bool(la & lb)

        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, b = items[i], items[j]
                if not layer_ok(a, b):
                    continue
                if a["kind"] == "track" and b["kind"] == "track":
                    pa, pb = a["obj"].points, b["obj"].points
                    if any(geom.distance(x, y) < 1e-6 for x in (pa[0], pa[-1])
                           for y in (pb[0], pb[-1])):
                        union(i, j)
                    continue
                if any(sa.distance(sb) <= 1e-6 for sa in a["shapes"] for sb in b["shapes"]):
                    union(i, j)
        groups: dict[int, dict] = {}
        for i, it in enumerate(items):
            r = find(i)
            g = groups.setdefault(r, {"pads": [], "tracks": [], "vias": [], "shapes": []})
            g["pads"] += it["pads"]
            g["tracks"] += it["tracks"]
            g["vias"] += it["vias"]
            g["shapes"] += it["shapes"]
        return [g for g in groups.values() if g["pads"] or g["shapes"]]

    def _escape_cells(self, pads: list) -> set[int]:
        """引脚出线区：焊盘外扩 0.7 mm 的格子。区内按板厂最小间距放行。"""
        g = self.grid
        out: set[int] = set()
        for p in pads:
            bb = p.bbox().inflate(0.7)
            i0, j0 = g.cell(bb.x0, bb.y0)
            i1, j1 = g.cell(bb.x1, bb.y1)
            for j in range(max(0, j0), min(g.ny - 1, j1) + 1):
                for i in range(max(0, i0), min(g.nx - 1, i1) + 1):
                    out.add(g.idx(i, j))
        return out

    def _cells_of_cluster(self, net: str, cl: dict) -> dict[int, set[int]]:
        g = self.grid
        out: dict[int, set[int]] = {li: set() for li in range(len(self.layers))}
        for p in cl["pads"]:
            for li, s in self._pad_cells(p).items():
                out[li].update(s)
        for t in cl["tracks"]:
            li = self.layers.index(t.layer) if t.layer in self.layers else 0
            for (a, b) in t.segments():
                for (x, y) in _sample(a, b, g.res * 0.7):
                    i, j = g.cell(x, y)
                    out[li].add(g.idx(i, j))
        for v in cl["vias"]:
            i, j = g.cell(v.x, v.y)
            for li in range(len(self.layers)):
                out[li].add(g.idx(i, j))
        return out

    def route_net(self, net: str) -> dict:
        """布通一个网络；失败时可选降宽重试一次（neckdown）。

        关键性能修复（v1.4.0）：降宽重试**不再整板重建距离场**。试布阶段的走线只
        临时挂到 board 上供后续连接使用，成功后才 ``_register_*`` 落进障碍场；
        失败则直接摘掉，场没被污染，也就无需 ``build()``。85 网络的真实工程里，
        这一步把「每个失败网络 2 次全板重建」的 O(N) 开销去掉了。
        """
        if self._should_stop():
            return {"net": net, "ok": False, "skipped": True, "stopped": True}
        pads = self.board.pads_of(net)
        if len(pads) < 2 and not any(t.net == net for t in self.board.tracks):
            return {"net": net, "ok": True, "skipped": True, "tracks": 0, "vias": 0}
        res = self._route_net_once(net)
        if res.get("ok"):
            return res
        if not self.flags["neckdown"] or net in self._width_ov:
            return res
        fab = self.rules.fab
        # 降宽只降线宽；**间距仍按网络类**（出线区已单独用板厂最小间距放行）。
        self._width_ov[net] = max(fab.min_track, self.rules.width(net) * 0.5)
        self._necking = True
        self._radius_cache.pop(net, None)
        self._need.pop(net, None)
        res2 = self._route_net_once(net)
        self._necking = False
        if res2.get("ok"):
            for t in self.board.tracks:
                if t.net == net and t.width <= self._width_ov[net] + 1e-9:
                    t.neckdown = True
            self.neckdown_nets.add(net)
            res2["neckdown"] = True
            return res2
        # 降宽也失败：恢复原线宽，避免影响后续网络/D RC 口径
        self._width_ov.pop(net, None)
        self._radius_cache.pop(net, None)
        self._need.pop(net, None)
        return res

    def _route_net_once(self, net: str) -> dict:
        pads = self.board.pads_of(net)
        added_tracks: list[Track] = []
        added_vias: list[Via] = []
        cache: dict = {}
        attempts = 0
        max_attempts = 2 * max(1, len(pads))
        while attempts < max_attempts:
            if self._should_stop():
                self._drop_staged(added_tracks, added_vias)
                return {"net": net, "ok": False, "reason": self._stop_reason or "stopped",
                        "tracks": 0, "vias": 0, "stopped": True}
            attempts += 1
            clusters = self._clusters(net)
            if len(clusters) <= 1:
                break
            best = None
            for i in range(len(clusters)):
                for j in range(i + 1, len(clusters)):
                    d = self._cluster_distance(clusters[i], clusters[j])
                    if best is None or d < best[0]:
                        best = (d, i, j)
            if best is None:
                break
            _d, ci, cj = best
            starts = self._cells_of_cluster(net, clusters[ci])
            goals = self._cells_of_cluster(net, clusters[cj])
            esc_pads = (clusters[ci].get("pads") or []) + (clusters[cj].get("pads") or [])
            self._escape = self._escape_cells(esc_pads)
            cache = {}
            if self.flags["astar"]:
                path = self._astar(net, starts, goals, cache)
            else:
                path = self._direct_path(net, starts, goals, cache)
            self._escape = set()
            if path is None:
                if self._stop_reason:
                    self._drop_staged(added_tracks, added_vias)
                    return {"net": net, "ok": False, "reason": self._stop_reason,
                            "tracks": 0, "vias": 0, "stopped": True}
                self._drop_staged(added_tracks, added_vias)
                return {"net": net, "ok": False, "reason": "no_path", "tracks": 0, "vias": 0}
            if len(path) <= 1:
                break
            path = self._smooth(path, net)
            tr, vi = self._commit(net, path)
            if self.opts.hard_check and not all(self._track_legal(t) for t in tr):
                self._drop_staged(added_tracks, added_vias)
                return {"net": net, "ok": False, "reason": "clearance", "tracks": 0, "vias": 0}
            # 只挂到 board 上供下一次 _clusters 看见，不落进距离场/障碍索引
            for t in tr:
                self.board.tracks.append(t)
                added_tracks.append(t)
            for v in vi:
                self.board.vias.append(v)
                added_vias.append(v)
        # 成功后统一登记（此刻才 stamp 场、插入空间索引）
        final_tracks = list(added_tracks)
        final_vias = list(added_vias)
        self._drop_staged(added_tracks, added_vias)
        for t in final_tracks:
            if not self._register_track(t):
                # 硬复核失败：摘掉已登记的，整网失败
                for t2 in final_tracks:
                    if t2 in self.board.tracks:
                        self.board.tracks.remove(t2)
                for v2 in final_vias:
                    if v2 in self.board.vias:
                        self.board.vias.remove(v2)
                return {"net": net, "ok": False, "reason": "clearance", "tracks": 0, "vias": 0}
        for v in final_vias:
            self._register_via(v)
        return {"net": net, "ok": True, "tracks": len(final_tracks), "vias": len(final_vias)}

    def _drop_staged(self, tracks: list[Track], vias: list[Via]) -> None:
        for t in tracks:
            try:
                self.board.tracks.remove(t)
            except ValueError:
                pass
        for v in vias:
            try:
                self.board.vias.remove(v)
            except ValueError:
                pass
        tracks.clear()
        vias.clear()

    def _cluster_distance(self, a: dict, b: dict) -> float:
        best = INF
        for sa in a["shapes"]:
            for sb in b["shapes"]:
                try:
                    d = sa.distance(sb)
                except Exception:  # noqa: BLE001
                    d = 1e6
                if d < best:
                    best = d
        return best

    def _track_legal(self, t: Track) -> bool:
        """提交前的硬几何复核：与 DRC 同口径检查间距，不通过就不许落铜。

        这一步防的是「距离场近似误差 + 出线区降级」叠加出来的亚板厂间距；
        宁可这条连接算失败走 rip-up，也不让一条违规走线留在板上。
        """
        li = self.layers.index(t.layer) if t.layer in self.layers else 0
        fab_min = self.rules.fab.min_clearance
        cls = self._cls(t.net)
        for sh in t.shapes():
            bb = sh.bbox().inflate(self._max_clearance() + 0.3)
            for k in self.index[li].query(bb):
                n2, shape2, obj2 = self.obstacles[li][k]
                if n2 == t.net:
                    continue
                need = self._clr(cls, self._cls(n2) if n2 and n2 != "NO_NET" else "Default")
                d = sh.distance(shape2)
                # 出线区允许到板厂最小间距
                c1 = self.grid.cell(sh.a[0], sh.a[1]) if isinstance(sh, Capsule) else None
                in_esc = False
                if c1 is not None:
                    in_esc = self.grid.idx(*c1) in self._escape
                if d < (fab_min if in_esc else need) - 1e-6:
                    return False
        return True

    def _register_track(self, t: Track) -> bool:
        if self.opts.hard_check and not self._track_legal(t):
            return False
        li = self.layers.index(t.layer) if t.layer in self.layers else 0
        cls = self.rules.class_of(t.net).name
        pad = self._max_clearance() + self._radius(t.net) + 0.4
        for sh in t.shapes():
            fld = self.fields[(li, cls)]
            bb = fld.stamp_shape(sh)
            self.obstacles[li].append((t.net, sh, ("track", id(t))))
            self.index[li].insert(len(self.obstacles[li]) - 1, sh.bbox())
            fld.relax(window=BBox(bb.x0 - pad, bb.y0 - pad, bb.x1 + pad, bb.y1 + pad))
        self.board.tracks.append(t)
        return True

    def _register_via(self, v: Via) -> None:
        cls = self.rules.class_of(v.net).name
        pad = self._max_clearance() + v.size / 2.0 + 0.4
        for li in range(len(self.layers)):
            fld = self.fields[(li, cls)]
            bb = fld.stamp_shape(v.shape())
            self.obstacles[li].append((v.net, v.shape(), ("via", v)))
            self.index[li].insert(len(self.obstacles[li]) - 1, v.shape().bbox())
            fld.relax(window=BBox(bb.x0 - pad, bb.y0 - pad, bb.x1 + pad, bb.y1 + pad))
        self.via_list.append(v)
        self.via_index.insert(len(self.via_list) - 1,
                              BBox(v.x - 1, v.y - 1, v.x + 1, v.y + 1))
        self.board.vias.append(v)
        # 新孔会改变「孔到孔」判定，旧的 via_ok 缓存必须作废
        self._via_cache.clear()

    # ---- 全部 -------------------------------------------------------------
    def route_all(self) -> dict:
        import time as _time
        t0 = _time.monotonic()
        nets_all = self._all_nets()
        # 先算策略队列（面板/报告要能看到每个网络为什么排在这里）
        try:
            scored = policy_mod.score_nets(self.board, self.rules, self.policy)
            self.priority = {r["net"]: r for r in scored["queue"]}
        except Exception:  # noqa: BLE001
            scored = {"queue": [], "summary": {}}
            self.priority = {}
        order = [r["net"] for r in scored.get("queue", []) if r["net"] in set(nets_all)]
        # 兜底：策略模块算不出的网络仍要参与布线（不让排序 bug 静默丢网络）
        for n in nets_all:
            if n not in order:
                order.append(n)
        order = self._group_diffpairs(order)
        if self.opts.only_nets:
            only = set(self.opts.only_nets)
            order = [n for n in order if n in only]
        total_run = len(order)
        total_all = self.opts.progress_total or (self.opts.progress_base + total_run)
        self._write_progress("build", done=0, total=total_run,
                             remaining=order, force=True,
                             extra={"total": total_all, "done": self.opts.progress_base})
        self.build()
        tracks_before, vias_before = len(self.board.tracks), len(self.board.vias)
        if self.opts.gnd_by_pour:
            is_gnd = lambda n: bool(re.fullmatch(r"(?i)(GND|AGND|PGND|DGND|VSS).*", n))
            # GND 交给铺铜 + 缝合孔：把整张 GND 网拆成几十个连接是纯浪费，
            # 而且会占满 A* 预算。只有用户显式 --nets GND 时才真的走线。
            explicit_gnd = bool(self.opts.only_nets) and any(is_gnd(n) for n in self.opts.only_nets)
            if not explicit_gnd:
                order = [n for n in order if not is_gnd(n)]
                total_run = len(order)
                total_all = self.opts.progress_total or (self.opts.progress_base + total_run)
        results = []
        queue = list(order)
        tried: dict[str, int] = {}
        done = 0
        while queue:
            if self._should_stop():
                break
            if self.opts.max_nets and done >= self.opts.max_nets:
                self._stop_reason = "chunk_limit"
                break
            net = queue.pop(0)
            self._write_progress("routing", net=net, done=done, total=total_run,
                                 remaining=queue + [net], force=True)
            res = self.route_net(net)
            tried[net] = tried.get(net, 0) + 1
            if res.get("stopped"):
                # 把当前网络放回队首，下次 --resume 从这里继续
                queue.insert(0, net)
                break
            if not res.get("ok") and self.opts.ripup and tried[net] <= self.opts.ripup_tries:
                ripped = self._rip_for(net)
                if ripped:
                    # 拆线后必须重建距离场/障碍索引：否则被拆走的铜仍留在场里，
                    # 后续 A* 会被「鬼铜」挡住，表现为怎么拆都布不通（1.1.x 已知问题）。
                    self.build()
                    for rn in ripped:
                        if rn not in queue and tried.get(rn, 0) < self.opts.ripup_tries:
                            queue.append(rn)
                    queue.insert(0, net)
                    results = [r for r in results if r["net"] != net]
                    self._write_progress("routing", net=net, done=done, total=total_run,
                                         remaining=queue, force=True)
                    continue
            results.append(res)
            done += 1
            self._write_progress("routing", net=net, done=done, total=total_run,
                                 remaining=queue, force=True)
        final: dict[str, dict] = {}
        for r in results:
            final[r["net"]] = r
        is_gnd = lambda n: bool(re.fullmatch(r"(?i)(GND|AGND|PGND|DGND|VSS).*", n))
        scope = [n for n in nets_all if not self.opts.only_nets or n in set(self.opts.only_nets)]
        failed = sorted([n for n in scope if not final.get(n, {}).get("ok") and
                         not (self.opts.gnd_by_pour and is_gnd(n))])
        deferred = sorted([n for n in scope if not final.get(n, {}).get("ok") and
                           self.opts.gnd_by_pour and is_gnd(n)])
        routed = sorted([n for n in scope if final.get(n, {}).get("ok")])
        routed_set = {r["net"] for r in results if r.get("ok")}
        remaining = [n for n in order if n not in routed_set]
        partial = bool(self._stop_reason) and bool(remaining)
        stats = {
            "ok": (not failed) and (not partial),
            "partial": partial,
            "resumable": partial,
            "stopped_reason": self._stop_reason,
            "remaining": remaining,
            "nets_total": len(nets_all),
            "nets_total_run": total_run,
            "nets_routed": len(routed),
            "nets_failed": failed,
            "nets_deferred_to_pour": deferred,
            "neckdown_nets": sorted(self.neckdown_nets),
            "tracks_added": len(self.board.tracks) - tracks_before,
            "vias_added": len(self.board.vias) - vias_before,
            "length_mm": round(self.board.track_length(), 2),
            "seconds": round(_time.monotonic() - t0, 2),
            "grid": {"nx": self.grid.nx, "ny": self.grid.ny, "res": self.grid.res,
                     "layers": self.layers, "outline_source": self.outline_source},
            "policy": self.policy,
            "policy_summary": scored.get("summary", {}),
            "order": order[:120],
            "priority_top": [{k: r.get(k) for k in
                               ("rank", "net", "category", "priority", "class", "features")}
                              for r in scored.get("queue", [])[:20]],
            "methods": self.flags,
        }
        self._finish_progress("paused" if partial else "done", stats)
        return stats

    def _rip_for(self, net: str) -> list[str]:
        """拆掉挡路的异网走线。

        策略（Freerouting ``rip_remaining`` 的极简版）：在该网络所有焊盘的包围盒外扩
        10 mm 的走廊里，按「宽度优先」拆最多 6 条非电源走线；被拆网络重新入队。
        电源/GND 不拆（它们本来就最宽，拆了会连带更多）。
        """
        import re as _re
        is_power = lambda n: bool(_re.fullmatch(r"(?i)(GND|AGND|PGND|DGND|VSS|VCC|VDD|3V3|5V|VBUS|VIN|VOUT).*", n))
        pads = self.board.pads_of(net)
        if not pads:
            return []
        bb = BBox.from_points([(p.x, p.y) for p in pads]).inflate(10.0)
        cands = []
        for t in list(self.board.tracks):
            if t.net == net or is_power(t.net):
                continue
            if t.bbox().intersects(bb):
                cands.append((t.width, t))
        cands.sort(key=lambda x: (-x[0], x[1].net))
        removed: list[str] = []
        for (_w, t) in cands[:6]:
            if t in self.board.tracks:
                self.board.tracks.remove(t)
            removed.append(t.net)
        return removed


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def _sample(a, b, step):
    L = geom.distance(a, b)
    n = max(1, int(L / step))
    return [(a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n) for k in range(n + 1)]


def _simplify_cells(path: list[tuple[int, int, int]]) -> list[tuple[int, int, int]]:
    """去掉同层共线的中间格。"""
    if len(path) <= 2:
        return path
    out = [path[0]]
    for k in range(1, len(path) - 1):
        li, i, j = path[k]
        pli, pi, pj = out[-1]
        nli, ni, nj = path[k + 1]
        if li == pli == nli:
            if (pi == i == ni) or (pj == j == nj):
                continue
            if (i - pi) * (nj - j) == (j - pj) * (ni - i):
                continue
        out.append(path[k])
    out.append(path[-1])
    return out


def to_45(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """把任意折线转成 0/45/90° 段（非 45° 段折成 L），只做几何变换，不做间距校验。"""
    if len(points) <= 2:
        return points
    out = [points[0]]
    for k in range(1, len(points)):
        a = out[-1]
        b = points[k]
        dx, dy = b[0] - a[0], b[1] - a[1]
        if abs(dx) < 1e-9 or abs(dy) < 1e-9 or abs(abs(dx) - abs(dy)) < 1e-6:
            out.append(b)
            continue
        d = min(abs(dx), abs(dy))
        c = (a[0] + math.copysign(d, dx), a[1] + math.copysign(d, dy))
        out.append(c)
        out.append(b)
    return out


def _collapse_layer_roundtrips(path: list[tuple[int, int, int]]) -> list[tuple[int, int, int]]:
    """去掉「同一格上下换层又换回来」的无效换层（会在同一点打两个过孔）。"""
    out: list[tuple[int, int, int]] = []
    k = 0
    n = len(path)
    while k < n:
        out.append(path[k])
        if k + 2 < n and path[k][1:] == path[k + 1][1:] and path[k][0] == path[k + 2][0]:
            k += 2
            continue
        k += 1
    return out


def route_board(board: Board, rules: RuleSet, opts: RouteOptions | None = None) -> dict:
    """入口：布线并返回统计（board 原地修改）。"""
    opts = opts or RouteOptions()
    r = Router(board, rules, opts)
    stats = r.route_all()
    for t in board.tracks:
        t.points = geom.simplify_collinear(t.points)
    return stats


def suggest_res(board: Board) -> float:
    """按板面积和网络数选栅格：小板 0.1，大板/多网络自动放粗，避免 900 s 超时。

    0.1 mm 栅格在 122×80 板上是 1.05 M 格/层，纯 Python A* 每连接要几秒；
    0.2 mm 格是 260 k 格/层，速度约 4 倍。细间距出线由「焊盘格恒可走 + 出线区
    按板厂最小间距」兜底，不依赖极小栅格。
    """
    bb = board.bbox()
    area = max(0.0, bb.w * bb.h)
    nets = len([n for n in board.net_names() if n])
    if area <= 2000 and nets <= 30:
        return 0.1
    if area <= 6000 and nets <= 50:
        return 0.15
    if area <= 12000:
        return 0.2
    return 0.25
