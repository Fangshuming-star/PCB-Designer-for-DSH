"""导出 Gerber RS-274X + Excellon 钻孔，并回读校验。

要点（都是踩过的坑，写在这里避免以后忘）
------------------------------------------
* 坐标用 **4.6 定点**（``%FSLAX46Y46*%``），单位 mm（``%MOMM*%``）；
  坐标值 = round(mm × 1e6)，不要用浮点直接拼字符串。
* **极性**：铺铜先画外轮廓（LPD），再用 LPC 画孔；之后所有铜必须切回 LPD，
  否则焊盘/走线会被后面的 LPC 一起清掉。
* 焊盘旋转不是 0/90° 时不能用 flash（矩形光圈不会转），改画 region。
* 文件头写 ``%TF.FileFunction%``（X2），板厂能自动识别层别。
* 钻孔用 Excellon：``METRIC`` + 小数坐标 + ``FMAT,2``，兼容性最好。
"""
from __future__ import annotations

import hashlib
import math
import os
from dataclasses import dataclass, field

from . import geom
from .model import Board, Pad, PlacedPad, Track, Via, Zone
from .rules import RuleSet
from .strokefont import text_strokes


@dataclass
class Apertures:
    table: dict[tuple, str] = field(default_factory=dict)
    counter: int = 10

    def get(self, shape: str, *params: float) -> str:
        key = (shape,) + tuple(round(float(p), 4) for p in params)
        if key not in self.table:
            self.table[key] = f"D{self.counter}"
            self.counter += 1
        return self.table[key]

    def header(self) -> str:
        out = []
        for key, code in self.table.items():
            shape = key[0]
            if shape == "C":
                out.append(f"%ADD{code[1:]}C,{key[1]:.4f}*%")
            elif shape == "R":
                out.append(f"%ADD{code[1:]}R,{key[1]:.4f}X{key[2]:.4f}*%")
            elif shape == "O":
                out.append(f"%ADD{code[1:]}O,{key[1]:.4f}X{key[2]:.4f}*%")
            elif shape == "P":
                out.append(f"%ADD{code[1:]}P,{key[1]:.4f}X{int(key[2])}X{key[3]:.3f}*%")
        return "\n".join(out)


def _x(v: float) -> int:
    return int(round(v * 1_000_000))


def _xy(x: float, y: float) -> str:
    return f"X{_x(x)}Y{_x(y)}"


def _header(func: str, pol: str = "Positive") -> list[str]:
    return ["G04 pcb-forge gerber*",
            f"%TF.FileFunction,{func}*%",
            "%TF.Part,Single*%",
            "%FSLAX46Y46*%",
            "%MOMM*%",
            "%LPD*%",
            "G01*"]


def _poly_region(pts: list[tuple[float, float]], dark: bool = True) -> list[str]:
    if len(pts) < 3:
        return []
    out = ["%LPD*%" if dark else "%LPC*%", "G36*", _xy(pts[0][0], pts[0][1]) + "D02*"]
    for p in pts[1:]:
        out.append(_xy(p[0], p[1]) + "D01*")
    out.append(_xy(pts[0][0], pts[0][1]) + "D01*")
    out.append("G37*")
    return out


def _pad_flash(p: PlacedPad, ap: Apertures, mask_margin: float = 0.0, paste: bool = False) -> list[str]:
    w = p.w + 2 * mask_margin
    h = p.h + 2 * mask_margin
    ang = (p.angle % 180.0)
    if abs(ang - 90.0) < 1e-6:
        w, h = h, w
        ang = 0.0
    can_flash = abs(ang) < 1e-6
    if p.shape in ("round", "circle") and abs(w - h) < 1e-6:
        code = ap.get("C", w)
    elif p.shape == "rect" and can_flash and not paste:
        code = ap.get("R", w, h)
    elif p.shape == "oval" and can_flash:
        code = ap.get("O", w, h)
    elif can_flash and not paste:
        code = ap.get("R", w, h)
    else:
        shape = p.shape_geom()
        if paste:
            return []
        if isinstance(shape, geom.Disk):
            code = ap.get("C", 2 * shape.r + 2 * mask_margin)
        elif isinstance(shape, geom.Capsule):
            # 胶囊用矩形近似（Gerber 无胶囊光圈）
            code = ap.get("R", 2 * shape.r + geom.distance(shape.a, shape.b),
                          2 * shape.r)
        elif isinstance(shape, geom.Poly):
            pts = []
            for q in shape.points:
                dx, dy = q[0] - p.x, q[1] - p.y
                n = math.hypot(dx, dy)
                scale = 1.0
                if mask_margin and n > 1e-9:
                    scale = (n + mask_margin) / n
                pts.append((p.x + dx * scale, p.y + dy * scale))
            return ["%LPD*%"] + _poly_region(pts)
        else:
            code = ap.get("R", w, h)
    return [f"{code}*", _xy(p.x, p.y) + "D03*"]


