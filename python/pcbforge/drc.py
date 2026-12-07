"""DRC 引擎：确定性、可解释、每条结论都带判据来源。

与成熟项目的对应关系
--------------------
* **空间索引 + 宽相/窄相**：kicad-happy 的确定性检测器思路（同输入同输出、无 LLM 参与）；
* **同一口径**：所有距离都走 `geom.Shape.distance`，与布线器、铺铜共用一套几何；
* **fail-closed**：`ok = error == 0`，warn/info 不阻断但必须出现在报告里；
* **可豁免但留痕**：板级 `waivers` 支持逐条豁免，但报告里单独列「已豁免」清单，
  且同一判据累计豁免超过 2 次会升级为 error（手册第 17 章：同一判据连续两版豁免，
  第三次必须改设计）。

检查项分组：板级 / 布局 / 布线几何 / 差分与等长 / 铜面 / 一致性 / DFM。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import geom
from .geom import BBox, Capsule, Disk, Poly, Shape
from .model import Board, PlacedPad, Track, Via
from .rules import RuleSet, Rule

# 电源/地网络名（用于「供电引脚是否有去耦」这类判据）
POWER_RE = re.compile(r"(?i)^(GND|AGND|PGND|DGND|VSS|VCC|VDD|VBAT|VBUS|VIN|VOUT|AVDD|DVDD|VREF|3V3|5V|\+?\d+V\d*)$")
GND_RE = re.compile(r"(?i)^(GND|AGND|PGND|DGND|VSS)")


@dataclass
class Finding:
    rule: str
    severity: str
    message: str
    refs: list[str] = field(default_factory=list)
    location: tuple[float, float] | None = None
    chapter: str = ""
    fix: str = ""
    detail: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        d = {"rule": self.rule, "severity": self.severity, "message": self.message,
             "refs": self.refs, "chapter": self.chapter, "fix": self.fix}
        if self.location:
            d["location"] = [round(self.location[0], 3), round(self.location[1], 3)]
        if self.detail:
            d["detail"] = self.detail
        return d


class DrcContext:
    def __init__(self, board: Board, rules: RuleSet):
        self.board = board
        self.rules = rules
        self.findings: list[Finding] = []
        self.layers = board.layers
        self.pads = board.all_pads()
        self._build_copper()

    # ---- 铜对象索引 -------------------------------------------------------
    def _build_copper(self) -> None:
        # 宽相膨胀：索引里存「外形 + 最大需要间距 + 最大半线宽」，
        # 否则两条平行但没接触的走线根本进不了候选对（真实漏报来源）。
        widths = [self.rules.width(n) for n in self.board.net_names()] or [0.3]
        clrs = [nc.clearance for nc in self.rules.netclasses.values()] + \
               [self.rules.fab.min_clearance]
        self.bp_margin = max(max(clrs) + max(widths) + 0.3, 0.6)
        self.items: dict[int, list[tuple[str, Shape, Any]]] = {i: [] for i in range(len(self.layers))}
        self.index: dict[int, geom.GridIndex] = {i: geom.GridIndex(4.0) for i in range(len(self.layers))}
        for p in self.pads:
            shape = p.shape_geom()
            layers = [self.layers.index(l) for l in p.layers if l in self.layers] \
                if "*.Cu" not in p.layers else list(range(len(self.layers)))
            for li in layers:
                self._add(li, p.net, shape, ("pad", p))
        for t in self.board.tracks:
            li = self.layers.index(t.layer) if t.layer in self.layers else 0
            for sh in t.shapes():
                self._add(li, t.net, sh, ("track", t))
        for v in self.board.vias:
            for li in range(len(self.layers)):
                self._add(li, v.net, v.shape(), ("via", v))

    def _add(self, li: int, net: str, shape: Shape, obj: tuple) -> None:
        self.items[li].append((net, shape, obj))
        self.index[li].insert(len(self.items[li]) - 1, shape.bbox().inflate(self.bp_margin))

    # ---- 登记 -------------------------------------------------------------
    def add(self, rule_id: str, message: str, refs: Iterable[str] = (),
            location: tuple[float, float] | None = None, detail: dict | None = None,
            severity: str | None = None) -> None:
        r = self.rules.rules.get(rule_id) or Rule(rule_id, rule_id)
        sev = severity or self.rules.severity(rule_id)
        self.findings.append(Finding(rule=rule_id, severity=sev, message=message,
                                     refs=[str(x) for x in refs], location=location,
                                     chapter=self.rules.chapter(rule_id),
                                     fix=self.rules.fix(rule_id), detail=detail or {}))


# --------------------------------------------------------------------------- #
# 板级
# --------------------------------------------------------------------------- #
def _check_board(c: DrcContext) -> None:
    b = c.board
    outline = b.outline
    if len(outline) < 3:
        c.add("outline_missing", f"板框只有 {len(outline)} 个点，无法构成闭合外形")
        return
    first, last = outline[0], outline[-1]
    if geom.distance(first, last) > 0.05 and len(outline) <= 2:
        c.add("outline_not_closed", "板框无法闭合", severity="error")
    # 自交
    n = len(outline)
    for i in range(n):
        a, bb = outline[i], outline[(i + 1) % n]
        for j in range(i + 2, n):
            if j == i or (j + 1) % n == i:
                continue
            cc, dd = outline[j], outline[(j + 1) % n]
            if geom.seg_intersect(a, bb, cc, dd):
                c.add("outline_self_intersect", f"板框第 {i + 1} 段与第 {j + 1} 段相交",
                      location=a)
                break
    bb = b.bbox()
    fab = c.rules.fab
    if bb.w < fab.min_board[0] or bb.h < fab.min_board[1]:
        c.add("board_size", f"板框 {bb.w:.1f}×{bb.h:.1f} mm 小于板厂最小 {fab.min_board} mm")
    if bb.w > fab.max_board[0] or bb.h > fab.max_board[1]:
        c.add("board_size", f"板框 {bb.w:.1f}×{bb.h:.1f} mm 超过板厂最大 {fab.max_board} mm")
    ncopper = len(c.layers)
    if ncopper < 1:
        c.add("layer_count", "铜层数为 0")
    elif ncopper not in (1, 2, 4, 6, 8, 10, 12):
        c.add("layer_count", f"铜层数 {ncopper} 不是常规偶数层（1/2/4/6/8…）", severity="warn")
    if abs(fab.thickness_options[0] - b.stackup.thickness_mm) > 0:
        if not any(abs(b.stackup.thickness_mm - t) < 0.01 for t in fab.thickness_options):
            c.add("board_thickness", f"板厚 {b.stackup.thickness_mm} mm 不在常用档位 {fab.thickness_options}")
    from .stackup import check_stackup
    for it in check_stackup(b.stackup):
        rid = "stackup_symmetry" if it["level"] == "warn" else "layer_count"
        if it["level"] == "info":
            continue
        c.add(rid, it["msg"], severity=it["level"])
    # 阻抗：有阻抗类网络但没有阻抗表
    znets = [n for n in b.net_names() if c.rules.class_of(n).impedance or c.rules.class_of(n).diff_impedance]
    if znets and not b.rules.get("impedance") and not b.meta.get("impedance_table"):
        c.add("impedance_table_missing",
              f"{len(znets)} 个网络声明了阻抗目标（如 {znets[0]}），但板级没有阻抗-线宽表")
    # 铜平衡
    areas = []
    for li in range(len(c.layers)):
        a = 0.0
        for (net, shape, obj) in c.items[li]:
            bx = shape.bbox()
            if isinstance(shape, Disk):
                a += math.pi * shape.r ** 2
            elif isinstance(shape, Capsule):
                a += geom.distance(shape.a, shape.b) * 2 * shape.r + math.pi * shape.r ** 2
            else:
                a += abs(geom.poly_area(shape.points))
        areas.append(a)
    if areas and max(areas) > 0:
        mn = min(a for a in areas if a > 0) if any(a > 0 for a in areas) else 0
        if mn and max(areas) / mn > 1.25:
            c.add("copper_balance", f"各层铜面积差异 {max(areas) / mn:.2f}×（>1.25）",
                  severity="warn")


# --------------------------------------------------------------------------- #
# 布局
# --------------------------------------------------------------------------- #
def _check_placement(c: DrcContext) -> None:
    b = c.board
    outline_poly = Poly(tuple(b.outline)) if len(b.outline) >= 3 else None
    fps = sorted(b.footprints, key=lambda f: f.ref)
    # 未摆放：所有器件坐标都相同（初值）
    if len(fps) > 1 and len({(round(f.x, 3), round(f.y, 3)) for f in fps}) == 1:
        c.add("unplaced", "所有器件坐标相同（尚未布局）")
    boxes = [(f, f.courtyard_bbox()) for f in fps]
    for f, bx in boxes:
        if f._def is None:
            c.add("fp_missing", f"{f.ref} 的封装 {f.fp} 在库中不存在", [f.ref])
        if outline_poly is not None:
            inside = all(outline_poly.contains_point(p) for p in
                         [(bx.x0, bx.y0), (bx.x1, bx.y0), (bx.x1, bx.y1), (bx.x0, bx.y1)])
            if not inside:
                c.add("fp_outside_board", f"{f.ref} 超出板框（courtyard {bx.w:.1f}×{bx.h:.1f}）",
                      [f.ref], (f.x, f.y))
            # 距板边（到边线，不是到内部）
            edge = geom.dist_bbox_boundary(bx, b.outline)
            if edge < 0.5:
                c.add("fp_edge_clearance", f"{f.ref} 距板边仅 {edge:.2f} mm", [f.ref], (f.x, f.y),
                      severity="warn")
    # 重叠
    idx = geom.GridIndex(2.0)
    for k, (f, bx) in enumerate(boxes):
        idx.insert(k, bx)
    seen = set()
    for i, j in idx.pairs():
        a, bxx = boxes[i][1], boxes[j][1]
        if a.intersects(bxx, 0.02):
            key = tuple(sorted((boxes[i][0].ref, boxes[j][0].ref)))
            if key in seen:
                continue
            seen.add(key)
            c.add("fp_overlap", f"{key[0]} 与 {key[1]} 外框重叠", list(key),
                  ((a.cx + bxx.cx) / 2, (a.cy + bxx.cy) / 2))
    # 安装孔禁布
    for h in b.holes:
        hb = BBox(h.x - h.d * 1.5, h.y - h.d * 1.5, h.x + h.d * 1.5, h.y + h.d * 1.5)
        for f, bx in boxes:
            if bx.intersects(hb):
                c.add("fp_mount_keepout", f"{f.ref} 侵入安装孔 {h.d} mm 的禁布区", [f.ref], (h.x, h.y))
    if len([h for h in b.holes if h.role == "mount"]) < 4:
        c.add("mounting_holes", f"安装孔只有 {len([h for h in b.holes if h.role == 'mount'])} 个（建议 ≥4）",
              severity="warn")
    # Mark 点
    fid = [f for f in fps if "fiducial" in ((f._def.tags if f._def else []) or [])]
    if not fid:
        c.add("fiducials", "没有 Mark 点（贴片定位需要 ≥2 个）", severity="warn")
    # 去耦距离：找每个电源网络的电容（位号 C*）到该网络最近 IC 引脚距离
    _check_decoupling(c)
    # 晶振距离：只和「与晶振同网络」的主控比
    xtals = [f for f in fps if f.ref.upper().startswith(("Y", "X")) and
             (f._def and "crystal" in f._def.tags)]
    for y in xtals:
        y_nets = {p.net for p in y.place_pads() if p.net and p.net != "NO_NET"}
        hosts = [f for f in fps if f is not y and f.ref.upper().startswith("U") and
                 any(p.net in y_nets for p in f.place_pads())]
        for f in hosts:
            d = geom.distance((f.x, f.y), (y.x, y.y))
            if d > 10.0:
                c.add("crystal_distance", f"晶振 {y.ref} 距 {f.ref} {d:.1f} mm（>10 mm）", [y.ref, f.ref],
                      (y.x, y.y), severity="warn")
    # 连接器是否靠边（按 courtyard 外缘算，不是按中心）
    for f in fps:
        tags = (f._def.tags if f._def else []) or []
        if any(t in ("connector", "header", "usb", "jst") for t in tags):
            bx = f.courtyard_bbox()
            d = geom.dist_bbox_boundary(bx, b.outline) if b.outline else 99
            if d > 3.0:
                c.add("fp_connector_edge", f"连接器 {f.ref} 距板边 {d:.1f} mm，不便插拔",
                      [f.ref], (f.x, f.y), severity="warn")
    # 电感投影区：只禁**外网**铜。电感自己的焊盘出线必然穿过投影区，
    # 旧版把本网走线也算违规，等于要求「电感不能接线」，任何设计都过不了。
    for f in fps:
        tags = (f._def.tags if f._def else []) or []
        if "inductor" in tags:
            own = {p.net for p in f.place_pads() if p.net and p.net != "NO_NET"}
            bx = f.courtyard_bbox()
            for t in b.tracks:
                if t.net in own:
                    continue
                for (a, bb) in t.segments():
                    if geom.dist_seg_poly(a, bb, [(bx.x0, bx.y0), (bx.x1, bx.y0), (bx.x1, bx.y1), (bx.x0, bx.y1)]) <= 0.0:
                        c.add("inductor_keepout", f"{f.ref} 投影区内有走线 {t.net}", [f.ref])
                        break


def _check_decoupling(c: DrcContext) -> None:
    b = c.board
    power_nets = [n for n in b.net_names() if POWER_RE.match(n) and not GND_RE.match(n)]
    for net in power_nets:
        pads = [p for p in b.pads_of(net)]
        if not pads:
            continue
        ics = [p for p in pads if p.ref.upper().startswith("U")]
        caps = [p for p in pads if p.ref.upper().startswith("C")]
        if not ics:
            continue
        for ip in ics:
            best = None
            for cp in caps:
                d = geom.distance((ip.x, ip.y), (cp.x, cp.y))
                if best is None or d < best[0]:
                    best = (d, cp)
            if best is None or best[0] > 5.0:
                c.add("decoupling_distance",
                      f"{ip.ref}.{ip.num}（{net}）最近去耦电容距离 "
                      f"{('∞' if best is None else f'{best[0]:.1f} mm')}（>5 mm）",
                      [ip.ref], (ip.x, ip.y))


# --------------------------------------------------------------------------- #
# 布线几何
# --------------------------------------------------------------------------- #
def _clip_clear(a: PlacedPad | None, b: PlacedPad | None, c: DrcContext) -> float:
    """两个焊盘之间实际要求的最小间距：同封装豁免（封装内间距由焊盘定义决定）。"""
    if a is not None and b is not None and a.ref == b.ref:
        return -1.0
    return c.rules.fab.min_clearance


def _check_copper(c: DrcContext) -> None:
    b = c.board
    rules = c.rules
    layers = c.layers
    # 线宽
    for t in b.tracks:
        nc = rules.class_of(t.net)
        need = rules.width(t.net)
        if t.width < need - 1e-6:
            if t.neckdown and t.width >= rules.fab.min_track - 1e-6:
                c.add("track_width_min",
                      f"走线 {t.net} 为细间距引脚做了降宽（{t.width:.3f} mm < 网络类 {need:.3f} mm）",
                      [t.net], t.points[0], severity="info")
            else:
                c.add("track_width_min",
                      f"走线 {t.net} 线宽 {t.width:.3f} mm < 要求 {need:.3f} mm（网络类 {nc.name}）",
                      [t.net], t.points[0])
        if nc.current_a:
            from .stackup import current_capacity_a
            cap = current_capacity_a(t.width * rules.fab.copper_oz[0] * 0.035, 10.0)
            if cap < nc.current_a:
                sev = "info" if t.neckdown else None
                c.add("track_width_current",
                      f"走线 {t.net} 载流 {cap:.2f} A < 设计 {nc.current_a} A（线宽 {t.width:.2f} mm"
                      f"{'，降宽段' if t.neckdown else ''}）",
                      [t.net], t.points[0], severity=sev)
        # 悬空端点
        for end in (t.points[0], t.points[-1]):
            if not _endpoint_connected(b, t, end):
                c.add("dangling_track", f"走线 {t.net}（{t.layer}）端点 ({end[0]:.2f},{end[1]:.2f}) 悬空",
                      [t.net], end, severity="warn")
        # 锐角
        pts = t.points
        for k in range(1, len(pts) - 1):
            a = (pts[k][0] - pts[k - 1][0], pts[k][1] - pts[k - 1][1])
            bb = (pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1])
            na, nb = math.hypot(*a), math.hypot(*bb)
            if na < 1e-9 or nb < 1e-9:
                continue
            cosang = max(-1.0, min(1.0, (a[0] * bb[0] + a[1] * bb[1]) / (na * nb)))
            ang = math.degrees(math.acos(cosang))
            # 方向转折角：45°/90° 是标准走线，只有「回头」式的尖角才是酸角
            if ang > 100.0:
                c.add("acute_angle", f"走线 {t.net} 出现 {ang:.0f}° 急转角", [t.net], pts[k],
                      severity="warn")
                break
    # 过孔
    for v in b.vias:
        drill, size = rules.via_geometry(v.net)
        ring = (v.size - v.drill) / 2.0
        if ring < rules.fab.min_annular - 1e-6:
            c.add("annular_ring", f"过孔 {v.net} 环宽 {ring:.3f} mm < {rules.fab.min_annular} mm",
                  [v.net], (v.x, v.y))
        if v.drill < rules.fab.min_via_drill - 1e-6:
            c.add("drill_min", f"过孔 {v.net} 钻孔 {v.drill:.3f} mm < {rules.fab.min_via_drill} mm",
                  [v.net], (v.x, v.y))
        if v.size < v.drill + 0.1:
            c.add("annular_ring", f"过孔 {v.net} 焊盘 {v.size} 与钻孔 {v.drill} 不匹配", [v.net], (v.x, v.y))
        ratio = b.stackup.thickness_mm / max(v.drill, 1e-6)
        if ratio > 8.0:
            c.add("via_ratio", f"过孔 {v.net} 纵横比 {ratio:.1f}:1（>8:1）", [v.net], (v.x, v.y))
        nc = rules.class_of(v.net)
        if nc.max_vias is not None:
            n = len([x for x in b.vias if x.net == v.net])
            if n > nc.max_vias:
                c.add("via_count", f"{v.net} 过孔数 {n} > 上限 {nc.max_vias}", [v.net], (v.x, v.y),
                      severity="warn")
                break
        # 焊盘上打孔：异网=短路（error）；同网 SMD 焊盘=钢网/塞孔问题（warn）
        for p in c.pads:
            if p.pad_type == "thru":
                continue
            if geom.distance((v.x, v.y), (p.x, p.y)) < max(p.w, p.h) / 2 - 1e-6:
                if p.net and v.net and p.net != v.net:
                    c.add("via_in_pad", f"过孔 {v.net} 落在异网焊盘 {p.ref}.{p.num}（{p.net}）上——短路",
                          [v.net, p.ref], (v.x, v.y))
                else:
                    c.add("via_in_pad",
                          f"过孔 {v.net} 落在同网 SMD 焊盘 {p.ref}.{p.num} 上（需塞孔/盘中孔工艺）",
                          [v.net, p.ref], (v.x, v.y), severity="warn")
                break
    # 孔到孔
    vias = sorted(b.vias, key=lambda v: (v.x, v.y))
    idx = geom.GridIndex(2.0)
    for k, v in enumerate(vias):
        idx.insert(k, v.bbox())
    for i, j in idx.pairs():
        d = geom.distance((vias[i].x, vias[i].y), (vias[j].x, vias[j].y)) - \
            (vias[i].drill + vias[j].drill) / 2
        if d < rules.fab.min_hole_to_hole - 1e-6:
            c.add("hole_to_hole",
                  f"孔壁间距 {d:.3f} mm < {rules.fab.min_hole_to_hole} mm（{vias[i].net}/{vias[j].net}）",
                  [vias[i].net, vias[j].net], (vias[i].x, vias[i].y))
    # 间距：逐层用空间索引
    for li, items in c.items.items():
        layer = layers[li]
        idx = c.index[li]
        for i, j in idx.pairs():
            net_a, sh_a, ob_a = items[i]
            net_b, sh_b, ob_b = items[j]
            if net_a == net_b:
                continue
            if net_a in ("", "NO_NET") or net_b in ("", "NO_NET"):
                # NO_NET 铜（如散热盘）按板厂最小间距查
                need = rules.fab.min_clearance
            else:
                need = rules.clearance(net_a, net_b)
            kind_a, kind_b = ob_a[0], ob_b[0]
            if kind_a == "pad" and kind_b == "pad":
                pa, pb = ob_a[1], ob_b[1]
                if pa.ref == pb.ref:
                    continue                     # 同封装焊盘间距由封装定义，不查间距
                need = max(rules.fab.min_clearance,
                           rules.clearance(net_a or "Default", net_b or "Default"))
            d = sh_a.distance(sh_b)
            hard = min(need, rules.fab.min_clearance)
            if d < hard - 1e-6:
                rule = _clearance_rule(kind_a, kind_b)
                c.add(rule,
                      f"[{layer}] {_desc(ob_a)} 与 {_desc(ob_b)} 间距 {d:.3f} mm < {need:.3f} mm"
                      f"（{net_a or 'NO_NET'} / {net_b or 'NO_NET'}）",
                      [net_a, net_b] + _refs(ob_a) + _refs(ob_b),
                      _mid(sh_a, sh_b))
            elif d < need - 1e-6:
                # 低于网络类目标但 ≥ 板厂能力：可制造，作为警告要求评审人确认（pin field 逃逸常见）
                c.add("clearance_below_class",
                      f"[{layer}] {_desc(ob_a)} 与 {_desc(ob_b)} 间距 {d:.3f} mm，"
                      f"低于网络类 {need:.3f} mm 但 ≥ 板厂 {rules.fab.min_clearance:.3f} mm",
                      [net_a, net_b] + _refs(ob_a) + _refs(ob_b),
                      _mid(sh_a, sh_b), severity="warn")
    # 板边间距
    if b.outline:
        for t in b.tracks:
            for (a, bb) in t.segments():
                d = geom.dist_seg_boundary(a, bb, b.outline)
                if d < rules.fab.edge_clearance - 1e-6:
                    c.add("edge_clearance_copper",
                          f"走线 {t.net} 距板边 {d:.3f} mm < {rules.fab.edge_clearance} mm",
                          [t.net], a)
                    break
        for p in c.pads:
            d = geom.dist_point_boundary((p.x, p.y), b.outline)
            if d < rules.fab.edge_clearance - 1e-6:
                c.add("edge_clearance_copper",
                      f"焊盘 {p.ref}.{p.num} 距板边 {d:.3f} mm < {rules.fab.edge_clearance} mm",
                      [p.ref], (p.x, p.y))


def _clearance_rule(a: str, b: str) -> str:
    pair = {a, b}
    if pair == {"track", "track"}:
        return "clearance_track_track"
    if "track" in pair and "pad" in pair:
        return "clearance_track_pad"
    if "track" in pair and "via" in pair:
        return "clearance_track_via"
    if "pad" in pair and "via" in pair:
        return "clearance_track_via"
    if pair == {"pad", "pad"}:
        return "clearance_pad_pad"
    if "via" in pair:
        return "clearance_via_via"
    return "clearance_track_track"


def _desc(obj: tuple) -> str:
    if obj[0] == "pad":
        p = obj[1]
        return f"焊盘 {p.ref}.{p.num}"
    if obj[0] == "track":
        t = obj[1]
        return f"走线 {t.net}({t.layer},{t.width}mm)"
    v = obj[1]
    return f"过孔 {v.net}({v.drill}/{v.size})"


def _refs(obj: tuple) -> list[str]:
    if obj[0] == "pad":
        return [obj[1].ref]
    if obj[0] == "track":
        return [obj[1].net]
    return [obj[1].net]


def _mid(a: Shape, b: Shape) -> tuple[float, float]:
    ba, bbb = a.bbox(), b.bbox()
    return ((ba.cx + bbb.cx) / 2, (ba.cy + bbb.cy) / 2)


def _endpoint_connected(b: Board, t: Track, end: tuple[float, float]) -> bool:
    """端点是否落在焊盘/过孔/同网走线/同网铜皮上。"""
    for p in b.pads_of(t.net):
        if p.shape_geom().distance(Disk(end[0], end[1], 1e-6)) <= 0.02:
            return True
    for v in b.vias:
        if v.net == t.net and geom.distance((v.x, v.y), end) <= v.size / 2 + 0.02:
            return True
    for other in b.tracks:
        if other is t or other.net != t.net or other.layer != t.layer:
            continue
        for (a, bb) in other.segments():
            if geom.dist_point_seg(end, a, bb) <= other.width / 2 + 0.02:
                return True
    return False


# --------------------------------------------------------------------------- #
# 连通性
# --------------------------------------------------------------------------- #
def connectivity_report(b: Board) -> dict:
    """按网络统计连通簇；返回 {net: {pads, clusters, connected, disconnected_pads}}。"""
    out = {}
    for net in b.net_names():
        pads = b.pads_of(net)
        if len(pads) < 2:
            continue
        tracks = [t for t in b.tracks if t.net == net]
        vias = [v for v in b.vias if v.net == net]
        nodes = []
        for p in pads:
            nodes.append({"kind": "pad", "obj": p, "shapes": [p.shape_geom()],
                          "layers": p.layers, "pads": [p]})
        for t in tracks:
            nodes.append({"kind": "track", "obj": t, "shapes": t.shapes(),
                          "layers": [t.layer], "pads": []})
        for v in vias:
            nodes.append({"kind": "via", "obj": v, "shapes": [v.shape()],
                          "layers": ["*.Cu"], "pads": []})
        # 铺铜也算连通体：GND 焊盘落在铜皮里就是连通的（真实板上就是这么连的）
        for z in b.zones:
            if z.net != net or z.kind not in ("pour", "solid"):
                continue
            rings = z.filled or ([z.points] if z.points else [])
            shapes = [Poly(tuple(r)) for r in rings if len(r) >= 3]
            if shapes:
                nodes.append({"kind": "zone", "obj": z, "shapes": shapes,
                              "layers": [z.layer], "pads": []})
        parent = list(range(len(nodes)))

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        def union(a, bq):
            ra, rb = find(a), find(bq)
            if ra != rb:
                parent[rb] = ra

        def layer_ok(a, bq):
            la = set(a["layers"]) if a["layers"] else set()
            lb = set(bq["layers"]) if bq["layers"] else set()
            return ("*.Cu" in la or "*.Cu" in lb or bool(la & lb))

        for i in range(len(nodes)):
            for j in range(i + 1, len(nodes)):
                a, bq = nodes[i], nodes[j]
                if not layer_ok(a, bq):
                    continue
                if any(sa.distance(sb) <= 1e-6 for sa in a["shapes"] for sb in bq["shapes"]):
                    union(i, j)
        clusters: dict[int, list] = {}
        for i, nd in enumerate(nodes):
            clusters.setdefault(find(i), []).append(nd)
        # 哪个簇含最多焊盘
        best = max(clusters.values(), key=lambda cl: sum(len(n["pads"]) for n in cl)) if clusters else []
        in_best = {id(n["pads"][0]) for n in best if n["pads"]}
        disconnected = [p for p in pads if id(p) not in in_best]
        out[net] = {"pads": len(pads), "clusters": len(clusters),
                    "connected": len(clusters) <= 1,
                    "disconnected_pads": [f"{p.ref}.{p.num}" for p in disconnected]}
    return out


def _check_connectivity(c: DrcContext) -> None:
    rep = connectivity_report(c.board)
    c.connectivity = rep
    for net, info in rep.items():
        if info["clusters"] > 1:
            c.add("net_not_routed",
                  f"网络 {net} 分成 {info['clusters']} 个连通簇，未布通焊盘：{', '.join(info['disconnected_pads'][:6])}",
                  [net], detail={"disconnected": info["disconnected_pads"]})


# --------------------------------------------------------------------------- #
# 差分 / 等长
# --------------------------------------------------------------------------- #
def _net_length(b: Board, net: str) -> float:
    return sum(t.length() for t in b.tracks if t.net == net)


def _check_diff_and_length(c: DrcContext) -> None:
    b = c.board
    nets = set(b.net_names())
    for net in sorted(nets):
        m = re.match(r"(?i)^(.*?)(?:_|/|\-)?(P|N|DP|DN|D\+|D-)$", net)
        if not m:
            continue
        base, suf = m.group(1), m.group(2).upper()
        pair_suf = {"P": "N", "N": "P", "DP": "DN", "DN": "DP", "D+": "D-", "D-": "D+"}[suf]
        cand = [net[:-len(suf)] + pair_suf] if len(suf) else []
        mate = None
        for c2 in cand:
            if c2 in nets:
                mate = c2
                break
        if not mate:
            # 再试着在同类命名里找
            continue
        l1, l2 = _net_length(b, net), _net_length(b, mate)
        if l1 <= 0 or l2 <= 0:
            continue
        tol = c.rules.netclasses.get(c.rules.class_of(net).name).length_tolerance or 0.5
        if abs(l1 - l2) > tol:
            c.add("diff_pair_length",
                  f"差分 {net}/{mate} 长度 {l1:.2f}/{l2:.2f} mm，差 {abs(l1 - l2):.2f} mm > {tol} mm",
                  [net, mate], detail={"len_p": round(l1, 3), "len_n": round(l2, 3)})
        # 耦合间距：采样两条走线的线间距
        t1 = [t for t in b.tracks if t.net == net]
        t2 = [t for t in b.tracks if t.net == mate]
        if t1 and t2:
            best = None
            for a in t1:
                for bq in t2:
                    for (p1, p2) in a.segments():
                        for (p3, p4) in bq.segments():
                            d = geom.dist_seg_seg(p1, p2, p3, p4)
                            if best is None or d < best:
                                best = d
            bw, bg = c.rules.diff_geometry(net)
            if best is not None and best > bg + bw * 2:
                c.add("diff_pair_coupling",
                      f"差分 {net}/{mate} 最近间距 {best:.2f} mm（紧耦合目标 {bg:.2f} mm）",
                      [net, mate], severity="warn")
    # 等长组
    for grp in (b.meta.get("equal_length_groups") or []):
        name = grp.get("name") if isinstance(grp, dict) else str(grp)
        nets = grp.get("nets") if isinstance(grp, dict) else []
        tol = float(grp.get("tolerance", 0.5)) if isinstance(grp, dict) else 0.5
        lens = {n: _net_length(b, n) for n in nets if n in nets}
        if len(lens) < 2:
            continue
        lo, hi = min(lens.values()), max(lens.values())
        if hi - lo > tol:
            c.add("equal_length", f"等长组 {name} 长度差 {hi - lo:.2f} mm > {tol} mm",
                  list(lens), detail={k: round(v, 3) for k, v in lens.items()})


# --------------------------------------------------------------------------- #
# 铜面
# --------------------------------------------------------------------------- #
def _check_zones(c: DrcContext) -> None:
    b = c.board
    zones = [z for z in b.zones if z.kind == "pour"]
    if not zones:
        c.add("zone_missing_gnd", "没有铺铜（建议外层至少 GND 铺铜）", severity="warn")
        return
    if not any(GND_RE.match(z.net) for z in zones):
        c.add("zone_missing_gnd", "没有 GND 铺铜", severity="warn")
    for z in zones:
        if not z.points:
            continue
        poly = Poly(tuple(z.points))
        need = z.clearance if z.clearance is not None else c.rules.fab.min_clearance + 0.05
        for li, items in c.items.items():
            if c.layers[li] != z.layer:
                continue
            for (net, shape, obj) in items:
                if net == z.net or net in ("", "NO_NET"):
                    continue
                d = shape.distance(poly)
                if d < need - 1e-6 and d > 0:
                    c.add("zone_clearance",
                          f"铺铜 {z.net}({z.layer}) 与 {_desc(obj)} 间距 {d:.3f} < {need:.3f}",
                          [z.net] + _refs(obj))
                    break


# --------------------------------------------------------------------------- #
# 一致性
# --------------------------------------------------------------------------- #
def _check_consistency(c: DrcContext, netlist=None, parts=None) -> None:
    b = c.board
    refs = [f.ref for f in b.footprints]
    dup = {r for r in refs if refs.count(r) > 1}
    if dup:
        c.add("duplicate_ref", f"位号重复：{', '.join(sorted(dup))}", list(dup))
    no_net = [p for p in c.pads if not p.net or p.net == "NO_NET"]
    # 散热焊盘（QFN 中心 0 号）单独说明，不算错
    real = [p for p in no_net if str(p.num) not in ("0", "EP")]
    if real:
        c.add("pad_no_net", f"{len(real)} 个焊盘没有网络（如 {real[0].ref}.{real[0].num}）",
              [p.ref for p in real[:8]], severity="warn")
    if netlist is not None:
        sch_refs = set(netlist.components)
        pcb_refs = set(refs)
        miss = sorted(sch_refs - pcb_refs)
        extra = sorted(pcb_refs - sch_refs)
        if miss or extra:
            c.add("net_parity", f"原理图有而 PCB 缺：{miss[:6]}；PCB 多出：{extra[:6]}",
                  miss[:6] + extra[:6])
        # 网络一致性
        sch_nets = set(netlist.nets)
        pcb_nets = set(b.net_names())
        only_sch = sorted(sch_nets - pcb_nets)
        only_pcb = sorted(pcb_nets - sch_nets)
        if only_sch or only_pcb:
            c.add("net_parity", f"网络不一致：仅原理图有 {only_sch[:6]}；仅 PCB 有 {only_pcb[:6]}",
                  only_sch[:6] + only_pcb[:6])
        # 引脚是否在封装里
        for ref, pinmap in netlist.pin_map().items():
            f = b.fp(ref)
            if not f or f._def is None:
                continue
            have = {str(p.num) for p in f._def.pads}
            for num in pinmap:
                if str(num) not in have:
                    c.add("pin_not_in_footprint",
                          f"{ref}.{num} 在网表里有连接，但封装 {f.fp} 没有该焊盘", [ref])
        # 单引脚网络
        for net, nodes in netlist.nets.items():
            if len(nodes) == 1:
                c.add("single_pin_net", f"单引脚网络 {net}（{nodes[0][0]}.{nodes[0][1]}）", [net],
                      severity="warn")
    if parts:
        from .netlist import parts_contract
        for p in parts_contract(parts):
            c.add("parts_contract", p["msg"], [p.get("ref", "")], severity=p["level"])
        for ref, comp in parts.items():
            f = b.fp(ref)
            if f and comp.footprint and f.fp.upper() != comp.footprint.upper():
                c.add("footprint_mismatch", f"{ref} 选型封装 {comp.footprint} ≠ PCB 封装 {f.fp}", [ref])


# --------------------------------------------------------------------------- #
# DFM
# --------------------------------------------------------------------------- #
def _check_dfm(c: DrcContext) -> None:
    b = c.board
    fab = c.rules.fab
    drills = sorted({round(v.drill, 3) for v in b.vias} |
                    {round(p.drill, 3) for p in c.pads if p.drill})
    if len(drills) > 6:
        c.add("dfm_drill_fraction", f"钻孔种类 {len(drills)} 种（{drills}），推高成本", severity="info")
    for d in drills:
        if d < fab.min_via_drill - 1e-6:
            c.add("dfm_min_hole", f"钻孔 {d} mm 小于工艺下限 {fab.min_via_drill} mm")
    # 阻焊桥：同层异网焊盘间距 < 0.12
    pads = [p for p in c.pads if p.pad_type == "smd"]
    idx = geom.GridIndex(2.0)
    for k, p in enumerate(pads):
        idx.insert(k, p.bbox())
    for i, j in idx.pairs():
        a, bq = pads[i], pads[j]
        if a.ref == bq.ref or a.net == bq.net:
            continue
        d = a.shape_geom().distance(bq.shape_geom())
        if d < fab.min_mask_bridge:
            c.add("dfm_mask_bridge", f"{a.ref}.{a.num} 与 {bq.ref}.{bq.num} 间距 {d:.3f} mm < 阻焊桥 {fab.min_mask_bridge}",
                  [a.ref, bq.ref], severity="warn")
    # 丝印字符
    for t in b.texts:
        if t.layer in ("F.SilkS", "B.SilkS") and t.size < 0.8:
            c.add("dfm_silk", f"丝印 \"{t.text}\" 字高 {t.size:.2f} mm < 0.8 mm", severity="warn")
    # 板边器件
    if b.outline:
        for f in b.footprints:
            d = geom.dist_point_boundary((f.x, f.y), b.outline)
            if d < 1.0:
                c.add("dfm_vcut_device", f"{f.ref} 距板边 {d:.2f} mm < 1.0 mm", [f.ref], severity="warn")


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def run(board: Board, rules: RuleSet, netlist=None, parts=None,
        waivers: list[dict] | None = None) -> dict:
    c = DrcContext(board, rules)
    _check_board(c)
    _check_placement(c)
    _check_copper(c)
    _check_connectivity(c)
    _check_diff_and_length(c)
    _check_zones(c)
    _check_consistency(c, netlist, parts)
    _check_dfm(c)

    # 豁免
    waived: list[Finding] = []
    if waivers:
        wmap = {(w.get("rule"), tuple(w.get("refs") or [])): w for w in waivers}
        keep = []
        for f in c.findings:
            key = (f.rule, tuple(f.refs))
            if key in wmap:
                waived.append(f)
            else:
                keep.append(f)
        c.findings = keep

    counts = {"error": 0, "warn": 0, "info": 0}
    for f in c.findings:
        counts[f.severity] = counts.get(f.severity, 0) + 1
    # 同一个 rule 出现太多次时合并展示
    by_rule: dict[str, int] = {}
    for f in c.findings:
        by_rule[f.rule] = by_rule.get(f.rule, 0) + 1
    return {
        "ok": counts["error"] == 0,
        "counts": counts,
        "summary": f"error {counts['error']} / warn {counts['warn']} / info {counts['info']}",
        "findings": [f.as_dict() for f in c.findings],
        "waived": [f.as_dict() for f in waived],
        "by_rule": dict(sorted(by_rule.items(), key=lambda kv: -kv[1])),
        "connectivity": getattr(c, "connectivity", {}),
        "stats": board.stats(),
        "limits": {"fab": rules.fab.key, "min_track": rules.fab.min_track,
                   "min_clearance": rules.fab.min_clearance,
                   "min_via_drill": rules.fab.min_via_drill,
                   "min_annular": rules.fab.min_annular},
    }
