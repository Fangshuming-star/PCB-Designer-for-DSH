"""量化指标：HPWL / 面积 / DRC / 布线完成率（调研文档 §4.7 / 契约 §3.5）。

口径（写进 ``checks/metrics.json`` 的 ``method`` 字段，避免和人工基线吵架）
-----------------------------------------------------------------------
* **HPWL**：优先用**焊盘中心**（``pad-center``）——每个网络取所有焊盘坐标的
  包围盒半周长；缺封装定义（或 board 未装载封装库）时退化为**封装中心**
  （``footprint-center``），并在 ``method`` 里如实标注。只统计器件数 >= 2 的网络。
* **面积**：``area_mm2`` 是板框面积；``component_area_mm2`` 是器件 courtyard 面积之和；
  ``area_util`` = 器件面积 / 板框面积（板框为 0 时给 ``null``，不臆造）。
* **DRC**：读 ``checks/drc.json`` 的 ``counts``；没有就 ``null``（不臆造 0）。
* **布线完成率**：优先 ``checks/route.json`` 的 ``nets_routed/nets_total``；否则从
  ``board.json`` 推导 =「至少有一段走线的多焊盘网络」/「全部多焊盘网络」。
  没有多焊盘网络时为 1.0（无网可布），空板为 ``null``。口径是「布过即算」，
  不是「每个焊盘都连上」；真正的连通性由 DRC 的 connectivity 判。
* ``vias`` / ``track_total_mm``：直接统计 ``board.vias`` 与 ``board.tracks``。

为什么
------
调研 §4.7 要求插件「必须能自证」：HPWL、面积利用率、DRC 违规、布线完成率是
相对人工基线最可比的四个数。这里只做**只读统计**，不修改 board.json。

输出：``<proj>/checks/metrics.json``（契约 §3.5）+ ``<proj>/reports/metrics.md``。
"""
from __future__ import annotations

import argparse
import json
import os
from typing import Any

from . import util
from .model import Board

METRICS_VERSION = "0.1"


