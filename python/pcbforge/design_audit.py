"""工程规范审计：把“好看/好焊/好修/好布线”落成可核条目。

与 DRC 的分工：
* DRC 判“电气/几何是否违规”；
* 本模块判“工程习惯是否达标”：无源器件同向对齐、接口集中、调试/测试点、
  板框圆角、功率回路、模拟/功率隔离、大电流过孔、散热铜皮、对称电路。

这些条目默认是 **warn**，除非会造成明确装配/焊接/调试阻断；P6/P8 会把它作为
“设计质量证据”展示，PCB 评审子智能体必须逐条核对，不能主 AI 自评。
"""
from __future__ import annotations

import math
import re
from typing import Any

from . import geom
from .geom import BBox
from .model import Board


def _fp_bbox(f):
    try:
        return f.courtyard_bbox()
    except Exception:  # noqa: BLE001
        return None


def _is_ic(f) -> bool:
    return bool(re.match(r"^(U|IC|MCU)\d", str(f.ref), re.I))


def _is_passive(f) -> bool:
    return bool(re.match(r"^[RCL]\d", str(f.ref), re.I))


def _center(b: BBox):
    return b.cx, b.cy


def _ang(angle: float) -> float:
    return abs(float(angle)) % 180.0


def _check_passives(board: Board) -> dict:
    ps = [f for f in board.footprints if _is_passive(f)]
    if len(ps) < 8:
        return {"id": "passive_alignment", "severity": "info", "ok": True,
                "msg": f"无源器件 {len(ps)} 颗，样本太少，不判对齐"}
    horiz = sum(1 for f in ps if _ang(f.angle) < 10 or abs(_ang(f.angle) - 180) < 10)
    vert = sum(1 for f in ps if abs(_ang(f.angle) - 90) < 10)
    off = len(ps) - horiz - vert
    bad = off > max(2, len(ps) * 0.08) or (horiz and vert and min(horiz, vert) > len(ps) * 0.25)
    msg = f"无源 {len(ps)}：水平 {horiz} / 垂直 {vert} / 斜放 {off}"
    if bad:
        msg += "；同规格阻容应同向成排，斜放会增加贴片/AOI/返修成本"
    return {"id": "passive_alignment", "severity": "warn" if bad else "info",
            "ok": not bad, "msg": msg,
            "evidence": "board.json footprints angle/坐标"}


def _check_connector_sides(board: Board) -> dict:
    from .place import is_connector
    conns = [f for f in board.footprints if is_connector(f)]
    if len(conns) < 4:
        return {"id": "connector_sides", "severity": "info", "ok": True,
                "msg": f"连接器 {len(conns)} 个，样本少"}
    bb = board.bbox()
    sides = []
    for f in conns:
        b = _fp_bbox(f)
        if not b:
            continue
        d = {"left": b.x0 - bb.x0, "right": bb.x1 - b.x1,
             "bottom": b.y0 - bb.y0, "top": bb.y1 - b.y1}
        sides.append(min(d, key=d.get))
    uniq = sorted(set(sides))
    ok = len(uniq) <= 2
    return {"id": "connector_sides", "severity": "warn" if not ok else "info",
            "ok": ok,
            "msg": f"连接器分布在 {len(uniq)} 个板边（{', '.join(uniq)}）；"
                   + ("接口分散，外壳/线束/装配会变复杂" if not ok else "接口集中"),
            "evidence": "board.json connectors 的贴边位置"}


def _check_debug(board: Board) -> dict:
    refs = {str(f.ref).upper() for f in board.footprints}
    ics = [f for f in board.footprints if _is_ic(f)]
    nets = {str(n).upper() for n in board.net_names()}
    # 没有 MCU/复位网络的小测试板不强行要求复位/BOOT（避免误伤简单板）
    if not ics and not any(n in nets for n in ("RESET", "BOOT5", "BOOT")):
        return {"id": "debug_provision", "severity": "info", "ok": True,
                "msg": "未识别到 MCU/复位网络，跳过调试配套"}
    # 物理按键/测试点才算；只有网络名不算（当前 2027 就是“有 RESET 网络但没有复位键”）。
    has_reset = any(r.startswith(("SW", "KEY", "BTN")) for r in refs)
    has_boot = any(r.startswith(("SW", "KEY", "BTN")) for r in refs)
    try:
        reset_refs = {p.ref.upper() for p in board.pads_of("RESET")}
        boot_refs = {p.ref.upper() for p in board.pads_of("BOOT5")}
        has_reset = has_reset or bool(reset_refs & {r for r in refs if r.startswith("TP")})
        has_boot = has_boot or bool(boot_refs & {r for r in refs if r.startswith("TP")})
    except Exception:  # noqa: BLE001
        pass
    tps = [r for r in refs if r.startswith("TP")]
    ok = has_reset and has_boot and len(tps) >= 3
    missing = []
    if not has_reset:
        missing.append("复位按键/RESET 测试点")
    if not has_boot:
        missing.append("BOOT/下载选择")
    if len(tps) < 3:
        missing.append(f"测试点仅 {len(tps)} 个（建议电源/时钟/关键采样各 1）")
    return {"id": "debug_provision", "severity": "error" if not ok else "info",
            "ok": ok,
            "msg": ("调试配套齐全" if ok else "调试配套缺少：" + "、".join(missing)),
            "evidence": "board.json refs / net names"}


