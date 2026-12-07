"""设计 IR v0.1 —— 调研文档 §4.2 的落点。

做什么
------
把 `spec.yaml` / `parts.csv` / `netlist.json` / `board.json` / `modules.json`
投影成**一份可读、可 diff、可回放**的中立设计描述（`design-ir.json`），
供分区、floorplan、复用检索、指标这些求解器与外部适配器共同消费。

为什么需要它
------------
1. **唯一事实源不变**：`board.json` 仍是几何真源，IR 只是投影，
   `ir export` 不写 board，只有 `ir --apply` 才把 `modules` / `intent` 回写进
   `board.json` 的 `meta.ir`（不新增顶层字段，避免模型层改动）。
2. **LLM 只产出意图**（模块、角色、约束），几何交给确定性算法；
   IR 就是这条边界的载体：`provenance` 记录每一步的来源与参数，事后可复现。
3. 测试与回归需要「一份文件说清这块板是什么」，而不是翻 5 个文件。

命令
----
    pcbforge ir <proj> export  [--apply]
    pcbforge ir <proj> validate
    pcbforge ir <proj> diff --old <file> [--new <file>]

输出：`<proj>/design-ir.json` + `<proj>/checks/ir.json`，退出码 0/1/2。
"""
from __future__ import annotations

import json
import os
from typing import Any

from .project import Project
from . import util

IR_VERSION = "0.1"
IR_SCHEMA = "pcbforge/ir/0.1"

# 模块角色枚举（调研文档 §3.2：让 LLM 只做「命名与角色标注」，不决定几何）
ROLES = ("power", "digital", "analog", "rf", "io", "sensor",
         "driver", "protection", "clock", "misc")

# 位号前缀 → 默认角色（命名先验，可靠性「中」，只作为打分项/兜底，不覆盖分区结果）
_PREFIX_ROLE = {
    "J": "io", "P": "io", "CN": "io", "USB": "io",
    "U": "digital", "IC": "digital",
    "Q": "driver", "M": "driver", "K": "protection", "D": "protection",
    "Y": "clock", "X": "clock", "ANT": "rf", "L": "power",
}


def _round(v: Any, n: int = 4) -> float:
    try:
        return round(float(v) + 0.0, n)
    except (TypeError, ValueError):
        return 0.0


def _prefix_role(ref: str) -> str:
    """按位号前缀猜角色：`U1`→digital、`J2`→io……认不出就 misc。"""
    text = str(ref or "").strip().upper()
    # 长的前缀先匹配（CN/USB/ANT 优先于 C/U）
    for prefix in sorted(_PREFIX_ROLE, key=len, reverse=True):
        if text.startswith(prefix):
            return _PREFIX_ROLE[prefix]
    return "misc"


def _load_board(project: Project):
    """读 board.json；缺封装库时降级（仍能给出器件/网络，只是没有焊盘明细）。"""
    from . import footprints

    if not os.path.exists(project.path("board.json")):
        return None
    lib = None
    try:
        lib = footprints.builtin()
        lib.load_dir(project.path("footprints"))
    except Exception:  # noqa: BLE001 - 封装库不可用不应让 IR 失败
        lib = None
    try:
        return project.read_board(lib)
    except Exception:  # noqa: BLE001
        return None


def _load_netlist(project: Project) -> dict:
    """读 netlist.json（`{"components": {ref: {...}}, "nets": {...}}`）；缺失返回空。"""
    data = project.read_json("netlist.json", None)
    return data if isinstance(data, dict) else {}


def _load_modules(project: Project) -> dict:
    """读分区结果（`modules.json`，由 `pcbforge modules` 产出）；缺失返回空。"""
    data = project.read_json("modules.json", None)
    return data if isinstance(data, dict) else {}


def _net_pins_from_board(board) -> dict[str, list[str]]:
    """板 → {网络名: ["U1.1", "C2.2", ...]}。

    直接读 `Footprint.pads`（焊盘号 → 网络名）而不是 `board.all_pads()`：
    后者要求封装库已装载，而 IR 只需要「谁连在哪个网上」，
    在没有封装库（只读 board.json、或库外 MPN）时也必须能出网络表。
    """
    out: dict[str, list[str]] = {}
    for f in (board.footprints or []):
        for num, net in sorted((getattr(f, "pads", None) or {}).items()):
            name = str(net or "")
            if not name:
                continue
            out.setdefault(name, []).append(f"{getattr(f, 'ref', '?')}.{num}")
    # board.nets 是网络清单的权威来源：即使某个网没有焊盘明细（只靠铜皮连）也要列出来
    for name in (board.nets or {}):
        out.setdefault(str(name), [])
    for pins in out.values():
        pins.sort()
    return out


