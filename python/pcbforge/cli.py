"""命令行入口：`python -m pcbforge <command> [args]`。

设计约定
--------
* 所有命令都接受工程目录；输出同时写 `checks/*.json`（机器可读）与 `reports/*.md`（人读）。
* 退出码：0 通过 / 1 有失败 / 2 参数或前置条件错 / 3 需要人工确认。
* **没有 --force**：越门只能人工改 `project.json` 并在 `reports/` 留痕。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

# 导入策略（1.6.0 提效）
# ----------------------
# 顶层只留「每次调用都要、且很轻」的模块（util / project）。
# 其余按子命令在 `main()` 里用 `_need()` **延迟导入**并注入本模块命名空间——
# 这样 `python -m pcbforge status` 不必为 route/team/eda 这些重模块付导入税。
# 本机实测：29 个模块一次性 import ≈180ms（热缓存）/ 900ms（FUSE 冷缓存），
# 而 status/gate/journal/phase 这类命令一个重模块都不需要。
from . import util
from .project import PHASES, Project, create_project

# 延迟加载的模块：（本模块里的属性名 → 真实模块名）
_ALIAS = {"edit_mod": "edit", "team_mod": "team"}
_LAZY_MODULES = (
    "design_audit", "dfm", "drc", "edit_mod", "emit_easyeda", "emit_gerber",
    "emit_kicad", "footprints", "geom", "model", "netlist", "place", "policy",
    "pour", "render", "report", "review", "route", "rules", "stackup", "team_mod",
    "plan", "rulebook",
)
_ALL_MODULES = tuple(_LAZY_MODULES)

# 每个子命令**直接**用到的模块（AST 静态分析得出）。没列的按全量加载，宁可慢也不错。
_COMMAND_MODULES: dict[str, tuple[str, ...]] = {
    "init": (), "plan": ("plan",), "select": (), "datasheet": (),
    "netlist": ("netlist",),
    "board": ("model", "netlist", "place", "stackup", "geom"),
    "place": ("place", "policy", "design_audit", "model"),
    "route": ("route", "drc", "policy"),
    "policy": ("policy",),
    "pour": ("pour",),
    "render": ("render",),
    "drc": ("drc", "dfm", "netlist", "report", "design_audit"),
    "export": ("emit_kicad", "emit_gerber", "emit_easyeda", "dfm"),
    "review": ("review",),
    "edit": ("edit_mod",),
    "report": ("report",),
    "version": ("stackup",),
    "panel": ("drc", "design_audit", "team_mod"),
    "rulebook": ("rulebook",),
    # 以下命令自身不直接引用模块名（函数内已局部 import），可以零加载
    "gate": (), "phase": (), "journal": (), "checkpoint": (), "freeze": (),
    "verify": (), "status": (), "graph": (), "bridge": (), "eda": (), "team": (),
    "demo": (), "mcp": (),
    # 1.6.0 新命令：实现在各自模块里，cli 只做转发（`_lazy_cmd`），这里零加载
    "ir": (), "modules": (), "floorplan": (), "intra": (), "reuse": (),
    "metrics": (), "edacli": (), "activity": (),
}


def _need(*names: str):
    """按需导入模块并注入本模块全局命名空间，返回第一个（方便 `x = _need("x")`）。

    幂等：已加载的模块不会重复 import。用属性名寻址，`edit_mod`/`team_mod`
    这类别名会映射回真实模块名。
    """
    import importlib

    first = None
    for name in names:
        if name not in globals():
            globals()[name] = importlib.import_module(
                "." + _ALIAS.get(name, name), __package__)
        if first is None:
            first = globals()[name]
    return first


def _lazy_cmd(module: str, func: str):
    """生成一个「调用时才 import 目标模块」的命令入口。

    1.6.0 的新命令都放在独立模块里（modules/floorplan/intra/reuse/metrics/ir/edacli），
    cli.py 只做 argparse 接线；这样既避免并行开发时改同一个文件，
    也让 `pcbforge --help` 不必把它们的依赖全部加载进来。
    """

    def run(args):
        import importlib

        mod = importlib.import_module("." + module, __package__)
        return int(getattr(mod, func)(args) or 0)

    run.__name__ = f"lazy_{module}_{func}"
    return run


def _rule_set(proj: Project) -> "rules.RuleSet":
    _need("rules")
    spec = proj.read_spec()
    fab = (spec.get("targets") or {}).get("fab") or spec.get("fab") or "jlc-2l"
    rs = rules.RuleSet.default(fab)
    merged = (spec.get("targets") or {}).get("netclasses") or {}
    for name, val in merged.items():
        if isinstance(val, dict):
            val.setdefault("name", name)
            rs.netclasses[name] = rules.NetClass.from_dict(val)
    return rs


def _lib(proj: Project):
    _need("footprints")
    lib = footprints.builtin()
    lib.load_dir(proj.path("footprints"))
    return lib


def _is_gnd_net(name: str) -> bool:
    import re
    return bool(re.fullmatch(r"(?i)(GND|AGND|PGND|DGND|VSS).*", str(name or "")))


def _policy_arg(raw: str) -> dict:
    """``--policy`` 可以是内联 JSON、文件路径，或空（用 board.json 里的）。"""
    text = (raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        data = json.loads(text)
    elif os.path.exists(text):
        with open(text, encoding="utf-8-sig") as f:
            data = json.load(f)
    else:
        raise ValueError(f"--policy 既不是 JSON 也不是存在的文件：{text[:80]}")
    if not isinstance(data, dict):
        raise ValueError("--policy 必须是 JSON 对象")
    # 允许直接给 methods/weights/order，也允许给 {"policy": {...}}
    return data.get("policy") if isinstance(data.get("policy"), dict) else data


def _out(data: dict, as_json: bool = True) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(data)


# --------------------------------------------------------------------------- #
# 命令实现
# --------------------------------------------------------------------------- #
def cmd_init(args) -> int:
    spec = None
    if not args.empty:
        from .plan import spec_template
        spec = spec_template(args.name or os.path.basename(args.project))
    p = create_project(args.project, args.name or "", spec)
    util.write_text(p.path("reports", "README.md"),
                    "# 工程说明\n\n1. 改 spec.yaml（需求/分块/约束）\n"
                    "2. 填 parts.csv（选型）\n3. 放 netlist（KiCad .net / .enet / CSV）\n"
                    "4. 依次跑 place → route → pour → drc → export\n")
    print(json.dumps({"ok": True, "project": p.root, "phase": p.phase}, ensure_ascii=False, indent=2))
    return 0


def cmd_plan(args) -> int:
    p = Project(args.project)
    spec = p.read_spec()
    if not spec:
        return _fail("缺 spec.yaml；先 `pcbforge init <proj>`")
    from .plan import check_blocks, plan_markdown
    util.write_text(p.path("reports", "plan.md"), plan_markdown(spec))
    res = check_blocks(spec)
    util.write_json(p.path("checks", "plan.json"), res)
    g0, g1 = p.gate("P0"), p.gate("P1")
    out = {"ok": res["ok"] and g0.ok and g1.ok, "blocks": res,
           "gates": {"P0": g0.as_dict(), "P1": g1.as_dict()}}
    _out(out)
    return 0 if out["ok"] else 1


def cmd_select(args) -> int:
    p = Project(args.project)
    parts = p.read_parts()
    if not parts:
        return _fail("缺 parts.csv")
    from .netlist import parts_contract
    probs = parts_contract(parts)
    util.write_json(p.path("checks", "parts.json"), {"count": len(parts), "problems": probs})
    bom = ["| 位号 | 型号 | 值 | 封装 | 手册 | 风险 |", "|---|---|---|---|---|---|"]
    for ref, c in sorted(parts.items()):
        bom.append(f"| {ref} | {c.mpn} | {c.value} | {c.footprint} | {c.datasheet} | "
                   f"{c.props.get('risk', '')} |")
    util.write_text(p.path("reports", "bom.md"), "\n".join(bom) + "\n")
    g2 = p.gate("P2")
    _out({"ok": g2.ok, "parts": len(parts), "problems": probs, "gate": g2.as_dict()})
    return 0 if g2.ok else 1


def cmd_netlist(args) -> int:
    p = Project(args.project)
    nl = netlist.load_netlist(args.source)
    probs = nl.validate()
    nl.save(p.path("netlist.json"))
    util.write_json(p.path("checks", "netlist.json"),
                    {"summary": nl.summary(), "problems": probs})
    _out({"ok": not any(p2["level"] == "error" for p2 in probs),
          "summary": nl.summary(), "problems": probs[:20]})
    return 0 if not any(x["level"] == "error" for x in probs) else 1


def cmd_board(args) -> int:
    p = Project(args.project)
    spec = p.read_spec()
    lib = _lib(p)
    nl = None
    if os.path.exists(p.path("netlist.json")):
        nl = netlist._from_netlist_dict(p.read_json("netlist.json", {}))
    parts = p.read_parts()
    # 叠层
    targets = spec.get("targets") or {}
    layers = int(targets.get("layers") or 2)
    thickness = float(targets.get("thickness_mm") or 1.6)
    st = stackup.preset_stackup(f"{layers}L-{thickness:g}") if f"{layers}L-{thickness:g}" in \
        stackup.STACK_PRESETS else model.Stackup.simple(layers, thickness)
    # 板框
    mech = spec.get("mechanical") or {}
    size = mech.get("size_mm") or mech.get("size") or [0, 0]
    if isinstance(size, dict):
        size = [size.get("w") or size.get("width") or 0, size.get("h") or size.get("height") or 0]
    if not isinstance(size, (list, tuple)) or len(size) < 2:
        size = [0, 0]
    b = model.Board(name=p.name, stackup=st)
    # 重新生成 board 时保留策略：route.policy 是用户/面板的配置，不属于「可推导几何」
    old = p.read_board() if os.path.exists(p.path("board.json")) else None
    if old is not None and getattr(old, "route", None):
        b.route = dict(old.route)
    refs = set(parts) | (set(nl.components) if nl else set())
    for ref in sorted(refs):
        comp = parts.get(ref) or (nl.components.get(ref) if nl else None)
        fp = (comp.footprint if comp else "") or "GEN-1"
        value = comp.value if comp else ""
        mpn = comp.mpn if comp else ""
        try:
            lib.resolve(fp, 2)
        except KeyError:
            pass
        b.add_footprint(ref, fp, 0.0, 0.0, value=value, mpn=mpn, lib=lib)
    if nl:
        for ref, pinmap in nl.pin_map().items():
            f = b.fp(ref)
            if f:
                f.pads = dict(pinmap)
        b.nets = {n: len(v) for n, v in nl.nets.items()}
    # 尺寸：spec 给了就用，没给按器件面积估
    def _mm(v, default=0.0):
        try:
            return float(str(v).strip().lower().replace("mm", ""))
        except (TypeError, ValueError):
            return default
    w, h = _mm(size[0]), _mm(size[1])
    if w <= 1 or h <= 1:
        w, h = place.suggest_board_size(b, None, margin=3.0)
    # 手册第 45 章：板框默认圆角，防打样崩边/装配割线/划伤。
    # 未显式给 corner_radius 时默认 1.0 mm；异形板仍走人工 outline。
    radius = _mm(mech.get("corner_radius"), 1.0)
    if radius <= 0:
        radius = 1.0
    b.outline = geom.rounded_rect(w, h, radius)
    b.corners_radius = radius
    # 安装孔
    if mech.get("mounting", "4×M3"):
        inset = 3.0
        for (x, y) in ((inset, inset), (w - inset, inset), (inset, h - inset),
                       (w - inset, h - inset)):
            b.holes.append(model.Hole(x, y, 3.2, role="mount"))
    b.rules = {"fab": (targets.get("fab") or "jlc-2l"),
               "impedance_table": stackup.impedance_table(st) if targets.get("impedance") else []}
    # 只要有网络类声明了阻抗目标，就必须有阻抗-线宽表（手册第 2 章：出图前三件套之一）
    rs0 = _rule_set(p)
    if any((nc.impedance or nc.diff_impedance) for nc in rs0.netclasses.values()):
        table = stackup.impedance_table(st)
        b.rules["impedance"] = table
        b.meta["impedance_table"] = table
    p.save_board(b)
    util.write_json(p.path("checks", "board-build.json"),
                    {"footprints": len(b.footprints), "nets": len(b.nets),
                     "size": [w, h], "layers": layers, "problems": b.problems})
    _out({"ok": True, "board": p.path("board.json"), "size": [round(w, 2), round(h, 2)],
          "footprints": len(b.footprints), "nets": len(b.nets), "problems": b.problems})
    return 0


def cmd_datasheet(args) -> int:
    p = Project(args.project)
    man = p.read_json("datasheets/manifest.json", {}) or {"schema": "pcbforge/datasheets/1",
                                                         "parts": {}}
    if args.action == "add":
        man["parts"][args.part] = {"url": args.url or "", "status": "added",
                                   "at": util.now_iso(), "sha256": ""}
        if args.url and args.url.startswith("http"):
            os.makedirs(p.path("datasheets"), exist_ok=True)
            import urllib.request
            try:
                with urllib.request.urlopen(args.url, timeout=30) as r:
                    data = r.read()
                pdf = p.path("datasheets", f"{args.part}.pdf")
                with open(pdf, "wb") as f:
                    f.write(data)
                man["parts"][args.part].update(
                    {"status": "downloaded", "sha256": util.sha256_bytes(data),
                     "bytes": len(data), "file": f"datasheets/{args.part}.pdf"})
            except Exception as e:  # noqa: BLE001
                man["parts"][args.part]["status"] = "needs_vision"
                man["parts"][args.part]["error"] = str(e)
        util.write_json(p.path("datasheets", "manifest.json"), man)
    out = {"ok": True, "parts": man.get("parts"), "gate": p.gate("P3").as_dict()}
    _out(out)
    return 0


def cmd_place(args) -> int:
    p = Project(args.project)
    rs = _rule_set(p)
    lib = _lib(p)
    b = p.read_board(lib)
    if b is None:
        return _fail("缺 board.json（先跑 board）")
    blockmap = p.read_json("blockmap.json", None)
    # 重新布局会移动器件，旧走线/过孔全部失效；不清掉就会在渲染图上留下
    # “器件已挪走、铜还停在原地”的鬼铜，后面 P7 也分不清哪条是新的。
    cleared_routing = len(b.tracks) + len(b.vias)
    if cleared_routing:
        b.tracks.clear()
        b.vias.clear()
        for z in b.zones:
            z.filled = []
        p.journal("place-cleared-routing", {"cleared": cleared_routing})
    # 布局器在密板上对初始位置敏感；用同一份输入做 3 个确定性变体，取第一个
    # 严格通过的结果，全部失败就恢复原板——不允许把「2 重叠/3 个未放置」写盘。
    base = model.Board.from_dict(b.to_dict(), lib=lib)
    variants = [(args.margin, args.gap, args.iterations), (0.8, 0.15, 320), (0.6, 0.25, 240)]
    attempts: list[dict] = []
    best_board, rep = None, None
    for margin, gap, iterations in variants:
        b = model.Board.from_dict(base.to_dict(), lib=lib)
        try:
            r = place.auto_place(b, rs, place.PlaceOptions(margin=margin, gap=gap,
                                                           iterations=iterations),
                                 policy=policy.load_board_policy(b),
                                 blockmap=blockmap)
        except Exception as e:  # noqa: BLE001
            r = {"ok": False, "error": "place_exception", "hint": str(e)}
        attempts.append({"margin": margin, "gap": gap,
                         "ok": bool(r.get("ok")), "error": r.get("error"),
                         "overlaps": r.get("overlaps"), "unplaced": r.get("unplaced")})
        if r.get("ok"):
            best_board, rep = b, r
            break
    if best_board is None:
        b = base
        rep = {"ok": False, "error": "layout_failed",
               "hint": "3 个确定性布局变体都没有通过严格判定；原板未改动",
               "attempts": attempts, "overlaps": 0, "unplaced": [],
               "outside": [], "connector_edges": {}, "keepouts": []}
    else:
        b = best_board
        rep["attempts"] = attempts
    rep["cleared_routing"] = cleared_routing
    p.save_board(b)
    from .audit import layout_audit
    audit = layout_audit(b)
    rep["barriers"] = audit.get("barriers") or []
    rep["routing"] = audit.get("routing") or {}
    eng = design_audit.design_audit(b)
    rep["design"] = eng
    util.write_json(p.path("checks", "place.json"), rep)
    g = p.gate("P6")
    if g.ok and p.phase in ("P0", "P1", "P2", "P3", "P4", "P5"):
        p.set_phase("P6", note="place 严格门控通过")
    _out({"ok": rep.get("ok") and g.ok, "place": {k: rep.get(k) for k in
                                                  ("ok", "error", "hint", "hpwl_before", "hpwl_after",
                                                   "overlaps", "decoupled", "relocated", "outside",
                                                   "unplaced", "connector_edges", "keepouts",
                                                   "keepout_conflicts", "density", "blockmap",
                                                   "cleared_routing", "attempts", "barriers", "routing",
                                                   "design")},
          "layout_audit": {k: audit.get(k) for k in ("ok", "counts", "density", "outside",
                                                    "unplaced", "overlaps", "connectors",
                                                    "barriers", "routing", "design",
                                                    "inductor_missing_keepout", "issues")},
          "gate": g.as_dict()})
    return 0 if (rep.get("ok") and g.ok) else 1


def cmd_route(args) -> int:
    p = Project(args.project)
    rs = _rule_set(p)
    lib = _lib(p)
    b = p.read_board(lib)
    if b is None:
        return _fail("缺 board.json")
    # ---- 策略：CLI 覆盖 > board.json.route.policy > 默认 ------------------
    try:
        override = _policy_arg(getattr(args, "policy", "") or "")
    except (ValueError, json.JSONDecodeError) as e:
        return _fail(f"策略无效：{e}")
    base_policy = policy.load_board_policy(b)
    active_policy = policy.normalize({**base_policy, **override}) if override else base_policy
    if override and getattr(args, "save_policy", False):
        b.route = dict(b.route or {})
        b.route["policy"] = active_policy
        b.route["policy_updated"] = util.now_iso()

    flags = policy.route_flags(active_policy)
    progress_path = p.path("checks", "route-progress.json")
    resume_info = {}
    done0, total0 = 0, 0
    only_nets = None
    if getattr(args, "resume", False):
        old = p.read_json("checks/route-progress.json", None) or {}
        remaining = old.get("remaining") if isinstance(old, dict) else None
        if not remaining:
            old_route = p.read_json("checks/route.json", None) or {}
            remaining = old_route.get("remaining") or old_route.get("nets_failed") or None
        if not remaining:
            return _fail("没有可续跑的进度（checks/route-progress.json 无 remaining）")
        only_nets = tuple(str(x) for x in remaining if x)
        done0 = int(old.get("done") or 0)
        total0 = int(old.get("total") or 0) or (done0 + len(only_nets))
        resume_info = {"resume": True, "remaining": len(only_nets), "done": done0,
                       "total": total0}
    if getattr(args, "nets", ""):
        only_nets = tuple(n.strip() for n in str(args.nets).split(",") if n.strip())
        resume_info = {**resume_info, "nets_filter": list(only_nets)}
    debug_nets = only_nets if (only_nets and not getattr(args, "resume", False)) else None
    cleared = 0
    if not getattr(args, "keep", False) and not getattr(args, "resume", False) and \
            (b.tracks or b.vias):
        cleared = len(b.tracks) + len(b.vias)
        b.tracks.clear()
        b.vias.clear()
        for z in b.zones:
            z.filled = []
        p.journal("unroute", {"cleared": cleared})
    cancel_file = getattr(args, "cancel_file", "") or ""
    if cancel_file and os.path.exists(cancel_file):
        try:
            os.remove(cancel_file)
        except OSError:
            pass
    active_res = args.res if getattr(args, "res", None) is not None else route.suggest_res(b)
    opts = route.RouteOptions(
        res=active_res, ripup=not args.no_ripup, angle45=not args.no_45,
        policy=active_policy,
        max_iter=int(getattr(args, "max_iter", 300000) or 300000),
        time_budget=float(getattr(args, "time_budget", 240.0) or 0),
        cancel_file=cancel_file or None,
        progress_path=progress_path,
        max_nets=int(getattr(args, "max_nets", 0) or 0),
        only_nets=only_nets,
        progress_base=done0, progress_total=total0,
    )
    if not flags["astar"]:
        opts.hard_check = False
    st = route.route_board(b, rs, opts)
    st["cleared_before"] = cleared
    st["policy_used"] = active_policy
    st["resume"] = resume_info
    if getattr(args, "keep", False) or getattr(args, "resume", False):
        st["kept_existing"] = True

    # ---- 分段：未布完就保存现场，下一次 --resume 继续；不跑修复/门控 ----
    if st.get("partial"):
        p.save_board(b)
        util.write_json(p.path("checks", "route.json"), st)
        prog = p.read_json("checks/route-progress.json", None) or {}
        prog.update({
            "running": False, "partial": True, "resumable": True,
            "remaining": st.get("remaining") or [],
            "stop_reason": st.get("stopped_reason"),
            "updated": util.now_iso(),
        })
        util.write_json(progress_path, prog)
        _out({"ok": False, "partial": True, "resumable": True,
              "route": st, "next": "pcbforge route <project> --resume --policy ...",
              "reason": st.get("stopped_reason")})
        return 0

    # ---- DRC 自修复：只针对「间距类」error，拆掉相关网络重布，逐轮加余量 ----
    repairs = []
    for attempt in range(2):
        if getattr(args, "no_repair", False) or debug_nets:
            break
        d = drc.run(b, rs)
        viol = [f for f in d.get("findings") or []
                if f.get("severity") == "error" and str(f.get("rule", "")).startswith("clearance")]
        if not viol:
            break
        nets = set()
        for f in viol:
            for r in f.get("refs") or []:
                if r in b.nets and not _is_gnd_net(r):
                    nets.add(r)
        if not nets:
            break
        before = len(b.tracks)
        b.tracks = [t for t in b.tracks if t.net not in nets]
        b.vias = [v for v in b.vias if v.net not in nets]
        for z in b.zones:
            z.filled = []
        sub = route.RouteOptions(res=active_res, ripup=not args.no_ripup,
                                 angle45=not args.no_45,
                                 clr_margin=0.06 * (attempt + 1),
                                 only_nets=tuple(sorted(nets)),
                                 policy=active_policy)
        st2 = route.route_board(b, rs, sub)
        repairs.append({"round": attempt + 1, "nets": sorted(nets),
                        "removed": before - len(b.tracks) + len(nets) * 0,
                        "rerouted_ok": st2.get("ok"),
                        "failed": st2.get("nets_failed")})
        p.journal("drc_repair", repairs[-1])
    if repairs:
        st["repair_rounds"] = repairs
    # 最终以「连通性」判定布通，而不是各轮结果的并集（重布可能已修好）
    from .drc import connectivity_report
    conn = connectivity_report(b)
    scope = set(debug_nets) if debug_nets else None
    failed = sorted(n for n, info in conn.items()
                    if (scope is None or n in scope) and info["clusters"] > 1
                    and not (opts.gnd_by_pour and _is_gnd_net(n)))
    st["nets_failed"] = failed
    routed = sorted(n for n, info in conn.items()
                    if (scope is None or n in scope) and info["clusters"] <= 1
                    and not (opts.gnd_by_pour and _is_gnd_net(n)))
    st["nets_routed"] = len(routed)
    st["nets_connected"] = routed
    st["ok"] = not failed
    st["partial"] = not st["ok"]
    if debug_nets:
        st["debug_nets"] = list(debug_nets)
    p.save_board(b)
    if debug_nets:
        # 调试只布指定网络：单独落盘，不覆盖正式 route.json / 进度 / P7 门控
        util.write_json(p.path("checks", "route-debug.json"), st)
        _out({"ok": st["ok"], "route": st, "debug": True,
              "note": "只布了 --nets 指定网络；结果写 checks/route-debug.json"})
        return 0 if st["ok"] else 1
    if st["ok"] and p.phase in ("P0", "P1", "P2", "P3", "P4", "P5", "P6"):
        p.set_phase("P7", note="route 全部网络连通")
    util.write_json(p.path("checks", "route.json"), st)
    total = int(st.get("nets_total") or 0)
    done = int(st.get("nets_routed") or 0)
    remaining = st.get("remaining") or st.get("nets_failed") or []
    util.write_json(progress_path, {
        **(p.read_json("checks/route-progress.json", None) or {}),
        "running": False,
        "phase": "done" if st["ok"] else "paused",
        "partial": not st["ok"],
        "resumable": not st["ok"],
        "remaining": [] if st["ok"] else remaining,
        "remaining_untried": [] if st["ok"] else st.get("remaining_untried", []),
        "percent": 100.0 if st["ok"] else round(min(99.9, 100.0 * done / max(1, total)), 1),
        "stop_reason": st.get("stopped_reason"),
        "done": done, "total": total,
        "result": {k: st.get(k) for k in ("nets_total", "nets_routed", "nets_failed",
                                          "tracks_added", "vias_added", "length_mm")},
        "updated": util.now_iso(),
    })
    g = p.gate("P7")
    _out({"ok": st.get("ok") and g.ok, "route": st, "gate": g.as_dict()})
    return 0 if (st.get("ok") and g.ok) else 1


def cmd_policy(args) -> int:
    """读取/保存/解释 route.policy（面板与 CLI 共用同一条路径）。"""
    p = Project(args.project)
    b = p.read_board(_lib(p))
    if b is None:
        return _fail("缺 board.json（先跑 board）")
    action = getattr(args, "action", "get") or "get"
    if action == "set":
        raw = getattr(args, "json", "") or ""
        file = getattr(args, "file", "") or ""
        if file:
            with open(file, encoding="utf-8-sig") as f:
                raw = f.read()
        if not raw.strip():
            return _fail("policy set 需要 --json 或 --file")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            return _fail(f"策略 JSON 无效：{e}")
        if isinstance(data.get("policy"), dict):
            data = data["policy"]
        try:
            res = policy.save_board_policy(p, data)
        except Exception as e:  # noqa: BLE001
            return _fail(f"保存策略失败：{e}")
        rs = _rule_set(p)
        scored = policy.score_nets(b, rs, res["policy"])
        util.write_json(p.path("checks", "policy.json"),
                        {"ok": True, "policy": res["policy"],
                         "summary": scored["summary"], "queue": scored["queue"],
                         "at": util.now_iso()})
        _out({"ok": True, "policy": res["policy"], "board": res["board"],
              "summary": scored["summary"]})
        return 0
    active = policy.load_board_policy(b)
    if getattr(args, "policy", ""):
        try:
            active = policy.normalize({**active, **_policy_arg(args.policy)})
        except (ValueError, json.JSONDecodeError) as e:
            return _fail(f"策略无效：{e}")
    rs = _rule_set(p)
    scored = policy.score_nets(b, rs, active)
    if action == "score":
        _out({"ok": True, "policy": active, "queue": scored["queue"],
              "summary": scored["summary"]})
        return 0
    _out({"ok": True, "project": p.root, "policy": active,
          "summary": scored["summary"],
          "top": scored["queue"][:12]})
    return 0


def cmd_pour(args) -> int:
    p = Project(args.project)
    rs = _rule_set(p)
    b = p.read_board(_lib(p))
    if b is None:
        return _fail("缺 board.json")
    rep = pour.pour_all(b, rs, stitch=not args.no_stitch, spacing=args.spacing)
    p.save_board(b)
    util.write_json(p.path("checks", "pour.json"), rep)
    _out({"ok": True, "pour": rep})
    return 0


def cmd_drc(args) -> int:
    p = Project(args.project)
    rs = _rule_set(p)
    b = p.read_board(_lib(p))
    if b is None:
        return _fail("缺 board.json")
    nl = netlist._from_netlist_dict(p.read_json("netlist.json", {})) \
        if os.path.exists(p.path("netlist.json")) else None
    parts = p.read_parts() or None
    res = drc.run(b, rs, netlist=nl, parts=parts,
                  waivers=(p.read_spec().get("waivers") or []))
    util.write_json(p.path("checks", "drc.json"), res)
    # 工程规范审计（不是 DRC 电气违规；布局/工艺/可调试习惯）
    eng = design_audit.design_audit(b)
    util.write_json(p.path("checks", "design.json"), eng)
    # DFM 一并算
    d = dfm.dfm_summary(b, rs)
    cost = dfm.cost_estimate(b, rs, qty=int((p.read_spec().get("cost") or {}).get("qty") or 5))
    util.write_json(p.path("checks", "dfm.json"), {"summary": d, "cost": cost,
                                                   "panel": dfm.panelize(b)})
    route_st = p.read_json("checks/route.json", None)
    place_st = p.read_json("checks/place.json", None)
    report.write_reports(p, b, res, route=route_st, place=place_st, dfm=d,
                         reviews=p.read_json("reviews/merged.json", None))
    out = {"ok": res["ok"], "drc": {"counts": res["counts"], "summary": res["summary"]},
           "design": {"ok": eng.get("ok"), "counts": eng.get("counts"),
                      "summary": eng.get("summary")},
           "dfm": {"ok": d["ok"], "min_track": d["min_track_mm"],
                   "min_pad_clearance": d["min_pad_clearance_mm"]},
           "report": p.path("reports", "last.md")}
    _out(out)
    return 0 if res["ok"] else 1


def cmd_render(args) -> int:
    p = Project(args.project)
    b = p.read_board(_lib(p))
    if b is None:
        return _fail("缺 board.json")
    findings = (p.read_json("checks/drc.json", None) or {}).get("findings") or []
    out = render.render_views(b, p.path("renders"), findings)
    util.write_json(p.path("checks", "render.json"), out)
    ok = all(v["valid"].get("ok") for v in out.values())
    _out({"ok": ok, "views": {k: v["valid"] for k, v in out.items()}})
    return 0 if ok else 1


def cmd_export(args) -> int:
    p = Project(args.project)
    b = p.read_board(_lib(p))
    if b is None:
        return _fail("缺 board.json")
    rs = _rule_set(p)
    what = set((args.what or "kicad,gerber,easyeda").split(","))
    out: dict[str, Any] = {}
    exp = p.path("export")
    os.makedirs(exp, exist_ok=True)
    if "kicad" in what:
        path = os.path.join(exp, f"{b.name}.kicad_pcb")
        emit_kicad.write_kicad(b, path)
        out["kicad"] = {"path": path, **emit_kicad.verify_export(b, path)}
    if "gerber" in what:
        man = emit_gerber.write_gerber(b, os.path.join(exp, "gerber"), rs)
        out["gerber"] = {"dir": os.path.join(exp, "gerber"),
                         **emit_gerber.verify_gerber(b, os.path.join(exp, "gerber"), man),
                         "files": len(man.get("files") or {})}
    if "easyeda" in what:
        path = os.path.join(exp, f"{b.name}.epcb")
        emit_easyeda.write_easyeda(b, path)
        out["easyeda"] = {"path": path, **emit_easyeda.verify_epcb(b, path),
                          "note": "原生 .epcb 为 beta：格式按官方 V3 规范生成，"
                                  "未在桌面 EDA 内实测；导入请优先用 KiCad 文件"}
    if "bom" in what or True:
        util.write_text(os.path.join(exp, "bom.csv"), dfm.bom_csv(b))
        util.write_text(os.path.join(exp, "cpl.csv"), dfm.cpl_csv(b))
        out["bom"] = {"bom": os.path.join(exp, "bom.csv"),
                      "cpl": os.path.join(exp, "cpl.csv")}
    ok = all(v.get("ok", True) for k, v in out.items() if isinstance(v, dict))
    util.write_json(p.path("checks", "export.json"), out)
    _out({"ok": ok, "export": out})
    return 0 if ok else 1


def cmd_review(args) -> int:
    p = Project(args.project)
    if args.action == "init":
        roles = list(review.REQUIRED) if args.role == "all" else [args.role]
        out = {r: review.init_review(p, r, args.reviewer or "") for r in roles}
        _out({"ok": True, "created": list(out)})
        return 0
    if args.action == "merge":
        res = review.merge(p, None if args.role == "all" else [args.role])
        _out(res)
        return 0 if res["ok"] else 1
    if args.action == "checklist":
        print(review.checklist_markdown(args.role))
        return 0
    if args.action == "submit":
        payload = util.read_json(args.file, None)
        if not payload:
            return _fail(f"读不到评审 JSON：{args.file}")
        res = review.submit(p, args.role, payload)
        _out(res)
        return 0 if res["ok"] else 1
    return _fail("未知 review 动作")


def cmd_gate(args) -> int:
    p = Project(args.project)
    phases = PHASES if args.phase in ("all", None) else [args.phase.upper()]
    out = {}
    for ph in phases:
        out[ph] = p.gate(ph).as_dict()
    ok = all(v["ok"] for v in out.values())
    _out({"ok": ok, "gates": out})
    return 0 if ok else 1


def cmd_phase(args) -> int:
    p = Project(args.project)
    if args.set:
        p.set_phase(args.set.upper(), note=args.note or "")
    _out({"ok": True, "phase": p.phase, "history": len(p.meta.get("phase_history") or [])})
    return 0


def cmd_journal(args) -> int:
    p = Project(args.project)
    events = p.journal_read()
    _out({"ok": True, "events": len(events), "tail": events[-args.tail:]})
    return 0


def cmd_checkpoint(args) -> int:
    p = Project(args.project)
    if args.restore:
        _out(p.restore(args.restore))
        return 0
    path = p.checkpoint(args.label or "")
    _out({"ok": True, "checkpoint": path, "all": p.checkpoints()})
    return 0


def cmd_freeze(args) -> int:
    p = Project(args.project)
    man = p.freeze()
    ver = p.verify_freeze()
    _out({"ok": ver["ok"], "files": len(man.get("files") or {}), "verify": ver})
    return 0 if ver["ok"] else 1


def cmd_verify(args) -> int:
    p = Project(args.project)
    ver = p.verify_freeze()
    gates = {ph: p.gate(ph).as_dict() for ph in ("P8", "P9")}
    _out({"ok": ver["ok"], "release": ver, "gates": gates})
    return 0 if ver["ok"] else 1


def cmd_status(args) -> int:
    """工程总览：阶段、门控状态、统计、检查点。给人和插件一个「先看这里」的入口。"""
    p = Project(args.project)
    gates = {ph: (p.meta.get("gates") or {}).get(ph, {}).get("status") for ph in PHASES}
    b = p.read_board(_lib(p)) if os.path.exists(p.path("board.json")) else None
    stats = b.stats() if b is not None else None
    failing = [ph for ph, st in gates.items() if st not in (None, "pass")]
    out = {"ok": True, "healthy": not failing, "project": p.name, "root": p.root,
           "phase": p.phase, "gates": gates, "failing_gates": failing, "stats": stats,
           "checkpoints": len(p.checkpoints()),
           "has": {k: os.path.exists(p.path(k)) for k in
                   ("spec.yaml", "parts.csv", "netlist.json", "board.json",
                    "design.json", "release/SHA256-files.json")}}
    _out(out)
    return 0


def _panel_activity(p: Project) -> dict:
    """面板热力图数据；任何异常都退化成空态，绝不让面板整页 500。"""
    try:
        from . import activity as activity_mod

        return activity_mod.collect(p)
    except Exception as e:  # noqa: BLE001
        return {"version": "0.1", "days": [], "max_count": 0, "total": 0,
                "active_days": 0, "streak": {"current": 0, "longest": 0},
                "recent": [], "level_scale": [], "error": str(e)}


def cmd_panel(args) -> int:
    """插件面板的一次性聚合接口：状态 + 图形 + 策略 + 进度 + 板摘要 + 动作日志。

    单独一条命令返回面板需要的全部数据，避免前端来回请求把宿主卡住。
    所有图（门控/拓扑/关系/热力/雷达/优先级）都在这里生成 SVG，前端只负责摆放，
    因此面板刷新不依赖任何前端图表库，也不联网。
    """
    from . import graph as graphmod
    from . import policy as policy_mod
    p = Project(args.project)
    gates = {ph: (p.meta.get("gates") or {}).get(ph, {}).get("status") for ph in PHASES}
    failing = [ph for ph, st in gates.items() if st not in (None, "pass")]
    lib = _lib(p)
    board = p.read_board(lib) if os.path.exists(p.path("board.json")) else None
    stats = board.stats() if board is not None else None

    drc = {"ran": False, "counts": {}, "summary": "", "findings": []}
    if os.path.exists(p.path("checks", "drc.json")):
        d = util.read_json(p.path("checks", "drc.json"), {}) or {}
        finds = (d.get("findings") or [])[:80]
        drc = {"ran": True, "ok": d.get("ok"), "counts": d.get("counts") or {},
               "summary": d.get("summary") or "",
               "findings": [{"rule": f.get("rule"), "severity": f.get("severity"),
                             "message": f.get("message"), "fix": f.get("fix"),
                             "chapter": f.get("chapter"), "refs": f.get("refs") or [],
                             "location": f.get("location")}
                            for f in finds],
               "connectivity": d.get("connectivity") or {}}

    fps = []
    if board is not None:
        try:
            for f in sorted(board.footprints, key=lambda x: x.ref):
                bb = f.courtyard_bbox()
                fps.append({"ref": f.ref, "value": getattr(f, "value", ""), "fp": f.fp,
                            "footprint": f.fp, "mpn": getattr(f, "mpn", ""),
                            "locked": bool(getattr(f, "locked", False)),
                            "x": round(f.x, 3), "y": round(f.y, 3), "angle": f.angle,
                            "side": getattr(f, "side", "top"),
                            "w": round(bb.w, 2), "h": round(bb.h, 2)})
        except Exception:  # noqa: BLE001
            pass
    # 尺寸兜底：board.outline → 器件范围 → spec.mechanical.size_mm；永远解释来源
    size, size_source = None, "none"
    if board is not None:
        w, h, src = board.outline_size()
        if w > 0 and h > 0:
            size, size_source = [round(w, 2), round(h, 2)], src
    if not size:
        spec = p.read_spec() or {}
        mech = spec.get("mechanical") or {}
        raw = mech.get("size_mm") or mech.get("size") or []
        try:
            if isinstance(raw, dict):
                raw = [raw.get("w") or raw.get("width"), raw.get("h") or raw.get("height")]
            size = [round(float(raw[0]), 2), round(float(raw[1]), 2)]
            size_source = "spec"
        except (TypeError, ValueError, IndexError):
            size, size_source = [0, 0], "none"
    renders = {}
    for name in ("net-composite.png", "net-front.png", "net-back.png"):
        if os.path.exists(p.path("renders", name)):
            renders[name.split("-")[1].split(".")[0]] = name

    actions = []
    ap = p.path(".pcbforge", "actions.jsonl")
    if os.path.exists(ap):
        try:
            with open(ap, encoding="utf-8") as f:
                lines = f.readlines()[-40:]
            actions = [json.loads(x) for x in lines if x.strip()]
        except Exception:  # noqa: BLE001
            actions = []

    # ---- 策略 / 图形 -------------------------------------------------------
    active_policy = policy_mod.load_board_policy(board) if board is not None else \
        policy_mod.normalize(None)
    scored = {"queue": [], "summary": {}}
    if board is not None:
        try:
            scored = policy_mod.score_nets(board, _rule_set(p), active_policy)
        except Exception:  # noqa: BLE001
            scored = {"queue": [], "summary": {}}
    graphs = {"gates": {}, "topology": {}, "relations": {}, "heatmap": {},
              "radar": {}, "priority": {}}
    try:
        g = graphmod.plan_graph(p)
        graphs["gates"] = {"svg": g["svg"], "mermaid": g["mermaid"], "summary": g["summary"]}
    except Exception:  # noqa: BLE001
        graphs["gates"] = {"svg": "", "mermaid": "", "summary": {}}
    if board is not None:
        try:
            graphs["topology"] = graphmod.topology_svg(board, _rule_set(p), scored)
        except Exception:  # noqa: BLE001
            graphs["topology"] = {"svg": ""}
        try:
            graphs["relations"] = graphmod.relationship_svg(board, _rule_set(p), scored)
        except Exception:  # noqa: BLE001
            graphs["relations"] = {"svg": ""}
        try:
            graphs["heatmap"] = graphmod.drc_heatmap_svg(board, drc.get("findings"),
                                                         ran=drc.get("ran", False))
        except Exception:  # noqa: BLE001
            graphs["heatmap"] = {"svg": ""}
    try:
        graphs["radar"] = graphmod.policy_radar_svg(active_policy)
    except Exception:  # noqa: BLE001
        graphs["radar"] = {"svg": ""}
    try:
        graphs["priority"] = graphmod.priority_bars_svg(scored)
    except Exception:  # noqa: BLE001
        graphs["priority"] = {"svg": ""}

    route_progress = p.read_json("checks/route-progress.json", None) or {}
    route_last = p.read_json("checks/route.json", None) or {}
    layout_audit = None
    eng_audit = None
    if board is not None:
        try:
            from .audit import layout_audit as _audit
            layout_audit = _audit(board)
        except Exception:  # noqa: BLE001
            layout_audit = None
        try:
            eng_audit = design_audit.design_audit(board)
        except Exception:  # noqa: BLE001
            eng_audit = None
    team_plan = p.read_json("checks/team-plan.json", None) or {}
    team_critics = (p.read_json("reviews/team-plan.json", None) or {}).get("critics") or {}
    team_merged = p.read_json("reviews/merged.json", None)
    try:
        task_tree = team_mod.build_tree(p, team_plan, team_critics, team_merged)
    except Exception as e:  # noqa: BLE001
        task_tree = {"id": "project", "title": p.name, "status": "pending",
                     "detail": f"任务树不可用：{e}", "children": []}
    jlc_status = p.read_json("checks/eda-status.json", None)
    jlc_ext = p.read_json("checks/eda-extensions.json", None)
    result = {
        "ok": True, "project": p.name, "root": p.root, "phase": p.phase,
        "eda_backend": os.environ.get("PCB_FORGE_EDA_BACKEND", "auto"),
        "jlc": {"status": jlc_status, "extensions": jlc_ext},
        "team": {"tree": task_tree, "tasks": team_plan.get("tasks") or [],
                 "critics": team_critics, "merged": team_merged},
        "gates": gates, "failing_gates": failing, "stats": stats, "size": size,
        "size_source": size_source,
        "outline": [[round(x, 3), round(y, 3)] for x, y in (board.outline if board else [])],
        "footprints": fps, "drc": drc, "renders": renders, "actions": actions,
        "layout_audit": layout_audit,
        "design_audit": eng_audit,
        "policy": active_policy,
        "policy_summary": scored.get("summary") or {},
        "policy_queue": (scored.get("queue") or [])[:120],
        "graphs": graphs,
        "route_progress": route_progress,
        "route_last": {k: route_last.get(k) for k in
                       ("ok", "partial", "nets_total", "nets_routed", "nets_failed",
                        "nets_deferred_to_pour", "tracks_added", "vias_added", "seconds",
                        "stopped_reason", "remaining")} if route_last else {},
        "activity": _panel_activity(p),
        "files": {k: os.path.exists(p.path(k)) for k in
                  ("spec.yaml", "parts.csv", "netlist.json", "board.json",
                   "checks/drc.json", "checks/route.json", "release/SHA256-files.json")},
    }
    _out(result)
    return 0


def cmd_graph(args) -> int:
    """生成 P0–P9 规划图（Mermaid 源码 + 自带 SVG），供 CLI/插件 UI 使用。"""
    from . import graph as graphmod
    p = Project(args.project)
    g = graphmod.write_graph(p)
    _out({"ok": True, "summary": g["summary"], "nodes": g["nodes"],
          "mermaid": g["mermaid"], "svg": g["svg_path"], "mmd": g["mermaid_path"]})
    return 0


def cmd_rulebook(args) -> int:
    p = Project(args.project)
    rb = _need("rulebook").get_rulebook((p.meta or {}).get("rulebook_path") or None)
    if not rb.available:
        _out({"ok": False, "error": "手册不可用：设置 project.json.rulebook_path 或环境变量 "
                                    "PCB_FORGE_RULEBOOK 指向 rulebook 目录"})
        return 2
    if args.action == "search":
        _out({"ok": True, "root": rb.root, "hits": rb.search(args.keyword or "")})
        return 0
    if args.action == "chapter":
        res = rb.chapter(args.chapter or 1)
        if args.full:
            print(res.get("text", ""))
            return 0 if res.get("ok") else 1
        res.pop("text", None)
        _out(res)
        return 0 if res.get("ok") else 1
    if args.action == "ack":
        _out(rb.ack(p))
        return 0
    _out(rb.integrity())
    return 0


def cmd_bridge(args) -> int:
    from . import bridge
    action = getattr(args, "action", "status") or "status"
    if action == "ensure":
        _out(bridge.ensure(project=getattr(args, "project", None),
                           launch_eda=getattr(args, "launch_eda", False),
                           wait=getattr(args, "wait", 15.0)))
        return 0
    if action == "health":
        _out(bridge.health())
        return 0
    if action == "windows":
        _out(bridge.eda_windows())
        return 0
    if action == "select":
        _out(bridge.select_window(getattr(args, "window", "") or ""))
        return 0
    if action == "probe":
        _out(bridge.probe())
    elif action == "dump":
        _out(bridge.dump_pcb(args.project or "."))
    elif action == "drc":
        _out(bridge.run_drc())
    elif action == "shot":
        _out(bridge.shot(args.project or ".", args.name or "easyeda-pcb.png"))
    elif action == "exec":
        _out(bridge.exec_js(args.code or "", yes=args.yes))
    elif action == "apply":
        ops = util.read_json(args.file or "", []) or []
        _out(bridge.apply_ops(ops, yes=args.yes))
    else:
        _out(bridge.status(getattr(args, "project", None)))
    return 0


def cmd_eda(args) -> int:
    """嘉立创EDA 读写入口：status/ensure/project/schematic/import/shot。"""
    from . import eda
    action = getattr(args, "action", "status") or "status"
    project = getattr(args, "project", None)
    try:
        if action == "status":
            res = eda.status(project, launch_eda=getattr(args, "launch_eda", False))
        elif action == "ensure":
            res = eda.ensure(project, launch_eda=getattr(args, "launch_eda", False))
        elif action == "project":
            res = eda.project_summary(project)
        elif action == "schematic":
            res = eda.schematic(project, yes=getattr(args, "yes", False),
                                name=getattr(args, "name", "") or "",
                                stub=getattr(args, "stub", 1),
                                max_components=getattr(args, "max_components", 0) or 0,
                                launch_eda=getattr(args, "launch_eda", False),
                                reuse_current=getattr(args, "reuse_current", False))
        elif action == "draw-pcb":
            res = eda.draw_pcb(project, yes=getattr(args, "yes", False),
                               schematic_uuid=getattr(args, "schematic", "") or "",
                               launch_eda=getattr(args, "launch_eda", False),
                               with_copper=getattr(args, "with_copper", False),
                               from_schematic=getattr(args, "from_schematic", False))
        elif action == "jlc-auto":
            res = eda.jlc_auto(project, yes=getattr(args, "yes", False),
                               layout=not getattr(args, "no_layout", False),
                               route=not getattr(args, "no_route", False))
        elif action == "drc":
            res = eda.drc_check(project)
        elif action == "config":
            res = eda.config_action(
                project, backend=getattr(args, "backend", "") or "",
                auto_close=(getattr(args, "auto_close", None)))
        elif action == "close":
            res = eda.close_documents(project, restore_project=getattr(args, "restore", "") or "")
        elif action == "jlc-auto-status":
            res = eda.jlc_auto_status(project,
                                      timeout=float(getattr(args, "wait", 120) or 120))
        elif action == "workflow":
            res = eda.workflow(project, mode=getattr(args, "mode", "both") or "both",
                               yes=getattr(args, "yes", False),
                               name=getattr(args, "name", "") or "",
                               launch_eda=getattr(args, "launch_eda", False))
        elif action == "import-board":
            res = eda.import_board(project, yes=getattr(args, "yes", False),
                                   name=getattr(args, "name", "") or "",
                                   launch_eda=getattr(args, "launch_eda", False))
        elif action == "import":
            res = eda.import_project(project, file=getattr(args, "file", "") or "",
                                     yes=getattr(args, "yes", False),
                                     name=getattr(args, "name", "") or "",
                                     file_type=getattr(args, "type", "KiCad") or "KiCad",
                                     launch_eda=getattr(args, "launch_eda", False))
        elif action == "extensions":
            res = eda.extensions(project)
        elif action == "extension":
            res = eda.extension_info(project, name=getattr(args, "name", "") or "")
        elif action == "cleanup":
            res = eda.cleanup_test_projects(yes=getattr(args, "yes", False))
        elif action == "invoke":
            res = eda.invoke_external(
                getattr(args, "namespace", "") or "",
                getattr(args, "api", "") or "",
                json.loads(getattr(args, "args", "") or "[]"),
                yes=getattr(args, "yes", False))
        elif action == "shot":
            res = eda.shot(project, name=getattr(args, "name", "") or "")
        else:
            res = {"ok": False, "error": f"未知 eda 动作：{action}"}
    except Exception as e:  # noqa: BLE001  工具入口不能把异常抛给会话
        res = {"ok": False, "error": f"eda {action} 异常：{e}"}
    # 面板不直接打桥；工具跑完把只读状态缓存到 checks/，面板读缓存即可
    cache = {"status": "eda-status.json", "extensions": "eda-extensions.json",
             "project": "eda-project.json"}.get(action)
    if cache and project and os.path.isdir(project):
        try:
            check_dir = os.path.join(project, "checks")
            os.makedirs(check_dir, exist_ok=True)
            payload = dict(res)
            payload["_at"] = util.now_iso()
            util.write_json(os.path.join(check_dir, cache), payload)
            res["saved"] = f"checks/{cache}"
        except Exception as e:  # noqa: BLE001
            res["cache_error"] = str(e)
    _out(res)
    return 0 if res.get("ok") else 1


def cmd_team(args) -> int:
    """团队编排：plan/status/merge（真正派子智能体由 Host 侧 pcb_team 工具做）。"""
    from . import team
    action = getattr(args, "action", "plan") or "plan"
    project = getattr(args, "project", None)
    try:
        if action == "plan":
            res = team.plan(project, integrated=bool(getattr(args, "integrated", False)))
        elif action == "status":
            res = team.status(project)
        elif action == "merge":
            res = team.merge(project)
        else:
            res = {"ok": False, "error": f"未知 team 动作：{action}"}
    except Exception as e:  # noqa: BLE001
        res = {"ok": False, "error": f"team {action} 异常：{e}"}
    _out(res)
    return 0 if res.get("ok") else 1


def cmd_edit(args) -> int:
    """人工微调单颗器件：move/rotate/lock/unlock/list。"""
    try:
        res = edit_mod.edit(
            args.project, args.action, ref=args.ref or "",
            x=args.x, y=args.y, angle=args.angle,
            locked=getattr(args, "lock", None),
            clear_routing=not getattr(args, "keep_routing", False),
        )
    except Exception as e:  # noqa: BLE001
        res = {"ok": False, "error": f"edit 异常：{e}"}
    _out(res)
    return 0 if res.get("ok") else 1


def cmd_report(args) -> int:
    p = Project(args.project)
    b = p.read_board(_lib(p))
    d = p.read_json("checks/drc.json", None) or {"ok": False, "counts": {}, "summary": "未跑 DRC"}
    res = report.write_reports(p, b, d,
                               route=p.read_json("checks/route.json", None),
                               place=p.read_json("checks/place.json", None),
                               dfm=(p.read_json("checks/dfm.json", None) or {}).get("summary"),
                               reviews=p.read_json("reviews/merged.json", None))
    _out({"ok": True, **res})
    return 0


def cmd_mcp(args) -> int:
    from .mcp_server import serve
    serve()
    return 0


def cmd_demo(args) -> int:
    from .demo import build_demo
    res = build_demo(args.dir)
    _out(res)
    return 0 if res.get("ok") else 1


def cmd_version(args) -> int:
    from . import __version__
    _need("stackup")
    _out({"version": __version__, "python": sys.version.split()[0],
          "fab_profiles": sorted(stackup.FAB_PROFILES)})
    return 0


def cmd_activity(args) -> int:
    """`pcbforge activity <proj>` —— 面板热力图数据的命令行视图（不写文件，除非 --save）。"""
    from . import activity as activity_mod

    p = Project(args.project)
    data = activity_mod.collect(p, weeks=getattr(args, "weeks", 26))
    if getattr(args, "save", False):
        util.write_json(p.path("checks", "activity.json"), data)
    _out({"ok": True, "range": data["range"], "total": data["total"],
          "active_days": data["active_days"], "max_count": data["max_count"],
          "streak": data["streak"],
          "top": sorted([d for d in data["days"] if d["count"]],
                        key=lambda d: -d["count"])[:10]})
    return 0


_EDACLI_SUBS = ("doctor", "open", "sessions", "invoke", "validate",
                "close", "build-sch", "build-pcb", "workflow")


def cmd_edacli_entry(args) -> int:
    """`edacli` 的位置参数顺序无关适配：把 first/second 归一成 `args.sub` + `args.project`。

    这样 Host 侧（子命令在前）与手工 CLI（工程在前）两种写法都能用，
    而 `edacli.py` 只需要认 `args.sub` / `args.project` 两个字段。
    """
    first = str(getattr(args, "first", "") or "")
    second = str(getattr(args, "second", "") or "")
    if first in _EDACLI_SUBS:
        args.sub, args.project = first, second or first
    elif second in _EDACLI_SUBS:
        args.project, args.sub = first, second
    else:
        args.project, args.sub = first, "doctor"
    return _lazy_cmd("edacli", "cmd_edacli")(args)


def _fail(msg: str) -> int:
    print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False, indent=2))
    return 2


# --------------------------------------------------------------------------- #
# 参数
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="pcbforge", description="PCB 自动绘制智能体")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="建工程"); p.add_argument("project")
    p.add_argument("--name", default=""); p.add_argument("--empty", action="store_true")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("plan", help="P0/P1：需求与分块"); p.add_argument("project")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("select", help="P2：选型契约"); p.add_argument("project")
    p.set_defaults(func=cmd_select)

    p = sub.add_parser("netlist", help="导入网表"); p.add_argument("project")
    p.add_argument("--from", dest="source", required=True); p.set_defaults(func=cmd_netlist)

    p = sub.add_parser("board", help="生成 board.json"); p.add_argument("project")
    p.set_defaults(func=cmd_board)

    p = sub.add_parser("datasheet", help="P3：数据手册"); p.add_argument("project")
    p.add_argument("action", choices=["add", "list"]); p.add_argument("--part", default="")
    p.add_argument("--url", default=""); p.set_defaults(func=cmd_datasheet)

    p = sub.add_parser("place", help="自动布局"); p.add_argument("project")
    p.add_argument("--margin", type=float, default=1.0)
    p.add_argument("--gap", type=float, default=0.35)
    p.add_argument("--iterations", type=int, default=240)
    p.set_defaults(func=cmd_place)

    p = sub.add_parser("route", help="自动布线"); p.add_argument("project")
    p.add_argument("--res", type=float, default=None,
                   help="栅格 mm（缺省按板面积/网络数自动选 0.1–0.25）")
    p.add_argument("--max-iter", dest="max_iter", type=int, default=300000,
                   help="单个连接的 A* 迭代上限（默认 300000，按网络跨度自适应到 60000 起）")
    p.add_argument("--no-ripup", action="store_true"); p.add_argument("--no-45", action="store_true")
    p.add_argument("--keep", action="store_true", help="保留已有走线（默认先清空重布）")
    p.add_argument("--no-repair", action="store_true", help="关闭 DRC 自修复重布")
    p.add_argument("--policy", default="", help="策略 JSON 或策略文件（缺省用 board.json.route.policy）")
    p.add_argument("--save-policy", action="store_true", help="把 --policy 写回 board.json")
    p.add_argument("--time-budget", dest="time_budget", type=float, default=240.0,
                   help="单次运行秒数上限（0=不限）；到点保存现场，--resume 续跑")
    p.add_argument("--resume", action="store_true", help="从 checks/route-progress.json 的 remaining 续跑")
    p.add_argument("--cancel-file", dest="cancel_file", default="",
                   help="出现该文件时在检查点停下（面板取消按钮用）")
    p.add_argument("--max-nets", dest="max_nets", type=int, default=0,
                   help="单次最多布多少个网络（与时间预算取先到者）")
    p.add_argument("--nets", default="", help="只布这些网络（逗号分隔，调试/修复用）")
    p.set_defaults(func=cmd_route)

    p = sub.add_parser("pour", help="铺铜/缝合孔"); p.add_argument("project")
    p.add_argument("--spacing", type=float, default=4.0)
    p.add_argument("--no-stitch", action="store_true"); p.set_defaults(func=cmd_pour)

    p = sub.add_parser("policy", help="布线策略：读取/保存/解释 route.policy")
    p.add_argument("project")
    p.add_argument("action", nargs="?", default="get", choices=["get", "set", "score"])
    p.add_argument("--json", default="", help="内联 JSON 策略")
    p.add_argument("--file", default="", help="策略 JSON 文件")
    p.add_argument("--policy", default="", help="get/score 时临时覆盖（不写盘）")
    p.set_defaults(func=cmd_policy)

    p = sub.add_parser("drc", help="DRC + DFM + 报告"); p.add_argument("project")
    p.set_defaults(func=cmd_drc)

    p = sub.add_parser("render", help="渲染 front/back/composite"); p.add_argument("project")
    p.set_defaults(func=cmd_render)

    p = sub.add_parser("export", help="导出 kicad/gerber/easyeda/bom"); p.add_argument("project")
    p.add_argument("--what", default="kicad,gerber,easyeda,bom")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("review", help="三评审"); p.add_argument("project")
    p.add_argument("action", choices=["init", "merge", "checklist", "submit"])
    p.add_argument("--role", default="all", choices=["all", "pcb", "manufacturing", "project"])
    p.add_argument("--reviewer", default=""); p.add_argument("--file", default="")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("gate", help="阶段门控"); p.add_argument("project")
    p.add_argument("phase", nargs="?", default="all"); p.set_defaults(func=cmd_gate)

    p = sub.add_parser("status", help="工程总览（阶段/门控/统计）"); p.add_argument("project")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("graph", help="生成规划图（Mermaid + 自带 SVG）"); p.add_argument("project")
    p.set_defaults(func=cmd_graph)

    p = sub.add_parser("panel", help="插件面板聚合数据（状态/图/DRC/板/动作）"); p.add_argument("project")
    p.set_defaults(func=cmd_panel)

    p = sub.add_parser("phase", help="读/设阶段"); p.add_argument("project")
    p.add_argument("--set", default=""); p.add_argument("--note", default="")
    p.set_defaults(func=cmd_phase)

    p = sub.add_parser("journal", help="事件日志"); p.add_argument("project")
    p.add_argument("--tail", type=int, default=20); p.set_defaults(func=cmd_journal)

    p = sub.add_parser("checkpoint", help="检查点/恢复"); p.add_argument("project")
    p.add_argument("--label", default=""); p.add_argument("--restore", default="")
    p.set_defaults(func=cmd_checkpoint)

    p = sub.add_parser("freeze", help="发行冻结"); p.add_argument("project")
    p.set_defaults(func=cmd_freeze)

    p = sub.add_parser("verify", help="校验发行清单"); p.add_argument("project")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("rulebook", help="内置手册检索"); p.add_argument("project")
    p.add_argument("action", choices=["search", "chapter", "ack", "integrity"])
    p.add_argument("--keyword", default=""); p.add_argument("--chapter", type=int, default=1)
    p.add_argument("--full", action="store_true"); p.set_defaults(func=cmd_rulebook)

    p = sub.add_parser("bridge", help="嘉立创EDA 桥接（PC）")
    p.add_argument("action", nargs="?", default="status",
                   choices=["status", "health", "ensure", "windows", "select", "probe",
                            "dump", "drc", "shot", "exec", "apply"])
    p.add_argument("project", nargs="?", help="工程目录（dump/shot/apply 用）")
    p.add_argument("--code", default=""); p.add_argument("--file", default="")
    p.add_argument("--name", default=""); p.add_argument("--yes", action="store_true")
    p.add_argument("--launch-eda", dest="launch_eda", action="store_true",
                   help="bridge ensure 时顺带启动嘉立创EDA专业版")
    p.add_argument("--wait", type=float, default=15.0, help="等待 /health 的秒数（默认 15）")
    p.add_argument("--window", default="", help="select 时的 EDA windowId")
    p.set_defaults(func=cmd_bridge)

    p = sub.add_parser("eda", help="嘉立创EDA 读写：状态/工程/原理图/导入/截图")
    p.add_argument("action", nargs="?", default="status",
                   choices=["status", "ensure", "project", "schematic", "draw-pcb", "jlc-auto", "jlc-auto-status", "drc", "config", "close", "workflow",
                            "import", "import-board", "shot", "extensions", "extension", "cleanup", "invoke"])
    p.add_argument("project", nargs="?", default=".", help="pcbforge 工程目录")
    p.add_argument("--yes", action="store_true", help="真正写入（默认 dry-run）")
    p.add_argument("--file", default="", help="import 的 KiCad 工程 zip")
    p.add_argument("--type", default="KiCad", help="import 的文件类型（默认 KiCad）")
    p.add_argument("--name", default="", help="新工程名/截图文件名")
    p.add_argument("--stub", type=int, default=1,
                   help="每个网络引脚加的短线长度（原理图单位，1=10mil）")
    p.add_argument("--max-components", dest="max_components", type=int, default=0,
                   help="只落前 N 个器件（0=全部）")
    p.add_argument("--launch-eda", dest="launch_eda", action="store_true",
                   help="EDA 未启动时尝试自动启动")
    p.add_argument("--namespace", default="", help="invoke 的扩展 namespace")
    p.add_argument("--api", default="", help="invoke 的扩展 API 名")
    p.add_argument("--args", default="[]", help="invoke 参数 JSON 数组")
    p.add_argument("--schematic", default="", help="draw-pcb 绑定的 JLC 原理图 UUID")
    p.add_argument("--mode", default="both", choices=["schematic", "pcb", "both"],
                   help="workflow 组合模式")
    p.add_argument("--backend", default="", choices=["", "jlc", "kicad", "none"],
                   help="config：默认 EDA 后端（jlc/kicad/none）")
    p.add_argument("--auto-close", dest="auto_close", action="store_true", default=None,
                   help="config：写入类动作结束后自动关闭自己打开的 EDA 标签页")
    p.add_argument("--no-auto-close", dest="auto_close", action="store_false",
                   help="config：不自动关闭")
    p.add_argument("--restore", default="", help="close：关闭后切回的工程 uuid")
    p.add_argument("--from-schematic", action="store_true",
                   help="draw-pcb 的网络以 JLC 原理图导出的网表为准（先原理图再 PCB）")
    p.add_argument("--with-copper", action="store_true",
                   help="draw-pcb 同时画本地走线/过孔（默认不画，铜交给 jlc-auto 原生布线）")
    p.add_argument("--no-layout", action="store_true", help="jlc-auto 跳过自动布局")
    p.add_argument("--no-route", action="store_true", help="jlc-auto 跳过自动布线")
    p.add_argument("--reuse-current", action="store_true",
                   help="schematic 复用当前 JLC 工程，不新建工程")
    p.set_defaults(func=cmd_eda)

    p = sub.add_parser("team", help="多子智能体规划/评审：plan/status/merge")
    p.add_argument("action", nargs="?", default="plan", choices=["plan", "status", "merge"])
    p.add_argument("project", nargs="?", default=".", help="pcbforge 工程目录")
    p.add_argument("--integrated", action="store_true",
                   help="目标是集成 MCU（例如 STC32G LQFP48），用于检查 J2 核心板座是否该删")
    p.set_defaults(func=cmd_team)

    p = sub.add_parser("edit", help="人工微调器件（move/rotate/lock/unlock/list）")
    p.add_argument("action", nargs="?", default="list",
                   choices=["move", "rotate", "lock", "unlock", "list"])
    p.add_argument("project", nargs="?", default=".", help="pcbforge 工程目录")
    p.add_argument("--ref", default="")
    p.add_argument("--x", type=float, default=None)
    p.add_argument("--y", type=float, default=None)
    p.add_argument("--angle", type=float, default=None)
    p.add_argument("--lock", dest="lock", action="store_true", default=None)
    p.add_argument("--keep-routing", dest="keep_routing", action="store_true")
    p.set_defaults(func=cmd_edit)

    # ---- 1.6.0：调研→实现（设计 IR / 模块化两级布局 / 复用 / 指标 / 官方 CLI）----
    p = sub.add_parser("ir", help="设计 IR：export / validate / diff（调研文档 §4.2）")
    p.add_argument("project")
    p.add_argument("sub", nargs="?", default="export",
                   choices=["export", "validate", "diff"])
    p.add_argument("--apply", action="store_true",
                   help="把 modules/intent 回写到 board.json 的 meta.ir（默认只读）")
    p.add_argument("--old", default="", help="diff 的基准 IR 文件")
    p.add_argument("--new", default="", help="diff 的目标 IR 文件（默认 design-ir.json）")
    p.set_defaults(func=_lazy_cmd("ir", "cmd_ir"))

    p = sub.add_parser("modules", help="可解释功能分区（块 + 理由 + 置信度）")
    p.add_argument("project")
    p.add_argument("--max-blocks", dest="max_blocks", type=int, default=24)
    p.add_argument("--min-size", dest="min_size", type=int, default=2)
    p.add_argument("--explain", action="store_true", help="人读报告里逐条给出「为什么在一起」")
    p.add_argument("--apply", action="store_true", help="写回 board.json.modules")
    p.set_defaults(func=_lazy_cmd("modules", "cmd_modules"))

    p = sub.add_parser("floorplan", help="块间 floorplan：块当宏单元摆进板框")
    p.add_argument("project")
    p.add_argument("--iters", type=int, default=8000)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--margin", type=float, default=0.4, help="块间距余量 mm")
    p.add_argument("--record", action="store_true", help="记录每轮目标值（排查用）")
    p.add_argument("--cancel-file", dest="cancel_file", default="",
                   help="出现该文件即按当前状态落位（可中断）")
    p.add_argument("--apply", action="store_true", help="把块坐标写到 board.json 器件")
    p.set_defaults(func=_lazy_cmd("floorplan", "cmd_floorplan"))

    p = sub.add_parser("intra", help="块内布局：常见电路模板优先，SA 兜底")
    p.add_argument("project")
    p.add_argument("--iters", type=int, default=4000)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=_lazy_cmd("intra", "cmd_intra"))

    p = sub.add_parser("reuse", help="布局复用库：list / search / save / apply")
    p.add_argument("project")
    p.add_argument("sub", nargs="?", default="list",
                   choices=["list", "search", "save", "apply"])
    p.add_argument("--block", "-b", default="", help="块 id（save/apply 必填）")
    p.add_argument("--query", "-q", default="", help="search 关键词（角色/器件/网络）")
    p.add_argument("--name", default="", help="复用块的显示名（save 时用）")
    p.add_argument("--min-score", dest="min_score", type=float, default=0.55)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=_lazy_cmd("reuse", "cmd_reuse"))

    p = sub.add_parser("metrics", help="量化指标：HPWL/面积/DRC/布线完成率 + 基线对比")
    p.add_argument("project")
    p.add_argument("--baseline", default="", help="基线 JSON 路径")
    p.add_argument("--save-baseline", dest="save_baseline", action="store_true")
    p.set_defaults(func=_lazy_cmd("metrics", "cmd_metrics"))

    p = sub.add_parser("edacli", help="嘉立创EDA 官方 CLI 通道（lceda-pro / easyeda-pro）")
    # 位置参数顺序无关：既接受 `edacli <proj> doctor`，也接受 `edacli doctor <proj>`
    # （Host 侧工具按「子命令在前」拼参数，手工 CLI 习惯「工程在前」，两边都放行）
    p.add_argument("first", help="工程目录或子命令（顺序随意）")
    p.add_argument("second", nargs="?", default="")
    p.add_argument("--exe", default="", help="指定客户端可执行文件（覆盖自动发现）")
    p.add_argument("--fn", default="", help="invoke 的函数名（默认 run）")
    p.add_argument("--args", dest="json_args", default="{}", help="invoke 的 JSON 参数")
    p.add_argument("--path", default="", help="open 的 .eprj3 工程路径")
    p.add_argument("--headless", action="store_true")
    p.add_argument("--code", default="")
    p.add_argument("--code-file", dest="code_file", default="")
    p.add_argument("--stdin", action="store_true", help="从 stdin 读 JS")
    p.add_argument("--timeout", type=int, default=60000)
    p.add_argument("--file", default="", help="validate 的设计文件")
    p.add_argument("--session", default="")
    p.add_argument("--destroy", action="store_true")
    p.add_argument("--mode", default="api",
                   help="build-pcb 写入方式 api|file；workflow 场景可用 schematic|pcb|both")
    p.add_argument("--io-mode", dest="io_mode", default="api",
                   help="同 --mode 的显式别名（api|file）")
    p.add_argument("--yes", action="store_true",
                   help="真的执行客户端（默认 dry-run，只生成脚本与证据）")
    p.set_defaults(func=cmd_edacli_entry)

    p = sub.add_parser("activity", help="活动热力图数据（面板专用，调试时可直接看）")
    p.add_argument("project")
    p.add_argument("--weeks", type=int, default=26)
    p.add_argument("--save", action="store_true", help="写 checks/activity.json")
    p.set_defaults(func=cmd_activity)

    p = sub.add_parser("report", help="生成报告"); p.add_argument("project")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("demo", help="生成并跑通示例工程"); p.add_argument("dir", nargs="?",
                                                                        default="examples/demo-buck")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("mcp", help="以 MCP stdio 运行"); p.set_defaults(func=cmd_mcp)

    p = sub.add_parser("version", help="版本"); p.set_defaults(func=cmd_version)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    # 延迟加载：按子命令只 import 它需要的重模块（未知命令退回全量，宁可慢也不错）
    cmd = str(getattr(args, "cmd", "") or "")
    _need(*_COMMAND_MODULES.get(cmd, _ALL_MODULES))
    try:
        return int(args.func(args) or 0)
    except Exception as e:  # noqa: BLE001
        # 这个 CLI 是 Host 工具的后端：任何未捕获异常都必须以结构化 JSON + 非零码返回，
        # 否则 Host 侧只能看到一个 traceback 字符串，模型无从修复。traceback 仍打到 stderr。
        import traceback

        traceback.print_exc()
        _out({"ok": False, "error": {"code": "UNCAUGHT", "message": f"{type(e).__name__}: {e}",
                                     "command": cmd}})
        return 1


if __name__ == "__main__":
    sys.exit(main())
