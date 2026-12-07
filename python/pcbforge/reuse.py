"""布局复用库：子图同构 + 属性过滤（调研文档 §1.4 / 契约 §3.4）。

做什么
------
把「已经摆好、验证过」的功能块存成复用库（``<proj>/reuse/layouts.json``），
以后遇到相同电路直接套用相对布局：

* ``list``：列库里的块（id/名称/角色/器件数/来源）；
* ``search``：拿当前板上的某个功能块当查询，返回候选 + 匹配分 + 逐器件映射；
* ``save``：把当前 ``board.modules`` 里的某块（器件属性 + 拓扑 + 相对坐标）存进库；
* ``apply``：把库块的相对坐标套回目标块（要求成员**一一对应**），冲突则拒绝。

匹配算法（调研 §1.4 的「类似复用」）
------------------------------------
拓扑为主、属性过滤，**不认位号、不认网络名**：

1. 属性过滤：库块每个器件与目标器件按 mpn/footprint/value 归一化后比较，
   库里的空字段是通配符；
2. 拓扑：把器件当节点、共享网络当超边，节点指纹 =「挂在哪些规模的网络上」的多重集，
   配对标签 =「两节点共同所在的网络规模」多重集；剪枝后回溯做子图同构；
3. 打分：拓扑同构 0.5 + 属性强度 0.3 + 覆盖度 0.2；``apply`` 额外要求器件数完全相同。

为什么
------
多通道/重复电路（电源、CAN、USB、运放）重复画是最大浪费之一；但复用必须
「长得一样」才安全，因此这里不认名字只认拓扑与属性，且在 ``apply`` 前检查
锁定位号、越界、与块外器件重叠——**不能因为复用把板子搞坏**。

输出
----
* ``<proj>/reuse/layouts.json``（复用库，契约 §3.4）；
* ``<proj>/checks/reuse.json``（每次动作的机器可读证据）；
* ``<proj>/reports/reuse.md``（人读摘要）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
from typing import Any

from . import util
from .model import Board

REUSE_VERSION = "0.1"


def _print_json(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _fail(msg: str) -> int:
    _print_json({"ok": False, "error": msg})
    return 2


def _prefix(ref: str) -> str:
    m = re.match(r"([A-Za-z]+)", str(ref))
    return m.group(1).upper() if m else ""


def normalize_attr(value: Any) -> str:
    """属性归一：小写、去首尾空白、压掉所有空白（"10 uH" 与 "10uH" 视为同值）。"""
    return re.sub(r"\s+", "", str(value or "").strip().lower())


# --------------------------------------------------------------------------- #
# 纯函数：属性图 / 指纹 / 子图同构
# --------------------------------------------------------------------------- #
def block_graph(board: Board, members: list[str]) -> dict:
    """从 board 的某块成员构造「属性图」：器件属性 + 拓扑（内部网络成员集合）。"""
    refs = sorted({str(r) for r in members if board.fp(str(r)) is not None})
    index = {r: i for i, r in enumerate(refs)}
    comp_nets: dict[str, set[str]] = {}
    net_pins: dict[str, int] = {}
    for ref in refs:
        f = board.fp(ref)
        nets: set[str] = set()
        if f is not None:
            nets = {str(n) for n in (f.pads or {}).values()
                    if n and str(n) not in ("", "NO_NET")}
            if not nets:
                try:
                    nets = {str(p.net) for p in f.place_pads()
                            if p.net and p.net not in ("", "NO_NET")}
                except KeyError:
                    nets = set()
            for n in nets:
                net_pins[n] = net_pins.get(n, 0) + 1
        comp_nets[ref] = nets
    net_members: dict[str, list[str]] = {}
    for ref in refs:
        for net in comp_nets[ref]:
            net_members.setdefault(net, []).append(ref)
    topology: list[list[int]] = []
    for _net, rs in sorted(net_members.items()):
        members_idx = sorted({index[r] for r in rs})
        if len(members_idx) >= 2:
            topology.append(members_idx)
    topology = sorted({tuple(t) for t in topology})
    components = []
    for ref in refs:
        f = board.fp(ref)
        components.append({
            "ref": ref,
            "mpn": str(getattr(f, "mpn", "") or ""),
            "footprint": str(getattr(f, "fp", "") or ""),
            "value": str(getattr(f, "value", "") or ""),
        })
    return {
        "components": components,
        "nets": {n: net_pins[n] for n in sorted(net_pins)},
        "topology": [list(t) for t in topology],
    }


def library_graph(lib_block: dict) -> dict:
    """库块 → 匹配用属性图；兼容缺 ``topology`` 的旧格式（此时返回空拓扑，匹配分 0）。"""
    sig = lib_block.get("signature") or {}
    comps = sig.get("components") or []
    layout = lib_block.get("components") or []
    out_comps = []
    for i, c in enumerate(comps):
        ref = ""
        if i < len(layout):
            ref = str(layout[i].get("ref") or "")
        out_comps.append({
            "ref": ref or f"L{i}",
            "mpn": str(c.get("mpn") or ""),
            "footprint": str(c.get("footprint") or ""),
            "value": str(c.get("value") or ""),
        })
    topo = []
    for net in sig.get("topology") or []:
        try:
            members = sorted({int(x) for x in net})
        except (TypeError, ValueError):
            continue
        if len(members) >= 2 and all(0 <= i < len(out_comps) for i in members):
            topo.append(members)
    return {"components": out_comps, "topology": sorted({tuple(t) for t in topo})}


def _node_fingerprint(topology: list, idx: int) -> tuple:
    return tuple(sorted(len(net) for net in topology if idx in net))


def _pair_labels(topology: list) -> dict[tuple[int, int], tuple]:
    labels: dict[tuple[int, int], list[int]] = {}
    for net in topology:
        members = sorted(net)
        size = len(members)
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                labels.setdefault((members[i], members[j]), []).append(size)
    return {k: tuple(sorted(v)) for k, v in labels.items()}


def attr_compatible(lib_comp: dict, target_comp: dict) -> bool:
    """属性过滤：库里有值的字段必须与目标一致；空字段是通配符。"""
    for field in ("mpn", "footprint", "value"):
        lv = normalize_attr(lib_comp.get(field))
        if not lv:
            continue
        if lv != normalize_attr(target_comp.get(field)):
            return False
    return True


def match_graphs(lib: dict, target: dict, max_steps: int = 200000,
                 attr_filter: bool = True) -> dict[int, int] | None:
    """子图同构：返回 库器件下标 → 目标器件下标 的映射；无解返回 None。

    ``attr_filter=True`` 时先做属性过滤（快）；``False`` 时只按拓扑匹配，
    用于把「拓扑一样但封装/值不同」的近似块也找出来，交给调用方列冲突说明。

    规模是「块内器件数」（契约要求 ≤30），回溯 + 指纹/属性剪枝足够；``max_steps``
    防止异常输入把 CPU 打满，超限按无解处理（宁可不用复用，也不卡死）。
    """
    lc = lib.get("components") or []
    tc = target.get("components") or []
    ltopo = list(lib.get("topology") or [])
    ttopo = list(target.get("topology") or [])
    if not lc or not tc or len(lc) > len(tc):
        return None
    lf = [_node_fingerprint(ltopo, i) for i in range(len(lc))]
    tf = [_node_fingerprint(ttopo, j) for j in range(len(tc))]
    llab = _pair_labels(ltopo)
    tlab = _pair_labels(ttopo)
    tgt_net_sets = {frozenset(n) for n in ttopo}
    cand: list[list[int]] = []
    for i in range(len(lc)):
        row = [j for j in range(len(tc))
               if lf[i] == tf[j] and (not attr_filter or attr_compatible(lc[i], tc[j]))]
        if not row:
            return None
        cand.append(row)
    degrees = [sum(len(net) for net in ltopo if i in net) for i in range(len(lc))]
    order = sorted(range(len(lc)), key=lambda i: (len(cand[i]), -degrees[i], i))
    mapping: dict[int, int] = {}
    used: set[int] = set()
    steps = [0]

    def consistent(u: int, j: int) -> bool:
        for v, w in mapping.items():
            a = (u, v) if u < v else (v, u)
            b = (j, w) if j < w else (w, j)
            if llab.get(a, ()) != tlab.get(b, ()):
                return False
        return True

    def backtrack(k: int) -> bool:
        steps[0] += 1
        if steps[0] > max_steps:
            return False
        if k == len(order):
            for net in ltopo:
                image = frozenset(mapping[x] for x in net)
                if image not in tgt_net_sets:
                    return False
            return True
        u = order[k]
        for j in cand[u]:
            if j in used:
                continue
            if not consistent(u, j):
                continue
            mapping[u] = j
            used.add(j)
            if backtrack(k + 1):
                return True
            del mapping[u]
            used.discard(j)
        return False

    return dict(mapping) if backtrack(0) else None


def score_match(lib: dict, target: dict, mapping: dict[int, int]) -> tuple[float, float, float]:
    """返回 (总分, 属性强度, 覆盖度)；一一对应且属性齐全时总分 1.0。"""
    if not mapping:
        return (0.0, 0.0, 0.0)
    strengths = []
    for i in mapping:
        comp = lib["components"][i]
        has_attr = any(normalize_attr(comp.get(f)) for f in ("mpn", "footprint", "value"))
        strengths.append(1.0 if has_attr else 0.5)
    attr = sum(strengths) / len(strengths)
    denom = max(1, max(len(lib["components"]), len(target["components"])))
    coverage = len(mapping) / denom
    score = round(0.5 + 0.3 * attr + 0.2 * min(1.0, coverage), 3)
    return (score, round(attr, 3), round(coverage, 3))


def describe_mapping(lib: dict, target: dict, mapping: dict[int, int]) -> list[dict]:
    out = []
    for i in sorted(mapping):
        out.append({"lib_ref": lib["components"][i]["ref"],
                    "target_ref": target["components"][mapping[i]]["ref"]})
    return out


def _attr_similarity(lib: dict, target: dict, mapping: dict[int, int]
                     ) -> tuple[float, list[dict]]:
    """映射后的属性相似度 + 逐条冲突说明（封装/值/型号不符）。"""
    if not mapping:
        return (0.0, [])
    sims: list[float] = []
    conflicts: list[dict] = []
    for i in sorted(mapping):
        lc = lib["components"][i]
        tc = target["components"][mapping[i]]
        fields = 0
        hits = 0
        bad: dict[str, dict] = {}
        for f in ("mpn", "footprint", "value"):
            lv = normalize_attr(lc.get(f))
            if not lv:
                continue                  # 库里空字段 = 通配符
            fields += 1
            tv = normalize_attr(tc.get(f))
            if lv == tv:
                hits += 1
            else:
                bad[f] = {"lib": lc.get(f, ""), "target": tc.get(f, "")}
        sims.append(0.5 if fields == 0 else hits / fields)
        if bad:
            conflicts.append({"kind": "attr_mismatch", "lib_ref": lc["ref"],
                              "target_ref": tc["ref"], "fields": bad})
    return (round(sum(sims) / len(sims), 3), conflicts)


def evaluate_library_block(lib_block: dict, target: dict) -> dict | None:
    """库块 vs 目标块：拓扑匹配 + 属性相似度 + 冲突清单。

    先用属性过滤做严格匹配；严格匹配无解时退化为纯拓扑匹配，
    这样 ``search`` 能把「拓扑一样但封装/值不同」的近似块也列出来（带冲突说明）。
    返回 ``None`` 表示连拓扑都对不上（或旧格式缺拓扑），不能复用。
    """
    lib = library_graph(lib_block)
    if not lib["topology"] and len(lib["components"]) > 1:
        return None                       # 旧格式没有拓扑：不敢复用
    strict = True
    mapping = match_graphs(lib, target, attr_filter=True)
    if mapping is None:
        strict = False
        mapping = match_graphs(lib, target, attr_filter=False)
    if mapping is None:
        return None
    attr, attr_conflicts = _attr_similarity(lib, target, mapping)
    coverage = len(mapping) / max(1, max(len(lib["components"]),
                                         len(target["components"])))
    score = round(0.5 + 0.3 * attr + 0.2 * min(1.0, coverage), 3)
    conflicts = list(attr_conflicts)
    n_lib = len(lib["components"])
    n_tgt = len(target["components"])
    if n_lib != n_tgt:
        conflicts.append({"kind": "member_count_mismatch",
                          "library": n_lib, "target": n_tgt,
                          "message": "复用块与目标块器件数不一致"})
    nets_lib = len((lib_block.get("signature") or {}).get("nets") or {})
    nets_tgt = len(target.get("nets") or {})
    if nets_lib and nets_lib != nets_tgt:
        conflicts.append({"kind": "net_count_mismatch",
                          "library": nets_lib, "target": nets_tgt,
                          "message": "复用块与目标块的网络数不一致"})
    exact = (n_lib == n_tgt == len(mapping) and not conflicts)
    reasons = [
        f"拓扑同构：{len(lib['topology'])} 条内部网络全部映射到目标块",
        f"属性相似度 {attr}：{len(mapping)} 个器件按 mpn/封装/值比较（空字段为通配）",
        f"匹配分 {score}（覆盖度 {round(coverage, 3)}）",
        "位号与网络名不参与匹配，因此可跨图纸/跨工程复用",
    ]
    if not strict:
        reasons.append("严格属性过滤未通过：这是拓扑近似匹配，冲突项见 conflicts")
    if conflicts:
        reasons.append(f"发现 {len(conflicts)} 条冲突，apply 会拒绝写盘")
    return {"match_score": score, "score": score, "attr_strength": attr,
            "coverage": round(coverage, 3), "exact": exact, "mapping": mapping,
            "pairs": describe_mapping(lib, target, mapping),
            "conflicts": conflicts, "reasons": reasons}


def match_library_block(lib_block: dict, target: dict,
                        min_score: float = 0.0) -> dict | None:
    """``evaluate_library_block`` 的过滤版：不达标或拓扑无解返回 None（兼容旧调用）。"""
    evaluated = evaluate_library_block(lib_block, target)
    if evaluated is None:
        return None
    if evaluated["match_score"] + 1e-9 < float(min_score):
        return None
    return evaluated


# --------------------------------------------------------------------------- #
# 库文件 / 工程读取（IO 层）
# --------------------------------------------------------------------------- #
def library_path(project) -> str:
    return project.path("reuse", "layouts.json")


def load_library(project) -> dict:
    path = library_path(project)
    data = util.read_json(path, None)
    if not isinstance(data, dict) or not isinstance(data.get("blocks"), list):
        return {"version": REUSE_VERSION, "blocks": []}
    data.setdefault("version", REUSE_VERSION)
    return data


def save_library(project, data: dict) -> None:
    data["version"] = REUSE_VERSION
    util.write_json(library_path(project), data)


def _module_blocks(project, board) -> list[dict]:
    blocks = list(board.modules or [])
    if not blocks:
        mod = project.read_json("modules.json", None) or \
            project.read_json("checks/modules.json", None)
        if isinstance(mod, dict):
            blocks = list(mod.get("blocks") or [])
    return blocks


def _find_block(blocks: list[dict], block_id: str) -> dict | None:
    for b in blocks:
        if str(b.get("id")) == str(block_id):
            return b
    return None


def _lib_text(lib_block: dict) -> str:
    """检索用文本：id/名称/角色/器件属性/网络名。"""
    parts = [str(lib_block.get("id", "")), str(lib_block.get("name", "")),
             str(lib_block.get("role", ""))]
    sig = lib_block.get("signature") or {}
    for c in sig.get("components") or []:
        parts.extend(str(c.get(k, "")) for k in ("mpn", "footprint", "value"))
    parts.extend(str(n) for n in (sig.get("nets") or {}).keys())
    return " ".join(parts).lower()


def _lib_layout(lib_block: dict) -> list[dict]:
    return [dict(c) for c in (lib_block.get("components") or [])]


def _block_origin(board, members: list[str]) -> tuple[float, float]:
    """块左下角：成员 courtyard 包围盒的最小角（没有封装库时退回器件坐标）。"""
    xs: list[float] = []
    ys: list[float] = []
    for ref in members:
        f = board.fp(ref)
        if f is None:
            continue
        try:
            b = f.courtyard_bbox()
            xs.append(b.x0)
            ys.append(b.y0)
        except KeyError:
            xs.append(f.x)
            ys.append(f.y)
    return (min(xs), min(ys)) if xs else (0.0, 0.0)


def _floorplan_origin(project, block_id: str) -> tuple[float, float] | None:
    rep = project.read_json("checks/floorplan.json", None)
    if not isinstance(rep, dict):
        return None
    for rec in rep.get("blocks") or []:
        if str(rec.get("id")) == str(block_id):
            return (float(rec.get("x", 0.0)), float(rec.get("y", 0.0)))
    return None


def _component_outside(board) -> list[dict]:
    from . import geom
    outline = list(board.outline or [])
    if len(outline) < 3:
        return []
    poly = geom.Poly(tuple(outline))
    out = []
    for f in sorted(board.footprints, key=lambda f: f.ref):
        try:
            b = f.courtyard_bbox()
        except KeyError:
            continue
        corners = [(b.x0, b.y0), (b.x1, b.y0), (b.x1, b.y1), (b.x0, b.y1)]
        if not all(poly.contains_point(c) for c in corners):
            out.append({"kind": "out_of_board", "ref": f.ref})
    return out


def _overlap_conflicts(board, members: list[str]) -> list[dict]:
    """套用后：块内两两是否重叠，以及是否压到块外器件的 courtyard。"""
    inside = set(members)
    out: list[dict] = []
    boxes: dict[str, Any] = {}
    for f in board.footprints:
        try:
            boxes[f.ref] = f.courtyard_bbox()
        except KeyError:
            continue
    refs = sorted(inside & set(boxes))
    for i in range(len(refs)):
        for j in range(i + 1, len(refs)):
            if boxes[refs[i]].intersects(boxes[refs[j]], 0.02):
                out.append({"kind": "overlap", "ref": refs[i], "with": refs[j]})
    for ref in refs:
        for other, ob in boxes.items():
            if other in inside:
                continue
            if boxes[ref].intersects(ob, 0.02):
                out.append({"kind": "overlap_outside_block", "ref": ref, "with": other})
    return out


def _write_evidence(project, payload: dict) -> None:
    payload.setdefault("version", REUSE_VERSION)
    payload["generated"] = util.now_iso()
    util.write_json(project.path("checks", "reuse.json"), payload)


def _write_report(project, payload: dict) -> None:
    lines = [f"# 布局复用报告（{payload.get('action', '')}）", ""]
    lines.append(f"- 生成时间：{payload.get('generated', '')}")
    lines.append(f"- 复用库：{payload.get('library', 'reuse/layouts.json')}")
    lines.append(f"- 库中块数：{payload.get('library_count', 0)}")
    lines.append("")
    if payload.get("blocks"):
        lines.append("| id | 名称 | 角色 | 器件数 | 来源 |")
        lines.append("|---|---|---|---|---|")
        for b in payload["blocks"]:
            lines.append(f"| {b.get('id')} | {b.get('name')} | {b.get('role')} | "
                         f"{b.get('components')} | {b.get('source', '')} |")
        lines.append("")
    if payload.get("candidates"):
        lines.append("## 候选（匹配分从高到低）")
        lines.append("")
        for c in payload["candidates"]:
            lines.append(f"- **{c['id']}** vs 块 {c.get('target_block')}："
                         f"score={c['score']}，一一对应={c.get('exact')}")
            for r in c.get("reasons") or []:
                lines.append(f"  - {r}")
        lines.append("")
    if payload.get("conflicts"):
        lines.append("## 冲突（拒绝写入）")
        lines.append("")
        for c in payload["conflicts"]:
            lines.append(f"- {c}")
        lines.append("")
    if payload.get("applied"):
        lines.append("✅ 已把复用块坐标写入 `board.json`（旧走线已清空，需重新布线）。")
    elif payload.get("action") == "apply":
        lines.append("ℹ️ 未写盘：预览模式或存在冲突；确认后加 `--apply` 重跑。")
    util.write_text(project.path("reports", "reuse.md"), "\n".join(lines) + "\n")


def _library_summary(block: dict) -> dict:
    sig = block.get("signature") or {}
    meta = block.get("meta") or {}
    return {"id": str(block.get("id", "")), "name": str(block.get("name", "")),
            "role": str(block.get("role", "")),
            "components": len(sig.get("components") or []),
            "source": str(meta.get("source", "")),
            "created": str(meta.get("created", ""))}


# --------------------------------------------------------------------------- #
# 四个子命令
# --------------------------------------------------------------------------- #
def cmd_list(project, board, lib: dict, args) -> int:
    query = str(getattr(args, "query", "") or "").strip().lower()
    blocks = [b for b in lib["blocks"]
              if not query or query in _lib_text(b)]
    payload = {"ok": True, "action": "list",
               "library": util.relposix(library_path(project), project.root),
               "library_count": len(lib["blocks"]),
               "count": len(blocks),
               "blocks": [_library_summary(b) for b in blocks]}
    _write_evidence(project, payload)
    _write_report(project, payload)
    _print_json(payload)
    return 0


def cmd_search(project, board, lib: dict, args) -> int:
    block_id = str(getattr(args, "block", "") or "")
    min_score = float(getattr(args, "min_score", 0.55) or 0.55)
    query = str(getattr(args, "query", "") or "").strip().lower()
    blocks = _module_blocks(project, board)
    if not blocks:
        return _fail("缺功能分区（先跑 pcbforge modules --apply 或生成 modules.json）")
    if block_id:
        block = _find_block(blocks, block_id)
        if block is None:
            return _fail(f"板上的块 {block_id} 不存在")
    else:
        block = sorted(blocks, key=lambda b: (-len(b.get("members") or []),
                                              str(b.get("id"))))[0]
    members = [str(r) for r in (block.get("members") or [])]
    target = block_graph(board, members)
    candidates = []
    for lb in lib["blocks"]:
        if query and query not in _lib_text(lb):
            continue
        matched = match_library_block(lb, target, min_score=min_score)
        if matched is None:
            continue
        candidates.append({
            "id": str(lb.get("id", "")), "name": str(lb.get("name", "")),
            "role": str(lb.get("role", "")),
            "target_block": str(block.get("id")),
            "match_score": matched["match_score"], "score": matched["match_score"],
            "exact": matched["exact"], "mapping": matched["pairs"],
            "conflicts": matched["conflicts"],
            "reasons": matched["reasons"],
        })
    candidates.sort(key=lambda c: (-c["score"], c["id"]))
    payload = {"ok": True, "action": "search",
               "library": util.relposix(library_path(project), project.root),
               "library_count": len(lib["blocks"]),
               "target_block": str(block.get("id")),
               "target_components": len(target["components"]),
               "min_score": min_score,
               "count": len(candidates), "candidates": candidates}
    _write_evidence(project, payload)
    _write_report(project, payload)
    _print_json(payload)
    return 0


def cmd_save(project, board, lib: dict, args) -> int:
    block_id = str(getattr(args, "block", "") or "")
    if not block_id:
        return _fail("save 需要 --block <块 id>（来自 board.modules）")
    blocks = _module_blocks(project, board)
    block = _find_block(blocks, block_id)
    if block is None:
        return _fail(f"板上的块 {block_id} 不存在")
    members = [str(r) for r in (block.get("members") or [])
               if board.fp(str(r)) is not None]
    if len(members) < 2:
        return _fail(f"块 {block_id} 成员不足 2 个，不需要复用")
    graph = block_graph(board, members)
    origin_x, origin_y = _block_origin(board, members)
    layout = []
    for ref in sorted(members):
        f = board.fp(ref)
        if f is None:
            continue
        layout.append({"ref": ref,
                       "dx": round(f.x - origin_x, 3),
                       "dy": round(f.y - origin_y, 3),
                       "rot": round(f.angle % 360.0, 1)})
    name = str(getattr(args, "name", "") or "") or str(block.get("name") or block_id)
    new_id = util.slug(name) if getattr(args, "name", "") else block_id
    record = {
        "id": new_id,
        "name": name,
        "role": str(block.get("role") or "misc"),
        "signature": {
            "components": [{"mpn": c["mpn"], "footprint": c["footprint"],
                            "value": c["value"]} for c in graph["components"]],
            "nets": graph["nets"],
            "topology": graph["topology"],
        },
        "components": layout,
        "meta": {"source": "auto", "project": project.name,
                 "created": util.now_iso(), "block": block_id},
    }
    replaced = False
    for i, old in enumerate(lib["blocks"]):
        if str(old.get("id")) == new_id:
            lib["blocks"][i] = record
            replaced = True
            break
    if not replaced:
        lib["blocks"].append(record)
    save_library(project, lib)
    project.journal("reuse-save", {"id": new_id, "block": block_id,
                                   "components": len(layout)})
    payload = {"ok": True, "action": "save",
               "library": util.relposix(library_path(project), project.root),
               "library_count": len(lib["blocks"]),
               "saved": _library_summary(record), "replaced": replaced}
    _write_evidence(project, payload)
    _write_report(project, payload)
    _print_json(payload)
    return 0


def cmd_apply(project, board, lib: dict, args) -> int:
    block_id = str(getattr(args, "block", "") or "")
    name = str(getattr(args, "name", "") or "")
    min_score = float(getattr(args, "min_score", 0.55) or 0.55)
    do_apply = bool(getattr(args, "apply", False))
    blocks = _module_blocks(project, board)
    if not blocks:
        return _fail("缺功能分区（先跑 pcbforge modules --apply 或生成 modules.json）")
    if block_id:
        block = _find_block(blocks, block_id)
        if block is None:
            return _fail(f"板上的块 {block_id} 不存在")
    else:
        block = sorted(blocks, key=lambda b: (-len(b.get("members") or []),
                                              str(b.get("id"))))[0]
    block_id = str(block.get("id"))
    members = [str(r) for r in (block.get("members") or [])]
    target = block_graph(board, members)

    chosen = None
    evaluated = None
    if name:
        for lb in lib["blocks"]:
            if str(lb.get("id", "")).lower() == name.lower() or \
                    str(lb.get("name", "")).lower() == name.lower():
                chosen = lb
                break
        if chosen is None:
            return _fail(f"复用库里没有块 {name}")
        evaluated = evaluate_library_block(chosen, target)
    else:
        best = None
        for lb in lib["blocks"]:
            ev = evaluate_library_block(lb, target)
            if ev is None:
                continue
            if ev["match_score"] + 1e-9 < min_score or ev["conflicts"] or not ev["exact"]:
                continue
            key = (ev["match_score"], str(lb.get("id", "")))
            if best is None or key > best[0]:
                best = (key, lb, ev)
        if best is None:
            candidates = []
            for b in lib["blocks"][:10]:
                ev = evaluate_library_block(b, target) or {}
                candidates.append({"id": str(b.get("id", "")),
                                   "match_score": ev.get("match_score", 0.0),
                                   "conflicts": ev.get("conflicts", [])})
            payload = {"ok": False, "action": "apply",
                       "error": (f"没有匹配分 >= {min_score}、无冲突且器件数一致的"
                                 f"复用块"),
                       "target_block": block_id, "candidates": candidates}
            _write_evidence(project, payload)
            _print_json(payload)
            return 1
        chosen, evaluated = best[1], best[2]

    if evaluated is None:
        payload = {"ok": False, "action": "apply", "target_block": block_id,
                   "library_block": str(chosen.get("id", "")) if chosen else "",
                   "error": "拓扑不匹配（子图同构无解），无法复用"}
        _write_evidence(project, payload)
        _write_report(project, payload)
        _print_json(payload)
        return 1
    if evaluated["match_score"] + 1e-9 < min_score:
        payload = {"ok": False, "action": "apply", "target_block": block_id,
                   "library_block": str(chosen.get("id", "")),
                   "match_score": evaluated["match_score"], "min_score": min_score,
                   "error": "匹配分低于 --min-score，拒绝套用"}
        _write_evidence(project, payload)
        _write_report(project, payload)
        _print_json(payload)
        return 1
    if evaluated["conflicts"] or not evaluated["exact"]:
        payload = {"ok": False, "action": "apply", "target_block": block_id,
                   "library_block": str(chosen.get("id", "")),
                   "match_score": evaluated["match_score"],
                   "conflicts": evaluated["conflicts"],
                   "mapping": evaluated["pairs"],
                   "error": "成员/封装/值/网络数不一致，拒绝套用（见 conflicts）"}
        _write_evidence(project, payload)
        _write_report(project, payload)
        _print_json(payload)
        return 1
    matched = evaluated

    lib_graph = library_graph(chosen)
    origin = _floorplan_origin(project, block_id) or _block_origin(board, members)
    layout = _lib_layout(chosen)
    proposed: dict[str, tuple[float, float, float]] = {}
    for i, entry in enumerate(layout):
        if i not in matched["mapping"]:
            continue
        target_ref = target["components"][matched["mapping"][i]]["ref"]
        proposed[target_ref] = (
            round(origin[0] + float(entry.get("dx", 0.0)), 4),
            round(origin[1] + float(entry.get("dy", 0.0)), 4),
            round(float(entry.get("rot", 0.0)) % 360.0, 4))

    snapshot = {f.ref: (f.x, f.y, f.angle) for f in board.footprints}
    conflicts: list[dict] = []
    for ref in sorted(proposed):
        f = board.fp(ref)
        if f is not None and f.locked:
            conflicts.append({"kind": "locked", "ref": ref})
    for ref, (x, y, angle) in proposed.items():
        f = board.fp(ref)
        if f is not None:
            f.x, f.y, f.angle = x, y, angle
    conflicts.extend(_component_outside(board))
    conflicts.extend(_overlap_conflicts(board, list(proposed)))
    applied = False
    if do_apply and not conflicts:
        cleared = len(board.tracks) + len(board.vias)
        board.tracks.clear()
        board.vias.clear()
        for z in board.zones:
            z.filled = []
        if not board.modules:
            board.modules = [dict(b) for b in blocks]
        project.save_board(board)
        project.journal("reuse-apply", {"library_block": str(chosen.get("id", "")),
                                        "target_block": block_id,
                                        "score": matched["score"],
                                        "cleared_routing": cleared})
        applied = True
    else:
        for ref, (x, y, angle) in snapshot.items():
            f = board.fp(ref)
            if f is not None:
                f.x, f.y, f.angle = x, y, angle

    payload = {"ok": not conflicts, "action": "apply",
               "library": util.relposix(library_path(project), project.root),
               "library_block": str(chosen.get("id", "")),
               "target_block": block_id,
               "match_score": evaluated["match_score"],
               "score": evaluated["match_score"], "exact": True,
               "mapping": matched["pairs"],
               "origin": [round(origin[0], 4), round(origin[1], 4)],
               "conflicts": conflicts, "applied": applied,
               "hint": "" if applied else (
                   "存在冲突，未写盘（先修冲突再重跑）" if conflicts else
                   "预览：确认无误后加 --apply 写入 board.json")}
    _write_evidence(project, payload)
    _write_report(project, payload)
    _print_json(payload)
    return 0 if not conflicts else 1


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def cmd_reuse(args) -> int:
    """``pcbforge reuse <project> <list|search|save|apply> [--block B]
    [--query Q] [--name N] [--min-score S] [--apply]``。"""
    root = getattr(args, "project", "") or "."
    sub = str(getattr(args, "sub", None) or "list")
    from .project import Project
    from . import footprints
    p = Project(root)
    lib = load_library(p)
    if sub == "list":
        return cmd_list(p, None, lib, args)
    # 需要封装库：复用/套用要在 courtyard 几何上做冲突检查
    flib = footprints.builtin()
    flib.load_dir(p.path("footprints"))
    board = p.read_board(flib)
    if board is None:
        return _fail("缺 board.json（先跑 board / place）")
    if sub == "search":
        return cmd_search(p, board, lib, args)
    if sub == "save":
        return cmd_save(p, board, lib, args)
    if sub == "apply":
        return cmd_apply(p, board, lib, args)
    return _fail(f"未知 reuse 子命令：{sub}（支持 list/search/save/apply）")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pcbforge.reuse", description="布局复用库")
    ap.add_argument("project")
    ap.add_argument("sub", nargs="?", default="list",
                    choices=["list", "search", "save", "apply"])
    ap.add_argument("--block", "-b", default="")
    ap.add_argument("--query", "-q", default="")
    ap.add_argument("--name", default="")
    ap.add_argument("--min-score", dest="min_score", type=float, default=0.55)
    ap.add_argument("--apply", action="store_true")
    return cmd_reuse(ap.parse_args(argv))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