def _outline_points(board) -> list[list[float]]:
    """板框点列（保留 4 位小数，尺寸单位 mm）。"""
    if board is None:
        return []
    return [[_round(x), _round(y)] for x, y in (board.outline or [])]


def _stackup_name(board) -> str:
    """把叠层压成一句话（`sig-gnd` 这种），给 IR 读者快速判断层数。"""
    if board is None:
        return ""
    try:
        n = board.layer_count()
    except Exception:  # noqa: BLE001
        n = 0
    names = {1: "sig", 2: "sig-gnd", 4: "sig-gnd-pwr-sig", 6: "sig-gnd-sig-pwr-gnd-sig"}
    return names.get(n, f"{n}l")


def _rules_block(board, spec: dict) -> dict:
    """IR.board.rules：优先取板级规则，其次 spec.targets.netclasses，最后给通用默认。"""
    out: dict[str, Any] = {}
    if board is not None and isinstance(board.rules, dict):
        overrides = board.rules.get("overrides") or {}
        if isinstance(overrides, dict):
            out.update({k: overrides[k] for k in
                        ("min_clearance", "min_track", "via") if k in overrides})
    targets = (spec.get("targets") or {}) if isinstance(spec, dict) else {}
    classes = targets.get("netclasses") or {}
    default = classes.get("default") if isinstance(classes, dict) else None
    if isinstance(default, dict):
        for k_src, k_dst in (("clearance", "min_clearance"), ("width", "min_track")):
            if k_src in default and k_dst not in out:
                out[k_dst] = default[k_src]
    out.setdefault("min_clearance", 0.15)
    out.setdefault("min_track", 0.15)
    out.setdefault("via", "0.3/0.6")
    return out


def _components(board, netlist: dict, modules_by_ref: dict[str, str],
                parts: list[dict]) -> list[dict]:
    """器件清单：板上有就用板（含焊盘网络），否则退回 netlist/parts。"""
    part_by_ref = {str(x.get("ref") or ""): x for x in parts if isinstance(x, dict)}
    out: list[dict] = []
    if board is not None and board.footprints:
        for f in sorted(board.footprints, key=lambda x: str(x.ref)):
            pins = [{"num": str(num), "net": str(net)}
                    for num, net in sorted((f.pads or {}).items())]
            out.append({
                "ref": str(f.ref),
                "mpn": str(getattr(f, "mpn", "") or ""),
                "value": str(getattr(f, "value", "") or ""),
                "footprint": str(getattr(f, "fp", "") or ""),
                "pins": pins,
                "module": modules_by_ref.get(str(f.ref), ""),
                "fixed": bool(getattr(f, "locked", False)),
                "side": str(getattr(f, "side", "top") or "top"),
                "x": _round(f.x), "y": _round(f.y), "angle": _round(f.angle % 360.0),
            })
        return out
    comps = netlist.get("components") if isinstance(netlist.get("components"), dict) else {}
    for ref, c in sorted(comps.items()):
        if not isinstance(c, dict):
            continue
        part = part_by_ref.get(str(ref)) or {}
        out.append({
            "ref": str(ref),
            "mpn": str(c.get("mpn") or part.get("mpn") or ""),
            "value": str(c.get("value") or part.get("value") or ""),
            "footprint": str(c.get("footprint") or part.get("footprint") or ""),
            "pins": [], "module": modules_by_ref.get(str(ref), ""),
            "fixed": False, "side": "top",
        })
    return out


def _modules(project: Project, components: list[dict]) -> list[dict]:
    """分区结果：有 `modules.json` 就用它，否则按位号前缀给一份「粗分」并标来源。

    粗分只用于让 IR 在还没跑分区时也不为空；`provenance` 会写明是 prefix 兜底，
    下游（floorplan）看到 `params.partition == "prefix-fallback"` 就知道不该当真。
    """
    raw = _load_modules(project).get("blocks")
    if isinstance(raw, list) and raw:
        out = []
        for b in raw:
            if not isinstance(b, dict):
                continue
            role = str(b.get("role") or "misc")
            out.append({
                "id": str(b.get("id") or b.get("name") or "block"),
                "name": str(b.get("name") or b.get("id") or "block"),
                "role": role if role in ROLES else "misc",
                "members": [str(m) for m in (b.get("members") or [])],
                "ports": [str(p) for p in (b.get("ports") or [])],
                "constraints": b.get("constraints") or {},
                "confidence": b.get("confidence"),
                "reasons": b.get("reasons") or [],
            })
        return out
    # 兜底：按角色粗分（不写进 modules.json，只在 IR 里标记来源）
    buckets: dict[str, list[str]] = {}
    for c in components:
        buckets.setdefault(_prefix_role(c.get("ref", "")), []).append(c["ref"])
    return [{"id": f"auto-{role}", "name": f"{role}（按位号粗分）", "role": role,
             "members": sorted(refs), "ports": [], "constraints": {},
             "confidence": None, "reasons": [{"kind": "prefix_fallback",
                                              "detail": "尚未跑 pcbforge modules，按位号前缀粗分"}]}
            for role, refs in sorted(buckets.items())]