def _check_rounded(board: Board) -> dict:
    if board.corners_radius and board.corners_radius > 0.2:
        return {"id": "rounded_outline", "severity": "info", "ok": True,
                "msg": f"板框圆角 R={board.corners_radius:g} mm"}
    pts = list(board.outline or [])
    if len(pts) < 4:
        return {"id": "rounded_outline", "severity": "warn", "ok": False,
                "msg": "板框点数不足，无法判断圆角"}
    # 矩形四角 90°；有圆角时 outline 会变成多点近似
    if len(pts) <= 4:
        return {"id": "rounded_outline", "severity": "warn", "ok": False,
                "msg": "板框为直角矩形；建议默认 R≥1 mm，防崩边/割线/划伤",
                "evidence": "board.json outline"}
    return {"id": "rounded_outline", "severity": "info", "ok": True,
            "msg": f"板框为 {len(pts)} 点外形（已含圆角/异形）"}


def _check_analog_power(board: Board) -> dict:
    ics = [f for f in board.footprints if _is_ic(f)]
    power = [f for f in board.footprints if re.match(r"^(U1|L\d|Q\d|D\d)", f.ref, re.I)]
    analog = [f for f in ics if f.ref.upper() in ("U3",)]
    if not analog:
        return {"id": "analog_power_separation", "severity": "info", "ok": True,
                "msg": "未识别到模拟 IC（U3），跳过"}
    bad = []
    for a in analog:
        ba = _fp_bbox(a)
        if not ba:
            continue
        for p in power:
            if p.ref == a.ref:
                continue
            bp = _fp_bbox(p)
            if not bp:
                continue
            d = geom.distance(_center(ba), _center(bp))
            if d < 3.0:
                bad.append((a.ref, p.ref, round(d, 2)))
    return {"id": "analog_power_separation", "severity": "warn" if bad else "info",
            "ok": not bad,
            "msg": ("模拟/功率间距不足：" + "、".join(f"{a}-{b} {d}mm" for a, b, d in bad[:4])
                    if bad else "模拟 IC 与功率器件已拉开"),
            "evidence": "board.json U3 与 U1/L1/Q/D 中心距"}


def _check_power_loop(board: Board) -> dict:
    # 关注 U1(Buck) 的输入/输出电容：VBAT_IN / 5V 网络上最近的 2 颗电容
    issues = []
    for ref, net in (("U1", "VBAT_IN"), ("U1", "5V"), ("U2", "5V"), ("U2", "3V3")):
        u = board.fp(ref)
        if not u:
            continue
        pads = [p for p in board.pads_of(net) if p.ref != ref]
        if not pads:
            continue
        try:
            ub = u.courtyard_bbox()
        except Exception:  # noqa: BLE001
            continue
        ds = sorted((geom.distance((p.x, p.y), _center(ub)), p.ref, p.num) for p in pads)
        if ds and ds[0][0] > 5.0:
            issues.append(f"{ref}.{net} 最近旁路 {ds[0][1]}.{ds[0][2]} {ds[0][0]:.1f}mm")
    ok = not issues
    return {"id": "power_loop", "severity": "warn" if issues else "info", "ok": ok,
            "msg": ("电源旁路回路过长：" + "；".join(issues[:4]) if issues
                    else "电源输入/输出旁路就近"),
            "evidence": "board.json U1/U2 与电源网络电容坐标"}


def _check_power_vias(board: Board) -> dict:
    power = re.compile(r"(?i)(VBAT|VBUS|5V|3V3|VCC|VDD|SERVO_V|MOT_)")
    rows = []
    for v in board.vias:
        if power.search(str(v.net)) and v.drill < 0.4 - 1e-9:
            rows.append(f"{v.net} 孔 drill={v.drill}mm")
    return {"id": "power_via_current", "severity": "warn" if rows else "info",
            "ok": not rows,
            "msg": ("大电流网络过孔偏小：" + "；".join(rows[:5]) if rows
                    else "电源/电机网络过孔尺寸未见偏小"),
            "evidence": "board.json vias drill/net"}


