"""网表：统一模型 + 多来源导入。

支持来源
--------
1. **KiCad .net（XML）**：`(export (version D) (components ...) (nets ...))`，最通用；
2. **嘉立创 .enet**：EasyEDA/JLCEDA 导出的网表（`components` 是对象，连接关系在
   `components[*].pinInfoMap[*].net`，见 docs/easyeda-api-map.md 第 6 节）；
3. **design.json**：本工具链原理图阶段产出的规范化模型；
4. **CSV**：`ref,value,footprint,mpn,net,pin` 一行一个引脚（便于手写与表格维护）；
5. **board.json**：从已布好的板反推网表（做一致性校验用）。

统一后的 `Netlist` 只有两件东西：器件表与时序无关的网络表。
所有导入器都必须产出它 —— 后续布局/布线/DRC 不再关心来源格式。
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Iterable


@dataclass
class Component:
    ref: str
    value: str = ""
    footprint: str = ""
    mpn: str = ""
    datasheet: str = ""
    description: str = ""
    props: dict[str, Any] = field(default_factory=dict)


@dataclass
class Netlist:
    components: dict[str, Component] = field(default_factory=dict)
    nets: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)

    # ---- 查询 -------------------------------------------------------------
    def refs(self) -> list[str]:
        return sorted(self.components)

    def pins(self, ref: str) -> list[str]:
        out = []
        for name, nodes in self.nets.items():
            for (r, p) in nodes:
                if r == ref:
                    out.append(p)
        return sorted(set(out), key=_pin_key)

    def net_of(self, ref: str, pin: str) -> str | None:
        for name, nodes in self.nets.items():
            for (r, p) in nodes:
                if r == ref and str(p) == str(pin):
                    return name
        return None

    def pin_map(self) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        for name, nodes in self.nets.items():
            for (r, p) in nodes:
                out.setdefault(r, {})[str(p)] = name
        return out

    def add_net(self, name: str, nodes: Iterable[tuple[str, str]]) -> None:
        lst = self.nets.setdefault(name, [])
        for n in nodes:
            if (n[0], str(n[1])) not in [(a, str(b)) for a, b in lst]:
                lst.append((n[0], str(n[1])))

    def merge(self, other: "Netlist") -> "Netlist":
        for ref, c in other.components.items():
            if ref not in self.components or not self.components[ref].footprint:
                self.components[ref] = c
        for name, nodes in other.nets.items():
            self.add_net(name, nodes)
        return self

    def net_pins(self, name: str) -> list[tuple[str, str]]:
        return list(self.nets.get(name) or [])

    def power_nets(self) -> list[str]:
        out = []
        for n in self.nets:
            if re.fullmatch(r"(?i)(GND|AGND|PGND|DGND|VSS|VCC|VDD|\+?\d+V\d*|\+?3V3|\+?5V|VBAT|VBUS|VIN|VOUT|AVDD|DVDD|VREF.*)", n):
                out.append(n)
        return sorted(set(out))

    # ---- 校验 -------------------------------------------------------------
    def validate(self) -> list[dict]:
        probs: list[dict] = []
        pin_sets: dict[tuple[str, str], list[str]] = {}
        for name, nodes in self.nets.items():
            if not nodes:
                probs.append({"level": "error", "msg": f"网络 {name} 没有任何引脚", "net": name})
            if len(nodes) == 1:
                probs.append({"level": "warn", "msg": f"单引脚网络 {name}（{nodes[0][0]}.{nodes[0][1]}）",
                              "net": name})
            for (r, p) in nodes:
                if r not in self.components:
                    probs.append({"level": "error", "msg": f"网络 {name} 引用了不存在的器件 {r}", "net": name})
                pin_sets.setdefault((r, str(p)), []).append(name)
        for (r, p), names in pin_sets.items():
            if len(names) > 1:
                probs.append({"level": "error",
                              "msg": f"{r}.{p} 同时属于多个网络：{', '.join(names)}（短路）",
                              "ref": r, "pin": p})
        for ref, c in self.components.items():
            if not c.footprint:
                probs.append({"level": "error", "msg": f"{ref} 缺封装（footprint）", "ref": ref})
            if not self.pins(ref):
                probs.append({"level": "warn", "msg": f"{ref} 没有连到任何网络（悬空器件）", "ref": ref})
        # 位号与封装规范性
        for ref in self.components:
            if not re.fullmatch(r"[A-Z]{1,3}\d+", ref):
                probs.append({"level": "warn", "msg": f"位号 {ref} 不符合 字母+数字 规范", "ref": ref})
        return probs

    # ---- 导出 -------------------------------------------------------------
    def to_dict(self) -> dict:
        return {"components": {r: c.__dict__ for r, c in sorted(self.components.items())},
                "nets": {n: [[r, p] for r, p in nodes] for n, nodes in sorted(self.nets.items())},
                "meta": self.meta}

    def save(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)

    def board_pads(self) -> dict[str, dict[str, str]]:
        return self.pin_map()

    def summary(self) -> str:
        return f"{len(self.components)} 器件 / {len(self.nets)} 网络 / {sum(len(v) for v in self.nets.values())} 引脚"


def _pin_key(p: str):
    m = re.match(r"(\d+)(.*)", str(p))
    return (0, int(m.group(1)), m.group(2)) if m else (1, 0, str(p))


# --------------------------------------------------------------------------- #
# 导入器
# --------------------------------------------------------------------------- #
def _coerce_netlist(components: dict[str, Component], nets: dict,
                    meta: dict | None = None) -> Netlist:
    nl = Netlist(components=components, meta=meta or {})
    for name, nodes in nets.items():
        clean = [(str(r), str(p)) for (r, p) in nodes]
        nl.nets[str(name)] = clean
    return nl


def from_kicad_net(text: str) -> Netlist:
    root = ET.fromstring(text)
    comps: dict[str, Component] = {}
    for c in root.findall("./components/comp"):
        ref = c.get("ref") or c.findtext("ref") or ""
        if not ref:
            continue
        props = {}
        for p in c.findall("property"):
            if p.get("name") and p.get("value"):
                props[p.get("name")] = p.get("value")
        comps[ref] = Component(
            ref=ref,
            value=(c.findtext("value") or props.get("Value") or "").strip(),
            footprint=(c.findtext("footprint") or props.get("Footprint") or "").strip(),
            mpn=props.get("MPN", "") or props.get("mpn", ""),
            datasheet=props.get("Datasheet", ""),
            props=props,
        )
    nets: dict[str, list] = {}
    for n in root.findall("./nets/net"):
        name = n.get("name") or n.get("code") or ""
        nodes = []
        for node in n.findall("node"):
            r, p = node.get("ref"), node.get("pin")
            if r and p is not None:
                nodes.append((r, str(p)))
        if name:
            nets[name] = nodes
    nl = _coerce_netlist(comps, nets, {"source": "kicad-net"})
    return nl


def from_easyeda_enet(text: str) -> Netlist:
    """嘉立创 .enet（JLCEDA）网表。兼容 components 为对象/数组两种写法。"""
    text = text.strip()
    data = None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # 逐行 JSON（部分版本一行一个对象）
        data = {}
        for line in text.splitlines():
            line = line.strip().rstrip(",")
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                data.update(obj)
    if not isinstance(data, dict):
        raise ValueError("无法解析 .enet：顶层不是 JSON 对象")

    raw_comps = data.get("components") or data.get("componentsMap") or {}
    comps: dict[str, Component] = {}
    nets: dict[str, list] = {}
    items: list[tuple[str, dict]] = []
    if isinstance(raw_comps, dict):
        items = [(k, v) for k, v in raw_comps.items() if isinstance(v, dict)]
    elif isinstance(raw_comps, list):
        for i, v in enumerate(raw_comps):
            if isinstance(v, dict):
                items.append((str(v.get("designator") or v.get("ref") or v.get("name") or i), v))
    for key, c in items:
        ref = str(c.get("designator") or c.get("ref") or c.get("name") or key)
        props = {k: v for k, v in c.items() if not isinstance(v, (dict, list))}
        comps[ref] = Component(
            ref=ref,
            value=str(c.get("value") or c.get("Value") or c.get("name") or ""),
            footprint=str(c.get("footprint") or c.get("footprintName") or c.get("package") or ""),
            mpn=str(c.get("mpn") or c.get("supplierPart") or c.get("device") or ""),
            props=props,
        )
        pinmap = c.get("pinInfoMap") or c.get("pins") or c.get("pinMap") or {}
        if isinstance(pinmap, dict):
            for pnum, info in pinmap.items():
                net = None
                if isinstance(info, dict):
                    net = info.get("net") or info.get("netName") or info.get("Net")
                elif isinstance(info, str):
                    net = info
                if net:
                    nets.setdefault(str(net), []).append((ref, str(pnum)))
        elif isinstance(pinmap, list):
            for info in pinmap:
                if not isinstance(info, dict):
                    continue
                pnum = info.get("number") or info.get("pinNumber") or info.get("pin")
                net = info.get("net") or info.get("netName")
                if pnum is not None and net:
                    nets.setdefault(str(net), []).append((ref, str(pnum)))
    # 兼容顶层 nets 写法
    for n in (data.get("nets") or data.get("netList") or []):
        if isinstance(n, dict):
            name = n.get("name") or n.get("net")
            for p in (n.get("pins") or n.get("nodes") or []):
                if isinstance(p, dict) and p.get("ref") and p.get("pin") is not None:
                    nets.setdefault(str(name), []).append((str(p["ref"]), str(p["pin"])))
    return _coerce_netlist(comps, nets, {"source": "easyeda-enet"})


def from_design_json(data: dict) -> Netlist:
    """本工具链原理图模型：components[].pins[].{number,net}。"""
    comps: dict[str, Component] = {}
    nets: dict[str, list] = {}
    for c in data.get("components") or []:
        ref = str(c.get("ref") or c.get("designator") or "")
        if not ref:
            continue
        comps[ref] = Component(ref=ref, value=str(c.get("value") or ""),
                               footprint=str(c.get("footprint") or c.get("package") or ""),
                               mpn=str(c.get("mpn") or ""),
                               datasheet=str(c.get("datasheet") or ""))
        for p in c.get("pins") or []:
            num = p.get("number", p.get("num"))
            net = p.get("net")
            if num is not None and net:
                nets.setdefault(str(net), []).append((ref, str(num)))
    for w in data.get("wires") or []:
        if w.get("net") and w.get("nodes"):
            for (r, p) in w["nodes"]:
                nets.setdefault(str(w["net"]), []).append((str(r), str(p)))
    return _coerce_netlist(comps, nets, {"source": "design.json"})


def from_csv(text: str) -> Netlist:
    """CSV：列 ref,value,footprint,mpn,net,pin（一行一个引脚；器件信息可只写首行）。"""
    text = text.lstrip("\ufeff")          # 兼容 Excel/PowerShell 写出的 BOM
    rd = csv.DictReader(io.StringIO(text))
    comps: dict[str, Component] = {}
    nets: dict[str, list] = {}
    for row in rd:
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        ref = row.get("ref") or row.get("位号") or ""
        if not ref:
            continue
        comps.setdefault(ref, Component(ref=ref, value=row.get("value", ""),
                                        footprint=row.get("footprint", "") or row.get("封装", ""),
                                        mpn=row.get("mpn", ""),
                                        datasheet=row.get("datasheet", "")))
        if row.get("value") and not comps[ref].value:
            comps[ref].value = row["value"]
        net = row.get("net") or row.get("网络") or ""
        pin = row.get("pin") or row.get("引脚") or ""
        if net and pin:
            nets.setdefault(net, []).append((ref, str(pin)))
    return _coerce_netlist(comps, nets, {"source": "csv"})


def from_board(board) -> Netlist:
    comps: dict[str, Component] = {}
    nets: dict[str, list] = {}
    for f in board.footprints:
        comps[f.ref] = Component(ref=f.ref, value=f.value, footprint=f.fp, mpn=f.mpn)
        for p in f.place_pads():
            if p.net and p.net != "NO_NET":
                nets.setdefault(p.net, []).append((f.ref, str(p.num)))
    for t in board.tracks:
        nets.setdefault(t.net, [])
    return _coerce_netlist(comps, nets, {"source": "board.json"})


# --------------------------------------------------------------------------- #
# 统一入口
# --------------------------------------------------------------------------- #
def load_netlist(path: str) -> Netlist:
    """按扩展名/内容自动识别并导入。"""
    ext = os.path.splitext(path)[1].lower()
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        text = f.read()
    if ext in (".net", ".xml"):
        return from_kicad_net(text)
    if ext in (".enet",) or ext == ".json" and '"pinInfoMap"' in text:
        return from_easyeda_enet(text)
    if ext == ".csv":
        return from_csv(text)
    if ext == ".json":
        data = json.loads(text)
        if isinstance(data, dict) and "nets" in data and "components" in data and \
                isinstance(data["components"], dict) and "schema" not in data:
            return Netlist.from_dict(data) if hasattr(Netlist, "from_dict") else _from_netlist_dict(data)
        if isinstance(data, dict) and data.get("schema", "").startswith("pcbforge/board"):
            from .model import Board
            return from_board(Board.from_dict(data))
        return from_design_json(data)
    # 兜底：按内容猜
    if text.lstrip().startswith("<"):
        return from_kicad_net(text)
    if text.lstrip().startswith("{"):
        return from_easyeda_enet(text)
    return from_csv(text)


def _from_netlist_dict(data: dict) -> Netlist:
    comps = {r: Component(**{k: v for k, v in c.items() if k in Component.__dataclass_fields__})
             for r, c in (data.get("components") or {}).items()}
    nets = {n: [(str(a), str(b)) for a, b in nodes] for n, nodes in (data.get("nets") or {}).items()}
    return _coerce_netlist(comps, nets, data.get("meta") or {})


# --------------------------------------------------------------------------- #
# 选型表（parts.csv）—— P2 门控的输入
# --------------------------------------------------------------------------- #
PARTS_COLUMNS = ["ref", "mpn", "value", "footprint", "datasheet", "qty", "risk", "alternates", "note"]


def load_parts_csv(path: str) -> dict[str, Component]:
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        rd = csv.DictReader(f)
        out: dict[str, Component] = {}
        for row in rd:
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
            ref = row.get("ref") or row.get("位号") or ""
            if not ref:
                continue
            out[ref] = Component(ref=ref, mpn=row.get("mpn", ""), value=row.get("value", ""),
                                 footprint=row.get("footprint") or row.get("封装", ""),
                                 datasheet=row.get("datasheet", ""),
                                 description=row.get("note", ""),
                                 props={k: v for k, v in row.items() if k not in
                                        ("ref", "mpn", "value", "footprint", "datasheet", "note")})
        return out


def parts_contract(parts: dict[str, Component]) -> list[dict]:
    """atomic-parts 契约：mpn + footprint + datasheet + value 四件套（手册第 33 章 / 文献要求）。

    例外：结构件/测试点/跳线这类**没有数据手册**的料，允许 `datasheet=N/A`，
    但只给 warn（必须在 `note` 里说明为什么没有），不给 error —— 否则会逼着人编造链接。
    """
    probs = []
    for ref, c in parts.items():
        missing = [k for k in ("mpn", "footprint", "value") if not getattr(c, k)]
        no_ds = not c.datasheet
        na_ds = (c.datasheet or "").strip().upper() in ("N/A", "NA", "NONE", "-")
        if no_ds:
            missing.append("datasheet")
        if missing:
            probs.append({"level": "error", "ref": ref,
                          "msg": f"{ref} 选型缺字段：{', '.join(missing)}（atomic-parts 契约）"})
        elif na_ds:
            probs.append({"level": "warn", "ref": ref,
                          "msg": f"{ref} 声明无数据手册（N/A），需在 note 说明理由"})
        elif not re.match(r"https?://", c.datasheet):
            probs.append({"level": "warn", "ref": ref,
                          "msg": f"{ref} 数据手册不是 http(s) 链接：{c.datasheet}"})
    return probs
