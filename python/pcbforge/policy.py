"""布线策略引擎：把「怎么布」从硬编码变成 ``board.json.route.policy``。

为什么要有这一层
----------------
顺序布线器的结果强依赖「先布谁、怎么绕、允不允许拆线/降宽」。成熟工具
（Freerouting / KiCadRoutingTools / 商用 autorouter）都把这组选择暴露成可调参数，
而不是写死一个顺序。这里把参数收敛成一份可校验、可复现、可被面板编辑的 JSON：

* ``methods``：可组合的方法集合（astar / ripup / neckdown / diffpair /
  length_first / via_min）。除 ``astar`` 外都是**附加能力**；关掉就退回更简单、
  更快的策略，而不是假装还能做到。
* ``weights``：via / length / layer / congestion / cross_talk / thermal 六轴权重，
  同时用于网络排队打分和布线器的过孔代价。
* ``order``：器件摆放顺序与网络布线顺序。类别顺序决定「车道」，权重决定车道内
  的排序；这样既不会让一个热网络插队到电源之前，也不会让同类的长线堵住短线。

优先级公式（每个网络）
----------------------
``priority = class_base + Σ(weight[k] * feature[k])``

* ``class_base``：网络类自带 priority / 100（电源 0.10、差分 0.15 …… Default 0.50）；
* ``feature.length``：预估长度（HPWL）/ 板对角线；
* ``feature.via``：最少过孔（同层可达=0，必须换层=1）；
* ``feature.layer``：跨层数 / 总层数；
* ``feature.congestion``：网络焊盘附近 5 mm 网格的拥挤度；
* ``feature.cross_talk``：4 mm 内高速/时钟网络焊盘密度；
* ``feature.thermal``：6 mm 内功率器件密度。

排序键是 ``(类别车道, priority, -预估长度, 名称)``。``length_first`` 会把长度项
提高到 1.5 倍并把同车道内的长线提前；``via_min`` 会把过孔项提高到 1 倍。
所有数值都落进 ``checks/policy.json``，面板直接画雷达图和优先级条形图。
"""
from __future__ import annotations

import math
import re
from typing import Any, Iterable

from . import util

SCHEMA = "pcbforge/route-policy/1"

METHODS = ["astar", "ripup", "neckdown", "diffpair", "length_first", "via_min"]
WEIGHTS = ["via", "length", "layer", "congestion", "cross_talk", "thermal"]
PLACE_ORDER = ["power", "high_speed", "analog", "digital", "io"]
NET_ORDER = ["diffpair", "clock", "power", "high_current", "analog", "gpio"]

DEFAULT_POLICY: dict[str, Any] = {
    "schema": SCHEMA,
    "methods": ["astar", "ripup", "neckdown", "via_min"],
    "weights": {"via": 4.0, "length": 3.0, "layer": 2.0,
                "congestion": 2.0, "cross_talk": 1.0, "thermal": 1.0},
    "order": {"place": list(PLACE_ORDER), "nets": list(NET_ORDER)},
    "limits": {"via_cost": 9.0, "time_budget_s": 0.0, "max_vias_per_net": 0},
    "diffpair": {"gap_mm": 0.0, "length_tolerance_mm": 1.0},
}

POWER_RE = re.compile(r"(?i)^(GND|AGND|PGND|DGND|VSS|VCC|VDD|VBAT|VBUS|VIN|VOUT|"
                      r"AVDD|DVDD|VREF|3V3|5V|\+?\d+V\d*)$")
GND_RE = re.compile(r"(?i)^(GND|AGND|PGND|DGND|VSS)")
MOTOR_RE = re.compile(r"(?i)(^|[_-])(MOT|MOTOR|FAN|PH|H[123]|L[123]|BEMF|VBAT)")
CLOCK_RE = re.compile(r"(?i)(CLK|SCK|SCL|OSC|XTAL|MCLK|PWM|SWCLK|TCK)")
DIFF_RE = re.compile(r"(?i)(?:[_-](?:P|N|DP|DN|D\+|D-)|[+-])$")
ANALOG_RE = re.compile(r"(?i)(ADC|EMG|OPT|AIN|VREF|SENSE|BEMF|ANALOG|ISENSE|"
                       r"COIL|HALL|TEMP|PHOTO)")
