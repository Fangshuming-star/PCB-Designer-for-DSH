"""规划图：把 P0–P9 与当前门控状态画成 Mermaid 源码 + 自带 SVG。

用途有两个：
- 命令行/文档里直接贴 Mermaid；
- 插件 UI 里显示「AI 现在走到哪一步、哪一步没过」，不依赖前端渲染库。

SVG 是自己写的（不引 mermaid/graphviz 依赖），保证离线可用。
"""
from __future__ import annotations

from . import util
from .geom import BBox

PHASE_TITLES = {
    "P0": "需求与规则",
    "P1": "功能分块",
    "P2": "器件选型",
    "P3": "数据手册",
    "P4": "原理图/网表",
    "P5": "封装核对",
    "P6": "布局",
    "P7": "布线",
    "P8": "检查/评审",
    "P9": "冻结出图",
}

# 颜色与前端约定的语义一致：绿=过，红=失败，橙=被阻塞，灰=未跑
COLORS = {
    "pass": ("#1f7a4d", "#d9f2e3"),
    "fail": ("#a4262c", "#fbe0e0"),
    "blocked": ("#8a5a00", "#fff0d1"),
    "stale": ("#6b5b00", "#fdf3c9"),
    "pending": ("#555555", "#ececec"),
    "running": ("#1b5e9e", "#dbeafe"),
}


def _status_of(gate: dict | None) -> str:
    if not gate:
        return "pending"
    st = gate.get("status") or ("pass" if gate.get("ok") else "fail")
    return st if st in COLORS else "pending"


def plan_graph(project) -> dict:
    """返回 {nodes, mermaid, svg, summary}。project 是 pcbforge.project.Project。"""
    gates = (project.meta.get("gates") or {})
    nodes = []
    for i, ph in enumerate(["P0", "P1", "P2", "P3", "P4", "P5", "P6", "P7", "P8", "P9"]):
        g = gates.get(ph) or {}
        st = _status_of(g) if g else "pending"
        msg = ""
        checks = g.get("checks") or []
        bad = [c for c in checks if not c.get("ok")]
        if bad:
            msg = bad[0].get("msg") or ""
        elif g.get("msg"):
            msg = g["msg"]
        nodes.append({"id": ph, "title": PHASE_TITLES[ph], "status": st, "msg": msg[:60]})

    # Mermaid：线性主链 + 未过节点标红
    lines = ["flowchart LR"]
    for n in nodes:
        label = f"{n['id']} {n['title']}"
        if n["status"] not in ("pass", "pending"):
            label += f"（{n['status']}）"
        lines.append(f'    {n["id"]}["{label}"]')
    for a, b in zip(nodes, nodes[1:]):
        lines.append(f"    {a['id']} --> {b['id']}")
    lines.append("    classDef pass fill:#d9f2e3,stroke:#1f7a4d,color:#0b3d23")
    lines.append("    classDef fail fill:#fbe0e0,stroke:#a4262c,color:#5c1216")
    lines.append("    classDef blocked fill:#fff0d1,stroke:#8a5a00,color:#4a3000")
    lines.append("    classDef pending fill:#ececec,stroke:#888888,color:#333333")
    for st in ("pass", "fail", "blocked", "stale"):
        ids = [n["id"] for n in nodes if n["status"] == st or (st == "fail" and n["status"] == "stale")]
        if ids:
            cls = "blocked" if st == "stale" else st
            lines.append(f"    class {','.join(ids)} {cls}")
    mermaid = "\n".join(lines)

    svg = _svg(nodes, project)
    summary = {
        "done": sum(1 for n in nodes if n["status"] == "pass"),
        "total": len(nodes),
        "failed": [n["id"] for n in nodes if n["status"] == "fail"],
        "blocked": [n["id"] for n in nodes if n["status"] == "blocked"],
        "pending": [n["id"] for n in nodes if n["status"] == "pending"],
    }
    return {"nodes": nodes, "mermaid": mermaid, "svg": svg, "summary": summary}


