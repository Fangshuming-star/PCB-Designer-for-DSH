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
    # ---- 失败收尾（脏板修复，见 docs/ROUTE-INTEGRITY.md） --------------------
    clean_failed: bool = True        # 清掉「本轮新增、且没布通」网络的铜/过孔
    rollback_failed: bool = True     # 本轮零成功时回到开始前铜（resume 的旧铜不丢）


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
        self._progress_total = 0            # 整个任务的总网络数（route_all 统一算，防止子集跑报 100%）
        self.priority: dict[str, dict] = {}
        # 收尾/完整性（v1.4.1）：失败网络的铜必须能按对象身份回收
        self._staged_vias: list[Via] = []          # 已挂到 board、还没 register 的过孔
        self._via_banned: dict[str, set[int]] = {}  # 因孔距冲突被禁掉的落孔格
        self._needs_rebuild = False                # 提交失败后距离场被污染，下个网络前重建
        self._scope: set[str] | None = None        # 本轮布线范围（清理只在这个范围内）
        self._base_track_ids: set[int] = set()     # 本轮开始前已有的铜（按对象身份）
        self._base_via_ids: set[int] = set()
        self._base_tracks: list[Track] = []        # 本轮开始前的铜（列表本身，回滚用）
        self._base_vias: list[Via] = []
        self._rolled_back = False
        self._tried_nets: set[str] = set()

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
                        force: bool = False, attempted: int = 0) -> None:
        """把进度原子写入 checks/route-progress.json；面板/CLI 都读这一份。

        字段语义（与 docs/ROUTE-INTEGRITY.md 保持一致）：

        * ``done`` / ``done_run``：**已布通**的网络数（分别含 progress_base 的总数、
          本次运行数）。布通 = 该网络只剩一个连通簇，不是「尝试过」。
        * ``attempted``：本次已经尝试过的网络数（成功 + 失败）。历史上把尝试数写进
          ``done``，于是出现 ``done=80/80`` 而 ``nets_routed=0`` 的假进度。
        * ``percent = done / total``，且 **没全部布通前最多 99.9**；只有 phase=done
          才允许 100。
        * ``remaining``：还没布通的续跑清单（去重、保持策略顺序）；``remaining_untried``
          是其中「一次都还没试过」的子集。
        """
        if not self.opts.progress_path:
            return
        now = time.monotonic()
        if not force and phase == "routing" and now - self._last_progress < 0.8:
            return
        self._last_progress = now
        elapsed = self._elapsed()
        total_all = self._progress_total or self.opts.progress_total or \
            (self.opts.progress_base + total)
        done_all = self.opts.progress_base + done
        pct = 100.0 * done_all / max(1, total_all)
        # 没全部布通之前不允许报 100%（历史 bug：done=80/80 但 nets_routed=0）
        pct = 100.0 if phase == "done" else min(99.9, pct)
        eta = round(elapsed / done * (total_all - done_all), 1) if done > 0 and \
            total_all > done_all else 0.0
        pend = _dedup(remaining or [])
        untried = [n for n in pend if n not in self._tried_nets]
        data = {
            "schema": "pcbforge/route-progress/1",
            "running": phase in ("build", "routing", "repair"),
            "phase": phase,
            "net": net,
            "done": done_all,
            "total": total_all,
            "done_run": done,
            "total_run": total,
            "attempted": attempted,
            "percent": round(pct, 1),
            "remaining": pend[:500],
            "remaining_untried": untried[:500],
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
        """收尾进度：done 只数布通，percent 只有全通才是 100。"""
        if not self.opts.progress_path:
            return
        done_run = int(stats.get("nets_routed") or 0)
        total_run = int(stats.get("nets_total_run") or 0)
        done_all = self.opts.progress_base + done_run
        total_all = stats.get("progress_total") or self._progress_total or \
            self.opts.progress_total or (self.opts.progress_base + total_run)
        pct = 100.0 if phase == "done" else \
            round(min(99.9, 100.0 * done_all / max(1, total_all)), 1)
        remaining = _dedup(stats.get("remaining") or [])
        data = dict(self._progress or {})
        data.update({
            "running": False,
            "phase": phase,
            "net": "",
            "done": done_all,
            "total": total_all,
            "done_run": done_run,
            "total_run": total_run,
            "attempted": int(stats.get("nets_attempted") or 0),
            "percent": pct,
            "remaining": remaining[:500],
            "remaining_untried": _dedup(stats.get("remaining_untried") or [])[:500],
            "partial": bool(stats.get("partial")),
            "resumable": bool(stats.get("resumable")),
            "stop_reason": self._stop_reason,
            "elapsed_s": self._elapsed(),
            "eta_s": 0,
            "result": {k: stats.get(k) for k in
                       ("nets_total", "nets_total_run", "nets_attempted", "nets_routed",
                        "nets_failed", "nets_deferred_to_pour", "tracks_added",
                        "tracks_removed", "vias_added", "vias_removed", "length_mm",
                        "partial", "remaining")},
            # CLI 收尾会覆盖 done/total/percent/phase（它表示「布线阶段结束」）；
            # 下面三个字段不会被覆盖，是进度文件里可核的真实布通率。
            "nets_routed": done_run,
            "nets_attempted": int(stats.get("nets_attempted") or 0),
            "percent_routed": pct,
            "all_routed": phase == "done",
            "updated": util.now_iso(),
        })
        if self._rolled_back:
            data["rolled_back"] = True
        try:
            util.write_json(self.opts.progress_path, data)
        except OSError:
            pass
        self._progress = data

    # ---- 完整性：基线 / 清理 / 回滚 / 孔距 ---------------------------------
    def _snapshot_copper(self) -> None:
        """记录本轮开始前已有的 tracks/vias（按对象身份，resume 时旧铜一律不碰）。"""
        self._base_tracks = list(self.board.tracks)
        self._base_vias = list(self.board.vias)
        self._base_track_ids = {id(t) for t in self._base_tracks}
        self._base_via_ids = {id(v) for v in self._base_vias}

    def _remove_by_id(self, tracks: Iterable[Track] = (),
                      vias: Iterable[Via] = ()) -> tuple[int, int]:
        """按 **对象身份** 移除铜。

        ``Track``/``Via`` 是 ``eq=True`` 的 dataclass，``list.remove()`` 按等值删除：
        板上如果有一根几何完全相同的线，就会删错对象（把历史铜删掉、留下本轮的新铜）。
        收尾/暂存回收必须按 ``id()`` 精确删。
        """
        tid = {id(t) for t in tracks}
        vid = {id(v) for v in vias}
        nt = nv = 0
        if tid:
            keep = []
            for t in self.board.tracks:
                if id(t) in tid:
                    nt += 1
                else:
                    keep.append(t)
            self.board.tracks[:] = keep
        if vid:
            keep = []
            for v in self.board.vias:
                if id(v) in vid:
                    nv += 1
                else:
                    keep.append(v)
            self.board.vias[:] = keep
            self._staged_vias[:] = [v for v in self._staged_vias if id(v) not in vid]
        return nt, nv

    def _clean_new_failed(self, scope: set[str], success: set[str]) -> tuple[int, int]:
        """清掉「本轮新增、且所属网络没布通」的铜；成功网络与历史铜一根不动。"""
        if not self.opts.clean_failed:
            return (0, 0)
        dead_t = [t for t in self.board.tracks
                  if id(t) not in self._base_track_ids
                  and t.net in scope and t.net not in success]
        dead_v = [v for v in self.board.vias
                  if id(v) not in self._base_via_ids
                  and v.net in scope and v.net not in success]
        nt, nv = self._remove_by_id(dead_t, dead_v)
        if nt or nv:
            self._via_cache.clear()
            self._needs_rebuild = True
        return nt, nv

    def _clean_orphan_vias(self, scope: set[str], success: set[str]) -> int:
        """清掉失败网络上「没有任何走线支撑」的过孔（含历史遗留）。

        只拆 track 不拆 via（旧版 rip-up）会让失败网络留下孤儿孔，真实工程里累积成
        240 孔 / 10 条 hole_to_hole。这里清的是**没布通网络**的孤儿孔，不碰成功网络。
        """
        if not self.opts.clean_failed:
            return 0
        net_tracks = {t.net for t in self.board.tracks}
        dead = [v for v in self.board.vias
                if v.net in scope and v.net not in success and v.net not in net_tracks]
        _nt, nv = self._remove_by_id((), dead)
        if nv:
            self._via_cache.clear()
            self._needs_rebuild = True
        return nv

    def _rollback(self) -> None:
        """恢复到本轮开始前的铜（本轮零成功时的兜底）。"""
        self.board.tracks[:] = list(self._base_tracks)
        self.board.vias[:] = list(self._base_vias)
        self._staged_vias = []
        self._via_cache.clear()
        self._needs_rebuild = True
        self._rolled_back = True

    def _emergency_cleanup(self, ok_nets: dict[str, bool]) -> None:
        """异常退出（含工具超时把异常抛进来）的兜底：别把半张网留给下一轮。"""
        scope = self._scope or set()
        success = {n for n, v in ok_nets.items() if v}
        self._clean_new_failed(scope, success)
        if self.opts.rollback_failed and not success:
            self._rollback()
        self._clean_orphan_vias(scope, success)

    def _remove_net_copper(self, net: str) -> int:
        """整网拆铜（tracks + vias）。返回移除的对象数。

        rip-up 必须整网拆：只拆 track 会把该网络的过孔留在板上成为孤儿孔。
        """
        nt, nv = self._remove_by_id([t for t in self.board.tracks if t.net == net],
                                    [v for v in self.board.vias if v.net == net])
        if nt or nv:
            self._via_cache.clear()
        return nt + nv

    def _hole_clear(self, x: float, y: float, drill: float, staged: bool = True) -> bool:
        """孔到孔：与已登记过孔（以及可选的本轮暂存过孔）的孔壁间距是否够。"""
        need = self.rules.fab.min_hole_to_hole
        for k in self.via_index.query(BBox(x - 1.2, y - 1.2, x + 1.2, y + 1.2)):
            v = self.via_list[k]
            if geom.distance((v.x, v.y), (x, y)) - (v.drill + drill) / 2.0 < need - 1e-6:
                return False
        if staged:
            for v in self._staged_vias:
                if abs(v.x - x) > 1.2 or abs(v.y - y) > 1.2:
                    continue
                if geom.distance((v.x, v.y), (x, y)) - (v.drill + drill) / 2.0 < need - 1e-6:
                    return False
        return True

    def _via_conflicts(self, vias: Sequence[Via]) -> list[tuple[int, int]]:
        """一条 A* 路径要打的孔里，哪些与已登记/已暂存/同批的孔距冲突。

        返回冲突孔的格点：调用方把这些格点写进 ``_via_banned``，A* 下次不会再往那里
        落孔。只靠 ``via_index`` 是不够的——staged 孔在成功前不进索引，同一网络的
        连续两次连接可能把两个孔打在几乎同一个位置（真实工程 hole_to_hole 的来源）。
        """
        if not vias:
            return []
        need = self.rules.fab.min_hole_to_hole

        def gap(a: Via, b: Via) -> float:
            return geom.distance((a.x, a.y), (b.x, b.y)) - (a.drill + b.drill) / 2.0

        out: list[tuple[int, int]] = []
        for k, v in enumerate(vias):
            bad = any(gap(v, other) < need - 1e-6 for other in vias[k + 1:])
            if not bad:
                for kk in self.via_index.query(
                        BBox(v.x - 1.2, v.y - 1.2, v.x + 1.2, v.y + 1.2)):
                    if gap(v, self.via_list[kk]) < need - 1e-6:
                        bad = True
                        break
            if not bad:
                for other in self._staged_vias:
                    if abs(other.x - v.x) > 1.2 or abs(other.y - v.y) > 1.2:
                        continue
                    if gap(v, other) < need - 1e-6:
                        bad = True
                        break
            if bad:
                out.append(self.grid.cell(v.x, v.y))
        return out

    def _push_stats(self, base_tracks: list[Track], base_vias: list[Via]) -> dict:
        """净增量口径：added = 结束时仍在板上的本轮新铜；removed = 基线里丢掉的铜。

        两者都非负；旧版用 ``len(after) - len(before)``，rip-up 拆掉历史铜后会算出
        ``tracks_added=-17`` 这种负数（真实工程回归）。
        """
        end_tracks = list(self.board.tracks)
        end_vias = list(self.board.vias)
        end_track_ids = {id(t) for t in end_tracks}
        end_via_ids = {id(v) for v in end_vias}
        return {
            "tracks_added": sum(1 for t in end_tracks if id(t) not in self._base_track_ids),
            "tracks_removed": sum(1 for t in base_tracks if id(t) not in end_track_ids),
            "vias_added": sum(1 for v in end_vias if id(v) not in self._base_via_ids),
            "vias_removed": sum(1 for v in base_vias if id(v) not in end_via_ids),
        }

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
        self._staged_vias = []          # 重建时不应该还有暂存孔；防御性清空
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
        # 电感投影禁布区存在 board.rules.inductor_keepouts（按器件 ref 给矩形），
        # 不在 zones 里；旧版只认 zones，所以走线会直接压到电感底下。
        # 豁免：电感自己的焊盘及其外扩 0.25 mm（否则自己的出线也出不来）。
        own_pad_cells: set[int] = set()
        ind_zones = self.board.rules.get("inductor_keepouts") or {}
        if ind_zones:
            for ref, rec in ind_zones.items():
                fp = next((f for f in self.board.footprints if f.ref == ref), None)
                if fp is None:
                    continue
                for p in fp.place_pads():
                    bb = p.bbox().inflate(0.25)
                    i0, j0 = g.cell(bb.x0, bb.y0)
                    i1, j1 = g.cell(bb.x1, bb.y1)
                    for j in range(max(0, j0), min(g.ny - 1, j1) + 1):
                        for i in range(max(0, i0), min(g.nx - 1, i1) + 1):
                            own_pad_cells.add(g.idx(i, j))
            for ref, rec in ind_zones.items():
                for rect in (rec.get("rects") or []):
                    if len(rect) != 4:
                        continue
                    x0, y0, x1, y1 = (float(v) for v in rect)
                    x0, x1 = min(x0, x1), max(x0, x1)
                    y0, y1 = min(y0, y1), max(y0, y1)
                    i0, j0 = g.cell(x0, y0)
                    i1, j1 = g.cell(x1, y1)
                    for j in range(max(0, j0), min(g.ny - 1, j1) + 1):
                        for i in range(max(0, i0), min(g.nx - 1, i1) + 1):
                            x, y = g.xy(i, j)
                            if not (x0 - 1e-9 <= x <= x1 + 1e-9 and y0 - 1e-9 <= y <= y1 + 1e-9):
                                continue
                            idx = g.idx(i, j)
                            if idx in own_pad_cells:
                                continue
                            for li in range(len(self.layers)):
                                self.blocked[li].add(idx)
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
                ok = self._only_own_near(net, li, g.xy(i, j), r + self._max_clearance(),
                                         radius=r)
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

    def _only_own_near(self, net: str, li: int, p: tuple[float, float], reach: float,
                      radius: float | None = None) -> bool:
        """被距离场挡住时，判断「挡路的是不是自己的铜」。

        只放行**同网络**铜（自己的焊盘/走线/过孔）。细间距 IC 的出线由
        `_in_own_pad`（焊盘内部格子恒可走）负责，不靠「同封装豁免」——那样会让
        走线从相邻引脚之间穿过去，是真实事故的来源。

        间距判定必须**逐类**（pairwise）用 r + clr(本类, 对侧类)，不能用全板最大
        间距：0.5 mm 间距的引脚场上，「最大间距」会把每个焊盘外围算成一圈死区，
        焊盘一条线都出不来（真实故障：74 个网络里 73 个 no_path）。
        """
        cand = self.index[li].query(BBox(p[0] - reach, p[1] - reach, p[0] + reach, p[1] + reach))
        if not cand:
            return True
        r = self._radius(net) if radius is None else radius
        cls = self._cls(net)
        for k in cand:
            n, shape, _obj = self.obstacles[li][k]
            if n == net:
                continue
            need = r + self._clr(cls, self._cls(n))
            if shape.distance(Disk(p[0], p[1], 0.0)) <= need:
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
        # 被孔距冲突禁掉的落孔格（同一条路径上两个孔太近时由 _via_conflicts 标记）
        if ok and g.idx(i, j) in self._via_banned.get(net, ()):
            ok = False
        # 孔到孔：与网络无关，任何两个孔太近都是断钻/CAF 风险；
        # staged 孔（已挂板、未登记）不在 via_index 里，必须一起查。
        if ok and not self._hole_clear(x, y, drill, staged=True):
            ok = False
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
        """线视平滑：把可直达的中间点删掉（降低台阶感，任意角度不碰障碍才算）。

        超预算/取消时直接返回**原始 A* 路径**（它本来就是合法路径）：
        大板上平滑是 O(路径长²) 的 passable 采样，不设检查点会把取消响应拖到几十秒。
        """
        if len(path) <= 2:
            return path
        cache: dict = {}
        out = [path[0]]
        cur = 0
        n = len(path)
        while cur < n - 1:
            if (cur & 63) == 0 and self._stop_reason:
                return path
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

    def _join_clusters(self, net: str, ca: dict, cb: dict) -> Track | None:
        """两簇在栅格上已经相邻（A* 起终点同格），但几何上还没连：就近补一段短铜。

        旧版在这里直接返回 ``zero_length`` 判整网失败，导致 5V/VBAT/UART_TX 这类
        「多数焊盘都连上了、只剩最后一对紧邻焊盘」的网络永远布不通。短铜依然要过
        `_register_track` 的硬几何复核，不合法就整网失败（fail-closed）。
        """
        pads_a = [p for p in (ca.get("pads") or []) if p.net == net]
        pads_b = [p for p in (cb.get("pads") or []) if p.net == net]
        if not pads_a or not pads_b:
            return None
        best = None
        for pa in pads_a:
            for pb in pads_b:
                d = geom.distance((pa.x, pa.y), (pb.x, pb.y))
                if best is None or d < best[0]:
                    best = (d, pa, pb)
        _d, pa, pb = best
        li = None
        for name in self.layers:
            if name in (pa.layers or ()) and name in (pb.layers or ()):
                li = name
                break
        if li is None:
            for name in self.layers:
                if name in (pa.layers or ()) or "*" in (list(pa.layers or ()) + list(pb.layers or ())):
                    li = name
                    break
        if li is None:
            li = self.layers[0]
        w = self._width_ov.get(net, self.rules.width(net))
        if _d <= 1e-6:
            return None
        return Track(net=net, layer=li, width=w, points=[(pa.x, pa.y), (pb.x, pb.y)])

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
        if self._needs_rebuild:
            # 上一次提交失败时场里可能还留着「鬼铜」，先重建再继续
            self.build()
            self._needs_rebuild = False
        pads = self.board.pads_of(net)
        added_tracks: list[Track] = []
        added_vias: list[Via] = []
        cache: dict = {}
        attempts = 0
        complete = False
        max_attempts = 2 * max(1, len(pads)) + 3
        while attempts < max_attempts:
            if self._should_stop():
                self._drop_staged(added_tracks, added_vias)
                return {"net": net, "ok": False, "reason": self._stop_reason or "stopped",
                        "tracks": 0, "vias": 0, "stopped": True}
            attempts += 1
            clusters = self._clusters(net)
            if len(clusters) <= 1:
                complete = True
                break
            best = None
            for i in range(len(clusters)):
                for j in range(i + 1, len(clusters)):
                    d = self._cluster_distance(clusters[i], clusters[j])
                    if best is None or d < best[0]:
                        best = (d, i, j)
            if best is None:
                complete = len(clusters) <= 1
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
                # 起终点落在同一格：栅格上两簇已相邻，几何上却还没连。
                # 用一段就近短铜接上（仍要过硬复核），而不是判整网失败。
                one = self._join_clusters(net, clusters[ci], clusters[cj])
                if one is None:
                    self._drop_staged(added_tracks, added_vias)
                    return {"net": net, "ok": False, "reason": "zero_length",
                            "tracks": 0, "vias": 0}
                path = None
                tr, vi = [one], []
            else:
                path = self._smooth(path, net)
                tr, vi = self._commit(net, path)
            if self.opts.hard_check and not all(self._track_legal(t) for t in tr):
                self._drop_staged(added_tracks, added_vias)
                return {"net": net, "ok": False, "reason": "clearance", "tracks": 0, "vias": 0}
            # 孔距复核：同一网络连续两次连接可能把两个孔打得太近（staged 孔不在
            # via_index 里），冲突就禁掉这些落孔格，让 A* 换路线，而不是硬落孔。
            conflicts = self._via_conflicts(vi)
            if conflicts:
                ban = self._via_banned.setdefault(net, set())
                for (bi, bj) in conflicts:
                    ban.add(self.grid.idx(bi, bj))
                self._via_cache.clear()
                continue
            # 只挂到 board 上供下一次 _clusters 看见，不落进距离场/障碍索引
            for t in tr:
                self.board.tracks.append(t)
                added_tracks.append(t)
            for v in vi:
                self.board.vias.append(v)
                added_vias.append(v)
                self._staged_vias.append(v)
            if vi:
                self._via_cache.clear()
        if not complete:
            # 尝试次数用尽仍不连通：绝不能当成布通（旧版这里会误报 ok=True）
            self._drop_staged(added_tracks, added_vias)
            return {"net": net, "ok": False, "reason": "attempts", "tracks": 0, "vias": 0}
        # 成功后统一登记（此刻才 stamp 场、插入空间索引）
        final_tracks = list(added_tracks)
        final_vias = list(added_vias)
        self._drop_staged(added_tracks, added_vias)
        for t in final_tracks:
            if not self._register_track(t):
                # 硬复核失败：摘掉已登记的，整网失败
                self._remove_by_id(final_tracks, final_vias)
                self._needs_rebuild = True
                return {"net": net, "ok": False, "reason": "clearance", "tracks": 0, "vias": 0}
        for v in final_vias:
            if not self._register_via(v):
                # 孔距在提交时被拒（浮点/顺序差异）：整网失败，别落下半张网
                self._remove_by_id(final_tracks, final_vias)
                self._needs_rebuild = True
                return {"net": net, "ok": False, "reason": "hole_to_hole",
                        "tracks": 0, "vias": 0}
        # 最终复核：必须真的只剩一个连通簇。`len(path) <= 1` 曾经被当成
        # “已经连通”，导致 3V3 这种多焊盘网络只连了 4/17 个焊盘也报 routed=1。
        if len(self._clusters(net)) > 1:
            self._remove_by_id(final_tracks, final_vias)
            self._needs_rebuild = True
            return {"net": net, "ok": False, "reason": "incomplete",
                    "tracks": 0, "vias": 0}
        return {"net": net, "ok": True, "tracks": len(final_tracks), "vias": len(final_vias)}

    def _drop_staged(self, tracks: list[Track], vias: list[Via]) -> None:
        """摘掉试布阶段的铜（按对象身份，绝不误删板上等值的既有铜）。"""
        had_vias = bool(vias)
        self._remove_by_id(tracks, vias)
        tracks.clear()
        vias.clear()
        if had_vias:
            self._via_cache.clear()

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

    def _register_via(self, v: Via) -> bool:
        """把过孔登记进板/距离场/孔索引；孔距不够则**拒绝登记**（返回 False）。"""
        if not self._hole_clear(v.x, v.y, v.drill, staged=True):
            return False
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
        return True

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
        # ---- GND：默认交给铺铜（先过滤，进度 total 才是真实要布的网络数） ----
        deferred: list[str] = []
        explicit_gnd = bool(self.opts.only_nets) and \
            any(self._is_gnd(n) for n in self.opts.only_nets)
        if self.opts.gnd_by_pour and not explicit_gnd:
            deferred = sorted(n for n in order if self._is_gnd(n))
            order = [n for n in order if not self._is_gnd(n)]
        order = _dedup(order)
        scope = list(order)
        self._scope = set(scope)
        self._tried_nets = set()
        total_run = len(scope)
        # 进度分母 = 整个任务要布的网络数，而不是「本次 scope」：
        # --nets 调试 / 局部重布只布 2 个网络时，不能因为 2 个都通就报 100%。
        routable_all = [n for n in nets_all
                        if not (self.opts.gnd_by_pour and not explicit_gnd and self._is_gnd(n))]
        if self.opts.progress_total:
            total_all = int(self.opts.progress_total)
        elif self.opts.only_nets:
            total_all = max(len(routable_all), self.opts.progress_base + total_run)
        else:
            total_all = self.opts.progress_base + total_run
        self._progress_total = total_all
        self._write_progress("build", done=0, total=total_run, remaining=scope,
                             force=True, attempted=0)
        self.build()
        # ---- 本轮基线：开始前已有的铜（resume 时这些铜一根都不许删） --------
        self._snapshot_copper()
        self._rolled_back = False
        ok_nets: dict[str, bool] = {}
        tried: dict[str, int] = {}
        queue = list(scope)
        try:
            while queue:
                if self._should_stop():
                    break
                if self.opts.max_nets and len(self._tried_nets) >= self.opts.max_nets:
                    self._stop_reason = "chunk_limit"
                    break
                net = queue.pop(0)
                self._write_progress("routing", net=net, done=len(ok_nets), total=total_run,
                                     remaining=queue, force=True,
                                     attempted=len(self._tried_nets))
                res = self.route_net(net)
                tried[net] = tried.get(net, 0) + 1
                self._tried_nets.add(net)
                if res.get("stopped"):
                    # 把当前网络放回队首，下次 --resume 从这里继续
                    queue.insert(0, net)
                    break
                if res.get("ok"):
                    ok_nets[net] = True
                elif self.opts.ripup and tried[net] <= self.opts.ripup_tries:
                    ripped = self._rip_for(net)
                    if ripped:
                        # 拆的是整网（track+via）：被拆网络的「已布通」状态同时作废，
                        # 否则会出现「结果说布通、板上其实没铜」。
                        for rn in ripped:
                            ok_nets.pop(rn, None)
                        if self._should_stop():
                            # 已经超预算/被取消：不再花几秒重建距离场，直接进收尾清理
                            break
                        # 拆线后必须重建距离场/障碍索引：否则被拆走的铜仍留在场里，
                        # 后续 A* 会被「鬼铜」挡住，表现为怎么拆都布不通（1.1.x 已知问题）。
                        self.build()
                        for rn in ripped:
                            if rn != net and rn not in queue and \
                                    tried.get(rn, 0) < self.opts.ripup_tries:
                                queue.append(rn)
                        queue.insert(0, net)
                        self._write_progress("routing", net=net, done=len(ok_nets),
                                             total=total_run, remaining=queue, force=True,
                                             attempted=len(self._tried_nets))
                        continue
                self._write_progress("routing", net=net, done=len(ok_nets), total=total_run,
                                     remaining=queue, force=True,
                                     attempted=len(self._tried_nets))
        except BaseException:
            # 异常/中断（含工具超时抛出的异常）：先把本轮失败铜回收再往上抛，
            # 绝不把「半张网 + 孤儿孔」留给下一次运行。
            try:
                self._emergency_cleanup(ok_nets)
            except Exception:  # noqa: BLE001
                pass
            raise
        # ---- 收尾 1：清掉「本轮新增、且没布通」的铜（成功的与历史铜保留） ----
        success = {n for n in scope if ok_nets.get(n)}
        cleared_t, cleared_v = self._clean_new_failed(self._scope, success)
        # ---- 收尾 2：零成功回滚到开始前铜（resume 的既有成功铜不丢） --------
        if self.opts.rollback_failed and not success and \
                (self._base_tracks or self._base_vias):
            self._rollback()
        # ---- 收尾 3：失败网络的孤儿过孔（只拆 track 不拆 via 会累积 hole_to_hole）
        orphan_v = self._clean_orphan_vias(self._scope, success)
        routed = sorted(success)
        remaining = [n for n in scope if n not in success]
        remaining_untried = [n for n in remaining if n not in self._tried_nets]
        failed = sorted(remaining)
        partial = bool(self._stop_reason) and bool(remaining)
        resumable = bool(remaining)
        net_stats = self._push_stats(self._base_tracks, self._base_vias)
        done_all = self.opts.progress_base + len(routed)
        if not remaining and done_all >= total_all and not self._stop_reason:
            final_phase = "done"
        elif not remaining:
            # 子集跑完（--nets 调试 / 局部重布）：通的是这几个网络，不是整板
            final_phase = "paused"
        elif self._stop_reason:
            final_phase = "paused"
        else:
            final_phase = "failed"
        pct = 100.0 if final_phase == "done" else \
            round(min(99.9, 100.0 * done_all / max(1, total_all)), 1)
        stats = {
            "ok": not remaining,
            "partial": partial,
            "resumable": resumable,
            "stopped_reason": self._stop_reason,
            "remaining": remaining,
            "remaining_untried": remaining_untried,
            "nets_total": len(nets_all),
            "nets_total_run": total_run,
            "nets_attempted": len(self._tried_nets),
            "nets_routed": len(routed),
            "nets_failed": failed,
            "nets_deferred_to_pour": deferred,
            "neckdown_nets": sorted(self.neckdown_nets),
            **net_stats,
            "cleared_tracks": cleared_t,
            "cleared_vias": cleared_v + orphan_v,
            "rolled_back": self._rolled_back,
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
            "progress_total": total_all,
            "progress": {"phase": final_phase, "done": done_all, "total": total_all,
                         "attempted": len(self._tried_nets), "percent": pct},
        }
        self._finish_progress(final_phase, stats)
        return stats

    _GND_RE = re.compile(r"(?i)(GND|AGND|PGND|DGND|VSS).*")

    def _is_gnd(self, net: str) -> bool:
        return bool(self._GND_RE.fullmatch(net or ""))

    def _rip_for(self, net: str) -> list[str]:
        """拆掉挡路的异网走线——**整网拆**（track + via），且只拆本轮 scope 内的网络。

        策略（Freerouting ``rip_remaining`` 的极简版）：在该网络所有焊盘的包围盒外扩
        10 mm 的走廊里，按「宽度优先」挑最多 6 个非电源网络整网拆掉；被拆网络重新入队。
        电源/GND 不拆（它们本来就最宽，拆了会连带更多）。

        v1.4.0 只拆 track、不拆 via：被拆网络重新入队后若再失败，旧过孔就永远留在板上
        ——真实工程里累积成 240 孔 / 10 条 hole_to_hole。这里按网络整拆，
        并且 resume 时绝不碰 `only_nets`（scope）之外的既有成功铜。
        """
        is_power = lambda n: bool(re.fullmatch(
            r"(?i)(GND|AGND|PGND|DGND|VSS|VCC|VDD|3V3|5V|VBUS|VIN|VOUT).*", n))
        pads = self.board.pads_of(net)
        if not pads:
            return []
        bb = BBox.from_points([(p.x, p.y) for p in pads]).inflate(10.0)
        cands: list[tuple[float, str]] = []
        for t in list(self.board.tracks):
            if t.net == net or is_power(t.net):
                continue
            if self._scope is not None and t.net not in self._scope:
                continue
            if t.bbox().intersects(bb):
                cands.append((t.width, t.net))
        cands.sort(key=lambda x: (-x[0], x[1]))
        victims: list[str] = []
        for (_w, n) in cands:
            if n in victims:
                continue
            victims.append(n)
            if len(victims) >= 6:
                break
        removed: list[str] = []
        for n in victims:
            if self._remove_net_copper(n) > 0:
                removed.append(n)
        return removed


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def _sample(a, b, step):
    L = geom.distance(a, b)
    n = max(1, int(L / step))
    return [(a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n) for k in range(n + 1)]


def _dedup(seq: Iterable[str]) -> list[str]:
    """去重且保持原顺序（进度 remaining / 网络队列共用）。"""
    seen: set[str] = set()
    out: list[str] = []
    for x in seq:
        if x in seen:
            continue
        seen.add(x)
        out.append(x)
    return out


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
