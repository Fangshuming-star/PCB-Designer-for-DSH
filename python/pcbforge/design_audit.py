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




# --------------------------------------------------------------------------- #
# 用户 2026-12-06 规范清单：新增可核条目
# --------------------------------------------------------------------------- #
_POWER_NET = re.compile(r"(?i)(VBAT|VBUS|5V|3V3|VCC|VDD|SERVO_V|MOT_|COIL|FAN_PWM)")
_ANALOG_NET = re.compile(r"(?i)(EMG_|ADC|VREF|COMP)")
_DIGITAL_NET = re.compile(r"(?i)(SPI|I2C|UART|IMU_|TOF_|SCLK|MOSI|MISO|SDA|SCL|ENC_|CAN)")


def _net_domain(net: str) -> str:
    n = str(net or "")
    if _POWER_NET.search(n):
        return "power"
    if _ANALOG_NET.search(n):
        return "analog"
    return "digital"


def _check_functional_zones(board: Board) -> dict:
    """功能分区：功率 / 模拟 / 数字 / 接口四区各自成团，互不穿插。

    用「近邻纯度」而不是外接矩形：外接矩形在大板上必然互相套住（功率区包住全板），
    近邻纯度看的是“邻居是不是同类”，更接近人眼看的分区。
    """
    groups: dict[str, list] = {"power": [], "analog": [], "digital": [], "interface": []}
    for f in board.footprints:
        if re.match(r"^J\d", str(f.ref), re.I):
            groups["interface"].append(f)
            continue
        votes: dict[str, int] = {}
        for net in (f.pads or {}).values():
            if not net:
                continue
            votes[_net_domain(net)] = votes.get(_net_domain(net), 0) + 1
        if votes:
            groups[max(votes, key=votes.get)].append(f)
    present = {k: v for k, v in groups.items() if len(v) >= 2}
    if len(present) < 3:
        return {"id": "functional_zones", "severity": "info", "ok": True,
                "msg": "可分区器件不足，跳过", "evidence": "board.json 器件网络分类"}

    items = []
    for dom, fs in present.items():
        if dom == "interface":
            # 接口按规则就贴四边，天然被别的区包着；把它们算进纯度等于用
            # 「接口必须贴边」去否定「分区」，两条规则会互相打架。
            continue
        for f in fs:
            bb = _fp_bbox(f)
            if bb:
                items.append((dom, bb.cx, bb.cy))
    if len(items) < 8:
        return {"id": "functional_zones", "severity": "info", "ok": True,
                "msg": "可定位器件不足 8 颗，跳过", "evidence": "board.json courtyard"}

    purity = []
    for i, (dom, x, y) in enumerate(items):
        ds = sorted((math.hypot(x2 - x, y2 - y), d2)
                    for j, (d2, x2, y2) in enumerate(items) if j != i)
        k = ds[:5]
        same = sum(1 for _, d2 in k if d2 == dom)
        purity.append((same / max(1, len(k)), dom, x, y))
    mean = sum(p for p, *_ in purity) / len(purity)
    bad_dom = {}
    for p, dom, x, y in purity:
        if p < 0.4:
            bad_dom[dom] = bad_dom.get(dom, 0) + 1
    # 阈值说明：125 器件的密板上，去耦电容共享电源网络本来就跨区；
    # 用 55% 均值 + 20% 混区作为「明显乱摆」的判定线（见 docs/PCB-RULES.md）
    ok = mean >= 0.55 and sum(bad_dom.values()) <= max(3, len(items) * 0.20)
    return {"id": "functional_zones", "severity": "error" if not ok else "info", "ok": ok,
            "msg": (f"分区穿插：近邻纯度均值 {mean:.0%}，"
                    f"混区器件 {sum(bad_dom.values())}/{len(items)}"
                    f"（{', '.join(f'{k}:{v}' for k, v in sorted(bad_dom.items()))}）"
                    if not ok else f"分区清晰：近邻纯度均值 {mean:.0%}"),
            "evidence": "board.json 器件网络分类 + 5 近邻纯度"}


def _check_power_test_points(board: Board) -> dict:
    rails = ["VBAT_IN", "5V", "3V3", "SERVO_V"]
    names = {str(n) for n in board.net_names()}
    tp_nets = set()
    for f in board.footprints:
        if re.match(r"^TP\d", str(f.ref), re.I):
            for net in (f.pads or {}).values():
                if net:
                    tp_nets.add(str(net))
    missing = [r for r in rails if r in names and r not in tp_nets]
    ok = not missing
    return {"id": "power_test_points", "severity": "warn" if not ok else "info", "ok": ok,
            "msg": (f"电源轨缺测试点：{', '.join(missing)}" if missing
                    else "电源轨都有测试点"),
            "evidence": "board.json TP* 焊盘网络"}