def _esc(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;"))


def _svg(nodes: list[dict], project) -> str:
    box_w, box_h, gap, pad = 96, 46, 26, 16
    width = pad * 2 + len(nodes) * box_w + (len(nodes) - 1) * gap
    height = 150
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="ui-sans-serif,Segoe UI,sans-serif">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
    ]
    # 标题
    name = getattr(project, "name", "") or ""
    parts.append(f'<text x="{pad}" y="22" font-size="13" fill="#333">{_esc(name)} · 阶段进度</text>')
    y = 40
    for i, n in enumerate(nodes):
        x = pad + i * (box_w + gap)
        stroke, fill = COLORS.get(n["status"], COLORS["pending"])
        parts.append(f'<rect x="{x}" y="{y}" width="{box_w}" height="{box_h}" rx="7" '
                     f'fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>')
        parts.append(f'<text x="{x + box_w/2}" y="{y + 19}" text-anchor="middle" font-size="12" '
                     f'fill="{stroke}" font-weight="600">{n["id"]}</text>')
        parts.append(f'<text x="{x + box_w/2}" y="{y + 35}" text-anchor="middle" font-size="10" '
                     f'fill="#333">{_esc(n["title"])}</text>')
        if i < len(nodes) - 1:
            ax = x + box_w + 4
            parts.append(f'<path d="M{ax},{y + box_h/2} h{gap - 8}" stroke="#888" stroke-width="1.4"/>')
            parts.append(f'<path d="M{ax + gap - 8},{y + box_h/2} l-5,-3 v6 z" fill="#888"/>')
    # 图例
    lx = pad
    ly = 118
    for st, label in (("pass", "通过"), ("fail", "失败"), ("blocked", "阻塞"), ("pending", "未跑")):
        stroke, fill = COLORS[st]
        parts.append(f'<rect x="{lx}" y="{ly}" width="12" height="10" rx="2" fill="{fill}" stroke="{stroke}"/>')
        parts.append(f'<text x="{lx + 17}" y="{ly + 9}" font-size="10" fill="#444">{label}</text>')
        lx += 64
    parts.append("</svg>")
    return "\n".join(parts)


def write_graph(project) -> dict:
    """生成并落盘 reports/plan-graph.{svg,mmd}，返回结果。"""
    g = plan_graph(project)
    svg_path = project.path("reports", "plan-graph.svg")
    mmd_path = project.path("reports", "plan-graph.mmd")
    util.write_text(svg_path, g["svg"])
    util.write_text(mmd_path, g["mermaid"] + "\n")
    g["svg_path"] = svg_path
    g["mermaid_path"] = mmd_path
    return g


# --------------------------------------------------------------------------- #
# 面板图形化（全部自绘 SVG，离线、无前端图表库）
#
# 手法参照《代码式绘图与可视化工具全维度图文解说手册》：
# * 「结构关系用节点-连线，不要用表格文字」→ 网络拓扑 / 器件-网络关系矩阵；
# * 「空间分布用热力图，颜色编码密度」→ DRC 热力分布；
# * 「多维指标用雷达图，先定轴再归一化」→ 策略六轴雷达；
# * 「排序用条形图，长度即数值」→ 网络优先级条形图；
# * 所有图共用一套坐标映射与配色，避免同一张板在多个视图里对不上。
# --------------------------------------------------------------------------- #
CAT_COLORS = {
    "diffpair": "#7b3fa0",
    "clock": "#1b5e9e",
    "power": "#a4262c",
    "high_current": "#c46a00",
    "analog": "#1f7a4d",
    "gpio": "#666666",
}
SEV_COLORS = {"error": "#d33b3b", "warn": "#e0a020", "info": "#4a90d9"}


def _category_of(net: str, rules) -> str:
    try:
        from . import policy as policy_mod
        cats = policy_mod.net_categories(net, rules)
        # 用默认顺序选主类别，仅用于配色；真实队列以 checks/policy.json 为准
        return policy_mod.primary_category(cats, policy_mod.NET_ORDER)
    except Exception:  # noqa: BLE001
        return "gpio"