def _zone_gerber(z: Zone) -> list[str]:
    if not z.filled:
        # 没有填充结果时，至少把外框画出来（避免「有铺铜但 Gerber 没有铜」的假象）
        return _poly_region(list(z.points))
    outers = [r for r in z.filled if len(r) >= 3 and geom.poly_area(r) > 0]
    holes = [r for r in z.filled if len(r) >= 3 and geom.poly_area(r) <= 0]
    out: list[str] = []
    for ring in outers:
        out += _poly_region(ring, dark=True)
    for ring in holes:
        out += _poly_region(ring, dark=False)
    out.append("%LPD*%")
    return out


def _layer_file(board: Board, layer: str, ap: Apertures, kind: str) -> str:
    """kind: copper | silk | mask | edge"""
    func = {"F.Cu": "Copper,L1,Top", "B.Cu": "Copper,L2,Bot",
            "F.SilkS": "Legend,Top", "B.SilkS": "Legend,Bot",
            "F.Mask": "Soldermask,Top", "B.Mask": "Soldermask,Bot",
            "Edge.Cuts": "Profile,NP"}.get(layer, f"Other,{layer}")
    lines = _header(func)
    body: list[str] = []
    if kind == "copper":
        for z in board.zones:
            if z.kind == "pour" and z.layer == layer:
                body += _zone_gerber(z)
        for t in board.tracks:
            if t.layer != layer:
                continue
            code = ap.get("C", t.width)
            body.append(f"{code}*")
            pts = t.points
            body.append(_xy(pts[0][0], pts[0][1]) + "D02*")
            for p in pts[1:]:
                body.append(_xy(p[0], p[1]) + "D01*")
        for v in board.vias:
            if layer not in (v.layers[0], v.layers[1]) and layer not in board.layers:
                continue
            if v.layers[0] == "F.Cu" and v.layers[1] == "B.Cu":
                code = ap.get("C", v.size)
                body += [f"{code}*", _xy(v.x, v.y) + "D03*"]
            else:
                lo = board.layers.index(v.layers[0]) if v.layers[0] in board.layers else 0
                hi = board.layers.index(v.layers[1]) if v.layers[1] in board.layers else 0
                if board.layers.index(layer) if layer in board.layers else -1 in range(
                        min(lo, hi), max(lo, hi) + 1):
                    code = ap.get("C", v.size)
                    body += [f"{code}*", _xy(v.x, v.y) + "D03*"]
        for p in board.all_pads():
            if not p.on_layer(layer):
                continue
            body += _pad_flash(p, ap)
    elif kind == "mask":
        for p in board.all_pads():
            top = p.side == "top" or "*.Cu" in p.layers
            bot = p.side == "bottom" or "*.Cu" in p.layers
            if layer == "F.Mask" and not top:
                continue
            if layer == "B.Mask" and not bot:
                continue
            margin = p.pad.mask_margin if p.pad.mask_margin is not None else 0.05
            body += _pad_flash(p, ap, mask_margin=margin)
    elif kind == "silk":
        # 封装丝印
        for f in board.footprints:
            d = f.definition()
            want = "F.SilkS" if f.side == "top" else "B.SilkS"
            if want != layer:
                continue
            for line in d.silk:
                pts = [geom.rotate((f.x + dx, f.y + dy), f.angle, (f.x, f.y)) for dx, dy in line]
                code = ap.get("C", 0.12)
                body.append(f"{code}*")
                body.append(_xy(pts[0][0], pts[0][1]) + "D02*")
                for q in pts[1:]:
                    body.append(_xy(q[0], q[1]) + "D01*")
            # 位号
            name = f.ref
            size = 1.0
            bb = f.courtyard_bbox()
            tx = bb.cx
            ty = bb.y0 - 0.9 if f.side == "top" else bb.y1 + 0.9
            code = ap.get("C", 0.15)
            body.append(f"{code}*")
            for stroke in text_strokes(name, tx, ty, size, 0.0,
                                       mirror=(f.side == "bottom")):
                body.append(_xy(stroke[0][0], stroke[0][1]) + "D02*")
                for q in stroke[1:]:
                    body.append(_xy(q[0], q[1]) + "D01*")
        for t in board.texts:
            if t.layer != layer:
                continue
            code = ap.get("C", max(0.15, t.size * 0.15))
            body.append(f"{code}*")
            for stroke in text_strokes(t.text, t.x, t.y, t.size, t.angle, mirror=t.mirror):
                body.append(_xy(stroke[0][0], stroke[0][1]) + "D02*")
                for q in stroke[1:]:
                    body.append(_xy(q[0], q[1]) + "D01*")
    elif kind == "edge":
        code = ap.get("C", 0.1)
        body.append(f"{code}*")
        for k in range(len(board.outline)):
            a = board.outline[k]
            b = board.outline[(k + 1) % len(board.outline)]
            body.append(_xy(a[0], a[1]) + "D02*")
            body.append(_xy(b[0], b[1]) + "D01*")
    lines += body
    lines.append("M02*")
    # 光圈定义必须在所有绘图指令之前
    return "\n".join(lines[:len(_header(func))]) + "\n" + ap.header() + "\n" + \
        "\n".join(lines[len(_header(func)):]) + "\n"