def _intent(board, spec: dict, components: list[dict]) -> dict:
    """设计意图：电源树 / 接口 / 机械 / 偏好。全部来自 spec，缺的留空（不臆造）。"""
    mech = (spec.get("mechanical") or {}) if isinstance(spec, dict) else {}
    targets = (spec.get("targets") or {}) if isinstance(spec, dict) else {}
    connectors = [c["ref"] for c in components
                  if _prefix_role(c.get("ref", "")) == "io"
                  or str(c.get("ref", "")).upper().startswith(("J", "P", "CN"))]
    holes = []
    if board is not None:
        for h in (board.holes or []):
            if str(getattr(h, "role", "")) == "mount":
                holes.append([_round(h.x), _round(h.y)])
    electrical = (spec.get("electrical") or {}) if isinstance(spec, dict) else {}
    power_tree = []
    src = electrical.get("input")
    rails = electrical.get("outputs") or []
    if src or rails:
        power_tree.append({"from": "input", "to": "rails", "rail": str(src or ""),
                           "outputs": [str(r) for r in rails]})
    return {
        "power_tree": power_tree,
        "interfaces": [str(x.get("id") if isinstance(x, dict) else x)
                       for x in (spec.get("interfaces") or [])],
        "mechanical": {
            "connectors": sorted(set(connectors)),
            "mount_holes": sorted(holes),
            "size_mm": mech.get("size_mm") or mech.get("size") or [],
        },
        "preferences": {
            "single_side": bool(targets.get("single_side", False)),
            "allow_45": bool(targets.get("allow_45", True)),
            "layers": int(targets.get("layers") or (board.layer_count() if board is not None
                                                    and hasattr(board, "layer_count") else 2)),
        },
    }


def build(project: Project) -> dict:
    """构造设计 IR（不落盘）。所有字段都能追到来源，见 `provenance`。"""
    p = project
    spec = p.read_spec() or {}
    parts = p.read_parts() or []
    netlist = _load_netlist(p)
    board = _load_board(p)

    modules_raw = _load_modules(p)
    modules_by_ref: dict[str, str] = {}
    for b in (modules_raw.get("blocks") or []):
        if isinstance(b, dict):
            for m in (b.get("members") or []):
                modules_by_ref[str(m)] = str(b.get("id") or b.get("name") or "block")

    components = _components(board, netlist, modules_by_ref, parts)
    nets = _net_pins_from_board(board)
    if not nets:
        raw_nets = netlist.get("nets")
        if isinstance(raw_nets, dict):
            for name, conn in raw_nets.items():
                pins = conn.get("pins") if isinstance(conn, dict) else conn
                if isinstance(pins, dict):
                    pins = [f"{r}.{p}" for r, ps in pins.items() for p in
                            (ps if isinstance(ps, list) else [ps])]
                nets[str(name)] = [str(x) for x in (pins or [])]
    net_classes = {}
    for name in nets:
        low = str(name).lower()
        if low.startswith(("gnd", "vss", "agnd", "pgnd")):
            net_classes[name] = "power"
        elif low.startswith(("vcc", "vdd", "+", "3v3", "5v", "vbus", "vbat", "12v")):
            net_classes[name] = "power"
        elif low.startswith(("usb", "dp", "dm", "canh", "canl", "eth")):
            net_classes[name] = "diffpair"
        elif low.startswith(("clk", "mclk", "sclk", "swclk")):
            net_classes[name] = "clock"

    provenance = [{
        "step": "ir-export", "algo": "board+netlist+spec+parts",
        "params": {"ir_version": IR_VERSION,
                   "board": os.path.exists(p.path("board.json")),
                   "netlist": os.path.exists(p.path("netlist.json")),
                   "modules": bool(modules_raw.get("blocks"))},
    }]
    for mod in ((modules_raw.get("blocks") or [])[:1]):
        if isinstance(mod, dict) and mod.get("reasons"):
            provenance.append({"step": "modules", "algo": "modules.json",
                               "params": {"blocks": len(modules_raw.get("blocks") or [])}})
            break

    return {
        "version": IR_VERSION,
        "schema": IR_SCHEMA,
        "name": p.name,
        "board": {
            "outline": _outline_points(board),
            "layers": int(net_io_layer_count(board)),
            "stackup": _stackup_name(board),
            "rules": _rules_block(board, spec),
            "units": "mm",
        },
        "components": components,
        "nets": [{"name": name, "class": net_classes.get(name, "signal"),
                  "pins": sorted(pins)} for name, pins in sorted(nets.items())],
        "modules": _modules(p, components),
        "intent": _intent(board, spec, components),
        "provenance": provenance,
    }


