"""规划图：把 P0–P9 与当前门控状态画成 Mermaid 源码 + 自带 SVG。

用途有两个：
- 命令行/文档里直接贴 Mermaid；
- 插件 UI 里显示「AI 现在走到哪一步、哪一步没过」，不依赖前端渲染库。

SVG 是自己写的（不引 mermaid/graphviz 依赖），保证离线可用。
"""
from __future__ import annotations

from . import util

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