def _board_frame(board):
    """返回 (bbox, 映射函数, 板框点)。板框退化时用器件范围兜底。"""
    w, h, _src = board.outline_size()
    bb = board.bbox()
    if w <= 1e-6 or h <= 1e-6:
        bb = board.footprint_bbox()
    if bb.w <= 1e-6 or bb.h <= 1e-6:
        bb = BBox(0, 0, 50, 35)

    def mapper(width: int, height: int, pad: int = 46):
        sx = (width - pad * 2) / max(1e-6, bb.w)
        sy = (height - pad * 2) / max(1e-6, bb.h)
        s = min(sx, sy)

        def mp(x, y):
            return (pad + (x - bb.x0) * s, height - pad - (y - bb.y0) * s)
        return mp
    return bb, mapper


def topology_svg(board, rules, scored: dict | None = None, width: int = 760,
                 height: int = 430, max_nets: int = 30) -> dict:
    """板级网络拓扑：器件按真实坐标落位，网络按策略优先级画连线。"""
    bb, mapper = _board_frame(board)
    mp = mapper(width, height)
    rows = (scored or {}).get("queue") or []
    rows = sorted(rows, key=lambda r: r.get("rank", 9999))[:max_nets]
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="ui-sans-serif,Segoe UI,sans-serif">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        f'<text x="18" y="24" font-size="13" font-weight="600" fill="#222">'
        f'网络拓扑 · 按策略优先级前 {len(rows)} 条</text>',
        f'<text x="18" y="40" font-size="10" fill="#777">器件=按 board.json 坐标；连线=该网络的焊盘；颜色=布线类别</text>',
    ]
    # 板框
    if board.outline and len(board.outline) >= 3:
        pts = " ".join(f"{mp(x, y)[0]:.1f},{mp(x, y)[1]:.1f}" for x, y in board.outline)
        parts.append(f'<polygon points="{pts}" fill="#f7faf8" stroke="#b8c8bd" '
                     f'stroke-width="1.2"/>')
    # 器件
    by_cat = {}
    for f in board.footprints:
        try:
            b = f.courtyard_bbox()
        except Exception:  # noqa: BLE001
            continue
        x0, y1 = mp(b.x0, b.y0)
        x1, y0 = mp(b.x1, b.y1)
        cat = _category_of(next((p.net for p in f.place_pads() if p.net and p.net != "NO_NET"), ""),
                           rules)
        by_cat[cat] = by_cat.get(cat, 0) + 1
        parts.append(f'<rect x="{min(x0,x1):.1f}" y="{min(y0,y1):.1f}" '
                     f'width="{max(1.5,abs(x1-x0)):.1f}" height="{max(1.5,abs(y1-y0)):.1f}" '
                     f'rx="1.2" fill="#dfe8e2" stroke="#8aa394" stroke-width="0.5"/>')
        if max(abs(x1 - x0), abs(y1 - y0)) >= 8:
            parts.append(f'<text x="{(x0+x1)/2:.1f}" y="{(y0+y1)/2+3:.1f}" '
                         f'font-size="6.5" text-anchor="middle" fill="#334">{_esc(f.ref)}</text>')
    # 网络连线
    for r in rows:
        net = r.get("net", "")
        cat = r.get("category") or _category_of(net, rules)
        color = CAT_COLORS.get(cat, "#888")
        try:
            pts = [(p.x, p.y) for p in board.pads_of(net)]
        except Exception:  # noqa: BLE001
            pts = []
        if len(pts) < 2:
            continue
        pts.sort(key=lambda p: (round(p[0], 1), round(p[1], 1)))
        if len(pts) > 12:
            pts = pts[:12]
        d = " ".join(f'{"M" if i == 0 else "L"}{mp(x, y)[0]:.1f},{mp(x, y)[1]:.1f}'
                     for i, (x, y) in enumerate(pts))
        parts.append(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="1.1" '
                     f'stroke-opacity="0.55"/>')
        x, y = mp(*pts[0])
        parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="1.8" fill="{color}"/>')
    # 图例
    lx, ly = 18, height - 22
    for cat in ["diffpair", "clock", "power", "high_current", "analog", "gpio"]:
        color = CAT_COLORS[cat]
        parts.append(f'<rect x="{lx}" y="{ly-8}" width="10" height="8" rx="1.5" fill="{color}"/>')
        parts.append(f'<text x="{lx+14}" y="{ly}" font-size="9" fill="#444">{cat}</text>')
        lx += 92
    if not rows:
        parts.append(f'<text x="{width/2}" y="{height/2}" text-anchor="middle" '
                     f'font-size="12" fill="#888">还没有网络数据（先跑 pcb_board）</text>')
    parts.append("</svg>")
    return {"svg": "\n".join(parts), "nets": len(rows),
            "categories": by_cat,
            "legend": [{"cat": c, "color": CAT_COLORS[c]} for c in CAT_COLORS]}


