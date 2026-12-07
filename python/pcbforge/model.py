"""板级规范化模型（`board.json`）—— 全系统唯一事实来源。

设计原则
--------
1. **只有一份数据**：布局、布线、DRC、Gerber、KiCad、EasyEDA 全部读写同一个 Board，
   不允许各输出器自带一套偏移逻辑。
2. **单位 mm、角度度**，序列化保留 4 位小数，保证 freeze 的 SHA-256 可复现。
3. **可回读**：`Board.load(dump)` 必须与写出前逐字段等价（由 tests 保证），
   这是「写完必读回」纪律的落点。
4. **坐标绝对化**：封装内部坐标只在 `FootprintDef` 里存在，Board 上每个焊盘都是绝对坐标，
   避免「旋转/镜像/翻面」三套变换在检查器里重现。

板级 JSON 结构（节选）::

    {
      "schema": "pcbforge/board/1",
      "name": "esp32-sensor",
      "stackup": {...},
      "outline": {"points": [[0,0],[40,0],[40,30],[0,30]], "corners_radius": 1.0},
      "rules": {"profit": "jlc-standard", "netclasses": {...}, "overrides": {}},
      "footprints": [{"ref":"U1","fp":"QFN-32","x":12.0,"y":15.0,"angle":0,"side":"top",
                      "value":"ESP32-C3","mpn":"ESP32-C3FN4","pads":{"1":"3V3", ...}}],
      "tracks": [{"net":"GND","layer":"F.Cu","width":0.3,"points":[[1,2],[3,4]]}],
      "vias": [{"net":"GND","x":1,"y":2,"drill":0.3,"size":0.6}],
      "zones": [...], "texts": [...], "holes": [...],
      "meta": {"created": "...", "generator": "pcbforge", "phase": "P6"}
    }
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Sequence

from . import geom
from .geom import BBox, Capsule, Disk, Poly, Shape

SCHEMA = "pcbforge/board/1"

# 铜层顺序（外层 → 内层 → 外层）
COPPER_ORDER: dict[int, list[str]] = {
    1: ["F.Cu"],
    2: ["F.Cu", "B.Cu"],
    4: ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
    6: ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"],
    8: ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "In5.Cu", "In6.Cu", "B.Cu"],
}
TECH_LAYERS = ["F.SilkS", "B.SilkS", "F.Mask", "B.Mask", "F.Paste", "B.Paste",
               "Edge.Cuts", "F.Fab", "B.Fab"]


def copper_layers(n: int) -> list[str]:
    if n in COPPER_ORDER:
        return list(COPPER_ORDER[n])
    out = ["F.Cu"] + [f"In{i}.Cu" for i in range(1, n - 1)] + ["B.Cu"]
    return out


def layer_side(layer: str) -> str:
    return "bottom" if layer.startswith("B.") else "top"


def other_side(side: str) -> str:
    return "bottom" if side == "top" else "top"


def round4(v: float) -> float:
    return round(float(v) + 0.0, 4)


def parse_outline(raw: Any) -> tuple[list[tuple[float, float]], float]:
    """宽容解析 board.json 的板框（v1.3 及更早版本出现过 bbox 宽=0 的真实事故）。

    接受的形态：
    * ``{"points": [[x, y], ...], "corners_radius": 1.0}``（当前格式）
    * ``{"points": [{"x": ..., "y": ...}, ...]}``
    * 裸点列表 ``[[x, y], ...]``（早期手工/脚本生成的 board.json）
    * 字符串数字（``"122.0"``），YAML/CSV 转换时常见

    任何单点解析失败都**跳过该点**而不是整块板报错；至少保留能解析的点，
    由调用方在 3 点以下时走 DRC 的 ``outline_missing`` 判据。这样即使板框数据
    有局部损坏，面板/渲染也不会退化成 0×0 或直接崩溃。
    """
    if isinstance(raw, dict):
        pts = raw.get("points")
        if pts is None:
            pts = raw.get("vertices")
        try:
            radius = float(raw.get("corners_radius") or 0.0)
        except (TypeError, ValueError):
            radius = 0.0
    else:
        pts = raw
        radius = 0.0
    out: list[tuple[float, float]] = []
    for p in pts or []:
        try:
            if isinstance(p, dict):
                x, y = p.get("x"), p.get("y")
            elif isinstance(p, (list, tuple)) and len(p) >= 2:
                x, y = p[0], p[1]
            else:
                continue
            x, y = float(x), float(y)
            if math.isfinite(x) and math.isfinite(y):
                out.append((x, y))
        except (TypeError, ValueError, IndexError):
            continue
    return out, radius


# --------------------------------------------------------------------------- #
# 焊盘
# --------------------------------------------------------------------------- #
@dataclass
class Pad:
    """封装内部的焊盘定义（局部坐标，原点=封装锚点）。"""
    num: str
    x: float
    y: float
    w: float
    h: float | None = None          # None → 与 w 相同（圆/方）
    shape: str = "round"            # round | rect | oval | roundrect | poly
    drill: float = 0.0
    pad_type: str = "smd"           # smd | thru | npth
    angle: float = 0.0              # 相对封装的角度
    roundrect_ratio: float = 0.25
    poly: list = field(default_factory=list)
    mask_margin: float | None = None

    @property
    def height(self) -> float:
        return self.w if self.h is None else self.h

    def shape_geom(self, absolute: tuple[float, float], angle: float,
                   side: str = "top") -> tuple[Shape, list[str]]:
        """返回 (形状, 生效铜层)。absolute/angle 为焊盘在板上的绝对位姿。"""
        w = self.w
        h = self.height
        layers = [f"{'F' if side == 'top' else 'B'}.Cu"] if self.pad_type == "smd" else ["*.Cu"]
        if self.pad_type == "npth":
            layers = []
        if self.shape == "poly" and self.poly:
            pts = [geom.rotate((absolute[0] + p[0] - self.x, absolute[1] + p[1] - self.y), angle, absolute)
                   for p in self.poly]
            return Poly(tuple(pts)), layers
        if self.shape == "round" and abs(w - h) < 1e-6:
            return Disk(absolute[0], absolute[1], w / 2.0), layers
        if self.shape == "oval" or (self.shape == "round" and abs(w - h) > 1e-6):
            # 长轴方向的胶囊
            if w >= h:
                a = (absolute[0] - (w - h) / 2.0, absolute[1])
                b = (absolute[0] + (w - h) / 2.0, absolute[1])
                return Capsule(geom.rotate(a, angle, absolute), geom.rotate(b, angle, absolute), h / 2.0), layers
            a = (absolute[0], absolute[1] - (h - w) / 2.0)
            b = (absolute[0], absolute[1] + (h - w) / 2.0)
            return Capsule(geom.rotate(a, angle, absolute), geom.rotate(b, angle, absolute), w / 2.0), layers
        if self.shape == "roundrect":
            r = min(self.roundrect_ratio * min(w, h), min(w, h) / 2.0)
            pts = _roundrect_local(w, h, r)
            pts = [geom.rotate((absolute[0] + dx, absolute[1] + dy), angle, absolute)
                   for dx, dy in pts]
            return Poly(tuple(pts)), layers
        # rect
        pts = [(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]
        pts = [geom.rotate((absolute[0] + dx, absolute[1] + dy), angle, absolute)
               for dx, dy in pts]
        return Poly(tuple(pts)), layers

    def to_dict(self) -> dict:
        d = {"num": str(self.num), "x": round4(self.x), "y": round4(self.y), "w": round4(self.w),
             "shape": self.shape}
        if self.h is not None:
            d["h"] = round4(self.h)
        if self.drill:
            d["drill"] = round4(self.drill)
        if self.pad_type != "smd":
            d["pad_type"] = self.pad_type
        if self.angle:
            d["angle"] = round4(self.angle)
        if self.shape == "roundrect":
            d["roundrect_ratio"] = self.roundrect_ratio
        if self.poly:
            d["poly"] = [[round4(p[0]), round4(p[1])] for p in self.poly]
        if self.mask_margin is not None:
            d["mask_margin"] = round4(self.mask_margin)
        return d

    @staticmethod
    def from_dict(d: dict) -> "Pad":
        return Pad(num=str(d.get("num", "")), x=float(d.get("x", 0)), y=float(d.get("y", 0)),
                   w=float(d.get("w", 1.0)), h=None if d.get("h") is None else float(d["h"]),
                   shape=d.get("shape", "round"), drill=float(d.get("drill", 0.0)),
                   pad_type=d.get("pad_type", "smd"), angle=float(d.get("angle", 0.0)),
                   roundrect_ratio=float(d.get("roundrect_ratio", 0.25)),
                   poly=[tuple(p) for p in d.get("poly") or []],
                   mask_margin=d.get("mask_margin"))


def _roundrect_local(w: float, h: float, r: float, n: int = 4) -> list[tuple[float, float]]:
    key = (round(w, 6), round(h, 6), round(r, 6), n)
    hit = _ROUNDRECT_CACHE.get(key)
    if hit is not None:
        return hit
    hw, hh = w / 2.0, h / 2.0
    pts: list[tuple[float, float]] = []
    for cx, cy, start in ((hw - r, hh - r, 0.0), (-hw + r, hh - r, 90.0),
                          (-hw + r, -hh + r, 180.0), (hw - r, -hh + r, 270.0)):
        for i in range(n + 1):
            a = math.radians(start + 90.0 * i / n)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    _ROUNDRECT_CACHE[key] = pts
    return pts


_ROUNDRECT_CACHE: dict[tuple, list[tuple[float, float]]] = {}


# --------------------------------------------------------------------------- #
# 封装定义与实例
# --------------------------------------------------------------------------- #
@dataclass
class FootprintDef:
    """封装库定义。pads 用局部坐标；courtyard 为 (w,h) 或 None。"""
    name: str
    pads: list[Pad] = field(default_factory=list)
    courtyard: tuple[float, float] | None = None
    silk: list[list[tuple[float, float]]] = field(default_factory=list)
    body: tuple[float, float] | None = None
    height: float = 1.0
    tags: list[str] = field(default_factory=list)

    def pad_by_num(self, num: str) -> Pad | None:
        for p in self.pads:
            if str(p.num) == str(num):
                return p
        return None

    def to_dict(self) -> dict:
        return {"name": self.name, "pads": [p.to_dict() for p in self.pads],
                "courtyard": list(self.courtyard) if self.courtyard else None,
                "silk": [[[round4(p[0]), round4(p[1])] for p in line] for line in self.silk],
                "body": list(self.body) if self.body else None,
                "height": self.height, "tags": self.tags}

    @staticmethod
    def from_dict(d: dict) -> "FootprintDef":
        return FootprintDef(name=d["name"], pads=[Pad.from_dict(p) for p in d.get("pads") or []],
                            courtyard=tuple(d["courtyard"]) if d.get("courtyard") else None,
                            silk=[[tuple(p) for p in line] for line in d.get("silk") or []],
                            body=tuple(d["body"]) if d.get("body") else None,
                            height=float(d.get("height", 1.0)), tags=list(d.get("tags") or []))


@dataclass
class PlacedPad:
    """布好局之后板上的焊盘（绝对坐标 + 网络）。DRC 只认这个。"""
    ref: str
    num: str
    net: str
    x: float
    y: float
    w: float
    h: float
    shape: str
    drill: float
    pad_type: str
    angle: float
    layers: list[str]
    pad: Pad
    side: str = "top"

    def shape_geom(self) -> Shape:
        return self.pad.shape_geom((self.x, self.y), self.angle, self.side)[0]

    def bbox(self) -> BBox:
        return self.shape_geom().bbox()

    def on_layer(self, layer: str) -> bool:
        return "*.Cu" in self.layers or layer in self.layers


@dataclass
class Footprint:
    ref: str
    fp: str                      # 封装名（去封装库里查）
    x: float
    y: float
    angle: float = 0.0
    side: str = "top"            # top | bottom
    value: str = ""
    mpn: str = ""
    locked: bool = False
    pads: dict[str, str] = field(default_factory=dict)   # num -> net
    props: dict[str, Any] = field(default_factory=dict)
    _def: FootprintDef | None = field(default=None, repr=False, compare=False)
    _cache_key: tuple | None = field(default=None, repr=False, compare=False)
    _cache_pads: list | None = field(default=None, repr=False, compare=False)

    def attach(self, fpdef: FootprintDef) -> "Footprint":
        self._def = fpdef
        self._cache_key = None
        self._cache_pads = None
        return self

    def definition(self) -> FootprintDef:
        if self._def is None:
            raise KeyError(f"封装 {self.ref}:{self.fp} 未装载定义")
        return self._def

    def place_pads(self) -> list[PlacedPad]:
        """板上的绝对焊盘。带缓存：布局/布线/DRC 会反复调用，坐标没变就直接返回。"""
        key = (round(self.x, 6), round(self.y, 6), round(self.angle, 6), self.side,
               tuple(sorted(self.pads.items())))
        if self._cache_key == key and self._cache_pads is not None:
            return self._cache_pads
        d = self.definition()
        out: list[PlacedPad] = []
        for pad in d.pads:
            gx, gy = geom.local_to_global((pad.x, pad.y), (self.x, self.y), self.angle)
            pa = pad.angle + self.angle
            if self.side == "bottom":
                gy = self.y - (gy - self.y)          # 镜像 Y
                pa = -pa
            nets = self.pads.get(str(pad.num), "")
            shape, layers = pad.shape_geom((gx, gy), pa, self.side)
            out.append(PlacedPad(ref=self.ref, num=str(pad.num), net=nets or "NO_NET",
                                 x=gx, y=gy, w=pad.w, h=pad.height, shape=pad.shape,
                                 drill=pad.drill, pad_type=pad.pad_type, angle=pa,
                                 layers=layers, pad=pad, side=self.side))
        self._cache_key = key
        self._cache_pads = out
        return out

    def courtyard_bbox(self) -> BBox:
        d = self.definition()
        if d.courtyard:
            w, h = d.courtyard
            pts = [(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]
        else:
            b = BBox.from_points([(p.x - p.w / 2, p.y - p.height / 2) for p in d.pads] or [(0, 0)])
            pts = [(b.x0, b.y0), (b.x1, b.y0), (b.x1, b.y1), (b.x0, b.y1)]
        g = [geom.rotate((self.x + dx, self.y + dy), self.angle, (self.x, self.y)) for dx, dy in pts]
        b = BBox.from_points(g)
        if self.side == "bottom":
            b = BBox(b.x0, 2 * self.y - b.y1, b.x1, 2 * self.y - b.y0)
        return b

    def anchor(self) -> tuple[float, float]:
        return (self.x, self.y)

    def to_dict(self) -> dict:
        d = {"ref": self.ref, "fp": self.fp, "x": round4(self.x), "y": round4(self.y),
             "angle": round4(self.angle % 360.0), "side": self.side,
             "value": self.value, "mpn": self.mpn}
        if self.locked:
            d["locked"] = True
        d["pads"] = {k: v for k, v in sorted(self.pads.items()) if v}
        if self.props:
            d["props"] = dict(self.props)
        return d

    @staticmethod
    def from_dict(d: dict) -> "Footprint":
        return Footprint(ref=d["ref"], fp=d["fp"], x=float(d["x"]), y=float(d["y"]),
                         angle=float(d.get("angle", 0.0)), side=d.get("side", "top"),
                         value=d.get("value", ""), mpn=d.get("mpn", ""),
                         locked=bool(d.get("locked", False)),
                         pads={str(k): str(v) for k, v in (d.get("pads") or {}).items()},
                         props=dict(d.get("props") or {}))


# --------------------------------------------------------------------------- #
# 走线 / 过孔 / 铜皮 / 文字 / 孔
# --------------------------------------------------------------------------- #
@dataclass
class Track:
    net: str
    layer: str
    width: float
    points: list[tuple[float, float]]
    neckdown: bool = False        # 是否因细间距引脚做过「降宽出线」

    def segments(self) -> list[tuple[tuple[float, float], tuple[float, float]]]:
        return [(self.points[i], self.points[i + 1]) for i in range(len(self.points) - 1)]

    def shapes(self) -> list[Capsule]:
        return [Capsule(a, b, self.width / 2.0) for a, b in self.segments()]

    def length(self) -> float:
        return geom.path_length(self.points)

    def bbox(self) -> BBox:
        b = BBox.from_points(self.points)
        return b.inflate(self.width / 2.0)

    def to_dict(self) -> dict:
        d = {"net": self.net, "layer": self.layer, "width": round4(self.width),
             "points": [[round4(p[0]), round4(p[1])] for p in self.points]}
        if self.neckdown:
            d["neckdown"] = True
        return d

    @staticmethod
    def from_dict(d: dict) -> "Track":
        return Track(net=d.get("net", "NO_NET"), layer=d["layer"], width=float(d["width"]),
                     points=[(float(p[0]), float(p[1])) for p in d["points"]],
                     neckdown=bool(d.get("neckdown", False)))


@dataclass
class Via:
    net: str
    x: float
    y: float
    drill: float = 0.3
    size: float = 0.6
    layers: tuple[str, str] = ("F.Cu", "B.Cu")
    stitch: bool = False

    def shape(self) -> Disk:
        return Disk(self.x, self.y, self.size / 2.0)

    def hole(self) -> Disk:
        return Disk(self.x, self.y, self.drill / 2.0)

    def bbox(self) -> BBox:
        return self.shape().bbox()

    def to_dict(self) -> dict:
        d = {"net": self.net, "x": round4(self.x), "y": round4(self.y),
             "drill": round4(self.drill), "size": round4(self.size)}
        if self.layers != ("F.Cu", "B.Cu"):
            d["layers"] = list(self.layers)
        if self.stitch:
            d["stitch"] = True
        return d

    @staticmethod
    def from_dict(d: dict) -> "Via":
        return Via(net=d.get("net", "NO_NET"), x=float(d["x"]), y=float(d["y"]),
                   drill=float(d.get("drill", 0.3)), size=float(d.get("size", 0.6)),
                   layers=tuple(d.get("layers") or ("F.Cu", "B.Cu")), stitch=bool(d.get("stitch", False)))


@dataclass
class Zone:
    net: str
    layer: str
    points: list[tuple[float, float]] = field(default_factory=list)
    priority: int = 0
    kind: str = "pour"            # pour | keepout | solid
    clearance: float | None = None
    thermal: bool = True
    min_width: float = 0.2
    keep_islands: bool = False
    filled: list = field(default_factory=list)   # 填充结果：[[x,y],...] 外轮廓 + 孔（后处理生成）

    def poly(self) -> Poly:
        return Poly(tuple(self.points))

    def bbox(self) -> BBox:
        return BBox.from_points(self.points)

    def to_dict(self) -> dict:
        d = {"net": self.net, "layer": self.layer, "kind": self.kind,
             "points": [[round4(p[0]), round4(p[1])] for p in self.points],
             "priority": self.priority}
        if self.clearance is not None:
            d["clearance"] = round4(self.clearance)
        if not self.thermal:
            d["thermal"] = False
        if self.keep_islands:
            d["keep_islands"] = True
        if self.filled:
            d["filled"] = [[[round4(p[0]), round4(p[1])] for p in ring] for ring in self.filled]
        return d

    @staticmethod
    def from_dict(d: dict) -> "Zone":
        return Zone(net=d.get("net", "GND"), layer=d["layer"], kind=d.get("kind", "pour"),
                    points=[(float(p[0]), float(p[1])) for p in d.get("points") or []],
                    priority=int(d.get("priority", 0)),
                    clearance=d.get("clearance"), thermal=bool(d.get("thermal", True)),
                    keep_islands=bool(d.get("keep_islands", False)),
                    filled=[[(float(p[0]), float(p[1])) for p in ring] for ring in d.get("filled") or []])


@dataclass
class BoardText:
    text: str
    layer: str
    x: float
    y: float
    size: float = 1.0
    angle: float = 0.0
    mirror: bool = False

    def bbox(self) -> BBox:
        w = max(0.6, 0.62 * self.size * max(1, len(self.text))) * math.cos(math.radians(self.angle)) \
            + 1.2 * self.size * abs(math.sin(math.radians(self.angle)))
        h = 1.2 * self.size
        return BBox(self.x - w / 2, self.y - h / 2, self.x + w / 2, self.y + h / 2)

    def to_dict(self) -> dict:
        return {"text": self.text, "layer": self.layer, "x": round4(self.x), "y": round4(self.y),
                "size": round4(self.size), "angle": round4(self.angle), "mirror": self.mirror}

    @staticmethod
    def from_dict(d: dict) -> "BoardText":
        return BoardText(text=d["text"], layer=d["layer"], x=float(d["x"]), y=float(d["y"]),
                         size=float(d.get("size", 1.0)), angle=float(d.get("angle", 0.0)),
                         mirror=bool(d.get("mirror", False)))


@dataclass
class Hole:
    x: float
    y: float
    d: float
    plated: bool = False
    role: str = "mount"          # mount | tooling | fiducial | slot

    def bbox(self) -> BBox:
        return BBox(self.x - self.d / 2, self.y - self.d / 2, self.x + self.d / 2, self.y + self.d / 2)

    def to_dict(self) -> dict:
        return {"x": round4(self.x), "y": round4(self.y), "d": round4(self.d),
                "plated": self.plated, "role": self.role}

    @staticmethod
    def from_dict(d: dict) -> "Hole":
        return Hole(x=float(d["x"]), y=float(d["y"]), d=float(d["d"]),
                    plated=bool(d.get("plated", False)), role=d.get("role", "mount"))


# --------------------------------------------------------------------------- #
# 叠层
# --------------------------------------------------------------------------- #
@dataclass
class StackLayer:
    name: str
    kind: str            # copper | dielectric | silkscreen | mask
    thickness: float     # mm
    material: str = "CU"
    er: float = 4.3
    loss_tangent: float = 0.02

    def to_dict(self) -> dict:
        return {"name": self.name, "kind": self.kind, "thickness": round4(self.thickness),
                "material": self.material, "er": self.er, "loss_tangent": self.loss_tangent}

    @staticmethod
    def from_dict(d: dict) -> "StackLayer":
        return StackLayer(name=d["name"], kind=d["kind"], thickness=float(d["thickness"]),
                          material=d.get("material", "CU"), er=float(d.get("er", 4.3)),
                          loss_tangent=float(d.get("loss_tangent", 0.02)))


@dataclass
class Stackup:
    layers: list[StackLayer]
    copper_weight_oz: float = 1.0
    thickness_mm: float = 1.6
    material: str = "FR4"
    er: float = 4.3

    @staticmethod
    def simple(n_copper: int = 2, thickness: float = 1.6, er: float = 4.3,
               dielectric: float | None = None) -> "Stackup":
        """生成对称叠层：外层铜 35μm，介质按总厚均分。"""
        names = copper_layers(n_copper)
        cu = 0.035
        n_diel = n_copper - 1
        diel_total = thickness - n_copper * cu
        d = dielectric if dielectric else diel_total / max(1, n_diel)
        layers: list[StackLayer] = []
        for i, nm in enumerate(names):
            layers.append(StackLayer(nm, "copper", cu))
            if i < n_diel:
                layers.append(StackLayer(f"dielectric-{i + 1}", "dielectric", d, "FR4", er))
        return Stackup(layers=layers, thickness_mm=thickness, er=er)

    def copper(self) -> list[str]:
        return [l.name for l in self.layers if l.kind == "copper"]

    def layer(self, name: str) -> StackLayer | None:
        for l in self.layers:
            if l.name == name:
                return l
        return None

    def dielectric_above(self, copper: str) -> float:
        """铜层到其上方参考平面的介质厚度（对外层=到第一个内层）。"""
        idx = [k for k, l in enumerate(self.layers) if l.name == copper]
        if not idx:
            return 0.2
        idx = idx[0]
        for k in range(idx - 1, -1, -1):
            if self.layers[k].kind == "dielectric":
                return self.layers[k].thickness
        for k in range(idx + 1, len(self.layers)):
            if self.layers[k].kind == "dielectric":
                return self.layers[k].thickness
        return 0.2

    def distance_to_plane(self, copper: str) -> float:
        return self.dielectric_above(copper)

    def to_dict(self) -> dict:
        return {"layers": [l.to_dict() for l in self.layers],
                "copper_weight_oz": self.copper_weight_oz,
                "thickness_mm": self.thickness_mm, "material": self.material, "er": self.er}

    @staticmethod
    def from_dict(d: dict) -> "Stackup":
        return Stackup(layers=[StackLayer.from_dict(x) for x in d.get("layers") or []],
                       copper_weight_oz=float(d.get("copper_weight_oz", 1.0)),
                       thickness_mm=float(d.get("thickness_mm", 1.6)),
                       material=d.get("material", "FR4"), er=float(d.get("er", 4.3)))


# --------------------------------------------------------------------------- #
# 板
# --------------------------------------------------------------------------- #
@dataclass
class Board:
    name: str = "board"
    stackup: Stackup = field(default_factory=Stackup.simple)
    outline: list[tuple[float, float]] = field(default_factory=list)
    corners_radius: float = 0.0
    footprints: list[Footprint] = field(default_factory=list)
    tracks: list[Track] = field(default_factory=list)
    vias: list[Via] = field(default_factory=list)
    zones: list[Zone] = field(default_factory=list)
    texts: list[BoardText] = field(default_factory=list)
    holes: list[Hole] = field(default_factory=list)
    nets: dict[str, int] = field(default_factory=dict)       # name -> pin count
    rules: dict[str, Any] = field(default_factory=dict)
    route: dict[str, Any] = field(default_factory=dict)      # route.policy / 上次布线统计
    meta: dict[str, Any] = field(default_factory=dict)
    # 1.6.0：可解释功能分区结果（`pcbforge modules --apply` 写入）。
    # 为空时**不写进 board.json**，保证旧工程的序列化结果逐字节不变。
    modules: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    # ---- 基本属性 ---------------------------------------------------------
    @property
    def layers(self) -> list[str]:
        return self.stackup.copper()

    def layer_count(self) -> int:
        return len(self.layers)

    def bbox(self) -> BBox:
        if self.outline:
            return BBox.from_points(self.outline)
        return BBox(0, 0, 0, 0)

    def footprint_bbox(self) -> BBox:
        """所有器件 courtyard 的并集；板框缺失/退化时的几何兜底。"""
        boxes = [f.courtyard_bbox() for f in self.footprints]
        if not boxes:
            return BBox(0, 0, 0, 0)
        out = boxes[0]
        for b in boxes[1:]:
            out = out.union(b)
        return out

    def outline_size(self) -> tuple[float, float, str]:
        """返回 (宽, 高, 来源)。永远不会因为 outline 解析失败而返回 ``(0, h)``。

        兜底顺序：板框 bbox → 器件 courtyard 并集 → 空板的 spec 尺寸（由调用方补）。
        这是对真实事故 ``sc2027-threadneedle`` 板框宽算成 0 的引擎侧修复：
        调用方拿到 ``source='footprints'`` 时应在 UI 里明确标注「按器件范围估算」，
        而不是把 0 当成板的真实宽度。
        """
        bb = self.bbox()
        if bb.w > 1e-6 and bb.h > 1e-6:
            return bb.w, bb.h, "outline"
        fb = self.footprint_bbox()
        if fb.w > 1e-6 and fb.h > 1e-6:
            return fb.w, fb.h, "footprints"
        return 0.0, 0.0, "none"

    def fp(self, ref: str) -> Footprint | None:
        for f in self.footprints:
            if f.ref == ref:
                return f
        return None

    def all_pads(self) -> list[PlacedPad]:
        out: list[PlacedPad] = []
        for f in self.footprints:
            try:
                out.extend(f.place_pads())
            except KeyError:
                # 未装载封装库（例如只读 board.json 做统计）时跳过，不让整块板炸掉
                continue
        return out

    def pads_of(self, net: str) -> list[PlacedPad]:
        return [p for p in self.all_pads() if p.net == net]

    def net_names(self) -> list[str]:
        s = set(self.nets)
        for t in self.tracks:
            s.add(t.net)
        for v in self.vias:
            s.add(v.net)
        for p in self.all_pads():
            s.add(p.net)
        s.discard("")
        s.discard("NO_NET")
        return sorted(s)

    def track_length(self, net: str | None = None) -> float:
        return sum(t.length() for t in self.tracks if net is None or t.net == net)

    # ---- 序列化 -----------------------------------------------------------
    def to_dict(self) -> dict:
        d = {
            "schema": SCHEMA,
            "name": self.name,
            "stackup": self.stackup.to_dict(),
            "outline": {"points": [[round4(p[0]), round4(p[1])] for p in self.outline],
                        "corners_radius": round4(self.corners_radius)},
            "footprints": [f.to_dict() for f in sorted(self.footprints, key=lambda f: f.ref)],
            "tracks": [t.to_dict() for t in self.tracks],
            "vias": [v.to_dict() for v in self.vias],
            "zones": [z.to_dict() for z in self.zones],
            "texts": [t.to_dict() for t in self.texts],
            "holes": [h.to_dict() for h in self.holes],
            "nets": {k: int(v) for k, v in sorted(self.nets.items())},
            "rules": self.rules,
            **({"route": self.route} if self.route else {}),
            "meta": self.meta,
            **({"modules": self.modules} if self.modules else {}),
        }
        if self.problems:
            d["problems"] = list(self.problems)
        return d

    def dumps(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2, sort_keys=False)

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            f.write(self.dumps())

    @staticmethod
    def from_dict(d: dict, lib=None) -> "Board":
        outline, corners_radius = parse_outline(d.get("outline"))
        b = Board(
            name=d.get("name", "board"),
            stackup=Stackup.from_dict(d.get("stackup") or Stackup.simple().to_dict()),
            outline=outline,
            corners_radius=corners_radius,
            footprints=[Footprint.from_dict(x) for x in d.get("footprints") or []],
            tracks=[Track.from_dict(x) for x in d.get("tracks") or []],
            vias=[Via.from_dict(x) for x in d.get("vias") or []],
            zones=[Zone.from_dict(x) for x in d.get("zones") or []],
            texts=[BoardText.from_dict(x) for x in d.get("texts") or []],
            holes=[Hole.from_dict(x) for x in d.get("holes") or []],
            nets={str(k): int(v) for k, v in (d.get("nets") or {}).items()},
            rules=dict(d.get("rules") or {}),
            route=dict(d.get("route") or {}),
            meta=dict(d.get("meta") or {}),
            modules=list(d.get("modules") or []),
            problems=list(d.get("problems") or []),
        )
        if lib is not None:
            b.attach_library(lib)
        return b

    @staticmethod
    def load(path: str, lib=None) -> "Board":
        with open(path, encoding="utf-8") as f:
            return Board.from_dict(json.load(f), lib=lib)

    def attach_library(self, lib) -> "Board":
        for f in self.footprints:
            try:
                f.attach(lib.get(f.fp))
            except KeyError:
                self.problems.append(f"缺少封装定义：{f.fp}（{f.ref}）")
        return self

    # ---- 便捷构造 ---------------------------------------------------------
    def add_footprint(self, ref: str, fp: str, x: float, y: float, angle: float = 0.0,
                      side: str = "top", value: str = "", mpn: str = "",
                      pads: dict[str, str] | None = None, lib=None) -> Footprint:
        f = Footprint(ref=ref, fp=fp, x=x, y=y, angle=angle, side=side, value=value,
                      mpn=mpn, pads=dict(pads or {}))
        if lib is not None:
            f.attach(lib.get(fp))
        self.footprints.append(f)
        return f

    def copy(self) -> "Board":
        return Board.from_dict(json.loads(self.dumps()))

    def stats(self) -> dict:
        try:
            pads = self.all_pads()
        except KeyError:
            pads = []                    # 未装载封装库时仍能给出结构统计
        return {
            "footprints": len(self.footprints),
            "pads": len(pads),
            "nets": len(self.net_names()),
            "tracks": len(self.tracks),
            "vias": len(self.vias),
            "zones": len(self.zones),
            "track_length_mm": round(self.track_length(), 3),
            "unrouted_nets": len([n for n in self.net_names() if not any(t.net == n for t in self.tracks)
                                  and len([p for p in pads if p.net == n]) > 1]),
            "layers": self.layer_count(),
        }
