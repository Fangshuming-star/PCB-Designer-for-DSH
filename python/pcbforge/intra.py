"""块内布局：常见电路模板优先，模拟退火兜底（调研文档 §3.3 / 契约 §2）。

做什么
------
对 ``board.modules`` 里的每个功能块：

1. **模板优先**：内置 10 个常见电路模板（DCDC / LDO / 晶振 / USB / CAN / 去耦 /
   运放 / LED / TVS / 复位）。模板是常量表：写清「主器件 + 输入/输出电容 + 储能电感 +
   保护二极管…」的相对方位与**硬间距**，按器件种类/型号关键词/网络名匹配；
   模板布局按实际封装尺寸算，不假设 0603，因此 0805/大电感也不会撞。
2. **SA 兜底**：没有模板可匹配（或模板布局因尺寸过大产生重叠）时，块内小规模
   （<20 件）用模拟退火：目标 = 飞线 HPWL + 重叠惩罚 + 面积；允许 0/90/180/270
   旋转；``--iters`` 上限、``--seed`` 固定即同结果、``cancel_check`` 可中断。
3. 输出块内**相对坐标**（以块左下角为原点），由 ``cmd_intra --apply`` 加上块原点后
   写进 ``board.json``；块间位置来自 ``checks/floorplan.json``（没有就按块尺寸在板框内
   做货架打包），所以两级布局可以分开跑、分开审查。

为什么
------
调研 §3.3 的结论是「模板优先、无模板再退火」：常见电路用模板质量高且可解释，
不常见电路用 SA 保证有结果。模板匹配只做「猜 + 给理由」，不决定电气正确性；
关键间距在这里是硬约束（重叠即判失败），真正的 DRC 留给布线后完整跑。

输出
----
* ``<proj>/checks/intra.json``（每个块的模板/理由/相对坐标/HPWL/重叠数）；
* ``<proj>/reports/intra.md``；
* ``--apply`` 时把成员绝对坐标写回 ``board.json`` 并 ``proj.save_board``。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
from typing import Callable

from . import geom, util
from .floorplan import rotate_rel

# 模板匹配阈值：低于它视为「没有可用模板」，直接走 SA
MATCH_THRESHOLD = 0.25
# SA 默认块内间隙（mm）
INTRA_GAP = 0.4
# 每个模板最多处理多少个成员；再大就交给 SA（模板规则按小电路写）
TEMPLATE_MAX_MEMBERS = 24


def _print_json(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _fail(msg: str) -> int:
    _print_json({"ok": False, "error": msg})
    return 2


def _prefix(ref: str) -> str:
    m = re.match(r"([A-Za-z]+)", str(ref))
    return m.group(1).upper() if m else ""


# --------------------------------------------------------------------------- #
# 器件分类（模板槽位用）：只认「种类」，不认位号含义
# --------------------------------------------------------------------------- #
def member_kind(m: dict) -> str:
    """器件种类：ic/capacitor/resistor/inductor/diode/crystal/connector/led/
    switch/transistor/other。模板槽位按这个分类取件。"""
    ref = str(m.get("ref", ""))
    pref = _prefix(ref)
    text = " ".join(str(m.get(k, "")) for k in ("fp", "value", "mpn")).lower()
    if pref in ("Y", "X") or "xtal" in text or "crystal" in text or "3225" in text:
        return "crystal"
    if pref == "L":
        return "inductor"
    if ref.upper().startswith("LED") or "led" in text:
        return "led"
    if pref in ("SW", "K", "KEY", "BTN") or "switch" in text or "按键" in text:
        return "switch"
    if pref == "Q":
        return "transistor"
    if pref in ("D", "TVS", "ESD"):
        return "diode"
    if pref == "R":
        return "resistor"
    if pref == "C":
        return "capacitor"
    if pref in ("U", "IC", "A"):
        return "ic"
    if pref in ("J", "USB", "CON", "P", "BAT") or any(
            w in text for w in ("connector", "header", "usb", "jst", "排针")):
        return "connector"
    return "other"


def _as_member(m, values: dict | None = None) -> dict:
    if isinstance(m, dict):
        out = dict(m)
    else:
        out = {"ref": str(m)}
    if values and out.get("ref") in values:
        out.setdefault("value", str(values[out["ref"]]))
    out.setdefault("ref", "")
    out.setdefault("fp", "")
    out.setdefault("value", "")
    out.setdefault("mpn", "")
    return out


def _member_text(m: dict) -> str:
    return " ".join(str(m.get(k, "")) for k in ("ref", "fp", "value", "mpn")).lower()


def _member_nets(m: dict) -> set[str]:
    nets = m.get("nets")
    if isinstance(nets, (set, frozenset, list, tuple)):
        return {str(n) for n in nets if n}
    return set()


# --------------------------------------------------------------------------- #
# 模板库（10 个常见电路；常量表，便于人工审阅与扩展）
# --------------------------------------------------------------------------- #
# 槽位 kind 取值 = member_kind 的返回值；count 可以是整数或 "rest"（剩余同类）。
CIRCUIT_TEMPLATES: tuple[dict, ...] = (
    {
        "id": "dcdc", "name": "DCDC 降压", "role": "power",
        "keywords": ("dcdc", "buck", "boost", "tps", "mp2", "mp15", "sy8",
                     "lm25", "regulator", "降压", "升压"),
        "net_keywords": ("SW", "LX", "BOOT", "VIN", "VOUT", "FB"),
        "requires": (("ic", 1), ("inductor", 1)),
        "slots": (
            {"slot": "ic", "kind": "ic", "count": 1},
            {"slot": "l", "kind": "inductor", "count": 1},
            {"slot": "cin", "kind": "capacitor", "count": 2},
            {"slot": "cout", "kind": "capacitor", "count": "rest"},
            {"slot": "d", "kind": "diode", "count": 1},
            {"slot": "rf", "kind": "resistor", "count": 2},
        ),
        # (父槽位, 子槽位, 方位, 硬间距)：输入电容贴 VIN、电感贴 SW、输出电容贴 VOUT、
        # 反馈分压靠 FB；环路（SW-电感-二极管）面积最小
        "relations": (("ic", "cin", "left", 0.8),
                      ("ic", "l", "right", 0.8),
                      ("l", "d", "right", 0.6),
                      ("ic", "cout", "bottom", 0.8),
                      ("ic", "rf", "bottom", 0.8)),
        "gap": 0.6,
    },
    {
        "id": "ldo", "name": "LDO 稳压", "role": "power",
        "keywords": ("ldo", "1117", "78l", "xc62", "regulator", "rt9", "sgm",
                     "稳压"),
        "net_keywords": ("VIN", "VOUT", "3V3", "5V"),
        "requires": (("ic", 1), ("capacitor", 1)),
        "slots": (
            {"slot": "ic", "kind": "ic", "count": 1},
            {"slot": "cin", "kind": "capacitor", "count": 1},
            {"slot": "cout", "kind": "capacitor", "count": "rest"},
        ),
        "relations": (("ic", "cin", "left", 0.8),
                      ("ic", "cout", "right", 0.8)),
        "gap": 0.5,
    },
    {
        "id": "crystal", "name": "晶振", "role": "clock",
        "keywords": ("xtal", "crystal", "3225", "hc49", "8m", "16m", "32.768",
                     "晶振"),
        "net_keywords": ("XTAL", "OSC", "XI", "XO", "CLK"),
        "requires": (("crystal", 1),),
        "slots": (
            {"slot": "y", "kind": "crystal", "count": 1},
            {"slot": "c1", "kind": "capacitor", "count": 1},
            {"slot": "c2", "kind": "capacitor", "count": "rest"},
        ),
        # 晶振对杂散电容敏感：间距给到 1.0 mm
        "relations": (("y", "c1", "left", 1.0),
                      ("y", "c2", "right", 1.0)),
        "gap": 1.0,
    },
    {
        "id": "usb", "name": "USB 接口", "role": "io",
        "keywords": ("usb", "type-c", "typec", "cc1", "cc2", "usb_"),
        "net_keywords": ("USB_DP", "USB_DM", "DP", "DM", "CC1", "CC2", "VBUS"),
        "requires": (("connector", 1),),
        "slots": (
            {"slot": "j", "kind": "connector", "count": 1},
            {"slot": "esd", "kind": "diode", "count": "rest"},
            {"slot": "c", "kind": "capacitor", "count": "rest"},
            {"slot": "r", "kind": "resistor", "count": "rest"},
        ),
        # ESD 必须紧贴接口（先保护后走线）
        "relations": (("j", "esd", "right", 0.6),
                      ("j", "c", "bottom", 0.5),
                      ("j", "r", "right", 0.6)),
        "gap": 0.5,
    },
    {
        "id": "can", "name": "CAN 收发", "role": "driver",
        "keywords": ("can", "tja", "max3051", "sn65", "canh", "canl"),
        "net_keywords": ("CANH", "CANL", "CAN_TX", "CAN_RX"),
        "requires": (("ic", 1), ("connector", 1)),
        "slots": (
            {"slot": "ic", "kind": "ic", "count": 1},
            {"slot": "j", "kind": "connector", "count": 1},
            {"slot": "r", "kind": "resistor", "count": "rest"},
            {"slot": "c", "kind": "capacitor", "count": "rest"},
        ),
        "relations": (("ic", "j", "right", 0.8),
                      ("ic", "r", "bottom", 0.6),
                      ("ic", "c", "left", 0.6)),
        "gap": 0.5,
    },
    {
        "id": "decoupling", "name": "去耦电容组", "role": "power",
        "keywords": ("100n", "0.1u", "decouple", "去耦", "0.1uf", "104"),
        "net_keywords": ("VCC", "VDD", "3V3", "5V", "GND"),
        "requires": (("capacitor", 2),),
        "slots": ({"slot": "c", "kind": "capacitor", "count": "rest"},),
        "relations": (),
        "gap": 0.35,
    },
    {
        "id": "opamp", "name": "运放", "role": "analog",
        "keywords": ("opamp", "lm358", "lm324", "opa", "tl07", "njm", "mcp600",
                     "运放"),
        "net_keywords": ("IN+", "IN-", "OUT", "V+", "V-"),
        "requires": (("ic", 1), ("resistor", 1)),
        "slots": (
            {"slot": "ic", "kind": "ic", "count": 1},
            {"slot": "rin", "kind": "resistor", "count": 1},
            {"slot": "rf", "kind": "resistor", "count": "rest"},
            {"slot": "c", "kind": "capacitor", "count": "rest"},
        ),
        "relations": (("ic", "rin", "left", 0.6),
                      ("ic", "rf", "top", 0.6),
                      ("ic", "c", "bottom", 0.6)),
        "gap": 0.5,
    },
    {
        "id": "led", "name": "LED 指示", "role": "io",
        "keywords": ("led", "indicator", "状态灯", "指示灯"),
        "net_keywords": ("LED", "GPIO", "3V3"),
        "requires": (("led", 1), ("resistor", 1)),
        "slots": (
            {"slot": "led", "kind": "led", "count": 1},
            {"slot": "r", "kind": "resistor", "count": "rest"},
            {"slot": "j", "kind": "connector", "count": "rest"},
        ),
        "relations": (("led", "r", "right", 0.5),
                      ("j", "led", "right", 0.8)),
        "gap": 0.4,
    },
    {
        "id": "tvs", "name": "TVS 保护", "role": "protection",
        "keywords": ("tvs", "esd", "smaj", "smb", "pesd", "保护"),
        "net_keywords": ("VBUS", "VIN", "GND", "SIG"),
        "requires": (("diode", 1),),
        "slots": (
            {"slot": "d", "kind": "diode", "count": 1},
            {"slot": "j", "kind": "connector", "count": "rest"},
            {"slot": "c", "kind": "capacitor", "count": "rest"},
        ),
        "relations": (("j", "d", "right", 0.5),
                      ("d", "c", "right", 0.5)),
        "gap": 0.5,
    },
    {
        "id": "reset", "name": "复位电路", "role": "digital",
        "keywords": ("reset", "nrst", "boot", "sw", "复位", "按键"),
        "net_keywords": ("NRST", "RESET", "BOOT", "EN"),
        "requires": (("resistor", 1), ("capacitor", 1)),
        "slots": (
            {"slot": "sw", "kind": "switch", "count": 1},
            {"slot": "r", "kind": "resistor", "count": "rest"},
            {"slot": "c", "kind": "capacitor", "count": "rest"},
            {"slot": "d", "kind": "diode", "count": "rest"},
        ),
        "relations": (("sw", "r", "right", 0.5),
                      ("sw", "c", "bottom", 0.5),
                      ("sw", "d", "left", 0.5)),
        "gap": 0.4,
    },
)

_TEMPLATE_BY_ID = {t["id"]: t for t in CIRCUIT_TEMPLATES}


def template_ids() -> list[str]:
    return [t["id"] for t in CIRCUIT_TEMPLATES]


# --------------------------------------------------------------------------- #
# 模板匹配与槽位分配（纯函数）
# --------------------------------------------------------------------------- #
def _requires_ok(tpl: dict, members: list[dict]) -> bool:
    kinds: dict[str, int] = {}
    for m in members:
        k = member_kind(m)
        kinds[k] = kinds.get(k, 0) + 1
    for kind, count in tpl.get("requires", ()):
        if kinds.get(kind, 0) < int(count):
            return False
    return True


def match_template(members: list, nets, values: dict | None = None
                   ) -> tuple[str | None, float, list[str]]:
    """按器件种类/型号关键词/网络名给块挑模板，返回 (模板 id, 匹配分, 理由)。

    * ``members``：器件 dict（含 ref/fp/value/mpn）或位号字符串；
    * ``nets``：块内网络名集合；
    * ``values``：可选的 位号→值（当 ``members`` 只给位号时补全）；
    纯函数：同输入同结果，不读文件。
    """
    ms = [_as_member(m, values) for m in members]
    if not ms:
        return (None, 0.0, ["空块：没有可匹配的器件"])
    text = " ".join(_member_text(m) for m in ms).lower()
    net_text = " ".join(sorted(str(n) for n in (nets or ()) if n)).lower()
    best: tuple[str | None, float, list[str]] = (None, 0.0, [])
    for tpl in CIRCUIT_TEMPLATES:
        if len(ms) > TEMPLATE_MAX_MEMBERS:
            continue
        if not _requires_ok(tpl, ms):
            continue
        text_hits = [kw for kw in tpl["keywords"] if kw.lower() in text]
        net_hits = [kw for kw in tpl["net_keywords"] if kw.lower() in net_text]
        if not text_hits and not net_hits:
            continue
        text_score = min(1.0, len(text_hits) / 2.0)
        net_score = min(1.0, len(net_hits) / 2.0)
        score = round(0.55 * text_score + 0.45 * net_score, 3)
        if score <= best[1]:
            continue
        reasons: list[str] = []
        if text_hits:
            reasons.append("型号/值关键词命中：" + "、".join(text_hits[:4]))
        if net_hits:
            reasons.append("网络名命中：" + "、".join(net_hits[:4]))
        req = "、".join(f"{k}×{c}" for k, c in tpl.get("requires", ()))
        reasons.append(f"必需器件满足：{req}（块内共 {len(ms)} 件）")
        best = (tpl["id"], score, reasons)
    if best[0] is None or best[1] < MATCH_THRESHOLD:
        return (None, round(best[1], 3), list(best[2]))
    return best


def assign_slots(tpl: dict, members: list[dict]) -> tuple[dict[str, list[str]], list[str]]:
    """把块内成员按模板槽位分类：返回 (槽位→位号列表, 未分配位号列表)。"""
    used: set[str] = set()
    assign: dict[str, list[str]] = {}
    for slot in tpl.get("slots", ()):
        kind = slot["kind"]
        avail = sorted(m["ref"] for m in members
                       if m["ref"] not in used and member_kind(m) == kind)
        count = slot.get("count", 1)
        take = avail if count == "rest" else avail[:max(0, int(count))]
        if take:
            assign[slot["slot"]] = take
            used.update(take)
    left = [m["ref"] for m in sorted(members, key=lambda x: str(x["ref"]))
            if m["ref"] not in used]
    return assign, left


# --------------------------------------------------------------------------- #
# 模板布局（按真实封装尺寸放，硬间距）
# --------------------------------------------------------------------------- #
def _box_of(center: tuple[float, float], w: float, h: float) -> tuple[float, float, float, float]:
    return (center[0] - w / 2.0, center[1] - h / 2.0,
            center[0] + w / 2.0, center[1] + h / 2.0)


def _overlap(a: tuple, b: tuple, gap: float = 0.0) -> float:
    ix = min(a[2], b[2]) - max(a[0], b[0]) + gap
    iy = min(a[3], b[3]) - max(a[1], b[1]) + gap
    if ix > 1e-9 and iy > 1e-9:
        return ix * iy
    return 0.0


def _bbox_of_refs(centers: dict, dims: dict, refs: list[str]) -> tuple | None:
    boxes = [_box_of(centers[r], *dims[r]) for r in refs if r in centers]
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _layout_template(tpl: dict, assign: dict[str, list[str]],
                     dims: dict[str, tuple[float, float]],
                     gap: float) -> tuple[dict[str, tuple[float, float]], float, float]:
    """按模板关系摆放：返回 (成员中心坐标, 块宽, 块高)，坐标以块左下角为原点。"""
    centers: dict[str, tuple[float, float]] = {}
    primary = tpl["slots"][0]["slot"] if tpl.get("slots") else None
    primary_refs = assign.get(primary, []) if primary else []
    x = 0.0
    for ref in primary_refs:
        w, h = dims[ref]
        centers[ref] = (x + w / 2.0, h / 2.0)
        x += w + gap
    # 同一 (父槽位, 方位) 的子件整体居中于父件该侧，避免不同关系互相压住
    group_total: dict[tuple[str, str], float] = {}
    group_max_gap: dict[tuple[str, str], float] = {}
    for parent, child, side, g in tpl.get("relations", ()):
        refs = assign.get(child, [])
        if not refs:
            continue
        key = (parent, side)
        along = 0 if side in ("bottom", "top") else 1
        length = sum(dims[r][along] for r in refs) + gap * max(0, len(refs) - 1)
        group_total[key] = group_total.get(key, 0.0) + length
        group_max_gap[key] = max(group_max_gap.get(key, 0.0), float(g))
    cursor: dict[tuple[str, str], float] = {}
    for parent, child, side, g in tpl.get("relations", ()):
        parent_refs = [r for r in assign.get(parent, []) if r in centers]
        child_refs = [r for r in assign.get(child, []) if r not in centers]
        if not parent_refs or not child_refs:
            continue
        pb = _bbox_of_refs(centers, dims, parent_refs)
        assert pb is not None
        key = (parent, side)
        if key not in cursor:
            cursor[key] = (pb[0] + pb[2]) / 2.0 if side in ("bottom", "top") \
                else (pb[1] + pb[3]) / 2.0
            cursor[key] -= group_total.get(key, 0.0) / 2.0
        for ref in child_refs:
            w, h = dims[ref]
            if side in ("left", "right"):
                cx = pb[0] - g - w / 2.0 if side == "left" else pb[2] + g + w / 2.0
                cy = cursor[key] + h / 2.0
                centers[ref] = (cx, cy)
                cursor[key] += h + max(g, group_max_gap.get(key, 0.0))
            else:
                cy = pb[1] - g - h / 2.0 if side == "bottom" else pb[3] + g + h / 2.0
                cx = cursor[key] + w / 2.0
                centers[ref] = (cx, cy)
                cursor[key] += w + max(g, group_max_gap.get(key, 0.0))
    # 未进任何槽位的成员：放到整体下方做货架，保持可复现
    left = [r for r in sorted(dims) if r not in centers]
    if left:
        bbox = _bbox_of_refs(centers, dims, list(centers)) if centers else (0.0, 0.0, 0.0, 0.0)
        row_x = bbox[0]
        row_y = bbox[1] - gap
        row_h = 0.0
        width_limit = max(bbox[2] - bbox[0], 20.0)
        for ref in sorted(left, key=lambda r: (-(dims[r][0] * dims[r][1]), r)):
            w, h = dims[ref]
            if row_x > bbox[0] and row_x + w > bbox[0] + width_limit:
                row_x = bbox[0]
                row_y -= row_h + gap
                row_h = 0.0
            centers[ref] = (row_x + w / 2.0, row_y - h / 2.0)
            row_x += w + gap
            row_h = max(row_h, h)
    if not centers:
        return ({}, 0.0, 0.0)
    # 归一化：整体平移到左下角原点
    boxes = [_box_of(centers[r], *dims[r]) for r in centers]
    min_x = min(b[0] for b in boxes)
    min_y = min(b[1] for b in boxes)
    max_x = max(b[2] for b in boxes)
    max_y = max(b[3] for b in boxes)
    out = {r: (round(cx - min_x, 4), round(cy - min_y, 4))
           for r, (cx, cy) in centers.items()}
    return (out, round(max_x - min_x, 4), round(max_y - min_y, 4))


def _count_overlaps(centers: dict, dims: dict, gap: float = 0.0) -> int:
    refs = sorted(centers)
    boxes = {r: _box_of(centers[r], *dims[r]) for r in refs}
    n = 0
    for i in range(len(refs)):
        for j in range(i + 1, len(refs)):
            if _overlap(boxes[refs[i]], boxes[refs[j]], gap) > 0.0:
                n += 1
    return n


# --------------------------------------------------------------------------- #
# SA 兜底（纯函数）
# --------------------------------------------------------------------------- #
def _shelf_centers(dims: dict[str, tuple[float, float]], gap: float
                   ) -> dict[str, tuple[float, float]]:
    refs = sorted(dims)
    if not refs:
        return {}
    total = sum(max(0.01, dims[r][0]) * max(0.01, dims[r][1]) for r in refs) or 1.0
    max_w = max(dims[r][0] for r in refs)
    target_w = max(max_w, math.sqrt(total) * 1.3)
    order = sorted(refs, key=lambda r: (-(dims[r][0] * dims[r][1]), r))
    x = y = row_h = 0.0
    out: dict[str, tuple[float, float]] = {}
    for r in order:
        w, h = dims[r]
        if x > 0.0 and x + w > target_w + 1e-9:
            x = 0.0
            y += row_h + gap
            row_h = 0.0
        out[r] = (x + w / 2.0, y + h / 2.0)
        x += w + gap
        row_h = max(row_h, h)
    return out


def _dims_at(dims: dict[str, tuple[float, float]], ref: str, rot: int) -> tuple[float, float]:
    w, h = dims[ref]
    return (h, w) if int(rot) % 180 == 90 else (w, h)


def _intra_hpwl(centers: dict, dims: dict, rots: dict,
                conns: list[tuple[str, str, float]]) -> float:
    total = 0.0
    for a, b, w in conns:
        if a not in centers or b not in centers:
            continue
        ax, ay = centers[a]
        bx, by = centers[b]
        total += max(1e-6, float(w)) * (abs(ax - bx) + abs(ay - by))
    return total


def _intra_cost(centers: dict, dims: dict, rots: dict,
                conns: list[tuple[str, str, float]], gap: float) -> float:
    refs = sorted(centers)
    boxes = {r: _box_of(centers[r], *_dims_at(dims, r, rots.get(r, 0))) for r in refs}
    cost = 0.0
    for i in range(len(refs)):
        for j in range(i + 1, len(refs)):
            area = _overlap(boxes[refs[i]], boxes[refs[j]], gap)
            if area > 0.0:
                cost += 800.0 * area + 20.0
    cost += _intra_hpwl(centers, dims, rots, conns)
    if refs:
        min_x = min(b[0] for b in boxes.values())
        min_y = min(b[1] for b in boxes.values())
        max_x = max(b[2] for b in boxes.values())
        max_y = max(b[3] for b in boxes.values())
        cost += 0.03 * (max_x - min_x) * (max_y - min_y)
    return cost


def _legalize_intra(centers: dict, dims: dict, rots: dict, gap: float,
                    max_rounds: int = 300) -> dict[str, tuple[float, float]]:
    pos = {r: tuple(c) for r, c in centers.items()}
    refs = sorted(pos)
    for _ in range(max_rounds):
        boxes = {r: _box_of(pos[r], *_dims_at(dims, r, rots.get(r, 0))) for r in refs}
        clash = None
        for i in range(len(refs)):
            for j in range(i + 1, len(refs)):
                a, b = refs[i], refs[j]
                if _overlap(boxes[a], boxes[b], gap) > 0.0:
                    clash = (a, b)
                    break
            if clash:
                break
        if clash is None:
            break
        a, b = clash
        ba, bb = boxes[a], boxes[b]
        ox = min(ba[2], bb[2]) - max(ba[0], bb[0])
        oy = min(ba[3], bb[3]) - max(ba[1], bb[1])
        ca = ((ba[0] + ba[2]) / 2.0, (ba[1] + ba[3]) / 2.0)
        cb = ((bb[0] + bb[2]) / 2.0, (bb[1] + bb[3]) / 2.0)
        if ox < oy:
            pos[b] = (pos[b][0] + (ox + gap) * (1.0 if cb[0] >= ca[0] else -1.0), pos[b][1])
        else:
            pos[b] = (pos[b][0], pos[b][1] + (oy + gap) * (1.0 if cb[1] >= ca[1] else -1.0))
    return pos


def anneal_intra(members: list[dict], conns: list[tuple[str, str, float]] | None = None,
                 gap: float = INTRA_GAP, iters: int = 4000, seed: int = 0,
                 cancel_check: Callable[[], bool] | None = None) -> dict:
    """块内模拟退火：平移/90° 旋转/交换，目标 HPWL + 重叠 + 面积。

    ``members``：``[{"ref","w","h"}]``；``conns``：``[(A,B,权重)]``（块内网络）。
    同 ``seed``/``iters`` 必得同结果；``cancel_check`` 每 64 次调用一次。
    """
    conns = list(conns or [])
    dims = {str(m["ref"]): (float(m["w"]), float(m["h"])) for m in members}
    refs = sorted(dims)
    if not refs:
        return {"placements": {}, "hpwl": 0.0, "overlaps": 0,
                "width": 0.0, "height": 0.0, "cancelled": False, "iterations": 0}
    rng = random.Random(int(seed))
    centers = _shelf_centers(dims, gap)
    rots = {r: 0 for r in refs}
    cur_cost = _intra_cost(centers, dims, rots, conns, gap)
    best_centers = dict(centers)
    best_rots = dict(rots)
    best_cost = cur_cost
    iters = max(0, int(iters))
    max_side = max(max(w, h) for w, h in dims.values())
    t0 = max(1.0, max_side * 1.5)
    t1 = max(0.01, t0 * 0.002)
    cancelled = False
    used = 0
    for it in range(iters):
        used = it + 1
        if cancel_check is not None and it % 64 == 0 and cancel_check():
            cancelled = True
            break
        frac = it / max(1, iters - 1)
        temp = t0 * ((t1 / t0) ** frac)
        cand_c = dict(centers)
        cand_r = dict(rots)
        roll = rng.random()
        if roll < 0.6 or len(refs) == 1:
            ref = refs[rng.randrange(len(refs))]
            step = max(0.25, temp)
            cand_c[ref] = (centers[ref][0] + rng.uniform(-step, step),
                           centers[ref][1] + rng.uniform(-step, step))
        elif roll < 0.82:
            ref = refs[rng.randrange(len(refs))]
            cand_r[ref] = (int(rots[ref]) + 90) % 360
        else:
            a = refs[rng.randrange(len(refs))]
            b = refs[rng.randrange(len(refs))]
            if a == b:
                b = refs[(refs.index(a) + 1) % len(refs)]
            cand_c[a], cand_c[b] = cand_c[b], cand_c[a]
        new_cost = _intra_cost(cand_c, dims, cand_r, conns, gap)
        delta = new_cost - cur_cost
        if delta <= 0.0 or rng.random() < math.exp(-delta / max(temp, 1e-9)):
            centers, rots, cur_cost = cand_c, cand_r, new_cost
            if new_cost < best_cost - 1e-9:
                best_centers = dict(cand_c)
                best_rots = dict(cand_r)
                best_cost = new_cost
    best_centers = _legalize_intra(best_centers, dims, best_rots, gap)
    # 归一化到左下角原点
    boxes = {r: _box_of(best_centers[r], *_dims_at(dims, r, best_rots.get(r, 0) % 360))
             for r in refs}
    min_x = min(b[0] for b in boxes.values())
    min_y = min(b[1] for b in boxes.values())
    max_x = max(b[2] for b in boxes.values())
    max_y = max(b[3] for b in boxes.values())
    placements = {}
    for r in refs:
        cx, cy = best_centers[r]
        placements[r] = {"dx": round(cx - min_x, 4), "dy": round(cy - min_y, 4),
                         "rot": int(best_rots.get(r, 0)) % 360}
    return {
        "placements": placements,
        "hpwl": round(_intra_hpwl(best_centers, dims, best_rots, conns), 3),
        "overlaps": _count_actual_overlaps(placements, dims),
        "width": round(max_x - min_x, 4),
        "height": round(max_y - min_y, 4),
        "cancelled": cancelled,
        "iterations": used,
    }


def _count_actual_overlaps(placements: dict, dims: dict[str, tuple[float, float]]) -> int:
    refs = sorted(placements)
    boxes = {r: _box_of((placements[r]["dx"], placements[r]["dy"]),
                        *_dims_at(dims, r, placements[r]["rot"])) for r in refs}
    n = 0
    for i in range(len(refs)):
        for j in range(i + 1, len(refs)):
            if _overlap(boxes[refs[i]], boxes[refs[j]], 0.0) > 0.0:
                n += 1
    return n


# --------------------------------------------------------------------------- #
# 一个块的完整块内布局（模板优先，SA 兜底）
# --------------------------------------------------------------------------- #
def place_block(members: list[dict], conns: list[tuple[str, str, float]] | None = None,
                template: str | None = None, gap: float = INTRA_GAP,
                iters: int = 4000, seed: int = 0,
                cancel_check: Callable[[], bool] | None = None) -> dict:
    """单块布局纯函数：返回模板/理由/相对坐标/HPWL/重叠数。"""
    members = [_as_member(m) for m in members]
    dims = {m["ref"]: (float(m["w"]), float(m["h"])) for m in members if m.get("ref")}
    members = [m for m in members if m["ref"] in dims]
    nets = set()
    for m in members:
        nets |= _member_nets(m)
    if template is None:
        tpl_id, score, reasons = match_template(
            members, nets, {m["ref"]: m.get("value", "") for m in members})
    elif template in _TEMPLATE_BY_ID:
        tpl_id, score, reasons = template, 1.0, [f"调用方指定模板 {template}"]
    else:
        tpl_id, score, reasons = None, 0.0, [f"未知模板 {template}，改用 SA"]
    if tpl_id and tpl_id in _TEMPLATE_BY_ID and len(members) <= TEMPLATE_MAX_MEMBERS:
        tpl = _TEMPLATE_BY_ID[tpl_id]
        assign, _left = assign_slots(tpl, members)
        centers, width, height = _layout_template(tpl, assign, dims, gap=tpl.get("gap", gap))
        overlaps = _count_overlaps(centers, dims, gap=0.0)
        if centers and not overlaps:
            rots = {r: 0 for r in centers}
            return {
                "template": tpl_id, "template_name": tpl["name"],
                "role": tpl["role"], "score": score,
                "reasons": reasons + [f"模板 {tpl['name']} 按 {len(tpl.get('relations', ()))} 条"
                                      f"相对位置关系摆放，硬间距 {tpl.get('gap', gap)} mm"],
                "placements": {r: {"dx": round(centers[r][0], 4),
                                   "dy": round(centers[r][1], 4), "rot": 0}
                               for r in centers},
                "hpwl": round(_intra_hpwl(centers, dims, rots, list(conns or [])), 3),
                "overlaps": 0, "width": width, "height": height,
                "cancelled": False, "iterations": 0, "degraded": False,
            }
        reasons = list(reasons) + [
            f"模板 {tpl_id} 布局出现 {overlaps} 处重叠（块内器件尺寸/数量不匹配），退化为 SA"]
    elif tpl_id is None and template is None:
        reasons = list(reasons) + ["无匹配模板：使用模拟退火（HPWL + 重叠 + 间距）"]
    sa = anneal_intra(members, conns, gap=gap, iters=iters, seed=seed,
                      cancel_check=cancel_check)
    return {
        "template": None, "template_name": "", "role": "misc", "score": score,
        "reasons": list(reasons),
        "placements": sa["placements"], "hpwl": sa["hpwl"],
        "overlaps": sa["overlaps"], "width": sa["width"], "height": sa["height"],
        "cancelled": sa["cancelled"], "iterations": sa["iterations"],
        "degraded": bool(tpl_id),
    }


# --------------------------------------------------------------------------- #
# 从工程读数据（IO 层）
# --------------------------------------------------------------------------- #
def _net_map(board) -> dict[str, set[str]]:
    nets: dict[str, set[str]] = {}
    for f in board.footprints:
        refs = {str(n) for n in (f.pads or {}).values()
                if n and str(n) not in ("", "NO_NET")}
        if not refs:
            try:
                refs = {str(p.net) for p in f.place_pads()
                        if p.net and p.net not in ("", "NO_NET")}
            except KeyError:
                refs = set()
        for n in refs:
            nets.setdefault(n, set()).add(f.ref)
    return nets


def _member_connections(refs: list[str], net_map: dict[str, set[str]]
                        ) -> list[tuple[str, str, float]]:
    """块内器件两两连线权重：共享网络 Σ1/(块内引脚-1)，确定性排序。"""
    rs = set(refs)
    acc: dict[tuple[str, str], float] = {}
    for net, all_refs in sorted(net_map.items()):
        inside = sorted(all_refs & rs)
        if len(inside) < 2:
            continue
        w = 1.0 / max(1, len(inside) - 1)
        for i in range(len(inside)):
            for j in range(i + 1, len(inside)):
                key = (inside[i], inside[j])
                acc[key] = acc.get(key, 0.0) + w
    return [(a, b, round(w, 6)) for (a, b), w in sorted(acc.items())]


def _block_members(board, members: list[str]) -> list[dict]:
    out: list[dict] = []
    nets = _net_map(board)
    for ref in sorted(str(r) for r in members):
        f = board.fp(ref)
        if f is None:
            continue
        try:
            b = f.courtyard_bbox()
        except KeyError:
            continue
        if b.w <= 1e-9 or b.h <= 1e-9:
            continue
        member_nets = {n for n, rs in nets.items() if ref in rs}
        out.append({"ref": ref, "w": float(b.w), "h": float(b.h),
                    "fp": f.fp, "value": f.value, "mpn": f.mpn,
                    "nets": member_nets, "prefix": _prefix(ref)})
    return out


def place_intra(board, blocks: list[dict], iters: int = 4000, seed: int = 0,
                cancel_check: Callable[[], bool] | None = None) -> dict:
    """对 ``board.modules`` 的每个块做块内布局（纯计算，不改 board）。"""
    results: list[dict] = []
    net_map = _net_map(board)
    for block in blocks:
        members = _block_members(board, list(block.get("members") or []))
        refs = [m["ref"] for m in members]
        conns = _member_connections(refs, net_map)
        res = place_block(members, conns, iters=iters, seed=seed,
                          cancel_check=cancel_check)
        res["id"] = str(block.get("id") or "")
        if not res.get("role") or res.get("role") == "misc":
            res["role"] = block.get("role", res.get("role", "misc"))
        res["members"] = refs
        results.append(res)
    templates = [r["template"] for r in results if r.get("template")]
    return {
        "version": "0.1",
        "blocks": results,
        "summary": {
            "blocks": len(results),
            "template_matched": len(templates),
            "sa_fallback": len(results) - len(templates),
            "overlaps": sum(int(r.get("overlaps") or 0) for r in results),
            "members": sum(len(r.get("members") or []) for r in results),
        },
    }


# --------------------------------------------------------------------------- #
# 坐标结算与落盘
# --------------------------------------------------------------------------- #
def _pack_origins(results: list[dict], bounds: tuple[float, float, float, float],
                  gap: float = 0.5) -> dict[str, tuple[float, float]]:
    """没有 floorplan 证据时：按块内布局尺寸在板框内做确定性货架打包。"""
    x0, y0, x1, _y1 = bounds
    out: dict[str, tuple[float, float]] = {}
    order = sorted(results, key=lambda r: (-(r["width"] * r["height"]), str(r["id"])))
    x, y, row_h = x0, y0, 0.0
    for r in order:
        w, h = float(r["width"]), float(r["height"])
        if x > x0 and x + w > x1:
            x = x0
            y += row_h + gap
            row_h = 0.0
        out[str(r["id"])] = (x, y)
        x += w + gap
        row_h = max(row_h, h)
    return out


def _component_outside(board) -> list[dict]:
    outline = list(board.outline or [])
    if len(outline) < 3:
        return []
    poly = geom.Poly(tuple(outline))
    out: list[dict] = []
    for f in sorted(board.footprints, key=lambda f: f.ref):
        try:
            b = f.courtyard_bbox()
        except KeyError:
            continue
        corners = [(b.x0, b.y0), (b.x1, b.y0), (b.x1, b.y1), (b.x0, b.y1)]
        if not all(poly.contains_point(c) for c in corners):
            out.append({"ref": f.ref})
    return out


def _absolute_positions(board, results: list[dict],
                        origins: dict[str, tuple[float, float]],
                        rotations: dict[str, int]) -> dict[str, tuple[float, float, float]]:
    out: dict[str, tuple[float, float, float]] = {}
    for res in results:
        bid = str(res["id"])
        if bid not in origins:
            continue
        ox, oy = origins[bid]
        rot = int(rotations.get(bid, 0)) % 360
        w, h = float(res["width"]), float(res["height"])
        for ref, p in (res.get("placements") or {}).items():
            f = board.fp(ref)
            if f is None:
                continue
            dx, dy = rotate_rel(float(p["dx"]), float(p["dy"]), rot, w, h)
            angle = (f.angle + int(p.get("rot", 0)) + rot) % 360.0
            out[ref] = (round(ox + dx, 4), round(oy + dy, 4), round(angle, 4))
    return out


def intra_markdown(report: dict) -> str:
    lines = ["# 块内布局报告", ""]
    lines.append(f"- 生成时间：{report.get('generated', '')}")
    lines.append(f"- 参数：iters={report['params']['iters']}，seed={report['params']['seed']}")
    s = report.get("summary") or {}
    lines.append(f"- 块数：{s.get('blocks')}（模板命中 {s.get('template_matched')}，"
                 f"SA 兜底 {s.get('sa_fallback')}），重叠 {s.get('overlaps')}")
    lines.append(f"- 应用：{'是' if report.get('applied') else '否（只出建议）'}")
    lines.append("")
    lines.append("## 1. 每块布局")
    lines.append("")
    lines.append("| 块 | 模板 | 匹配分 | 尺寸 mm | HPWL | 重叠 |")
    lines.append("|---|---|---|---|---|---|")
    for b in report.get("blocks") or []:
        tpl = b.get("template") or "SA 兜底"
        lines.append(f"| {b['id']} | {tpl} | {b.get('score', 0):.2f} | "
                     f"{b.get('width')}×{b.get('height')} | {b.get('hpwl')} | "
                     f"{b.get('overlaps')} |")
    lines.append("")
    lines.append("## 2. 可解释理由")
    lines.append("")
    for b in report.get("blocks") or []:
        lines.append(f"### {b['id']}（{len(b.get('members') or [])} 件）")
        lines.append("")
        for reason in b.get("reasons") or []:
            lines.append(f"- {reason}")
        lines.append("")
    lines.append("## 3. 说明")
    lines.append("")
    lines.append("模板是常量表（相对方位 + 硬间距），只决定块内质量；块间位置来自 "
                 "`checks/floorplan.json`，没有时按块尺寸在板框内货架打包。"
                 "`--apply` 前会检查越界，越界不写盘（退出码 3）。")
    return "\n".join(lines) + "\n"


def cmd_intra(args) -> int:
    """``pcbforge intra <project> [--iters 4000] [--seed 0] [--apply]``。"""
    root = getattr(args, "project", "") or "."
    iters = int(getattr(args, "iters", 4000) or 4000)
    seed = int(getattr(args, "seed", 0) or 0)
    apply = bool(getattr(args, "apply", False))
    cancel_file = getattr(args, "cancel_file", "") or ""

    from .project import Project
    from . import footprints
    p = Project(root)
    lib = footprints.builtin()
    lib.load_dir(p.path("footprints"))
    board = p.read_board(lib)
    if board is None:
        return _fail("缺 board.json（先跑 board）")
    mod_blocks = list(board.modules or [])
    if not mod_blocks:
        mod = p.read_json("modules.json", None) or p.read_json("checks/modules.json", None)
        if isinstance(mod, dict):
            mod_blocks = list(mod.get("blocks") or [])
    if not mod_blocks:
        return _fail("缺功能分区（先跑 pcbforge modules --apply，或生成 modules.json）")

    cancel_path = cancel_file or None
    if cancel_path and os.path.exists(cancel_path):
        try:
            os.remove(cancel_path)
        except OSError:
            pass

    def _cancelled() -> bool:
        return bool(cancel_path) and os.path.exists(cancel_path)

    result = place_intra(board, mod_blocks, iters=iters, seed=seed,
                         cancel_check=_cancelled if cancel_path else None)

    # 块原点：优先 floorplan.json（块间已定），否则按块尺寸在板框内打包
    bb = board.bbox()
    has_outline = len(board.outline) >= 3 and bb.w > 1e-6 and bb.h > 1e-6
    origins: dict[str, tuple[float, float]] = {}
    rotations: dict[str, int] = {}
    fplan = p.read_json("checks/floorplan.json", None)
    if isinstance(fplan, dict):
        for rec in fplan.get("blocks") or []:
            bid = str(rec.get("id") or "")
            if bid:
                origins[bid] = (float(rec.get("x", 0.0)), float(rec.get("y", 0.0)))
                rotations[bid] = int(rec.get("rotation", 0) or 0)
    missing = [r for r in result["blocks"] if str(r["id"]) not in origins]
    if missing:
        if not has_outline:
            if apply:
                return _fail("缺板框 outline，无法 --apply 块内坐标")
            for i, r in enumerate(missing):
                origins[str(r["id"])] = (0.0, i * 10.0)     # 仅报告用
        else:
            bounds = (bb.x0 + 1.0, bb.y0 + 1.0, bb.x1 - 1.0, bb.y1 - 1.0)
            packed = _pack_origins(result["blocks"], bounds, gap=0.5)
            for bid, pos in packed.items():
                origins.setdefault(bid, pos)

    member_pos = _absolute_positions(board, result["blocks"], origins, rotations)
    snapshot = {f.ref: (f.x, f.y, f.angle) for f in board.footprints}
    for ref, (x, y, angle) in member_pos.items():
        f = board.fp(ref)
        if f is not None:
            f.x, f.y, f.angle = x, y, angle
    outside = _component_outside(board) if apply else []
    applied = False
    cleared = 0
    if apply and not outside:
        cleared = len(board.tracks) + len(board.vias)
        board.tracks.clear()
        board.vias.clear()
        for z in board.zones:
            z.filled = []
        if not board.modules:
            board.modules = [dict(b) for b in mod_blocks]
        p.save_board(board)
        p.journal("intra-apply", {"blocks": len(result["blocks"]), "seed": seed})
        applied = True
    else:
        for ref, (x, y, angle) in snapshot.items():
            f = board.fp(ref)
            if f is not None:
                f.x, f.y, f.angle = x, y, angle

    report = {
        "version": "0.1",
        "blocks": result["blocks"],
        "summary": result["summary"],
        "origins": {k: [round(v[0], 4), round(v[1], 4)] for k, v in origins.items()},
        "rotations": rotations,
        "outside": outside,
        "applied": applied,
        "routing_cleared": cleared,
        "params": {"iters": iters, "seed": seed},
        "generated": util.now_iso(),
        "board": board.name,
    }
    util.write_json(p.path("checks", "intra.json"), report)
    util.write_text(p.path("reports", "intra.md"), intra_markdown(report))
    out = {
        "ok": result["summary"]["overlaps"] == 0,
        "project": p.root,
        "blocks": result["summary"]["blocks"],
        "template_matched": result["summary"]["template_matched"],
        "sa_fallback": result["summary"]["sa_fallback"],
        "overlaps": result["summary"]["overlaps"],
        "outside": outside,
        "applied": applied,
        "checks": util.relposix(p.path("checks", "intra.json"), p.root),
        "report": util.relposix(p.path("reports", "intra.md"), p.root),
    }
    _print_json(out)
    if apply and outside:
        return 3
    return 0 if result["summary"]["overlaps"] == 0 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pcbforge.intra", description="块内布局")
    ap.add_argument("project")
    ap.add_argument("--iters", type=int, default=4000)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--cancel-file", dest="cancel_file", default="")
    return cmd_intra(ap.parse_args(argv))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