def relationship_svg(board, rules, scored: dict | None = None, width: int = 760,
                     height: int = 430, max_nets: int = 26,
                     max_refs: int = 56) -> dict:
    """器件-网络关系矩阵：行=高优先级网络，列=连接最多的器件。"""
    rows = (scored or {}).get("queue") or []
    rows = sorted(rows, key=lambda r: r.get("rank", 9999))[:max_nets]
    net_refs: dict[str, set[str]] = {}
    ref_score: dict[str, int] = {}
    for f in board.footprints:
        try:
            for p in f.place_pads():
                if p.net and p.net != "NO_NET":
                    net_refs.setdefault(p.net, set()).add(f.ref)
                    ref_score[f.ref] = ref_score.get(f.ref, 0) + 1
        except Exception:  # noqa: BLE001
            continue
    refs = sorted(ref_score, key=lambda r: (-ref_score[r], r))[:max_refs]
    refs = sorted(refs, key=lambda r: r)
    if not rows or not refs:
        return {"svg": _empty_svg(width, height, "还没有器件/网络关系（先跑 pcb_board）"),
                "nets": 0, "refs": 0}
    left, top = 128, 68
    cw = (width - left - 18) / max(1, len(refs))
    ch = (height - top - 46) / max(1, len(rows))
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="ui-sans-serif,Segoe UI,sans-serif">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        f'<text x="18" y="24" font-size="13" font-weight="600" fill="#222">'
        f'器件 · 网络关系矩阵（{len(rows)} 网 × {len(refs)} 器件）</text>',
        f'<text x="18" y="40" font-size="10" fill="#777">行按策略优先级；列按连接数；颜色=网络类别</text>',
    ]
    for i, r in enumerate(rows):
        net = r.get("net", "")
        cat = r.get("category") or _category_of(net, rules)
        color = CAT_COLORS.get(cat, "#888")
        y = top + i * ch
        parts.append(f'<text x="{left-8}" y="{y+ch*0.72:.1f}" text-anchor="end" '
                     f'font-size="7.5" fill="#333">{_esc(net[:16])}</text>')
        refset = net_refs.get(net, set())
        for j, ref in enumerate(refs):
            x = left + j * cw
            if ref in refset:
                parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(1,cw-1):.1f}" '
                             f'height="{max(1,ch-1):.1f}" fill="{color}" fill-opacity="0.85"/>')
    parts.insert(3, f'<rect x="{left}" y="{top}" width="{len(refs)*cw:.1f}" '
                    f'height="{len(rows)*ch:.1f}" fill="#f0f3f1"/>')
    # 列标签（旋转）
    for j, ref in enumerate(refs):
        x = left + j * cw + cw / 2
        parts.append(f'<text transform="translate({x:.1f},{top-8}) rotate(-55)" '
                     f'font-size="6.5" fill="#555">{_esc(ref)}</text>')
    # 图例
    lx, ly = left, height - 18
    for cat in ["diffpair", "clock", "power", "high_current", "analog", "gpio"]:
        parts.append(f'<rect x="{lx}" y="{ly-8}" width="10" height="8" rx="1.5" '
                     f'fill="{CAT_COLORS[cat]}"/>')
        parts.append(f'<text x="{lx+14}" y="{ly}" font-size="9" fill="#444">{cat}</text>')
        lx += 92
    parts.append("</svg>")
    return {"svg": "\n".join(parts), "nets": len(rows), "refs": len(refs)}


def _empty_svg(width: int, height: int, text: str) -> str:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}" font-family="ui-sans-serif,Segoe UI,sans-serif">'
            f'<rect width="{width}" height="{height}" fill="#ffffff"/>'
            f'<text x="{width/2}" y="{height/2}" text-anchor="middle" font-size="12" '
            f'fill="#888">{_esc(text)}</text></svg>')


