"""叠层、阻抗、载流与信号完整性计算。

所有公式都在 docstring 里写明出处与适用范围，因为「算出来的数」必须能被评审复核：

* 微带线阻抗：IPC-2141A 经验式（Wheeler 修正前的常用工形式），误差约 ±10%，
  仅用于初选；正式阻抗以下单时板厂场解算结果为准（手册第 2 章：板厂二次修正 ±5%~10%）。
* 带状线阻抗：IPC-2141A 对称带状线式。
* 差分阻抗：紧耦合近似式（手册第 2/9 章：Zdiff=2×Zodd）。
* 载流：IPC-2221A 式 ``I = k · ΔT^0.44 · A^0.725``（A 单位 mil²，k 外层 0.048 / 内层 0.024）。
* 传播延时：``tpd = sqrt(εeff)/c``；临界长度 ``Lcrit = tr / (6·tpd)``（手册第 8 章 td≥tr/6）。
* 过孔 stub 陷波：``f = c / (4·l·sqrt(εr))``（手册第 40 章）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from .model import Stackup

C0 = 299_792_458.0          # m/s
MM2_MIL = 1.0 / 0.0254      # 1 mm = 39.3701 mil


# --------------------------------------------------------------------------- #
# 板厂工艺能力
# --------------------------------------------------------------------------- #
@dataclass
class FabProfile:
    key: str
    name: str
    layers: tuple[int, ...]
    min_track: float = 0.15          # mm
    min_clearance: float = 0.15
    min_via_drill: float = 0.3
    min_via_size: float = 0.6
    min_annular: float = 0.15
    min_hole_to_hole: float = 0.5
    edge_clearance: float = 0.3
    min_silk_width: float = 0.15
    min_mask_bridge: float = 0.12
    min_board: tuple[float, float] = (3.0, 3.0)
    max_board: tuple[float, float] = (500.0, 500.0)
    thickness_options: tuple[float, ...] = (0.8, 1.0, 1.2, 1.6, 2.0)
    copper_oz: tuple[float, ...] = (1.0, 2.0)
    impedance: bool = False
    note: str = ""
    source: str = ""

    def as_dict(self) -> dict:
        return {k: (list(v) if isinstance(v, tuple) else v) for k, v in self.__dict__.items()}


# 数值来源：JLCPCB 工艺能力页（Rigid PCB Capabilities）+ 官方布线能力说明；
# 一律取「工程保守值」，极限值只写进 note，不写进默认规则。
FAB_PROFILES: dict[str, FabProfile] = {
    "jlc-1l": FabProfile(
        key="jlc-1l", name="嘉立创 单面板（1 层）", layers=(1,),
        min_track=0.1524, min_clearance=0.1524, min_via_drill=0.3,
        min_annular=0.15, edge_clearance=0.3,
        note="常规 6/6 mil；不推荐用于有阻抗要求的信号",
        source="JLCPCB Rigid PCB Capabilities (2026)"),
    "jlc-2l": FabProfile(
        key="jlc-2l", name="嘉立创 双面板（2 层，默认）", layers=(2,),
        min_track=0.127, min_clearance=0.127, min_via_drill=0.3,
        min_annular=0.15, edge_clearance=0.3,
        note="5/5 mil 常规；极限 4/4 mil 需确认",
        source="JLCPCB Rigid PCB Capabilities (2026)"),
    "jlc-4l": FabProfile(
        key="jlc-4l", name="嘉立创 四层板", layers=(4,),
        min_track=0.0889, min_clearance=0.0889, min_via_drill=0.2,
        min_via_size=0.45, min_annular=0.13, edge_clearance=0.3,
        impedance=True,
        note="3.5/3.5 mil；阻抗控制 ±10%；0.2 mm 机械孔",
        source="JLCPCB Rigid PCB Capabilities (2026)"),
    "jlc-6l": FabProfile(
        key="jlc-6l", name="嘉立创 六层板", layers=(6,),
        min_track=0.0889, min_clearance=0.0889, min_via_drill=0.2,
        min_via_size=0.45, min_annular=0.13, edge_clearance=0.3,
        impedance=True,
        note="3.5/3.5 mil；建议每个信号层邻接完整平面",
        source="JLCPCB Rigid PCB Capabilities (2026)"),
    "jlc-hdi": FabProfile(
        key="jlc-hdi", name="嘉立创 HDI（1–3 阶）", layers=(4, 6, 8, 10, 12),
        min_track=0.0762, min_clearance=0.0762, min_via_drill=0.1,
        min_via_size=0.3, min_annular=0.10, edge_clearance=0.25,
        min_hole_to_hole=0.4, impedance=True,
        note="3/3 mil；激光微孔 0.075–0.15 mm；埋孔 0.15–0.55 mm",
        source="JLCPCB HDI capability (2026)"),
}

# 通用/教学用保守档：手工打样、不明板厂时用它，宁可画粗
FAB_PROFILES["generic"] = FabProfile(
    key="generic", name="通用保守档（不明板厂）", layers=(1, 2),
    min_track=0.2, min_clearance=0.2, min_via_drill=0.3, min_via_size=0.6,
    min_annular=0.2, edge_clearance=0.5,
    note="手册第 15 章常规工艺下限 0.15/0.15，这里再留余量",
    source="PCB Layout 设计规则手册 第 15 章 / 第 45 章")


def fab_profile(key: str) -> FabProfile:
    if key in FAB_PROFILES:
        return FAB_PROFILES[key]
    return FAB_PROFILES["jlc-2l"]


# --------------------------------------------------------------------------- #
# 阻抗
# --------------------------------------------------------------------------- #
def microstrip_z0(w: float, h: float, t: float = 0.035, er: float = 4.3) -> float:
    """微带线特性阻抗（Ω）。w/h 在 0.1–10 范围内误差较小。"""
    if w <= 0 or h <= 0:
        return 0.0
    try:
        return 87.0 / math.sqrt(er + 1.41) * math.log(5.98 * h / (0.8 * w + t))
    except ValueError:
        return 0.0


def stripline_z0(w: float, b: float, t: float = 0.035, er: float = 4.3) -> float:
    """对称带状线特性阻抗（Ω），b 为两参考平面间距。"""
    if w <= 0 or b <= 0:
        return 0.0
    try:
        return 60.0 / math.sqrt(er) * math.log(4.0 * b / (0.67 * math.pi * w * (0.8 + t / w)))
    except ValueError:
        return 0.0


def diff_microstrip_zdiff(w: float, s: float, h: float, t: float = 0.035, er: float = 4.3) -> float:
    z0 = microstrip_z0(w, h, t, er)
    return 2.0 * z0 * (1.0 - 0.48 * math.exp(-0.96 * s / h)) if h > 0 else 0.0


def diff_stripline_zdiff(w: float, s: float, b: float, t: float = 0.035, er: float = 4.3) -> float:
    z0 = stripline_z0(w, b, t, er)
    return 2.0 * z0 * (1.0 - 0.347 * math.exp(-2.9 * s / b)) if b > 0 else 0.0


def solve_width(target: float, kind: str, h: float, t: float = 0.035, er: float = 4.3,
                lo: float = 0.05, hi: float = 5.0) -> float:
    """二分求解给定阻抗目标的线宽（mm）。"""
    f = microstrip_z0 if kind == "microstrip" else stripline_z0
    for _ in range(80):
        mid = (lo + hi) / 2.0
        z = f(mid, h, t, er)
        if z > target:       # 线越宽阻抗越低
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2.0, 4)


def solve_gap(target_zdiff: float, w: float, h: float, kind: str = "microstrip",
              t: float = 0.035, er: float = 4.3) -> float:
    """给定差分阻抗目标与线宽，二分求间距。

    差分阻抗随间距**增大而升高**（耦合变弱），所以 ``z > target`` 时要把上界压低。
    """
    f = diff_microstrip_zdiff if kind == "microstrip" else diff_stripline_zdiff
    lo, hi = 0.05, 2.0
    for _ in range(80):
        mid = (lo + hi) / 2.0
        z = f(w, mid, h, t, er)
        if z > target_zdiff:
            hi = mid
        else:
            lo = mid
    return round((lo + hi) / 2.0, 4)


def er_eff_microstrip(w: float, h: float, er: float) -> float:
    if w <= 0 or h <= 0:
        return er
    return (er + 1) / 2.0 + (er - 1) / 2.0 / math.sqrt(1 + 12 * h / w)


def tpd_ps_per_mm(er_eff: float) -> float:
    """传播延时 ps/mm。FR4 εr=4.3 时微带约 5.9 ps/mm、带状线约 6.9 ps/mm（手册第 8 章）。"""
    return math.sqrt(max(1.0, er_eff)) / C0 * 1e12 / 1000.0 * 1000.0 / 1000.0


def critical_length_mm(tr_ns: float, er_eff: float) -> float:
    """传输线判据：超过该长度按传输线处理（td ≥ tr/6）。"""
    tpd = tpd_ps_per_mm(er_eff)
    return (tr_ns * 1000.0) / (6.0 * tpd)


def stub_notch_ghz(length_mm: float, er: float = 4.3) -> float:
    """过孔残桩陷波频率 f = c/(4·l·sqrt(εr))。"""
    if length_mm <= 0:
        return 0.0
    return (C0 / (4.0 * (length_mm / 1000.0) * math.sqrt(er))) / 1e9


# --------------------------------------------------------------------------- #
# 载流
# --------------------------------------------------------------------------- #
def current_capacity_a(area_mm2: float, delta_t: float = 10.0, internal: bool = False) -> float:
    """IPC-2221 载流：I = k·ΔT^0.44·A^0.725（A 由 mm² 换 mil²）。"""
    k = 0.024 if internal else 0.048
    a_mil2 = max(0.0, area_mm2) * (MM2_MIL ** 2)
    if a_mil2 <= 0:
        return 0.0
    return k * (delta_t ** 0.44) * (a_mil2 ** 0.725)


def width_for_current_a(current: float, copper_oz: float = 1.0, delta_t: float = 10.0,
                        internal: bool = False) -> float:
    """给定电流求最小线宽（mm）。1 oz = 35 μm。"""
    k = 0.024 if internal else 0.048
    if current <= 0:
        return 0.0
    a_mil2 = (current / (k * (delta_t ** 0.44))) ** (1.0 / 0.725)
    thickness_mm = 0.035 * max(0.5, copper_oz)
    return round(a_mil2 / (MM2_MIL ** 2) / thickness_mm, 4)


def via_current_a(drill: float, plating: float = 0.025, delta_t: float = 10.0) -> float:
    """过孔载流：孔壁铜环截面积 = π·d·t（手册第 40 章 0.3 mm/25 μm ≈0.7–0.9 A）。"""
    area = math.pi * drill * plating
    return current_capacity_a(area, delta_t)


def trace_resistance_mohm(length_mm: float, width_mm: float, copper_oz: float = 1.0,
                          temp_c: float = 25.0) -> float:
    """铜线电阻（mΩ）：ρ=1.72e-8·(1+0.00393·ΔT) Ω·m。"""
    if width_mm <= 0:
        return float("inf")
    rho = 1.72e-8 * (1 + 0.00393 * (temp_c - 20.0))
    thickness = 0.035 * max(0.5, copper_oz) / 1000.0
    return rho * (length_mm / 1000.0) / (width_mm / 1000.0 * thickness) * 1000.0


# --------------------------------------------------------------------------- #
# 叠层方案与阻抗表
# --------------------------------------------------------------------------- #
STACK_PRESETS: dict[str, dict[str, Any]] = {
    "2L-1.6": {"layers": 2, "thickness": 1.6, "er": 4.3, "desc": "双面 FR4，最便宜；无完整地平面，高速慎用"},
    "4L-SGPS": {"layers": 4, "thickness": 1.6, "er": 4.3,
                "desc": "S-G-P-S：通用四层（顶层信号 / 地 / 电源 / 底层信号），手册第 2 章推荐"},
    "4L-SGGS": {"layers": 4, "thickness": 1.6, "er": 4.3,
                "desc": "S-G-G-S：回流与 EMC 最好；无独立电源层，电源靠铜皮"},
    "6L-SGPSGS": {"layers": 6, "thickness": 1.6, "er": 4.3,
                  "desc": "六层通用：每两个信号层配一个平面"},
    "6L-SGPPGS": {"layers": 6, "thickness": 1.6, "er": 4.3,
                  "desc": "六层双电源：适合多电源域"},
}


def preset_stackup(name: str) -> Stackup:
    p = STACK_PRESETS.get(name) or STACK_PRESETS["2L-1.6"]
    return Stackup.simple(int(p["layers"]), float(p["thickness"]), float(p["er"]))


def impedance_table(stackup: Stackup, targets: list[dict] | None = None) -> list[dict]:
    """按叠层生成阻抗-线宽表。targets 形如 [{name, type, z0, layers:[..]}]。"""
    targets = targets or [
        {"name": "50R-microstrip", "type": "microstrip", "z0": 50, "layers": [stackup.copper()[0]]},
        {"name": "90R-diff-microstrip", "type": "diff-microstrip", "z0": 90,
         "layers": [stackup.copper()[0]]},
        {"name": "100R-diff-microstrip", "type": "diff-microstrip", "z0": 100,
         "layers": [stackup.copper()[0]]},
    ]
    out = []
    for t in targets:
        layer = (t.get("layers") or [stackup.copper()[0]])[0]
        h = stackup.distance_to_plane(layer)
        er = stackup.er
        tcu = 0.035 * stackup.copper_weight_oz
        row = {"name": t["name"], "type": t["type"], "target": t["z0"], "layer": layer,
               "h_mm": round(h, 4), "er": er, "copper_oz": stackup.copper_weight_oz}
        if t["type"] == "microstrip":
            w = solve_width(t["z0"], "microstrip", h, tcu, er)
            row.update({"w_mm": w, "z0_actual": round(microstrip_z0(w, h, tcu, er), 2),
                        "tpd_ps_mm": round(tpd_ps_per_mm(er_eff_microstrip(w, h, er)), 2)})
        elif t["type"] == "stripline":
            b = h
            w = solve_width(t["z0"], "stripline", b, tcu, er)
            row.update({"w_mm": w, "z0_actual": round(stripline_z0(w, b, tcu, er), 2),
                        "tpd_ps_mm": round(tpd_ps_per_mm(er), 2)})
        else:
            w = solve_width(t["z0"] / 2.0 if t["type"].startswith("diff") else t["z0"],
                            "microstrip" if "microstrip" in t["type"] else "stripline", h, tcu, er)
            s = solve_gap(t["z0"], w, h,
                          "microstrip" if "microstrip" in t["type"] else "stripline", tcu, er)
            row.update({"w_mm": round(w, 4), "s_mm": round(s, 4),
                        "zdiff_actual": round(diff_microstrip_zdiff(w, s, h, tcu, er), 2)
                        if "microstrip" in t["type"] else round(diff_stripline_zdiff(w, s, h, tcu, er), 2)})
        out.append(row)
    return out


def check_stackup(stackup: Stackup) -> list[dict]:
    """叠层合法性检查（手册第 2 章）。"""
    issues: list[dict] = []
    names = stackup.copper()
    if len(names) < 2:
        issues.append({"level": "error", "msg": "铜层少于 2 层", "chapter": 2})
    if abs(stackup.thickness_mm - sum(l.thickness for l in stackup.layers)) > 0.35:
        issues.append({"level": "warn",
                       "msg": f"叠层厚度合计 {sum(l.thickness for l in stackup.layers):.2f} mm 与板厚 "
                              f"{stackup.thickness_mm:.2f} mm 相差较大", "chapter": 2})
    # 对称性：从外到内的介质厚度应接近
    diel = [l for l in stackup.layers if l.kind == "dielectric"]
    if len(diel) >= 2:
        a, b = diel[0].thickness, diel[-1].thickness
        if max(a, b) > 3 * min(a, b):
            issues.append({"level": "warn", "msg": "叠层关于板厚中心不对称（易翘曲）", "chapter": 2})
    # 信号层邻接平面
    if len(names) >= 6:
        kinds = ["signal" if i % 2 == 0 else "plane" for i in range(len(names))]
        if all(k == "signal" for k in kinds[:4]):
            issues.append({"level": "info", "msg": "六层以上建议每两个信号层配一个完整平面", "chapter": 2})
    return issues
