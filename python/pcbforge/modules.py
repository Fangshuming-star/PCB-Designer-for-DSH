"""可解释功能分区（调研文档 §3.2 / 契约 §3.2）。

做什么
------
把 `board.json` 上的器件按**五类信号融合打分**切成若干功能块：

1. **网表连通性**：元件为点、网络为超边；每对器件的亲和度 = Σ 共享网络权重
   （``1/(net_pins-1)``，电源/网络降权，否则 GND 会把整块板连成一团）；
2. **电源域**：同一 LDO/DCDC 输出域（3V3/5V/VBAT…）的器件加分；
3. **位号/封装先验**：U/C/L/J/Y 等前缀 + 型号关键词（TPS/AMS1117/XTAL/USB…）
   给出 ``role`` 与同族加分；
4. **原理图页**：器件 `props.sheet/page` 相同则加分（没有这层数据就不臆造）；
5. **锚点**：连接器、晶振、天线、大功率器件当块种子，让
   「接口→保护→电源→主控→外设」这类工程直觉有落点。

为什么
------
调研 §4.1 的硬约束是「LLM 不做几何」。分区必须是**确定性、可复现、可审计**的一步：
后续 floorplan/intra 只消费这里的块。每个块必须能回答「为什么它们在一起」
（``reasons``：共享网络数、电源域、位号先验、锚点、同页），否则人在 P6 门控前
无法复核——这正是 SailWind 表格化「元件组 + 状态」的价值（调研 §1.5 第 5 条）。

输出
----
* ``<proj>/modules.json`` 与 ``<proj>/checks/modules.json``（同一份，契约 §3.2）；
* ``<proj>/reports/modules.md``（人读，含每块理由）；
* ``--apply`` 时才把块写进 ``<proj>/board.json`` 的顶层 ``modules`` 字段（不动几何/网络）。

只用标准库；纯函数（``partition`` 等）在前，IO/CLI（``cmd_modules``）在后，
测试与临时验证脚本可以直接 import 纯函数，不必造工程。
"""
from __future__ import annotations

import argparse
import json
import re
from typing import Any

from . import util
from .model import Board, Footprint

# 契约 §3.2 的 role 枚举（顺序固定，报告与测试都按这个顺序）
ROLES = ("power", "digital", "analog", "rf", "io", "sensor",
         "driver", "protection", "clock", "misc")
ROLE_NAMES = {
    "power": "电源", "digital": "主控", "analog": "模拟", "rf": "射频",
    "io": "接口", "sensor": "传感", "driver": "驱动", "protection": "保护",
    "clock": "时钟", "misc": "其他",
}
# 锚点优先级：连接器最先，其次时钟/射频/大功率
ANCHOR_PRIORITY = {"connector": 0, "clock": 1, "rf": 2, "power": 3}

# 合并阈值：低于它的亲和度视为「没有电气关系」，避免仅靠 GND 就把全板并成一块
MIN_MERGE_AFFINITY = 0.1

_GROUND_RE = re.compile(r"(?i)^(GND|AGND|PGND|DGND|VSS|VEE)(_.*)?$")
_POWER_RE = re.compile(
    r"(?i)^(VCC|VDD|AVDD|DVDD|VBAT|VBUS|VIN|VOUT|VREF.*|3V3|5V|\+?\d+V\d*)$")
_CONNECTOR_REF_RE = re.compile(r"(?i)^(J|USB|CON|BAT|P)\d")

# 型号/封装关键词 → 角色先验（只做「怎么归类」，不决定几何）
_TEXT_ROLE_HINTS = (
    ("power", ("dcdc", "buck", "boost", "ldo", "regulator", "ams1117", "tps",
               "mp2", "mp15", "lm25", "lm31", "lm34", "78l", "xc62", "sy8",
               "mt3", "sgm", "rt9", "power", "pwr")),
    ("clock", ("xtal", "crystal", "osc", "hc49", "3225")),
    ("rf", ("antenna", "nrf", "lora", "ble", "2g4")),
    ("sensor", ("sensor", "bme", "bmp", "mpu", "icm", "vl53", "tof", "aht",
                "sht", "ina2", "acs7")),
    ("analog", ("opamp", "lm358", "lm324", "opa", "tl07", "ad8", "njm",
                "mcp600", "ads1", "adc")),
    ("driver", ("drv", "l298", "tb6612", "a4988", "uln2", "mosfet", "gate")),
    ("protection", ("tvs", "esd", "smaj", "smb", "pesd", "ptc", "fuse",
                    "polyfuse")),
    ("io", ("usb", "can", "rs485", "rs232", "uart", "i2c", "connector",
            "header", "jst", "type-c")),
)