def drc_heatmap_svg(board, findings: list[dict] | None, width: int = 760,
                    height: int = 430, cell_mm: float = 4.0, ran: bool = True) -> dict:
    """DRC 热力分布：按 4 mm 网格统计问题密度，叠加板框与问题点。"""
    findings = findings or []
    bb, mapper = _board_frame(board)
    mp = mapper(width, height)
    bins: dict[tuple[int, int], float] = {}
    points = []
    weights = {"error": 3.0, "warn": 1.0, "info": 0.45}
    for f in findings:
        loc = f.get("location")
        if not loc:
            continue
        try:
            x, y = float(loc[0]), float(loc[1])
        except (TypeError, ValueError, IndexError):
            continue
        k = (int((x - bb.x0) // cell_mm), int((y - bb.y0) // cell_mm))
        bins[k] = bins.get(k, 0.0) + weights.get(str(f.get("severity")), 1.0)
        points.append((x, y, str(f.get("severity") or "warn"), str(f.get("rule") or "")))
    vmax = max(bins.values()) if bins else 1.0
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="ui-sans-serif,Segoe UI,sans-serif">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        f'<text x="18" y="24" font-size="13" font-weight="600" fill="#222">'
        f'DRC 热力分布 · {len(findings)} 条 · {len(bins)} 个热点格</text>',
        f'<text x="18" y="40" font-size="10" fill="#777">颜色越深=该 4 mm 网格 error/warn 加权越多；'
        f'圆点=问题位置（红 error / 橙 warn）</text>',
    ]
    # 板框
    if board.outline and len(board.outline) >= 3:
        pts = " ".join(f"{mp(x, y)[0]:.1f},{mp(x, y)[1]:.1f}" for x, y in board.outline)
        parts.append(f'<polygon points="{pts}" fill="#f8f9fa" stroke="#c2c8cd" stroke-width="1.2"/>')
    # 热力格
    for (i, j), w in bins.items():
        x0 = bb.x0 + i * cell_mm
        y0 = bb.y0 + j * cell_mm
        x1, y1 = mp(x0, y0)
        x2, y2 = mp(x0 + cell_mm, y0 + cell_mm)
        a = 0.16 + 0.74 * (w / vmax)
        parts.append(f'<rect x="{min(x1,x2):.1f}" y="{min(y1,y2):.1f}" '
                     f'width="{abs(x2-x1):.1f}" height="{abs(y2-y1):.1f}" '
                     f'fill="#d33b3b" fill-opacity="{a:.2f}"/>')
    # 问题点
    for (x, y, sev, rule) in points[:400]:
        cx, cy = mp(x, y)
        color = SEV_COLORS.get(sev, "#e0a020")
        parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="3" fill="none" '
                     f'stroke="{color}" stroke-width="1.2"><title>{_esc(rule)}: {_esc(sev)}</title></circle>')
    if not ran:
        parts.append(f'<text x="{width/2}" y="{height-34}" text-anchor="middle" font-size="11" '
                     f'fill="#888">尚未运行 DRC（先跑 pcb_drc）</text>')
    elif not findings:
        parts.append(f'<text x="{width/2}" y="{height-34}" text-anchor="middle" font-size="11" '
                     f'fill="#1f7a4d">DRC 0 问题</text>')
    parts.append("</svg>")
    return {"svg": "\n".join(parts), "findings": len(findings), "bins": len(bins),
            "max_weight": round(vmax, 2)}


