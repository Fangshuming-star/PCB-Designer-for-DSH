"""渲染：SVG / PNG（视觉核对用）。

渲染不是「截图好看」，而是**让检查看得见**：
* 每层一个颜色，可只渲染指定层；
* 铺铜、焊盘、走线、过孔、丝印、板框、安装孔、DRC 标记都能叠上去；
* PNG 额外做「有效性检查」（全黑/纯白/单色直接判不可用），对应实测坑
  「截图文件非零 ≠ 截图有效」。
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field

from . import geom
from .geom import Capsule, Disk, Poly
from .model import Board, Pad, PlacedPad
from .strokefont import text_strokes

COLORS = {
    "F.Cu": "#c83232",
    "B.Cu": "#3266c8",
    "In1.Cu": "#b08a2a",
    "In2.Cu": "#6a9a3a",
    "In3.Cu": "#8a4a9a",
    "In4.Cu": "#2a8a8a",
    "F.SilkS": "#e8e8e8",
    "B.SilkS": "#9aa0aa",
    "F.Mask": "#7a4a7a",
    "B.Mask": "#4a4a7a",
    "Edge.Cuts": "#ff66ff",
}


@dataclass
class RenderOptions:
    width_px: int = 1600
    margin_mm: float = 2.0
    layers: list[str] | None = None
    show_silk: bool = True
    show_pads: bool = True
    show_zones: bool = True
    show_tracks: bool = True
    show_text: bool = True
    background: str = "#101418"
    drc_findings: list[dict] = field(default_factory=list)
    title: str = ""
    flip: bool = False


def _s(v: float) -> str:
    return f"{v:.3f}".rstrip("0").rstrip(".")


def _map_points(pts, scale: float, bb) -> list[tuple[float, float]]:
    return [((p[0] - bb.x0) * scale, (bb.y1 - p[1]) * scale) for p in pts]


def _shape_path(shape, scale: float, bb, color: str, opacity: float = 1.0) -> str:
    def mp(x, y):
        return ((x - bb.x0) * scale, (bb.y1 - y) * scale)
    if isinstance(shape, Disk):
        cx, cy = mp(shape.cx, shape.cy)
        return (f'<circle cx="{_s(cx)}" cy="{_s(cy)}" r="{_s(shape.r * scale)}" '
                f'fill="{color}" fill-opacity="{opacity}"/>')
    if isinstance(shape, Capsule):
        x1, y1 = mp(*shape.a)
        x2, y2 = mp(*shape.b)
        return (f'<line x1="{_s(x1)}" y1="{_s(y1)}" x2="{_s(x2)}" y2="{_s(y2)}" '
                f'stroke="{color}" stroke-width="{_s(shape.r * 2 * scale)}" '
                f'stroke-linecap="round" stroke-opacity="{opacity}"/>')
    if isinstance(shape, Poly):
        pts = " ".join(f"{_s(x)},{_s(y)}" for x, y in _map_points(shape.points, scale, bb))
        return f'<polygon points="{pts}" fill="{color}" fill-opacity="{opacity}"/>'
    return ""


def _board_bb(board: Board, margin: float) -> geom.BBox:
    """渲染用 bbox：板框退化时按器件范围兜底，避免 scale 变成 1e6 的怪图。"""
    w, h, _src = board.outline_size()
    bb = board.bbox()
    if w <= 1e-6 or h <= 1e-6:
        bb = board.footprint_bbox()
    if bb.w <= 1e-6 or bb.h <= 1e-6:
        bb = geom.BBox(0, 0, 50, 35)
    return bb.inflate(margin)


def render_svg(board: Board, opts: RenderOptions | None = None) -> str:
    opts = opts or RenderOptions()
    bb = _board_bb(board, opts.margin_mm)
    scale = opts.width_px / max(1e-6, bb.w)
    h = bb.h * scale
    layers = opts.layers or board.layers + ["F.SilkS", "B.SilkS", "Edge.Cuts"]
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{opts.width_px}" '
           f'height="{_s(h)}" viewBox="0 0 {opts.width_px} {_s(h)}">',
           f'<rect width="100%" height="100%" fill="{opts.background}"/>']
    # 板框内底色
    if board.outline:
        pts = " ".join(f"{_s(x)},{_s(y)}" for x, y in _map_points(board.outline, scale, bb))
        out.append(f'<polygon points="{pts}" fill="#1b2a1b" stroke="#ff66ff" '
                   f'stroke-width="1.2"/>')
    # 铺铜
    if opts.show_zones:
        for z in board.zones:
            if z.kind != "pour" or z.layer not in layers:
                continue
            color = COLORS.get(z.layer, "#888")
            rings = z.filled or [z.points]
            for ring in rings:
                if len(ring) < 3:
                    continue
                pts = " ".join(f"{_s(x)},{_s(y)}" for x, y in _map_points(ring, scale, bb))
                out.append(f'<polygon points="{pts}" fill="{color}" fill-opacity="0.35"/>')
    # 走线
    if opts.show_tracks:
        for t in board.tracks:
            if t.layer not in layers:
                continue
            color = COLORS.get(t.layer, "#888")
            pts = [((p[0] - bb.x0) * scale, (bb.y1 - p[1]) * scale) for p in t.points]
            d = " ".join(f'{"M" if i == 0 else "L"}{_s(x)},{_s(y)}' for i, (x, y) in enumerate(pts))
            out.append(f'<path d="{d}" stroke="{color}" stroke-width="{_s(t.width * scale)}" '
                       f'fill="none" stroke-linecap="round" stroke-linejoin="round"/>')
    # 焊盘 / 过孔
    if opts.show_pads:
        for p in board.all_pads():
            lay = p.layers[0] if p.layers else "F.Cu"
            if "*.Cu" in p.layers:
                lay = "F.Cu"
            if lay not in layers:
                continue
            color = COLORS.get(lay, "#ccc")
            out.append(_shape_path(p.shape_geom(), scale, bb, color, 0.95))
            if p.drill:
                cx, cy = (p.x - bb.x0) * scale, (bb.y1 - p.y) * scale
                out.append(f'<circle cx="{_s(cx)}" cy="{_s(cy)}" r="{_s(p.drill / 2 * scale)}" '
                           f'fill="{opts.background}"/>')
        for v in board.vias:
            cx, cy = (v.x - bb.x0) * scale, (bb.y1 - v.y) * scale
            out.append(f'<circle cx="{_s(cx)}" cy="{_s(cy)}" r="{_s(v.size / 2 * scale)}" '
                       f'fill="{COLORS["F.Cu"]}" fill-opacity="0.9"/>')
            out.append(f'<circle cx="{_s(cx)}" cy="{_s(cy)}" r="{_s(v.drill / 2 * scale)}" '
                       f'fill="{opts.background}"/>')
    # 丝印
    if opts.show_silk:
        for f in board.footprints:
            d = f.definition()
            want = "F.SilkS" if f.side == "top" else "B.SilkS"
            if want not in layers:
                continue
            color = COLORS[want]
            for line in d.silk:
                pts = [geom.rotate((f.x + dx, f.y + dy), f.angle, (f.x, f.y)) for dx, dy in line]
                mp = _map_points(pts, scale, bb)
                dpath = " ".join(f'{"M" if i == 0 else "L"}{_s(x)},{_s(y)}'
                                 for i, (x, y) in enumerate(mp))
                out.append(f'<path d="{dpath}" stroke="{color}" stroke-width="1" fill="none"/>')
            bb2 = f.courtyard_bbox()
            tx, ty = bb2.cx, bb2.y0 - 0.9 if f.side == "top" else bb2.y1 + 0.9
            for stroke in text_strokes(f.ref, tx, ty, 1.0, 0.0, mirror=(f.side == "bottom")):
                mp = _map_points(stroke, scale, bb)
                dpath = " ".join(f'{"M" if i == 0 else "L"}{_s(x)},{_s(y)}'
                                 for i, (x, y) in enumerate(mp))
                out.append(f'<path d="{dpath}" stroke="{color}" stroke-width="1" fill="none"/>')
    if opts.show_text:
        for t in board.texts:
            if t.layer not in layers:
                continue
            color = COLORS.get(t.layer, "#fff")
            for stroke in text_strokes(t.text, t.x, t.y, t.size, t.angle, mirror=t.mirror):
                mp = _map_points(stroke, scale, bb)
                dpath = " ".join(f'{"M" if i == 0 else "L"}{_s(x)},{_s(y)}'
                                 for i, (x, y) in enumerate(mp))
                out.append(f'<path d="{dpath}" stroke="{color}" stroke-width="1.2" fill="none"/>')
    # 安装孔
    for h in board.holes:
        cx, cy = (h.x - bb.x0) * scale, (bb.y1 - h.y) * scale
        out.append(f'<circle cx="{_s(cx)}" cy="{_s(cy)}" r="{_s(h.d / 2 * scale)}" '
                   f'fill="{opts.background}" stroke="#ffcc00" stroke-width="1"/>')
    # DRC 标记
    for f in opts.drc_findings:
        loc = f.get("location")
        if not loc:
            continue
        cx, cy = (loc[0] - bb.x0) * scale, (bb.y1 - loc[1]) * scale
        color = "#ff3333" if f.get("severity") == "error" else "#ffaa33"
        out.append(f'<circle cx="{_s(cx)}" cy="{_s(cy)}" r="6" fill="none" '
                   f'stroke="{color}" stroke-width="1.5"/>')
        out.append(f'<title>{f.get("rule", "")}: {f.get("message", "")}</title>')
    out.append("</svg>")
    return "\n".join(out)


def render_png(board: Board, path: str, opts: RenderOptions | None = None) -> dict:
    """用 Pillow 画 PNG（无 Pillow 时退回 SVG 并返回提示）。"""
    opts = opts or RenderOptions()
    try:
        from PIL import Image, ImageDraw
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"缺少 Pillow：{e}"}
    bb = _board_bb(board, opts.margin_mm)
    scale = opts.width_px / max(1e-6, bb.w)
    w = int(opts.width_px)
    h = max(16, int(bb.h * scale))
    img = Image.new("RGB", (w, h), opts.background)
    dr = ImageDraw.Draw(img)

    def mp(x, y):
        return ((x - bb.x0) * scale, (bb.y1 - y) * scale)

    def poly_pts(pts):
        return [mp(p[0], p[1]) for p in pts]

    layers = opts.layers or board.layers + ["F.SilkS", "B.SilkS"]
    if board.outline:
        dr.polygon(poly_pts(board.outline), fill="#1b2a1b", outline="#ff66ff")
    if opts.show_zones:
        for z in board.zones:
            if z.kind != "pour" or z.layer not in layers:
                continue
            color = COLORS.get(z.layer, "#888")
            for ring in (z.filled or [z.points]):
                if len(ring) >= 3:
                    dr.polygon(poly_pts(ring), fill=color)
    if opts.show_tracks:
        for t in board.tracks:
            if t.layer not in layers:
                continue
            color = COLORS.get(t.layer, "#888")
            wpx = max(1, int(round(t.width * scale)))
            dr.line([mp(p[0], p[1]) for p in t.points], fill=color, width=wpx, joint="curve")
    if opts.show_pads:
        for p in board.all_pads():
            lay = "F.Cu" if "*.Cu" in p.layers else (p.layers[0] if p.layers else "F.Cu")
            if lay not in layers:
                continue
            color = COLORS.get(lay, "#ccc")
            shape = p.shape_geom()
            if isinstance(shape, Disk):
                cx, cy = mp(shape.cx, shape.cy)
                r = max(1, shape.r * scale)
                dr.ellipse([cx - r, cy - r, cx + r, cy + r], fill=color)
            elif isinstance(shape, Capsule):
                wpx = max(1, int(round(2 * shape.r * scale)))
                dr.line([mp(*shape.a), mp(*shape.b)], fill=color, width=wpx)
                for e in (shape.a, shape.b):
                    cx, cy = mp(*e)
                    dr.ellipse([cx - wpx / 2, cy - wpx / 2, cx + wpx / 2, cy + wpx / 2],
                               fill=color)
            elif isinstance(shape, Poly):
                dr.polygon(poly_pts(shape.points), fill=color)
            if p.drill:
                cx, cy = mp(p.x, p.y)
                r = max(1, p.drill / 2 * scale)
                dr.ellipse([cx - r, cy - r, cx + r, cy + r], fill=opts.background)
        for v in board.vias:
            cx, cy = mp(v.x, v.y)
            r = max(1, v.size / 2 * scale)
            dr.ellipse([cx - r, cy - r, cx + r, cy + r], fill=COLORS["F.Cu"])
            rh = max(1, v.drill / 2 * scale)
            dr.ellipse([cx - rh, cy - rh, cx + rh, cy + rh], fill=opts.background)
    if opts.show_silk:
        for f in board.footprints:
            want = "F.SilkS" if f.side == "top" else "B.SilkS"
            if want not in layers:
                continue
            color = COLORS[want]
            for line in f.definition().silk:
                pts = [geom.rotate((f.x + dx, f.y + dy), f.angle, (f.x, f.y)) for dx, dy in line]
                dr.line([mp(*p) for p in pts], fill=color, width=1)
            for stroke in text_strokes(f.ref, f.courtyard_bbox().cx,
                                       f.courtyard_bbox().y0 - 0.9, 1.0, 0.0,
                                       mirror=(f.side == "bottom")):
                dr.line([mp(*p) for p in stroke], fill=color, width=1)
    for t in board.texts:
        if t.layer not in layers:
            continue
        color = COLORS.get(t.layer, "#fff")
        for stroke in text_strokes(t.text, t.x, t.y, t.size, t.angle, mirror=t.mirror):
            dr.line([mp(*p) for p in stroke], fill=color, width=1)
    for hh in board.holes:
        cx, cy = mp(hh.x, hh.y)
        r = max(1, hh.d / 2 * scale)
        dr.ellipse([cx - r, cy - r, cx + r, cy + r], fill=opts.background,
                   outline="#ffcc00")
    for f in opts.drc_findings:
        loc = f.get("location")
        if not loc:
            continue
        cx, cy = mp(loc[0], loc[1])
        color = (255, 60, 60) if f.get("severity") == "error" else (255, 170, 50)
        dr.ellipse([cx - 5, cy - 5, cx + 5, cy + 5], outline=color, width=2)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    img.save(path)
    return {"ok": True, "path": path, "size": [w, h]}


def check_png(path: str) -> dict:
    """截图/渲染有效性：太小、全黑、纯白、单色都判不可用（实测坑）。"""
    try:
        from PIL import Image
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"缺少 Pillow：{e}"}
    if not os.path.exists(path) or os.path.getsize(path) < 1000:
        return {"ok": False, "error": "文件不存在或过小（<1KB）"}
    img = Image.open(path).convert("RGB")
    w, h = img.size
    if w < 200 or h < 120:
        return {"ok": False, "error": f"尺寸过小：{w}×{h}"}
    small = img.resize((64, 48))
    pixels = list(small.getdata())
    uniq = len(set(pixels))
    mean = tuple(sum(p[i] for p in pixels) / len(pixels) for i in range(3))
    nonbg = sum(1 for p in pixels if abs(p[0] - mean[0]) + abs(p[1] - mean[1]) +
                abs(p[2] - mean[2]) > 30)
    ok = uniq > 8 and nonbg > len(pixels) * 0.02 and max(mean) > 5
    return {"ok": ok, "size": [w, h], "unique_colors": uniq,
            "mean_rgb": [round(m, 1) for m in mean],
            "content_ratio": round(nonbg / len(pixels), 3),
            "error": "" if ok else "图像近乎单色/全黑，不能作为核对证据"}


def render_views(board: Board, outdir: str, findings: list[dict] | None = None,
                 width: int = 1600) -> dict:
    """渲染 front/back/composite + SVG，并逐个做有效性检查。"""
    os.makedirs(outdir, exist_ok=True)
    outs = {}
    views = {
        "front": RenderOptions(width_px=width, layers=["F.Cu", "F.SilkS", "Edge.Cuts"],
                               drc_findings=findings or [], title="FRONT"),
        "back": RenderOptions(width_px=width, layers=["B.Cu", "B.SilkS", "Edge.Cuts"],
                              drc_findings=[], title="BACK"),
        "composite": RenderOptions(width_px=width, layers=None,
                                   drc_findings=findings or [], title="COMPOSITE"),
    }
    for name, opts in views.items():
        svg = render_svg(board, opts)
        svg_path = os.path.join(outdir, f"net-{name}.svg")
        with open(svg_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(svg)
        png_path = os.path.join(outdir, f"net-{name}.png")
        r = render_png(board, png_path, opts)
        chk = check_png(png_path) if r.get("ok") else {"ok": False, "error": r.get("error")}
        outs[name] = {"svg": svg_path, "png": png_path, "valid": chk}
    return outs