_MISC_PREFIXES = ("TP", "FID", "MH", "H", "MARK", "LOGO")
_PROTECTION_PREFIXES = ("D", "TVS", "ESD", "F", "PTC", "Z")
_DRIVER_PREFIXES = ("Q", "MOS", "M")
_IO_SWITCH_PREFIXES = ("SW", "K", "KEY", "BTN")
_CONNECTOR_PREFIXES = ("J", "USB", "CON", "BAT", "P")


def _print_json(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _fail(msg: str) -> int:
    """契约 §2：参数/前置条件错 → 退出码 2（不抛异常、不 sys.exit）。"""
    _print_json({"ok": False, "error": msg})
    return 2


def _prefix(ref: str) -> str:
    m = re.match(r"([A-Za-z]+)", str(ref))
    return m.group(1).upper() if m else ""


def is_ground_net(net: str) -> bool:
    return bool(_GROUND_RE.match(str(net or "")))


def is_power_net(net: str) -> bool:
    return bool(_POWER_RE.match(str(net or "")))


def _net_class(net: str) -> str:
    if is_ground_net(net):
        return "ground"
    if is_power_net(net):
        return "power"
    return "signal"


# --------------------------------------------------------------------------- #
# 读板：器件 → 网络（不依赖封装库；board.json 的 pads 就够）
# --------------------------------------------------------------------------- #
def footprint_nets(f: Footprint) -> set[str]:
    """器件的网络集合：优先 board.json 的 pads 映射，缺封装库时也不炸。"""
    nets = {str(n) for n in (f.pads or {}).values()
            if n and str(n) not in ("", "NO_NET")}
    if nets:
        return nets
    try:
        return {str(p.net) for p in f.place_pads()
                if p.net and p.net not in ("", "NO_NET")}
    except KeyError:
        return set()


def build_hypergraph(board: Board) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """返回 (器件→网络, 网络→器件) 两个视图，是分区与所有理由的唯一数据源。"""
    comp_nets: dict[str, set[str]] = {}
    net_comps: dict[str, set[str]] = {}
    for f in board.footprints:
        rs = footprint_nets(f)
        comp_nets[f.ref] = rs
        for n in rs:
            net_comps.setdefault(n, set()).add(f.ref)
    return comp_nets, net_comps


# --------------------------------------------------------------------------- #
# 五个信号：角色先验 / 锚点 / 电源域 / 亲和度
# --------------------------------------------------------------------------- #
def classify_role(f: Footprint, nets: set[str] | None = None) -> str:
    """单个器件的角色先验（位号前缀 > 封装 tags > 型号关键词 > 网络类别）。

    这只是「归类」不是「几何」：结果写进块的 ``role``，供 floorplan/intra
    选模板和排序用；置信度由块的 ``confidence`` 表达。
    """
    nets = nets or set()
    ref = str(f.ref)
    pref = _prefix(ref)
    text = f"{getattr(f, 'fp', '')} {getattr(f, 'value', '')} {getattr(f, 'mpn', '')}".lower()
    tags = [str(t).lower() for t in ((f._def.tags if f._def is not None else []) or [])]

    if any(t in ("connector", "header", "jst", "usb") or t.startswith("conn")
           for t in tags):
        return "io"
    if any("sensor" in t for t in tags):
        return "sensor"
    if any("crystal" in t or t == "xtal" for t in tags):
        return "clock"
    if any("inductor" in t for t in tags):
        return "power"
    if any("led" in t for t in tags):
        return "io"

    if pref in ("Y", "X") or pref.startswith("XTAL"):
        return "clock"
    if pref.startswith("ANT"):
        return "rf"
    if pref in _MISC_PREFIXES:
        return "misc"
    if pref in _IO_SWITCH_PREFIXES:
        return "io"
    if pref in _PROTECTION_PREFIXES:
        return "protection"
    if pref in _DRIVER_PREFIXES:
        return "driver"
    if pref == "L":
        return "power"
    if ref.upper().startswith("LED"):
        return "io"
    if pref in _CONNECTOR_PREFIXES or ref.upper().startswith(("J", "USB", "CON")):
        # 连接器：只接电源/地的入口按电源块算，其余按接口
        if nets and all(_net_class(n) != "signal" for n in nets):
            return "power"
        return "io"
    if pref in ("R", "C", "RN", "FB"):
        return "misc"
    for role, words in _TEXT_ROLE_HINTS:
        if any(w in text for w in words):
            return role
    return "digital" if pref in ("U", "IC", "A") else "misc"


def pick_anchors(board: Board, comp_nets: dict[str, set[str]],
                 roles: dict[str, str]) -> list[str]:
    """挑锚点：连接器（贴边）→ 晶振（时钟拓扑）→ 天线 → 电源入口/大功率。

    锚点排序固定，保证同输入同结果；上限 8 个，避免「人人都是锚点」。
    """
    scored: list[tuple[int, str, str]] = []
    for f in board.footprints:
        ref = str(f.ref)
        pref = _prefix(ref)
        role = roles.get(ref, "misc")
        nets = comp_nets.get(ref, set())
        text = f"{getattr(f, 'fp', '')} {getattr(f, 'value', '')} {getattr(f, 'mpn', '')}".lower()
        if _CONNECTOR_REF_RE.match(ref):
            scored.append((ANCHOR_PRIORITY["connector"], ref, "connector"))
        elif role == "clock" and (pref in ("Y", "X") or "xtal" in text
                                  or "crystal" in text or "3225" in text):
            scored.append((ANCHOR_PRIORITY["clock"], ref, "clock"))
        elif role == "rf" or pref.startswith("ANT"):
            scored.append((ANCHOR_PRIORITY["rf"], ref, "rf"))
        elif role == "power" and pref in ("U", "Q") and any(
                w in text for w in ("dcdc", "buck", "boost", "ldo", "regulator",
                                    "tps", "ams1117", "power")):
            scored.append((ANCHOR_PRIORITY["power"], ref, "power"))
        elif role == "power" and pref == "L" and nets:
            # 电感是开关电源的储能件：无 IC 时也可当电源域锚点
            scored.append((ANCHOR_PRIORITY["power"] + 1, ref, "power"))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [ref for _prio, ref, _kind in scored[:8]]


def _power_domains(comp_nets: dict[str, set[str]]) -> dict[str, set[str]]:
    """器件 → 它所属的电源域网络集合（GND 不算域，它连接一切）。"""
    out: dict[str, set[str]] = {}
    for ref, nets in comp_nets.items():
        out[ref] = {n for n in nets if _net_class(n) == "power"}
    return out


def _shared_net_weight(net: str, members: int) -> float:
    """共享一条网络的权重：信号网络高，电源/地网络降权到 8%。"""
    if members < 2:
        return 0.0
    w = 1.0 / (members - 1)
    if _net_class(net) != "signal":
        w *= 0.08
    return w


def _page_of(f: Footprint | None) -> str:
    if f is None:
        return ""
    props = getattr(f, "props", None) or {}
    for key in ("sheet", "page", "sheet_name", "page_name"):
        val = props.get(key)
        if val not in (None, ""):
            return str(val)
    return ""


def pair_affinity(a: str, b: str, comp_nets: dict[str, set[str]],
                  net_comps: dict[str, set[str]], roles: dict[str, str],
                  domains: dict[str, set[str]], fps: dict[str, Footprint]) -> float:
    """两个器件「该不该在同一块」的融合打分（纯函数、确定性）。

    * 信号网络是主证据；只有电源/地相连时只给很小的电源域加分，
      否则 GND 会把整块板并成一个块（调研 §3.2「电源网络降权」）。
    """
    if a == b:
        return 0.0
    shared = comp_nets.get(a, set()) & comp_nets.get(b, set())
    sig = 0.0
    pwr = 0.0
    for net in sorted(shared):
        w = _shared_net_weight(net, len(net_comps.get(net, ())))
        if _net_class(net) == "signal":
            sig += w
        else:
            pwr += w
    if sig <= 0.0 and pwr <= 0.0:
        return 0.0
    score = sig + pwr
    if sig > 0.0:
        # 同一电源域说明供电同源，是信号连接之外的补充证据
        if domains.get(a, set()) & domains.get(b, set()):
            score += 0.7
        if roles.get(a) == roles.get(b):
            score += 0.25
        if _prefix(a) == _prefix(b):
            score += 0.15
        pa, pb = _page_of(fps.get(a)), _page_of(fps.get(b))
        if pa and pa == pb:
            score += 0.3
    elif domains.get(a, set()) & domains.get(b, set()):
        score += 0.05              # 仅共享电源域：弱关系
    return score


def _affinity_graph(board: Board, comp_nets: dict[str, set[str]],
                    net_comps: dict[str, set[str]], roles: dict[str, str],
                    domains: dict[str, set[str]]) -> dict[tuple[str, str], float]:
    """只给「至少共享一条网络」的器件对建边；O(Σ net_pins²)，块规模可控。"""
    fps = {f.ref: f for f in board.footprints}
    cand: set[tuple[str, str]] = set()
    for _net, members in net_comps.items():
        ms = sorted(members)
        for i in range(len(ms)):
            for j in range(i + 1, len(ms)):
                cand.add((ms[i], ms[j]))
    aff: dict[tuple[str, str], float] = {}
    for a, b in sorted(cand):
        val = pair_affinity(a, b, comp_nets, net_comps, roles, domains, fps)
        if val > 0.0:
            aff[(a, b)] = val
    return aff


# --------------------------------------------------------------------------- #
# 聚类：平均连接度的层次合并
# --------------------------------------------------------------------------- #
def _merge_clusters(clusters: list[dict], i: int, j: int) -> list[dict]:
    a, b = clusters[i], clusters[j]
    merged = {
        "members": set(a["members"]) | set(b["members"]),
        "anchor": bool(a["anchor"] or b["anchor"]),
        "anchor_refs": list(a.get("anchor_refs") or []) + list(b.get("anchor_refs") or []),
        "parts": int(a.get("parts", 1)) + int(b.get("parts", 1)),
    }
    out = [c for k, c in enumerate(clusters) if k not in (i, j)]
    out.append(merged)
    return out


def _cluster_affinity(ci: dict, cj: dict,
                      aff: dict[tuple[str, str], float]) -> float:
    """簇间平均连接度（average linkage）：两簇成员两两亲和度的平均。"""
    total = 0.0
    for a in ci["members"]:
        for b in cj["members"]:
            total += aff.get((a, b) if a < b else (b, a), 0.0)
    return total / max(1, len(ci["members"]) * len(cj["members"]))


def _cluster_key(c: dict) -> list[str]:
    return sorted(c["members"])


def _merge_structure(clusters: list[dict],
                     aff: dict[tuple[str, str], float]) -> list[dict]:
    """按电气连接把单件并成功能区：平均连接度 >= 阈值的就合并。

    两个「锚点块」不互相合并——它们是不同功能的种子；连接度为 0 时停手，
    ``max_blocks`` 只是上限，不是必须达到的目标（小板的块可以更少）。
    """
    clusters = list(clusters)
    while len(clusters) > 1:
        best: tuple[tuple[float, int, int], int, int] | None = None
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                if clusters[i]["anchor"] and clusters[j]["anchor"]:
                    continue
                sc = _cluster_affinity(clusters[i], clusters[j], aff)
                key = (sc, -len(clusters[i]["members"]) - len(clusters[j]["members"]),
                       -i - j)
                if best is None or key > best[0]:
                    best = (key, i, j)
        if best is None:
            break
        if best[0][0] < MIN_MERGE_AFFINITY:
            break
        clusters = _merge_clusters(clusters, best[1], best[2])
    return clusters


def _merge_until_cap(clusters: list[dict], max_blocks: int,
                     aff: dict[tuple[str, str], float]) -> list[dict]:
    """块数超过上限时强制合并（含锚点块），优先平均连接度最高的两簇。"""
    clusters = list(clusters)
    while len(clusters) > max_blocks:
        best = None
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                sc = _cluster_affinity(clusters[i], clusters[j], aff)
                key = (sc, -len(clusters[i]["members"]) - len(clusters[j]["members"]))
                if best is None or key > best[0]:
                    best = (key, i, j)
        if best is None:
            break
        if best[0][0] <= 0.0:
            # 全部没有电气连接：合并成员最少的两个簇（确定性），只为满足上限
            order = sorted(range(len(clusters)),
                           key=lambda k: (len(clusters[k]["members"]),
                                          _cluster_key(clusters[k])))
            i, j = order[0], order[1]
        else:
            i, j = best[1], best[2]
        clusters = _merge_clusters(clusters, i, j)
    return clusters


def _is_decoupling_cluster(cluster: dict, comp_nets: dict[str, set[str]]) -> bool:
    """去耦电容簇：成员只看 C/L、且只接电源/地（没有信号网络）。"""
    if cluster["anchor"]:
        return False
    if not cluster["members"]:
        return False
    for r in cluster["members"]:
        if _prefix(r) not in ("C", "L"):
            return False
        for net in comp_nets.get(r, set()):
            if _net_class(net) == "signal":
                return False
    return True


def _attach_decoupling(clusters: list[dict], comp_nets: dict[str, set[str]],
                       net_comps: dict[str, set[str]]) -> list[dict]:
    """把去耦电容簇并到「电源引脚最多」的块上（调研 §3.3 去耦优先同面近引脚）。"""
    clusters = list(clusters)
    guard = 0
    while guard < len(clusters) * 2 + 2:
        guard += 1
        cand = sorted((i for i, c in enumerate(clusters)
                       if _is_decoupling_cluster(c, comp_nets)),
                      key=lambda i: _cluster_key(clusters[i]))
        if not cand:
            return clusters
        i = cand[0]
        ci = clusters[i]
        best = None
        for j, cj in enumerate(clusters):
            if j == i:
                continue
            score = 0.0
            for r in ci["members"]:
                for net in comp_nets.get(r, set()):
                    if _net_class(net) == "power":
                        score += len(net_comps.get(net, set()) & cj["members"])
            if score > 0:
                key = (score, -len(cj["members"]), _cluster_key(cj))
                if best is None or key > best[0]:
                    best = (key, j)
        if best is None:
            return clusters          # 没有电源域邻居：保留为独立 misc 块
        clusters = _merge_clusters(clusters, i, best[1])
    return clusters


def _majority_role(members: set[str], roles: dict[str, str]) -> str:
    counts: dict[str, int] = {}
    for r in members:
        role = roles.get(r, "misc")
        counts[role] = counts.get(role, 0) + 1
    if not counts:
        return "misc"
    order = {name: i for i, name in enumerate(ROLES)}
    return sorted(counts, key=lambda r: (-counts[r], order.get(r, 99)))[0]


def _block_reasons(members: set[str], role: str, anchors_set: set[str],
                   comp_nets: dict[str, set[str]], net_comps: dict[str, set[str]],
                   domains: dict[str, set[str]], fps: dict[str, Footprint],
                   merged_parts: int) -> list[dict]:
    """生成「为什么它们在一起」的理由列表；至少 1 条（契约硬要求）。"""
    ms = sorted(members)
    reasons: list[dict] = []
    anchor_members = [r for r in ms if r in anchors_set]
    if anchor_members:
        reasons.append({"kind": "anchor",
                        "detail": f"块种子 {', '.join(anchor_members)}（连接器/晶振/天线/"
                                  f"大功率器件），其余成员按连接度并入"})
    internal = [n for n, rs in net_comps.items() if len(rs & members) >= 2]
    signals = sorted([n for n in internal if _net_class(n) == "signal"],
                     key=lambda n: (-len(net_comps[n] & members), str(n)))
    powers = sorted([n for n in internal if _net_class(n) == "power"])
    if signals:
        shown = signals[:3]
        extra = f" 等 {len(signals)} 条信号网络" if len(signals) > len(shown) else ""
        reasons.append({"kind": "shared_net",
                        "detail": f"共享网络 {'、'.join(shown)}{extra} 把 {len(ms)} 个成员"
                                  f"连在一起"})
    elif powers:
        reasons.append({"kind": "shared_net",
                        "detail": f"只通过电源/地网络（{', '.join(powers[:4])}）相连"})
    doms: dict[str, list[str]] = {}
    for r in ms:
        for d in sorted(domains.get(r, set())):
            doms.setdefault(d, []).append(r)
    if doms:
        dom, refs = sorted(doms.items(), key=lambda kv: (-len(kv[1]), kv[0]))[0]
        if len(refs) >= 2:
            reasons.append({"kind": "power_domain",
                            "detail": f"{', '.join(refs[:6])} 同属 {dom} 电源域"})
    pref_groups: dict[str, list[str]] = {}
    for r in ms:
        pref_groups.setdefault(_prefix(r), []).append(r)
    pref_hits = [(p, rs) for p, rs in pref_groups.items() if p and len(rs) >= 2]
    if pref_hits:
        pref, refs = sorted(pref_hits, key=lambda kv: (-len(kv[1]), kv[0]))[0]
        sample = ", ".join(sorted(refs)[:6])
        reasons.append({"kind": "prefix",
                        "detail": f"{pref} 前缀器件 {len(refs)} 只（{sample}）在先验上同族"})
    pages = {(_page_of(fps.get(r)) or "") for r in ms}
    pages.discard("")
    if len(pages) == 1:
        reasons.append({"kind": "same_page", "detail": f"原理图同页 {sorted(pages)[0]}"})
    if merged_parts > 1:
        reasons.append({"kind": "cluster",
                        "detail": f"由 {merged_parts} 个初始子簇按平均连接度合并而成"})
    if not reasons:
        if len(ms) == 1:
            reasons.append({"kind": "single",
                            "detail": f"{ms[0]} 无共享网络，按位号/型号先验单独成块"})
        else:
            reasons.append({"kind": "role",
                            "detail": f"无共享网络，按角色「{ROLE_NAMES.get(role, role)}」"
                                      f"与位号顺序归组"})
    return reasons


def _confidence(members: set[str], role: str, anchor: bool,
                comp_nets: dict[str, set[str]], domains: dict[str, set[str]]) -> float:
    """置信度 = 内聚度 + 锚点 + 电源域一致 + 成员规模，落在 0.05..0.99。"""
    del role
    n = len(members)
    if n <= 1:
        cohesion = 0.0
    else:
        pairs = n * (n - 1) / 2
        edge_pairs = 0
        ms = sorted(members)
        for i in range(len(ms)):
            for j in range(i + 1, len(ms)):
                if comp_nets.get(ms[i], set()) & comp_nets.get(ms[j], set()):
                    edge_pairs += 1
        cohesion = edge_pairs / pairs
    dom_sets = [domains.get(r, set()) for r in members]
    common = set.intersection(*dom_sets) if dom_sets else set()
    same_domain = 1.0 if common else 0.0
    conf = 0.35 + 0.40 * cohesion + (0.15 if anchor else 0.0) + \
        0.05 * same_domain + (0.05 if n >= 2 else 0.0)
    return round(max(0.05, min(0.99, conf)), 2)


def partition(board: Board, max_blocks: int = 24, min_size: int = 2,
              seed: int = 0) -> dict:
    """纯函数分区入口：同输入同参数**逐字节相同**的结果（``seed`` 仅入档）。

    ``max_blocks`` 会被夹到 1..30（调研 §3.2 的 8–30 是建议值，小板可以更少）；
    ``min_size`` 是「非锚点块」的目标规模，找不到电气邻居时允许保留更小的块。
    """
    max_blocks = max(1, min(30, int(max_blocks or 24)))
    min_size = max(1, int(min_size or 2))
    refs = sorted(str(f.ref) for f in board.footprints)
    params = {"max_blocks": max_blocks, "min_size": min_size, "seed": int(seed),
              "algorithm": "connectivity+power_domain+prefix+anchor"}
    if not refs:
        return {"version": "0.1", "blocks": [], "unassigned": [], "anchors": [],
                "params": params,
                "stats": {"components": 0, "nets": 0, "blocks": 0}}

    comp_nets, net_comps = build_hypergraph(board)
    fps = {f.ref: f for f in board.footprints}
    roles = {r: classify_role(fps[r], comp_nets.get(r, set())) for r in refs}
    domains = _power_domains(comp_nets)
    anchors = pick_anchors(board, comp_nets, roles)
    anchors_set = set(anchors)
    aff = _affinity_graph(board, comp_nets, net_comps, roles, domains)

    # 起始簇：锚点各自成簇（种子）；无网络器件合并成一个 misc 簇；其余单件
    clusters: list[dict] = []
    for r in anchors:
        clusters.append({"members": {r}, "anchor": True,
                         "anchor_refs": [r], "parts": 1})
    rest = [r for r in refs if r not in anchors_set]
    no_net = [r for r in rest if not comp_nets.get(r)]
    with_net = [r for r in rest if comp_nets.get(r)]
    if no_net:
        clusters.append({"members": set(no_net), "anchor": False,
                         "anchor_refs": [], "parts": 1})
    for r in with_net:
        clusters.append({"members": {r}, "anchor": False,
                         "anchor_refs": [], "parts": 1})

    clusters = _merge_structure(clusters, aff)
    clusters = _merge_until_cap(clusters, max_blocks, aff)
    clusters = _attach_decoupling(clusters, comp_nets, net_comps)

    # 稳定排序：成员多的块在前；同规模按最小位号。id/name 由角色分配（可复现）
    clusters.sort(key=lambda c: (-len(c["members"]), _cluster_key(c)))
    role_counter: dict[str, int] = {}
    blocks: list[dict] = []
    for c in clusters:
        members = sorted(c["members"])
        role = _majority_role(c["members"], roles)
        role_counter[role] = role_counter.get(role, 0) + 1
        n = role_counter[role]
        bid = role if n == 1 else f"{role}{n}"
        bname = ROLE_NAMES.get(role, role) + ("" if n == 1 else f" {n}")
        mset = set(members)
        ports = sorted(n for n, rs in net_comps.items()
                       if (rs & mset) and (rs - mset))
        anchor = bool(c["anchor"])
        blocks.append({
            "id": bid,
            "name": bname,
            "role": role,
            "members": members,
            "ports": ports,
            "anchor": anchor,
            "confidence": _confidence(mset, role, anchor, comp_nets, domains),
            "reasons": _block_reasons(mset, role, anchors_set, comp_nets, net_comps,
                                      domains, fps, int(c.get("parts", 1))),
        })
    assigned = {r for b in blocks for r in b["members"]}
    return {
        "version": "0.1",
        "blocks": blocks,
        "unassigned": sorted(set(refs) - assigned),
        "anchors": anchors,
        "params": params,
        "stats": {"components": len(refs), "nets": len(net_comps),
                  "blocks": len(blocks),
                  "power_domains": sorted({n for n in net_comps
                                           if _net_class(n) == "power"})},
    }


# --------------------------------------------------------------------------- #
# 人读报告
# --------------------------------------------------------------------------- #
def modules_markdown(result: dict, board: Board) -> str:
    """把分区结果写成人能审核的 Markdown（契约 §3.2 的可解释性落点）。"""
    blocks = result.get("blocks") or []
    stats = result.get("stats") or {}
    lines = [f"# 功能分区报告：{getattr(board, 'name', '')}", ""]
    lines.append(f"- 生成时间：{util.now_iso()}")
    lines.append(f"- 参数：max_blocks={result['params']['max_blocks']}，"
                 f"min_size={result['params']['min_size']}，"
                 f"seed={result['params']['seed']}")
    lines.append(f"- 规模：{stats.get('components', 0)} 个器件 / "
                 f"{stats.get('nets', 0)} 条网络 → {len(blocks)} 个功能块")
    lines.append(f"- 锚点：{', '.join(result.get('anchors') or []) or '（无）'}")
    lines.append("")
    lines.append("## 1. 块一览")
    lines.append("")
    lines.append("| 块 | 角色 | 成员数 | 端口数 | 锚点 | 置信度 | 成员 |")
    lines.append("|---|---|---|---|---|---|---|")
    for b in blocks:
        lines.append(f"| {b['id']} | {b['name']} | {len(b['members'])} | "
                     f"{len(b['ports'])} | {'是' if b['anchor'] else ''} | "
                     f"{b['confidence']:.2f} | {', '.join(b['members'])} |")
    lines.append("")
    if result.get("unassigned"):
        lines.append(f"**未归块器件**：{', '.join(result['unassigned'])}")
        lines.append("")
    lines.append("## 2. 每块解释（为什么在一起）")
    lines.append("")
    kind_names = {"anchor": "锚点", "shared_net": "共享网络",
                  "power_domain": "电源域", "prefix": "位号先验",
                  "same_page": "同页", "cluster": "子簇合并",
                  "single": "单器件", "role": "角色先验", "misc": "杂项"}
    for b in blocks:
        lines.append(f"### {b['id']} · {b['name']}（role={b['role']}，"
                     f"confidence={b['confidence']:.2f}）")
        lines.append("")
        lines.append(f"- 成员：{', '.join(b['members'])}")
        lines.append(f"- 端口：{', '.join(b['ports'][:24]) or '（无对外网络）'}"
                     + (" …" if len(b["ports"]) > 24 else ""))
        for reason in b["reasons"]:
            lines.append(f"- [{kind_names.get(reason['kind'], reason['kind'])}] "
                         f"{reason['detail']}")
        lines.append("")
    lines.append("## 3. 说明")
    lines.append("")
    lines.append("分区是确定性算法：同输入 + 同参数必得同结果。块的 ``reasons`` 是复核依据，"
                 "不是几何结论；几何由 `floorplan`（块间）与 `intra`（块内）负责。")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# 落盘 / CLI
# --------------------------------------------------------------------------- #
def _apply_modules(board: Board, result: dict) -> bool:
    """只在 --apply 时把块写进 ``board.modules``（model.py 的正式字段，不动几何/网络）。

    不能手写 JSON：``Board.to_dict()`` 是白名单序列化，未知顶层键会在下一次
    ``save_board`` 时丢掉；1.6.0 已给 Board 加了 ``modules`` 字段，走它才可回读。
    """
    board.modules = [dict(b) for b in result["blocks"]]
    return True


def cmd_modules(args) -> int:
    """``pcbforge modules <project> [--max-blocks N] [--min-size N] [--explain] [--apply]``。

    退出码：0 成功 / 2 缺前置条件。分区本身不产生几何冲突，所以没有 1/3。
    """
    root = getattr(args, "project", "") or "."
    max_blocks = int(getattr(args, "max_blocks", 24) or 24)
    min_size = int(getattr(args, "min_size", 2) or 2)
    seed = int(getattr(args, "seed", 0) or 0)
    explain = bool(getattr(args, "explain", False))
    apply = bool(getattr(args, "apply", False))

    from .project import Project
    p = Project(root)
    board = p.read_board()          # 分区只用 pads/位号/值，不依赖封装库
    if board is None:
        return _fail("缺 board.json（先跑 board / place）")

    result = partition(board, max_blocks=max_blocks, min_size=min_size, seed=seed)
    result["generated"] = util.now_iso()
    result["board"] = board.name
    result["source_sha256"] = util.sha256_text(board.dumps())
    util.write_json(p.path("modules.json"), result)
    util.write_json(p.path("checks", "modules.json"), result)
    util.write_text(p.path("reports", "modules.md"), modules_markdown(result, board))

    applied = False
    if apply:
        applied = _apply_modules(board, result)
        p.save_board(board)
        p.journal("modules-apply", {"blocks": len(result["blocks"]),
                                    "anchors": result["anchors"]})

    out: dict[str, Any] = {
        "ok": True,
        "project": p.root,
        "blocks": len(result["blocks"]),
        "anchors": result["anchors"],
        "unassigned": result["unassigned"],
        "applied": applied,
        "checks": util.relposix(p.path("checks", "modules.json"), p.root),
        "report": util.relposix(p.path("reports", "modules.md"), p.root),
    }
    if explain:
        out["detail"] = result["blocks"]
    _print_json(out)
    return 0


def main(argv: list[str] | None = None) -> int:
    """独立入口（便于 `python -m pcbforge.modules <proj>` 手工验证）。"""
    ap = argparse.ArgumentParser(prog="pcbforge.modules", description="可解释功能分区")
    ap.add_argument("project")
    ap.add_argument("--max-blocks", dest="max_blocks", type=int, default=24)
    ap.add_argument("--min-size", dest="min_size", type=int, default=2)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--explain", action="store_true")
    ap.add_argument("--apply", action="store_true")
    return cmd_modules(ap.parse_args(argv))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