def policy_radar_svg(policy: dict, width: int = 380, height: int = 330) -> dict:
    """六轴策略雷达：轴=via/length/layer/congestion/cross_talk/thermal。"""
    from . import policy as policy_mod
    p = policy_mod.normalize(policy)
    weights = p["weights"]
    axes = policy_mod.WEIGHTS
    cx, cy, radius = width / 2, height / 2 + 6, 112
    max_w = 10.0
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="ui-sans-serif,Segoe UI,sans-serif">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        f'<text x="16" y="22" font-size="12" font-weight="600" fill="#222">布线策略雷达</text>',
    ]
    import math as _math
    n = len(axes)
    def pt(i, v):
        ang = -_math.pi / 2 + 2 * _math.pi * i / n
        r = radius * max(0.02, v / max_w)
        return (cx + r * _math.cos(ang), cy + r * _math.sin(ang))
    for ring in (0.25, 0.5, 0.75, 1.0):
        pts = " ".join(f"{pt(i,ring*max_w)[0]:.1f},{pt(i,ring*max_w)[1]:.1f}" for i in range(n))
        parts.append(f'<polygon points="{pts}" fill="none" stroke="#dfe3e6" stroke-width="1"/>')
    poly = " ".join(f"{pt(i,weights[a])[0]:.1f},{pt(i,weights[a])[1]:.1f}" for i, a in enumerate(axes))
    parts.append(f'<polygon points="{poly}" fill="#1b5e9e" fill-opacity="0.22" '
                 f'stroke="#1b5e9e" stroke-width="1.8"/>')
    for i, a in enumerate(axes):
        x, y = pt(i, max_w)
        parts.append(f'<line x1="{cx}" y1="{cy}" x2="{x:.1f}" y2="{y:.1f}" '
                     f'stroke="#e6e9eb" stroke-width="1"/>')
        lx, ly = pt(i, max_w * 1.18)
        anchor = "middle"
        if lx > cx + 10:
            anchor = "start"
        elif lx < cx - 10:
            anchor = "end"
        parts.append(f'<text x="{lx:.1f}" y="{ly+3:.1f}" text-anchor="{anchor}" '
                     f'font-size="10" fill="#333">{a}</text>')
        vx, vy = pt(i, weights[a])
        parts.append(f'<circle cx="{vx:.1f}" cy="{vy:.1f}" r="2.5" fill="#1b5e9e"/>')
    parts.append(f'<text x="{cx}" y="{height-10}" text-anchor="middle" font-size="9" '
                 f'fill="#777">方法：{_esc("+".join(p["methods"]))}</text>')
    parts.append("</svg>")
    return {"svg": "\n".join(parts), "weights": weights, "methods": p["methods"]}


def priority_bars_svg(scored: dict, width: int = 760, height: int = 360,
                      top: int = 18) -> dict:
    """网络优先级条形图：长度=priority，颜色=类别，右侧标注名次。"""
    rows = (scored or {}).get("queue") or []
    rows = sorted(rows, key=lambda r: r.get("rank", 9999))[:top]
    if not rows:
        return {"svg": _empty_svg(width, height, "还没有网络优先级（先跑 pcb_board）")}
    left, top0 = 150, 54
    bar_h = min(16, (height - top0 - 26) / max(1, len(rows)))
    vmax = max(r.get("priority", 0) for r in rows) or 1
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="ui-sans-serif,Segoe UI,sans-serif">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        f'<text x="18" y="24" font-size="13" font-weight="600" fill="#222">'
        f'网络优先级（前 {len(rows)} 条，分数越小越先布）</text>',
        f'<text x="18" y="40" font-size="10" fill="#777">priority = class_base + Σ(weight·feature)</text>',
    ]
    plot_w = width - left - 90
    for i, r in enumerate(rows):
        y = top0 + i * bar_h
        w = max(2, plot_w * (r.get("priority", 0) / vmax))
        color = CAT_COLORS.get(r.get("category"), "#888")
        parts.append(f'<text x="{left-8}" y="{y+bar_h*0.72:.1f}" text-anchor="end" '
                     f'font-size="8" fill="#333">{_esc(str(r.get("net"))[:18])}</text>')
        parts.append(f'<rect x="{left}" y="{y+1}" width="{w:.1f}" height="{max(3,bar_h-3):.1f}" '
                     f'rx="2" fill="{color}" fill-opacity="0.8"/>')
        parts.append(f'<text x="{left+w+4:.1f}" y="{y+bar_h*0.72:.1f}" font-size="7.5" '
                     f'fill="#555">{r.get("priority", 0):.2f}</text>')
    parts.append("</svg>")
    return {"svg": "\n".join(parts), "rows": len(rows)}