def _check_silk_over_pad(board: Board) -> dict:
    pads = []
    for f in board.footprints:
        try:
            pads.extend(f.place_pads())
        except Exception:  # noqa: BLE001
            continue
    bad = []
    for t in board.texts:
        lay = str(getattr(t, "layer", "")).upper()
        if not lay.startswith(("F.SILK", "B.SILK")):
            continue
        tb = t.bbox()
        for p in pads:
            try:
                pb = p.bbox()
            except Exception:  # noqa: BLE001
                continue
            if tb.intersects(pb):
                bad.append(f'丝印 "{t.text}" 压 {p.ref}.{p.num}')
                break
    ok = not bad
    return {"id": "silk_over_pad", "severity": "error" if not ok else "info", "ok": ok,
            "msg": ("丝印压焊盘：" + "；".join(bad[:5]) if bad else "丝印未压焊盘"),
            "evidence": "board.json texts bbox vs place_pads bbox"}


def _check_footprint_library(board: Board) -> dict:
    """通用器件优先平台标准封装：本地库解析不到的按“自制封装”列出。"""
    from . import footprints as _fpmod
    lib = _fpmod.builtin()
    custom = []
    for f in board.footprints:
        try:
            lib.resolve(str(f.fp), None)
        except Exception:  # noqa: BLE001
            custom.append(f"{f.ref}({f.fp})")
    ok = len(custom) <= max(3, len(board.footprints) * 0.05)
    return {"id": "footprint_library", "severity": "warn" if not ok else "info", "ok": ok,
            "msg": (f"自制/非标准封装 {len(custom)} 颗：" + "、".join(custom[:8])
                    if custom else "封装全部来自本地标准库"),
            "evidence": "board.json footprint 名 vs footprints.builtin()"}


def _check_track_angle(board: Board) -> dict:
    """走线拐角：优先 45°；90°/锐角占比过高要报。"""
    total = right = acute = 0
    for t in board.tracks:
        pts = list(t.points or [])
        for k in range(1, len(pts) - 1):
            a = (pts[k][0] - pts[k - 1][0], pts[k][1] - pts[k - 1][1])
            b = (pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1])
            na, nb = math.hypot(*a), math.hypot(*b)
            if na < 1e-9 or nb < 1e-9:
                continue
            cosang = max(-1.0, min(1.0, (a[0] * b[0] + a[1] * b[1]) / (na * nb)))
            ang = math.degrees(math.acos(cosang))
            total += 1
            if 80.0 <= ang <= 100.0:
                right += 1
            elif ang > 100.0:
                acute += 1
    if total == 0:
        return {"id": "track_angle_style", "severity": "info", "ok": True,
                "msg": "无折线走线，跳过拐角检查"}
    ratio = right / total
    ok = ratio <= 0.25 and acute == 0
    return {"id": "track_angle_style", "severity": "error" if not ok else "info", "ok": ok,
            "msg": (f"走线拐角 {total} 处：90° {right}、锐角 {acute}（90° 占比 {ratio:.0%}，"
                    f"建议 45°）" if not ok else
                    f"拐角 {total} 处，90° 占比 {ratio:.0%}"),
            "evidence": "board.json tracks 折点夹角"}


CHECKS = [
    _check_passives, _check_connector_sides, _check_debug, _check_rounded,
    _check_analog_power, _check_power_loop, _check_power_vias, _check_thermal, _check_gnd_pour,
    _check_symmetry, _check_repair_clearance,
    # 2026-12-06 规范清单补充
    _check_functional_zones, _check_power_test_points, _check_silk_over_pad,
    _check_footprint_library, _check_track_angle,
]

# 规范条目 → 等级（用户 2026-12-06 清单：这一批是“必须修”，不是建议）
RULE_POLICY = {
    "passive_alignment": ("error", "布局-1 无源器件同向成排"),
    "repair_clearance": ("error", "布局-2 焊盘/芯片返修间隙"),
    "functional_zones": ("error", "布局-3 功能分区"),
    "connector_sides": ("warn", "布局-4 接口优先集中同侧（机械允许时）"),
    "rounded_outline": ("error", "布局-5 板框圆角"),
    "debug_provision": ("error", "原理图-1 调试配套（复位/BOOT/测试点）"),
    "footprint_library": ("warn", "封装-1 优先平台标准封装"),
    "silk_over_pad": ("error", "配套-1 丝印避让焊盘"),
    "power_test_points": ("warn", "可测性-1 电源轨测试点"),
    "power_via_current": ("error", "布线-3 过孔载流"),
    "thermal_copper": ("error", "布局-6 功率铺铜散热"),
    "gnd_pour": ("error", "分区-1 地铺铜"),
    "analog_power_separation": ("error", "分区-1 模拟/功率分离"),
    "power_loop": ("warn", "布线-4 电源旁路就近"),
    "symmetric_layout": ("warn", "布局-1 对称电路"),
    "track_angle_style": ("error", "布线-1 优先 45°、禁直角/锐角"),
}


def design_audit(board: Board) -> dict[str, Any]:
    rows = []
    for fn in CHECKS:
        try:
            rows.append(fn(board))
        except Exception as e:  # noqa: BLE001
            rows.append({"id": fn.__name__.replace("_check_", ""), "severity": "warn",
                         "ok": False, "msg": f"检查异常：{e}", "evidence": ""})
    # 按规范清单重定级：清单里要求的条目没达标就是 error，进 P6/P8 门控
    for r in rows:
        rule = RULE_POLICY.get(r.get("id"))
        if not rule:
            continue
        level, label = rule
        r["rule"] = label
        if not r.get("ok"):
            r["severity"] = level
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