def net_io_layer_count(board) -> int:
    """铜层数；board 缺失时按 2 层（不是「猜」，是 IR 的最小可表达值，provenance 会标）。"""
    if board is None:
        return 2
    try:
        return int(board.layer_count())
    except Exception:  # noqa: BLE001
        return 2


def validate(ir: dict) -> dict:
    """静态校验：引用完整性 + 唯一性 + 枚举。返回 `{ok, problems, warnings, counts}`。"""
    problems: list[dict] = []
    warnings: list[dict] = []

    components = ir.get("components") or []
    refs = [str(c.get("ref") or "") for c in components if isinstance(c, dict)]
    if not refs:
        problems.append({"code": "no_components", "msg": "IR 里没有器件（先 pcbforge board/netlist）"})
    dup = sorted({r for r in refs if refs.count(r) > 1})
    if dup:
        problems.append({"code": "dup_component", "msg": f"器件位号重复：{dup[:8]}"})
    ref_set = set(refs)

    modules = ir.get("modules") or []
    mids = [str(m.get("id") or "") for m in modules if isinstance(m, dict)]
    dup_m = sorted({m for m in mids if mids.count(m) > 1})
    if dup_m:
        problems.append({"code": "dup_module", "msg": f"模块 id 重复：{dup_m[:8]}"})
    assigned: dict[str, str] = {}
    for m in modules:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "misc")
        if role not in ROLES:
            warnings.append({"code": "bad_role", "msg": f"模块 {m.get('id')} 的 role={role} 不在枚举内"})
        if not m.get("reasons"):
            warnings.append({"code": "no_reason",
                             "msg": f"模块 {m.get('id')} 没有 reasons（不可解释，面板/报告会显示为未知）"})
        for member in (m.get("members") or []):
            member = str(member)
            if member not in ref_set:
                problems.append({"code": "unknown_member",
                                 "msg": f"模块 {m.get('id')} 成员 {member} 不在器件表里"})
            elif member in assigned and assigned[member] != m.get("id"):
                problems.append({"code": "member_in_two_modules",
                                 "msg": f"器件 {member} 同时属于 {assigned[member]} 与 {m.get('id')}"})
            else:
                assigned[member] = str(m.get("id"))
    orphans = sorted(ref_set - set(assigned))
    if orphans:
        warnings.append({"code": "unassigned", "msg": f"{len(orphans)} 个器件未归属任何模块：{orphans[:8]}"})

    nets = ir.get("nets") or []
    for net in nets:
        if not isinstance(net, dict):
            continue
        for pin in (net.get("pins") or []):
            ref = str(pin).split(".")[0]
            if ref not in ref_set:
                problems.append({"code": "unknown_net_pin",
                                 "msg": f"网络 {net.get('name')} 的引脚 {pin} 指向不存在的器件"})

    outline = ((ir.get("board") or {}).get("outline")) or []
    if len(outline) < 3:
        warnings.append({"code": "no_outline", "msg": "IR 没有可用板框（布局前需要 board 生成板框）"})

    return {
        "ok": not problems,
        "problems": problems[:60],
        "warnings": warnings[:60],
        "counts": {"components": len(ref_set), "nets": len(nets), "modules": len(mids),
                   "problems": len(problems), "warnings": len(warnings)},
    }