def _print_json(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _fail(msg: str) -> int:
    _print_json({"ok": False, "error": msg})
    return 2


# --------------------------------------------------------------------------- #
# 纯函数：网络 → 坐标、HPWL、面积、布线完成率
# --------------------------------------------------------------------------- #
def net_pins(board: Board) -> dict[str, list[tuple[str, str]]]:
    """网络 → [(位号, 焊盘号), ...]；优先 board.json 的 pads，缺封装库也尽量算。"""
    out: dict[str, list[tuple[str, str]]] = {}
    for f in board.footprints:
        pins = {str(k): str(v) for k, v in (f.pads or {}).items() if v}
        if not pins:
            try:
                pins = {str(p.num): str(p.net) for p in f.place_pads()
                        if p.net and p.net != "NO_NET"}
            except KeyError:
                pins = {}
        for num, net in pins.items():
            if not net or net == "NO_NET":
                continue
            out.setdefault(net, []).append((f.ref, num))
    return out


def _pad_coords(board: Board) -> tuple[dict[str, dict[str, tuple[float, float]]], str]:
    """器件焊盘坐标；缺封装定义时整板退化为封装中心（方法名如实标注）。"""
    try:
        coords: dict[str, dict[str, tuple[float, float]]] = {}
        for f in board.footprints:
            coords[f.ref] = {str(p.num): (p.x, p.y) for p in f.place_pads()}
        return (coords, "pad-center")
    except KeyError:
        coords = {}
        for f in board.footprints:
            coords[f.ref] = {str(k): (f.x, f.y) for k in (f.pads or {})}
        return (coords, "footprint-center")


def hpwl(board: Board) -> tuple[float, str]:
    """飞线总长（所有多器件网络的包围盒半周长之和）+ 口径名。"""
    nets = net_pins(board)
    coords, method = _pad_coords(board)
    total = 0.0
    for _net, nodes in nets.items():
        pts: list[tuple[float, float]] = []
        for ref, pin in nodes:
            pt = coords.get(ref, {}).get(str(pin))
            if pt is not None:
                pts.append(pt)
        if len(pts) < 2:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        total += (max(xs) - min(xs)) + (max(ys) - min(ys))
    return (round(total, 3), method)


def area_stats(board: Board) -> dict:
    """板框面积 / 器件 courtyard 面积 / 面积利用率（板框为 0 时 util 为 None）。"""
    bb = board.bbox()
    board_area = round(max(0.0, bb.w) * max(0.0, bb.h), 3)
    comp_area = 0.0
    for f in board.footprints:
        try:
            b = f.courtyard_bbox()
        except KeyError:
            continue
        comp_area += max(0.0, b.w) * max(0.0, b.h)
    comp_area = round(comp_area, 3)
    util_ratio = round(comp_area / board_area, 4) if board_area > 1e-9 else None
    return {"area_mm2": board_area, "component_area_mm2": comp_area,
            "area_util": util_ratio}


def route_stats(board: Board, checks_route: dict | None = None) -> dict:
    """布线完成率：优先 route 报告，否则按「有走线的多焊盘网络比例」推导。"""
    nets = net_pins(board)
    multi = {n: nodes for n, nodes in nets.items()
             if len({ref for ref, _pin in nodes}) >= 2}
    routed_nets = {t.net for t in board.tracks if t.net}
    routed = sorted(n for n in multi if n in routed_nets)
    total = len(multi)
    completion: float | None
    source = "derived-from-board"
    if total <= 0:
        completion = 1.0 if board.footprints else None
    else:
        completion = round(len(routed) / total, 4)
    if isinstance(checks_route, dict):
        nt = checks_route.get("nets_total")
        nr = checks_route.get("nets_routed")
        if isinstance(nt, (int, float)) and isinstance(nr, (int, float)) and nt > 0:
            completion = round(float(nr) / float(nt), 4)
            source = "checks/route.json"
    return {"route_completion": completion, "route_source": source,
            "multi_pin_nets": total, "routed_nets": len(routed)}


def compute_metrics(board: Board) -> dict:
    """纯函数：给定 Board 返回契约 §3.5 的指标字典（不读文件、不写盘）。"""
    hp, method = hpwl(board)
    area = area_stats(board)
    route = route_stats(board)
    return {
        "version": METRICS_VERSION,
        "hpwl": hp,
        "method": method,
        "area_mm2": area["area_mm2"],
        "component_area_mm2": area["component_area_mm2"],
        "area_util": area["area_util"],
        "drc_errors": None,
        "drc_warnings": None,
        "route_completion": route["route_completion"],
        "route_source": route["route_source"],
        "multi_pin_nets": route["multi_pin_nets"],
        "routed_nets": route["routed_nets"],
        "vias": len(board.vias),
        "track_total_mm": round(board.track_length(), 3),
        "components": len(board.footprints),
        "nets": len(net_pins(board)),
    }


# --------------------------------------------------------------------------- #
# 基线对比
# --------------------------------------------------------------------------- #
def _numeric(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def compare_baseline(metrics: dict, baseline: dict) -> dict:
    """当前指标 vs 基线：返回 {ratio, deltas}；基线不可用时 ratio=None。"""
    base = baseline
    if isinstance(base.get("metrics"), dict):
        base = base["metrics"]
    deltas: dict[str, Any] = {}
    ratio = None
    for key in ("hpwl", "component_area_mm2", "area_util", "vias",
                "track_total_mm", "route_completion", "drc_errors",
                "drc_warnings", "components"):
        cur = metrics.get(key)
        old = base.get(key)
        if _numeric(cur) and _numeric(old):
            deltas[key] = round(float(cur) - float(old), 3)
    old_hpwl = base.get("hpwl")
    if _numeric(metrics.get("hpwl")) and _numeric(old_hpwl) and float(old_hpwl) > 1e-9:
        ratio = round(float(metrics["hpwl"]) / float(old_hpwl), 3)
    return {"hpwl_ratio_vs_baseline": ratio, "deltas": deltas}


# --------------------------------------------------------------------------- #
# 报告
# --------------------------------------------------------------------------- #
def metrics_markdown(report: dict) -> str:
    lines = ["# 量化指标报告", ""]
    lines.append(f"- 生成时间：{report.get('generated', '')}")
    lines.append(f"- 板：{report.get('board', '')}")
    lines.append(f"- HPWL 口径：{report.get('method')}（只统计器件数 >= 2 的网络）")
    lines.append("")
    lines.append("| 指标 | 值 |")
    lines.append("|---|---|")
    rows = [
        ("HPWL", report.get("hpwl")),
        ("板面积 mm²", report.get("area_mm2")),
        ("器件面积 mm²", report.get("component_area_mm2")),
        ("面积利用率", report.get("area_util")),
        ("DRC error", report.get("drc_errors")),
        ("DRC warning", report.get("drc_warnings")),
        ("布线完成率", report.get("route_completion")),
        ("布线数据来源", report.get("route_source")),
        ("过孔数", report.get("vias")),
        ("总线长 mm", report.get("track_total_mm")),
        ("器件数", report.get("components")),
        ("网络数", report.get("nets")),
    ]
    for key, val in rows:
        lines.append(f"| {key} | {val} |")
    lines.append("")
    baseline = report.get("baseline") or {}
    lines.append("## 基线对比")
    lines.append("")
    if baseline.get("loaded"):
        lines.append(f"- 基线：{baseline.get('path')}")
        lines.append(f"- HPWL 比值：{report.get('hpwl_ratio_vs_baseline')}"
                     "（<=1.0 表示比基线更短）")
        lines.append("")
        lines.append("| 指标 | 差值（当前-基线） |")
        lines.append("|---|---|")
        for k, v in sorted((report.get("deltas") or {}).items()):
            lines.append(f"| {k} | {v} |")
    else:
        lines.append(f"- 未加载基线（baseline.path={baseline.get('path')}）。"
                     "用 `--save-baseline` 记录当前值。")
    lines.append("")
    lines.append("## 口径说明")
    lines.append("")
    lines.append("DRC 读 `checks/drc.json`，缺失时为 null（不臆造）；布线完成率优先读 "
                 "`checks/route.json`。所有指标只读 board.json，不改任何几何。")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def cmd_metrics(args) -> int:
    """``pcbforge metrics <project> [--baseline PATH] [--save-baseline]``。"""
    root = getattr(args, "project", "") or "."
    baseline_path = str(getattr(args, "baseline", "") or "")
    save_baseline = bool(getattr(args, "save_baseline", False))

    from .project import Project
    from . import footprints
    p = Project(root)
    lib = footprints.builtin()
    lib.load_dir(p.path("footprints"))
    board = p.read_board(lib)
    if board is None:
        return _fail("缺 board.json（先跑 board / place）")

    m = compute_metrics(board)

    # DRC：有报告就用，没有保持 null
    drc = p.read_json("checks/drc.json", None)
    if isinstance(drc, dict) and isinstance(drc.get("counts"), dict):
        counts = drc["counts"]
        m["drc_errors"] = int(counts.get("error", 0) or 0)
        m["drc_warnings"] = int(counts.get("warn", 0) or 0)
        m["drc_source"] = "checks/drc.json"
    else:
        m["drc_source"] = None

    # 布线：checks/route.json 优先于从 board 推导
    route_rep = p.read_json("checks/route.json", None)
    rs = route_stats(board, checks_route=route_rep if isinstance(route_rep, dict) else None)
    m["route_completion"] = rs["route_completion"]
    m["route_source"] = rs["route_source"]
    m["multi_pin_nets"] = rs["multi_pin_nets"]
    m["routed_nets"] = rs["routed_nets"]

    # 基线对比（先比旧基线）
    baseline: dict[str, Any] = {"path": None, "loaded": False}
    if baseline_path:
        read_path = baseline_path
        if not os.path.isabs(read_path) and not os.path.exists(read_path):
            alt = p.path(read_path)          # 相对路径优先按工程目录解析
            if os.path.exists(alt):
                read_path = alt
        data = util.read_json(read_path, None)
        if isinstance(data, dict):
            cmp = compare_baseline(m, data)
            m["hpwl_ratio_vs_baseline"] = cmp["hpwl_ratio_vs_baseline"]
            m["deltas"] = cmp["deltas"]
            baseline["path"] = util.relposix(os.path.abspath(read_path), p.root) \
                if os.path.isabs(read_path) else read_path
            baseline["loaded"] = True
    if "hpwl_ratio_vs_baseline" not in m:
        m["hpwl_ratio_vs_baseline"] = None

    # 保存基线（默认 checks/metrics-baseline.json；给了 --baseline 就写到那里）
    saved_path = None
    if save_baseline:
        target = baseline_path or p.path("checks", "metrics-baseline.json")
        target = os.path.abspath(target) if not os.path.isabs(target) else target
        util.write_json(target, {"version": METRICS_VERSION,
                                 "saved": util.now_iso(), "board": board.name,
                                 "metrics": {k: v for k, v in m.items()
                                             if k not in ("baseline", "generated")}})
        saved_path = util.relposix(target, p.root)
        baseline["path"] = saved_path
        baseline["saved"] = True

    m["baseline"] = baseline
    m["generated"] = util.now_iso()
    m["board"] = board.name
    util.write_json(p.path("checks", "metrics.json"), m)
    util.write_text(p.path("reports", "metrics.md"), metrics_markdown(m))

    out = {"ok": True, "project": p.root,
           "hpwl": m["hpwl"], "method": m["method"],
           "area_util": m["area_util"], "drc_errors": m["drc_errors"],
           "route_completion": m["route_completion"],
           "hpwl_ratio_vs_baseline": m.get("hpwl_ratio_vs_baseline"),
           "baseline": baseline, "saved_baseline": saved_path,
           "checks": util.relposix(p.path("checks", "metrics.json"), p.root),
           "report": util.relposix(p.path("reports", "metrics.md"), p.root)}
    _print_json(out)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pcbforge.metrics", description="量化指标")
    ap.add_argument("project")
    ap.add_argument("--baseline", default="")
    ap.add_argument("--save-baseline", dest="save_baseline", action="store_true")
    return cmd_metrics(ap.parse_args(argv))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