def _check_gnd_pour(board: Board) -> dict:
    """GND 铺铜是硬要求；没有 GND zone 不能靠“DRC error=0”混过去。"""
    try:
        pads = board.pads_of("GND")
    except Exception:  # noqa: BLE001
        pads = []
    if not pads:
        return {"id": "gnd_pour", "severity": "info", "ok": True,
                "msg": "无 GND 焊盘，跳过铺铜检查"}
    zones = [z for z in board.zones
             if str(z.net).upper().startswith(("GND", "AGND", "PGND", "DGND"))
             and z.kind in ("pour", "solid")]
    ok = bool(zones)
    return {"id": "gnd_pour", "severity": "error" if not ok else "info", "ok": ok,
            "msg": ("GND 铺铜已存在" if ok else
                    f"GND 有 {len(pads)} 个焊盘，但没有 GND 铺铜 zone；"
                    "P8 不允许用“DRC 0 error”放行"),
            "evidence": "board.json zones / GND pads"}


def _check_thermal(board: Board) -> dict:
    hot = [f for f in board.footprints
           if re.match(r"^(U1|U2|Q\d|L\d|D\d)", f.ref, re.I)]
    if not hot:
        return {"id": "thermal_copper", "severity": "info", "ok": True, "msg": "无功率器件"}
    wide = [t for t in board.tracks if t.width >= 0.8]
    zones = [z for z in board.zones if z.net.upper().startswith("GND")]
    ok = bool(wide or zones)
    return {"id": "thermal_copper", "severity": "warn" if not ok else "info", "ok": ok,
            "msg": ("功率区已有 ≥0.8mm 铜/铺铜" if ok else
                    "功率器件周围没有 ≥0.8mm 宽铜或 GND 铺铜，散热/载流不足"),
            "evidence": "board.json tracks width / zones"}


def _check_symmetry(board: Board) -> dict:
    refs = {str(f.ref): f for f in board.footprints}
    pairs = [("Q1", "Q4"), ("Q2", "Q5"), ("Q3", "Q6"),
             ("R20", "R24"), ("R21", "R25"), ("R22", "R26"), ("R23", "R27")]
    bb = board.bbox()
    bad = []
    for a, b in pairs:
        fa, fb = refs.get(a), refs.get(b)
        if not fa or not fb:
            continue
        try:
            ba, bb2 = fa.courtyard_bbox(), fb.courtyard_bbox()
        except Exception:  # noqa: BLE001
            continue
        # 以板中心镜像比较
        mx = bb.x0 + bb.x1 - ba.cx
        my = bb.y0 + bb.y1 - ba.cy
        d = math.hypot(mx - bb2.cx, my - bb2.cy)
        if d > 2.0:
            bad.append(f"{a}/{b} 镜像偏差 {d:.1f}mm")
    return {"id": "symmetric_layout", "severity": "warn" if bad else "info",
            "ok": not bad,
            "msg": ("对称电路未镜像：" + "；".join(bad[:4]) if bad
                    else "H 桥对称对已镜像/接近镜像"),
            "evidence": "board.json Q1-Q6/R20-R27 相对板中心坐标"}


def _check_repair_clearance(board: Board) -> dict:
    ics = [f for f in board.footprints if _is_ic(f)]
    passives = [f for f in board.footprints if _is_passive(f)]
    bad = []
    for p in passives:
        bp = _fp_bbox(p)
        if not bp:
            continue
        nearest = None
        for u in ics:
            bu = _fp_bbox(u)
            if not bu:
                continue
            dx = max(0.0, max(bu.x0 - bp.x1, bp.x0 - bu.x1))
            dy = max(0.0, max(bu.y0 - bp.y1, bp.y0 - bu.y1))
            d = math.hypot(dx, dy)
            if nearest is None or d < nearest[0]:
                nearest = (d, u.ref)
        if nearest and nearest[0] < 0.2:
            bad.append(f"{p.ref}-{nearest[1]} {nearest[0]:.2f}mm")
    return {"id": "repair_clearance", "severity": "warn" if bad else "info",
            "ok": not bad,
            "msg": ("阻容贴 IC 过近，烙铁/返修空间不足：" + "、".join(bad[:6]) if bad
                    else "阻容与 IC 保留了返修间隙"),
            "evidence": "board.json courtyard 间距"}


CHECKS = [
    _check_passives, _check_connector_sides, _check_debug, _check_rounded,
    _check_analog_power, _check_power_loop, _check_power_vias, _check_thermal, _check_gnd_pour,
    _check_symmetry, _check_repair_clearance,
]


def design_audit(board: Board) -> dict[str, Any]:
    rows = []
    for fn in CHECKS:
        try:
            rows.append(fn(board))
        except Exception as e:  # noqa: BLE001
            rows.append({"id": fn.__name__.replace("_check_", ""), "severity": "warn",
                         "ok": False, "msg": f"检查异常：{e}", "evidence": ""})
    errors = [r for r in rows if r["severity"] == "error" and not r["ok"]]
    warns = [r for r in rows if r["severity"] == "warn" and not r["ok"]]
    return {
        "ok": not errors,
        "schema": "pcbforge/design-audit/1",
        "checks": rows,
        "counts": {"total": len(rows), "error": len(errors), "warn": len(warns)},
        "summary": ("通过" if not errors else f"{len(errors)} error")
                   + f" / {len(warns)} warn",
    }