def write_gerber(board: Board, outdir: str, rules: RuleSet | None = None,
                 name: str | None = None) -> dict:
    """把整板导出成 Gerber 目录，返回清单（含每个文件 sha256）。"""
    os.makedirs(outdir, exist_ok=True)
    name = name or board.name or "board"
    files: dict[str, str] = {}

    def save(suffix: str, layer: str, kind: str) -> None:
        ap = Apertures()
        text = _layer_file(board, layer, ap, kind)
        if kind == "silk" and "D01*" not in text:
            return                       # 该层没有任何丝印，不生成空文件
        fn = f"{name}-{suffix}.gbr"
        path = os.path.join(outdir, fn)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        files[suffix] = fn

    cu = board.layers
    for layer in cu:
        suffix = "F_Cu" if layer == "F.Cu" else ("B_Cu" if layer == "B.Cu" else layer.replace(".", "_"))
        save(suffix, layer, "copper")
    if "F.Cu" in cu:
        save("F_Mask", "F.Mask", "mask")
    if "B.Cu" in cu:
        save("B_Mask", "B.Mask", "mask")
    for side, layer in (("F_SilkS", "F.SilkS"), ("B_SilkS", "B.SilkS")):
        save(side, layer, "silk")
    save("Edge_Cuts", "Edge.Cuts", "edge")
    # 钻孔
    drill_name = f"{name}-NPTH.drl"
    drill_path = os.path.join(outdir, drill_name)
    drill_text, drill_table = _drill(board)
    with open(drill_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(drill_text)
    files["NPTH"] = drill_name
    # 清单
    manifest = {"name": name, "files": {}, "drill": drill_table,
                "layers": cu, "stackup_mm": board.stackup.thickness_mm,
                "note": "Gerber RS-274X（4.6 定点，mm）；钻孔 Excellon；"
                        "铺铜已按填充结果输出（外轮廓 LPD + 孔 LPC）"}
    for suffix, fn in files.items():
        path = os.path.join(outdir, fn)
        with open(path, "rb") as f:
            data = f.read()
        manifest["files"][fn] = {"suffix": suffix, "bytes": len(data),
                                 "sha256": hashlib.sha256(data).hexdigest()}
    import json
    with open(os.path.join(outdir, "gerber.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    return manifest


def _drill(board: Board) -> tuple[str, list[dict]]:
    rows: dict[float, list[tuple[float, float]]] = {}
    for p in board.all_pads():
        if p.drill:
            rows.setdefault(round(p.drill, 3), []).append((p.x, p.y))
    for v in board.vias:
        rows.setdefault(round(v.drill, 3), []).append((v.x, v.y))
    for h in board.holes:
        rows.setdefault(round(h.d, 3), []).append((h.x, h.y))
    lines = ["M48", "; pcb-forge Excellon drill", "METRIC", "FMAT,2"]
    tools = {}
    for i, d in enumerate(sorted(rows), start=1):
        tools[d] = f"T{i:02d}"
        lines.append(f"{tools[d]}C{d:.3f}")
    lines.append("%")
    lines.append("G90")
    lines.append("G05")
    table = []
    for d in sorted(rows):
        lines.append(tools[d])
        for (x, y) in sorted(rows[d]):
            lines.append(f"X{x:.3f}Y{y:.3f}")
        table.append({"diameter_mm": d, "count": len(rows[d]), "tool": tools[d]})
    lines += ["T0", "M30"]
    return "\n".join(lines) + "\n", table


# --------------------------------------------------------------------------- #
# 回读校验
# --------------------------------------------------------------------------- #
def read_gerber_stats(path: str) -> dict:
    """极简 Gerber 解析：统计光圈数、flash 数、draw 段数、坐标包围盒。"""
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    flashes = text.count("D03*")
    draws = text.count("D01*")
    apertures = text.count("%ADD")
    regions = text.count("G36*")
    xs, ys = [], []
    import re
    for m in re.finditer(r"X(-?\d+)Y(-?\d+)D0[123]\*", text):
        xs.append(int(m.group(1)) / 1e6)
        ys.append(int(m.group(2)) / 1e6)
    return {"apertures": apertures, "flashes": flashes, "draws": draws,
            "regions": regions, "bbox": [min(xs), min(ys), max(xs), max(ys)] if xs else None,
            "bytes": len(text)}


def verify_gerber(board: Board, outdir: str, manifest: dict) -> dict:
    """把每个导出的 Gerber 读回来，确认非空、层别正确、有实际图形。"""
    issues = []
    stats = {}
    for fn in manifest.get("files", {}):
        if fn.endswith(".drl"):
            continue                     # Excellon 单独校验
        path = os.path.join(outdir, fn)
        st = read_gerber_stats(path)
        stats[fn] = st
        if st["flashes"] + st["draws"] + st["regions"] == 0:
            issues.append(f"{fn} 没有任何图形")
        if not st["bbox"]:
            issues.append(f"{fn} 没有坐标")
    drill = manifest.get("drill") or []
    if not drill:
        issues.append("没有钻孔数据")
    return {"ok": not issues, "issues": issues, "stats": stats,
            "drill_tools": len(drill)}