HS_RE = re.compile(r"(?i)(CLK|SCK|SDA|SCL|MISO|MOSI|TX|RX|USB|D\+|D-|SPI|I2C|UART)")


# --------------------------------------------------------------------------- #
# 校验 / 归一化
# --------------------------------------------------------------------------- #
def _num(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def _order_list(raw: Any, canonical: list[str]) -> list[str]:
    """把用户给的顺序归一化成 ``canonical`` 的一个排列。"""
    out: list[str] = []
    for item in raw or []:
        s = str(item).strip().lower()
        if s in canonical and s not in out:
            out.append(s)
    for s in canonical:
        if s not in out:
            out.append(s)
    return out


def normalize(raw: dict | None) -> dict:
    """把任意来源的策略归一化成合法值；未知键丢弃，数值夹到安全范围。"""
    raw = raw if isinstance(raw, dict) else {}
    methods = []
    for m in raw.get("methods") or DEFAULT_POLICY["methods"]:
        s = str(m).strip().lower()
        if s in METHODS and s not in methods:
            methods.append(s)
    if not methods:
        methods = ["astar"]
    weights = {}
    rw = raw.get("weights") if isinstance(raw.get("weights"), dict) else {}
    for k in WEIGHTS:
        weights[k] = round(min(10.0, max(0.0, _num(rw.get(k), DEFAULT_POLICY["weights"][k]))), 2)
    order = raw.get("order") if isinstance(raw.get("order"), dict) else {}
    limits = raw.get("limits") if isinstance(raw.get("limits"), dict) else {}
    diff = raw.get("diffpair") if isinstance(raw.get("diffpair"), dict) else {}
    return {
        "schema": SCHEMA,
        "methods": methods,
        "weights": weights,
        "order": {
            "place": _order_list(order.get("place"), PLACE_ORDER),
            "nets": _order_list(order.get("nets"), NET_ORDER),
        },
        "limits": {
            "via_cost": round(min(40.0, max(1.0, _num(limits.get("via_cost"),
                                                     DEFAULT_POLICY["limits"]["via_cost"]))), 2),
            "time_budget_s": round(min(3600.0, max(0.0, _num(limits.get("time_budget_s"), 0.0))), 1),
            "max_vias_per_net": int(max(0, min(64, _num(limits.get("max_vias_per_net"), 0)))),
        },
        "diffpair": {
            "gap_mm": round(min(2.0, max(0.0, _num(diff.get("gap_mm"), 0.0))), 3),
            "length_tolerance_mm": round(min(20.0, max(0.0, _num(
                diff.get("length_tolerance_mm"), 1.0))), 3),
        },
    }


def method_on(policy: dict | None, name: str) -> bool:
    return name in ((policy or {}).get("methods") or [])


def route_flags(policy: dict | None) -> dict:
    """布线器/CLI 真正要用的开关，集中一处，避免两条路径理解不一致。"""
    p = normalize(policy)
    w = p["weights"]
    return {
        "astar": "astar" in p["methods"],
        "ripup": "ripup" in p["methods"],
        "neckdown": "neckdown" in p["methods"],
        "diffpair": "diffpair" in p["methods"],
        "length_first": "length_first" in p["methods"],
        "via_min": "via_min" in p["methods"],
        "via_cost": round(p["limits"]["via_cost"] * (1.0 + 0.35 * w["via"]), 3),
        "layer_cost": round(0.8 * w["layer"], 3),
        "step_scale": round(1.0 + 0.04 * w["length"], 4),
    }


# --------------------------------------------------------------------------- #
# 读 / 写 board.json
# --------------------------------------------------------------------------- #
def load_board_policy(board) -> dict:
    raw = (getattr(board, "route", None) or {}).get("policy") if board is not None else None
    return normalize(raw)


def save_board_policy(project, policy: dict) -> dict:
    """写回 ``board.json.route.policy``；返回归一化后的策略与落盘路径。"""
    p = normalize(policy)
    board = project.read_board()
    if board is None:
        raise FileNotFoundError("缺 board.json（先跑 board）")
    board.route = dict(board.route or {})
    board.route["policy"] = p
    board.route["policy_updated"] = util.now_iso()
    project.save_board(board)
    util.write_json(project.path("checks", "policy.json"),
                    {"ok": True, "policy": p, "at": util.now_iso()})
    return {"ok": True, "policy": p, "board": project.path("board.json")}


# --------------------------------------------------------------------------- #
# 网络分类
# --------------------------------------------------------------------------- #
def net_categories(net: str, rules) -> set[str]:
    """一个网络可能属于多个类别；主类别由 ``policy.order.nets`` 决定。"""
    net = str(net or "")
    cats: set[str] = set()
    try:
        nc = rules.class_of(net)
        cls = nc.name
        current = nc.current_a or 0.0
    except Exception:  # noqa: BLE001
        cls, current = "Default", 0.0
    if cls == "DiffPair" or DIFF_RE.search(net):
        cats.add("diffpair")
    if cls == "HighSpeed" or CLOCK_RE.search(net) or HS_RE.search(net):
        cats.add("clock")
    if cls == "Power" or POWER_RE.match(net):
        cats.add("power")
    if cls == "MotorPwr" or MOTOR_RE.search(net) or current >= 1.0:
        cats.add("high_current")
    if ANALOG_RE.search(net):
        cats.add("analog")
    if not cats:
        cats.add("gpio")
    return cats


def primary_category(cats: Iterable[str], order: list[str]) -> str:
    have = set(cats)
    for cat in order:
        if cat in have:
            return cat
    return order[-1] if order else "gpio"


def pair_mate(net: str) -> str | None:
    """差分对候选的另一半：``X_P``→``X_N``、``X+``→``X-``、``X_DP``→``X_DN``。"""
    for a, b in (("_P", "_N"), ("_N", "_P"), ("_DP", "_DN"), ("_DN", "_DP"),
                 ("+", "-"), ("-", "+")):
        if net.endswith(a):
            return net[: -len(a)] + b
    return None


def _drop_unpaired(cats: set[str], net: str, all_nets: set[str]) -> set[str]:
    if "diffpair" in cats:
        mate = pair_mate(net)
        if not mate or mate not in all_nets:
            cats.discard("diffpair")
    return cats or {"gpio"}


# --------------------------------------------------------------------------- #
# 特征
# --------------------------------------------------------------------------- #
def _pad_points(board, net: str) -> list[tuple[float, float]]:
    try:
        return [(p.x, p.y) for p in board.pads_of(net)]
    except Exception:  # noqa: BLE001
        return []


def _pad_layers(board, net: str) -> set[str]:
    out: set[str] = set()
    try:
        for p in board.pads_of(net):
            layers = set(p.layers or [])
            if "*.Cu" in layers:
                return set(board.layers)
            out |= layers
    except Exception:  # noqa: BLE001
        pass
    return out


def _bin(x: float, y: float, cell: float = 5.0) -> tuple[int, int]:
    return int(math.floor(x / cell)), int(math.floor(y / cell))


def _features(board, rules, policy: dict) -> dict[str, dict]:
    """一次算出所有网络的特征；复杂度 O(pads²) 只在 4 mm 邻居筛选里出现。"""
    nets = sorted(n for n in board.net_names() if n and n != "NO_NET")
    layers = list(board.layers) or ["F.Cu"]
    bb = board.bbox()
    diag = max(1.0, math.hypot(bb.w, bb.h)) if bb.w > 0 and bb.h > 0 else 100.0

    pad_count: dict[tuple[int, int], int] = {}
    all_pads = []
    for p in board.all_pads():
        if not p.net or p.net == "NO_NET":
            continue
        all_pads.append(p)
        k = _bin(p.x, p.y)
        pad_count[k] = pad_count.get(k, 0) + 1
    hs_pads = [p for p in all_pads if HS_RE.search(p.net or "")]
    hot_fps = []
    for f in board.footprints:
        ref = f.ref.upper()
        if ref.startswith(("Q", "L", "D", "U")) and f.courtyard_bbox().w * f.courtyard_bbox().h >= 4.0:
            hot_fps.append(f)

    out: dict[str, dict] = {}
    for net in nets:
        pts = _pad_points(board, net)
        if len(pts) >= 2:
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            hpwl = (max(xs) - min(xs)) + (max(ys) - min(ys))
        else:
            hpwl = 0.0
        layer_set = _pad_layers(board, net)
        common = set(layers)
        if layer_set:
            common &= layer_set
        min_vias = 0.0 if (not layer_set or common) else 1.0
        layer_span = len(layer_set & set(layers)) / max(1, len(layers)) if layer_set else 0.0

        # 拥挤度：网络焊盘所在 5 mm 网格里其他网络的焊盘数
        bins = {_bin(x, y) for x, y in pts}
        density = max((pad_count.get(k, 0) for k in bins), default=0)
        congestion = min(1.0, max(0.0, (density - 1) / 18.0))

        # 串扰：4 mm 内的高速/时钟焊盘密度
        cross = 0
        for (x, y) in pts:
            for hp in hs_pads:
                if hp.net == net:
                    continue
                if abs(hp.x - x) <= 4.0 and abs(hp.y - y) <= 4.0:
                    cross += 1
        cross_talk = min(1.0, cross / 24.0)

        # 热：6 mm 内的功率/磁性/开关器件
        hot = 0
        for (x, y) in pts:
            for f in hot_fps:
                if abs(f.x - x) <= 6.0 and abs(f.y - y) <= 6.0:
                    hot += 1
        thermal = min(1.0, hot / 6.0)

        out[net] = {
            "length": round(min(1.0, max(0.0, hpwl / diag)), 4),
            "via": round(min_vias, 4),
            "layer": round(layer_span, 4),
            "congestion": round(congestion, 4),
            "cross_talk": round(cross_talk, 4),
            "thermal": round(thermal, 4),
            "est_length_mm": round(hpwl, 2),
            "pad_count": len(pts),
        }
    return out


# --------------------------------------------------------------------------- #
# 打分 / 排队
# --------------------------------------------------------------------------- #
def score_nets(board, rules, policy: dict | None = None) -> dict:
    """返回每个网络的类别、六轴特征、加权项与 priority，按布线队列排好序。"""
    p = normalize(policy)
    feats = _features(board, rules, p)
    w = p["weights"]
    order = p["order"]["nets"]
    all_nets = set(feats)
    rows = []
    for net, f in feats.items():
        cats = net_categories(net, rules)
        cats = _drop_unpaired(cats, net, all_nets)
        cat = primary_category(cats, order)
        try:
            base = min(1.0, max(0.0, rules.class_of(net).priority / 100.0))
        except Exception:  # noqa: BLE001
            base = 0.5
        terms = {k: round(w[k] * f[k], 4) for k in WEIGHTS}
        priority = base + sum(terms.values())
        if "length_first" in p["methods"]:
            priority += 1.5 * f["length"]
        if "via_min" in p["methods"]:
            priority += 1.0 * f["via"]
        if "diffpair" in p["methods"] and "diffpair" in cats:
            priority -= 0.5
        rows.append({
            "net": net,
            "category": cat,
            "categories": sorted(cats),
            "class": getattr(rules.class_of(net), "name", "Default"),
            "category_rank": order.index(cat) if cat in order else len(order),
            "base": round(base, 4),
            "features": f,
            "terms": terms,
            "priority": round(priority, 4),
        })
    rows.sort(key=lambda r: (r["category_rank"], r["priority"], -r["features"]["est_length_mm"],
                             r["net"]))
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return {
        "ok": True,
        "policy": p,
        "queue": rows,
        "summary": {
            "nets": len(rows),
            "methods": p["methods"],
            "weights": w,
            "order": order,
            "top": [{k: r[k] for k in ("rank", "net", "category", "priority", "class")}
                    for r in rows[:12]],
            "by_category": {c: sum(1 for r in rows if r["category"] == c) for c in order},
        },
    }


def order_nets(board, rules, policy: dict | None = None,
               only: Iterable[str] | None = None) -> list[dict]:
    scored = score_nets(board, rules, policy)
    rows = scored["queue"]
    if only is not None:
        keep = set(only)
        rows = [r for r in rows if r["net"] in keep]
    return rows


# --------------------------------------------------------------------------- #
# 器件摆放顺序
# --------------------------------------------------------------------------- #
def _is_connector(f) -> bool:
    ref = str(getattr(f, "ref", "")).upper()
    if ref.startswith(("J", "USB", "CON", "P", "BAT")):
        return True
    try:
        tags = (f.definition().tags or []) if getattr(f, "_def", None) else []
    except Exception:  # noqa: BLE001
        tags = []
    return any(t in ("connector", "header", "jst", "usb", "battery") for t in tags)


def footprint_category(f, rules, policy: dict | None = None) -> str:
    p = normalize(policy)
    if _is_connector(f):
        return "io"
    cats: set[str] = set()
    try:
        pads = f.place_pads()
    except Exception:  # noqa: BLE001
        pads = []
    for pad in pads:
        if pad.net and pad.net != "NO_NET":
            cats |= net_categories(pad.net, rules)
    ref = str(f.ref).upper()
    value = str(getattr(f, "value", "") or "").upper()
    if ref.startswith(("Q", "L", "D", "U")) and ("MOS" in value or "LDO" in value or
                                                 "DCDC" in value or "BUCK" in value):
        cats.add("power")
    if "clock" in cats or "diffpair" in cats:
        cats.add("high_speed")
    if "high_current" in cats:
        cats.add("power")
    if not cats:
        cats.add("digital")
    return primary_category(cats, p["order"]["place"])


def placement_order(board, rules, policy: dict | None = None) -> dict:
    """器件摆放顺序：先电源/功率，再高速，再模拟，再数字，最后 IO。

    连接器不参与前面的排序（它由 ``place._snap_connectors`` 贴边），但仍会出现在
    返回值里，方便报告说明「为什么这块先放」。
    """
    p = normalize(policy)
    order = p["order"]["place"]
    rows = []
    for f in board.footprints:
        cat = footprint_category(f, rules, p)
        area = 0.0
        try:
            b = f.courtyard_bbox()
            area = b.w * b.h
        except Exception:  # noqa: BLE001
            pass
        rows.append({"ref": f.ref, "category": cat,
                     "rank": order.index(cat) if cat in order else len(order),
                     "area": round(area, 2)})
    rows.sort(key=lambda r: (r["rank"], -r["area"], r["ref"]))
    return {
        "order": [r["ref"] for r in rows],
        "rows": rows,
        "categories": order,
        "by_category": {c: [r["ref"] for r in rows if r["category"] == c] for c in order},
    }


# --------------------------------------------------------------------------- #
# 汇总（面板/报告共用）
# --------------------------------------------------------------------------- #
def policy_radar(policy: dict | None) -> list[dict]:
    p = normalize(policy)
    return [{"axis": k, "value": p["weights"][k]} for k in WEIGHTS]


def describe(policy: dict | None) -> str:
    p = normalize(policy)
    w = p["weights"]
    return ("方法 " + "+".join(p["methods"]) +
            "；权重 " + " ".join(f"{k}={w[k]:g}" for k in WEIGHTS) +
            "；网络顺序 " + "→".join(p["order"]["nets"]))