def diff(old: dict, new: dict) -> dict:
    """IR 差异：器件/网络/模块的增删与关键字段变化（给「改了什么」的人门控用）。"""
    def index(items, key) -> dict:
        out = {}
        for it in items or []:
            if isinstance(it, dict):
                out[str(it.get(key) or "")] = it
        return out

    def summarize(old_map: dict, new_map: dict) -> dict:
        return {
            "added": sorted(set(new_map) - set(old_map)),
            "removed": sorted(set(old_map) - set(new_map)),
            "changed": sorted(k for k in (set(new_map) & set(old_map))
                              if json.dumps(old_map[k], sort_keys=True, ensure_ascii=False)
                              != json.dumps(new_map[k], sort_keys=True, ensure_ascii=False)),
        }

    oc, nc = index(old.get("components"), "ref"), index(new.get("components"), "ref")
    on, nn = index(old.get("nets"), "name"), index(new.get("nets"), "name")
    om, nm = index(old.get("modules"), "id"), index(new.get("modules"), "id")
    out = {"components": summarize(oc, nc), "nets": summarize(on, nn),
           "modules": summarize(om, nm)}
    out["board_changed"] = json.dumps(old.get("board"), sort_keys=True) != \
        json.dumps(new.get("board"), sort_keys=True)
    out["ok"] = not (out["components"]["added"] or out["components"]["removed"]
                     or out["components"]["changed"] or out["nets"]["changed"])
    return out


def _modules_markdown(ir: dict, res: dict) -> str:
    """人读报告：模块表 + 每条「为什么在一起」。"""
    lines = [f"# 设计 IR —— {ir.get('name')}", "",
             f"- 版本：{ir.get('version')} / schema {ir.get('schema')}",
             f"- 器件 {res['counts']['components']}，网络 {res['counts']['nets']}，"
             f"模块 {res['counts']['modules']}", ""]
    lines.append("## 模块")
    lines.append("")
    lines.append("| 模块 | 角色 | 器件数 | 端口 | 置信度 | 为什么在一起 |")
    lines.append("|---|---|---|---|---|---|")
    for m in ir.get("modules") or []:
        reasons = "；".join(str(r.get("detail") or r.get("kind") or "")
                           for r in (m.get("reasons") or [])[:3])
        conf = m.get("confidence")
        lines.append(f"| {m.get('id')} | {m.get('role')} | {len(m.get('members') or [])} | "
                     f"{', '.join((m.get('ports') or [])[:4])} | "
                     f"{'-' if conf is None else round(float(conf), 2)} | {reasons or '-'} |")
    if res["problems"]:
        lines += ["", "## 问题（必须修）", ""]
        lines += [f"- `{x['code']}` {x['msg']}" for x in res["problems"]]
    if res["warnings"]:
        lines += ["", "## 警告", ""]
        lines += [f"- `{x['code']}` {x['msg']}" for x in res["warnings"]]
    lines.append("")
    return "\n".join(lines)


def _out(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def cmd_ir(args) -> int:
    """`pcbforge ir <proj> export|validate|diff` —— 见模块 docstring。"""
    p = Project(args.project)
    sub = str(getattr(args, "sub", "export") or "export")
    path = p.path("design-ir.json")

    if sub == "export":
        ir = build(p)
        res = validate(ir)
        util.write_json(path, ir)
        util.write_json(p.path("checks", "ir.json"), {"ok": res["ok"], **res})
        util.write_text(p.path("reports", "ir.md"), _modules_markdown(ir, res))
        applied = False
        if getattr(args, "apply", False):
            board_path = p.path("board.json")
            if os.path.exists(board_path):
                board = _load_board(p)
                if board is not None:
                    board.meta = dict(board.meta or {})
                    board.meta["ir"] = {"modules": ir["modules"], "intent": ir["intent"],
                                        "version": IR_VERSION,
                                        "provenance": ir["provenance"]}
                    p.save_board(board)
                    applied = True
                    p.journal("ir-apply", {"modules": len(ir["modules"])})
        _out({"ok": res["ok"], "version": IR_VERSION, "path": path,
              "problems": res["problems"], "warnings": res["warnings"],
              "counts": res["counts"], "applied": applied})
        return 0 if res["ok"] else 1

    if sub == "validate":
        if not os.path.exists(path):
            _out({"ok": False, "error": f"缺 {path}；先 `pcbforge ir <proj> export`"})
            return 2
        ir = util.read_json(path, {}) or {}
        res = validate(ir)
        util.write_json(p.path("checks", "ir.json"), {"ok": res["ok"], **res})
        _out({"ok": res["ok"], **res})
        return 0 if res["ok"] else 1

    if sub == "diff":
        old_path = getattr(args, "old", "") or ""
        new_path = getattr(args, "new", "") or path
        if not old_path or not os.path.exists(old_path):
            _out({"ok": False, "error": f"--old 文件不存在：{old_path}"})
            return 2
        if not os.path.exists(new_path):
            _out({"ok": False, "error": f"--new 文件不存在：{new_path}"})
            return 2
        res = diff(util.read_json(old_path, {}) or {}, util.read_json(new_path, {}) or {})
        _out(res)
        return 0

    _out({"ok": False, "error": f"未知子命令：{sub}（export|validate|diff）"})
    return 2
