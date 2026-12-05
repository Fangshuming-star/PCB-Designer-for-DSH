"""封装库：参数化生成 + 名字解析 + 自定义 JSON 导入。

设计取舍
--------
* **不做「大而全」的封装库**：只内置最常用、能算准的 30 来种；其余走 `generic()` 兜底，
  并把「用了兜底封装」记进 `problems`，在 P4/P6 门控里必须人工确认 —— 宁可显式报警，不静默画错。
* 焊盘尺寸取 IPC-7351B 名义值（与 KiCad 官方库同源的常见数值），已在 `LAND` 表里标注。
  焊盘补偿统一按「中等密度（Nominal）」等级，手册第 15 章要求全板统一密度等级。
* 每个封装给出 courtyard（器件占位）与丝印外框，布局合法化与丝印检查都用它。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable

from .model import FootprintDef, Pad
from . import geom


def _rect_silk(w: float, h: float, margin: float = 0.1) -> list[list[tuple[float, float]]]:
    w2, h2 = w / 2 + margin, h / 2 + margin
    return [[(-w2, -h2), (w2, -h2), (w2, h2), (-w2, h2), (-w2, -h2)]]


def _pin1_dot(x: float, y: float, r: float = 0.12) -> list[tuple[float, float]]:
    return geom.circle_poly(x, y, r, 10)


def _fp(name: str, pads: list[Pad], body: tuple[float, float], height: float = 1.0,
        courtyard_margin: float = 0.25, tags: Iterable[str] = ()) -> FootprintDef:
    bw, bh = body
    silk = _rect_silk(bw, bh)
    # courtyard 必须覆盖**焊盘**，不能只按本体算：QFN/LQFP 的引脚伸出本体 0.8–1.5 mm，
    # 只按本体给占位会让别人的焊盘压到它身上（真实事故）。
    hx, hy = bw / 2.0, bh / 2.0
    for p in pads:
        hx = max(hx, abs(p.x) + p.w / 2.0)
        hy = max(hy, abs(p.y) + p.height / 2.0)
    return FootprintDef(name=name, pads=pads,
                        courtyard=(2 * hx + 2 * courtyard_margin, 2 * hy + 2 * courtyard_margin),
                        silk=silk, body=body, height=height, tags=list(tags))


# --------------------------------------------------------------------------- #
# 片式元件：IPC-7351B 名义值（pad_w, pad_h, 中心距）
# --------------------------------------------------------------------------- #
LAND = {
    "0201": (0.30, 0.35, 0.60, 0.6, 0.3),
    "0402": (0.54, 0.64, 1.02, 1.0, 0.5),
    "0603": (0.80, 0.95, 1.65, 1.6, 0.8),
    "0805": (1.025, 1.40, 1.90, 2.0, 1.25),
    "1206": (1.15, 1.80, 2.90, 3.2, 1.6),
    "1210": (1.15, 2.65, 2.90, 3.2, 2.5),
    "2010": (1.15, 2.65, 4.60, 5.0, 2.5),
    "2512": (1.30, 3.40, 5.20, 6.3, 3.2),
}


def chip(imperial: str, prefix: str = "C") -> FootprintDef:
    pw, ph, pitch, bw, bh = LAND[imperial]
    pads = [
        Pad("1", -pitch / 2, 0, pw, ph, "roundrect", 0, "smd", roundrect_ratio=0.25),
        Pad("2", pitch / 2, 0, pw, ph, "roundrect", 0, "smd", roundrect_ratio=0.25),
    ]
    d = _fp(f"{prefix}_{imperial}", pads, (bw, bh), height=0.5, tags=["passive", "chip", imperial])
    return d


# --------------------------------------------------------------------------- #
# 分立器件
# --------------------------------------------------------------------------- #
def sot23(pins: int = 3) -> FootprintDef:
    """SOT-23 / SOT-23-6。引脚 1 左上，逆时针。"""
    rows = 1 if pins == 3 else 2
    pads: list[Pad] = []
    y = 0.95
    if pins == 3:
        pads = [Pad("1", -0.95, y, 0.9, 0.8, "roundrect"),
                Pad("2", -0.95, -y, 0.9, 0.8, "roundrect"),
                Pad("3", 0.95, 0.0, 0.9, 0.8, "roundrect")]
    else:
        ys = [0.95, 0.0, -0.95]
        n = 0
        for i in range(3):
            n += 1
            pads.append(Pad(str(n), -0.95, ys[i], 0.9, 0.65, "roundrect"))
        for i in range(3):
            n += 1
            pads.append(Pad(str(n), 0.95, ys[2 - i], 0.9, 0.65, "roundrect"))
    return _fp(f"SOT-23-{pins}", pads, (2.9, 1.6 if pins == 3 else 1.6), 1.1, tags=["sot"])


def sot223() -> FootprintDef:
    # 引脚顺序：1(左) 2(中) 3(右) 在下方；4 为大散热焊盘（在上方）
    pads = [Pad("1", -2.3, -3.25, 2.0, 1.5, "roundrect"),
            Pad("2", 0.0, -3.25, 2.0, 1.5, "roundrect"),
            Pad("3", 2.3, -3.25, 2.0, 1.5, "roundrect"),
            Pad("4", 0.0, 3.25, 3.8, 2.0, "roundrect")]
    return _fp("SOT-223", pads, (6.5, 7.0), 1.8, tags=["sot", "power"])


def sod123() -> FootprintDef:
    return _fp("SOD-123", [Pad("1", -1.65, 0, 1.2, 1.0, "roundrect"),
                           Pad("2", 1.65, 0, 1.2, 1.0, "roundrect")], (2.7, 1.6), 1.0,
               tags=["diode"])


def sma() -> FootprintDef:
    return _fp("SMA", [Pad("1", -2.0, 0, 1.8, 1.6, "roundrect"),
                       Pad("2", 2.0, 0, 1.8, 1.6, "roundrect")], (4.3, 2.6), 2.3, tags=["diode"])


def smb() -> FootprintDef:
    return _fp("SMB", [Pad("1", -2.4, 0, 2.0, 2.0, "roundrect"),
                       Pad("2", 2.4, 0, 2.0, 2.0, "roundrect")], (5.3, 3.4), 2.4, tags=["diode"])


# --------------------------------------------------------------------------- #
# 有引线 IC
# --------------------------------------------------------------------------- #
def soic(n: int, wide: bool = False) -> FootprintDef:
    pitch = 1.27
    half = pitch * (n / 2 - 1) / 2
    x = 2.7 if not wide else 4.4
    per = n // 2
    pads = []
    # 1..per 在左侧自上而下，per+1..n 在右侧自下而上（标准 SOIC 引脚序）
    # 注意：左侧焊盘**长边沿 X**（1.55），短边沿 Y（0.6）；写反会让相邻引脚在 Y 上重叠
    for i in range(per):
        pads.append(Pad(str(i + 1), -x, half - i * pitch, 1.55, 0.6, "roundrect"))
    for i in range(per):
        pads.append(Pad(str(per + 1 + i), x, -half + i * pitch, 1.55, 0.6, "roundrect"))
    body = (3.9 if not wide else 7.5, max(3.0, n / 2 * pitch))
    return _fp(f"SOIC-{n}", pads, body, 1.75, tags=["soic", "ic"])


def tssop(n: int) -> FootprintDef:
    pitch = 0.65
    half = pitch * (n / 2 - 1) / 2
    per = n // 2
    pads = []
    for i in range(per):
        pads.append(Pad(str(i + 1), -2.9, half - i * pitch, 1.5, 0.45, "roundrect"))
    for i in range(per):
        pads.append(Pad(str(per + 1 + i), 2.9, -half + i * pitch, 1.5, 0.45, "roundrect"))
    body = (4.4, max(3.0, n / 2 * pitch))
    return _fp(f"TSSOP-{n}", pads, body, 1.2, tags=["tssop", "ic"])


def dip(n: int) -> FootprintDef:
    pitch = 2.54
    half = pitch * (n / 2 - 1) / 2
    per = n // 2
    pads = []
    for i in range(per):
        pads.append(Pad(str(i + 1), -3.81, half - i * pitch, 1.6, 1.6, "oval",
                        drill=0.8, pad_type="thru"))
    for i in range(per):
        pads.append(Pad(str(per + 1 + i), 3.81, -half + i * pitch, 1.6, 1.6, "oval",
                        drill=0.8, pad_type="thru"))
    body = (7.0, max(5.0, n / 2 * pitch))
    return _fp(f"DIP-{n}", pads, body, 3.3, tags=["dip", "ic"])


def qfn(n: int, pitch: float, size: float, thermal: bool = True) -> FootprintDef:
    """QFN 四周引脚 + 中心散热焊盘。

    引脚序按 JEDEC 标准：1 号在左上角，从左侧自上而下 → 下边自左向右 →
    右边自下而上 → 上边自右向左（俯视逆时针）。
    """
    per = n // 4
    half = (per - 1) * pitch / 2
    edge = size / 2
    pad_len = 0.8 if pitch >= 0.5 else 0.7
    pads: list[Pad] = []
    for i in range(per):     # 左边：上 → 下
        pads.append(Pad(str(i + 1), -edge - pad_len / 2 + 0.05, half - i * pitch,
                        pad_len, pitch * 0.55, "roundrect"))
    for i in range(per):     # 下边：左 → 右
        pads.append(Pad(str(per + 1 + i), -half + i * pitch, -edge - pad_len / 2 + 0.05,
                        pitch * 0.55, pad_len, "roundrect"))
    for i in range(per):     # 右边：下 → 上
        pads.append(Pad(str(2 * per + 1 + i), edge + pad_len / 2 - 0.05, -half + i * pitch,
                        pad_len, pitch * 0.55, "roundrect"))
    for i in range(per):     # 上边：右 → 左
        pads.append(Pad(str(3 * per + 1 + i), half - i * pitch, edge + pad_len / 2 - 0.05,
                        pitch * 0.55, pad_len, "roundrect"))
    if thermal:
        tp = (size - 2 * (pad_len + 0.3))
        pads.append(Pad("0", 0, 0, max(1.0, tp), max(1.0, tp), "roundrect", 0, "smd",
                        roundrect_ratio=0.15))
    return _fp(f"QFN-{n}-{size:g}x{size:g}", pads, (size, size), 0.85,
               courtyard_margin=0.35, tags=["qfn", "ic", "finepitch"])


def lqfp(n: int, size: float) -> FootprintDef:
    """LQFP：引脚序同 QFN，引脚 1 左上，逆时针。引脚间距按常见封装档位。"""
    per = n // 4
    pitch_tab = {32: 0.8, 44: 0.8, 48: 0.5, 64: 0.5, 100: 0.5, 144: 0.5}
    pitch = pitch_tab.get(n, 0.5)
    half = (per - 1) * pitch / 2
    edge = size / 2
    pad_len = 1.5
    pads: list[Pad] = []
    for i in range(per):
        pads.append(Pad(str(i + 1), -edge - pad_len / 2 + 0.1, half - i * pitch,
                        pad_len, pitch * 0.55, "roundrect"))
    for i in range(per):
        pads.append(Pad(str(per + 1 + i), -half + i * pitch, -edge - pad_len / 2 + 0.1,
                        pitch * 0.55, pad_len, "roundrect"))
    for i in range(per):
        pads.append(Pad(str(2 * per + 1 + i), edge + pad_len / 2 - 0.1, -half + i * pitch,
                        pad_len, pitch * 0.55, "roundrect"))
    for i in range(per):
        pads.append(Pad(str(3 * per + 1 + i), half - i * pitch, edge + pad_len / 2 - 0.1,
                        pitch * 0.55, pad_len, "roundrect"))
    return _fp(f"LQFP-{n}", pads, (size, size), 1.6, courtyard_margin=0.4,
               tags=["lqfp", "ic"])


# --------------------------------------------------------------------------- #
# 连接器 / 机电
# --------------------------------------------------------------------------- #
def pin_header(n: int, pitch: float = 2.54, rows: int = 1) -> FootprintDef:
    """排针。1xN：1 号在下、向上递增（与实物丝印一致）；2xN：奇偶交错。"""
    pads = []
    if rows == 1:
        y0 = -(n - 1) * pitch / 2
        for i in range(n):
            pads.append(Pad(str(i + 1), 0, y0 + i * pitch, 1.7, 1.7,
                            "rect" if i == 0 else "oval", drill=1.0, pad_type="thru"))
        body = (2.54, max(2.54, n * pitch))
        name = f"PIN-1x{n}-2.54"
    else:
        per = (n + 1) // 2
        y0 = -(per - 1) * pitch / 2
        for i in range(per):
            pads.append(Pad(str(2 * i + 1), -pitch / 2, y0 + i * pitch, 1.7, 1.7, "oval",
                            drill=1.0, pad_type="thru"))
        for i in range(n - per):
            pads.append(Pad(str(2 * i + 2), pitch / 2, y0 + i * pitch, 1.7, 1.7, "oval",
                            drill=1.0, pad_type="thru"))
        body = (2 * pitch, max(2.54, per * pitch))
        name = f"PIN-2x{n}-2.54"
    return _fp(name, pads, body, 2.54, courtyard_margin=0.3, tags=["connector", "header"])


def jst_ph(n: int = 2, pitch: float = 2.0) -> FootprintDef:
    """JST-PH 立贴/卧贴通用简化封装（2.0 mm 间距）。"""
    pads = []
    y = (n - 1) * pitch / 2
    for i in range(n):
        pads.append(Pad(str(i + 1), 0, y - i * pitch, 1.0, 1.5, "roundrect", drill=0.9,
                        pad_type="thru"))
    # 两侧固定脚
    pads.append(Pad("MP1", -2.4, 0, 1.2, 1.6, "rect", drill=0.9, pad_type="thru"))
    pads.append(Pad("MP2", 2.4, 0, 1.2, 1.6, "rect", drill=0.9, pad_type="thru"))
    return _fp(f"JST-PH-{n}", pads, (4.5, 2.0 + (n - 1) * pitch), 5.0,
               courtyard_margin=0.4, tags=["connector", "jst"])


def usb_c_16() -> FootprintDef:
    """USB Type-C 16pin 沉板/贴片简化封装（0.5 mm 间距）。"""
    pads: list[Pad] = []
    pitch = 0.5
    x0 = -(15 * pitch) / 2
    for i in range(16):
        pads.append(Pad(str(i + 1), x0 + i * pitch, -2.45, 0.3, 1.15, "roundrect"))
    for i, x in enumerate((-4.3, -3.0, 3.0, 4.3)):
        pads.append(Pad(f"SH{i + 1}", x, 2.0, 1.0, 2.2, "oval", drill=0.7, pad_type="thru"))
    return _fp("USB-C-16P", pads, (9.0, 7.2), 3.2, courtyard_margin=0.4,
               tags=["connector", "usb"])


def tact_switch() -> FootprintDef:
    pads = [Pad("1", -3.0, -2.25, 1.6, 1.2, "roundrect"),
            Pad("2", -3.0, 2.25, 1.6, 1.2, "roundrect"),
            Pad("3", 3.0, -2.25, 1.6, 1.2, "roundrect"),
            Pad("4", 3.0, 2.25, 1.6, 1.2, "roundrect")]
    return _fp("SW-6x6", pads, (6.0, 6.0), 4.3, tags=["switch"])


def crystal_3225() -> FootprintDef:
    pads = [Pad("1", -1.1, 0, 1.1, 1.4, "roundrect"),
            Pad("2", 1.1, 0, 1.1, 1.4, "roundrect")]
    return _fp("XTAL-3225", pads, (3.2, 2.5), 0.8, tags=["crystal"])


def crystal_hc49() -> FootprintDef:
    pads = [Pad("1", -2.4, 0, 1.6, 1.6, "oval", drill=0.8, pad_type="thru"),
            Pad("2", 2.4, 0, 1.6, 1.6, "oval", drill=0.8, pad_type="thru")]
    return _fp("XTAL-HC49", pads, (10.0, 4.5), 4.0, tags=["crystal"])


def led_0603() -> FootprintDef:
    return _fp("LED-0603", [Pad("1", -0.75, 0, 0.8, 0.8, "roundrect"),
                            Pad("2", 0.75, 0, 0.8, 0.8, "roundrect")], (1.6, 0.8), 0.6,
               tags=["led"])


def testpoint(size: float = 1.5) -> FootprintDef:
    return _fp("TP-1.5", [Pad("1", 0, 0, size, size, "round", 0, "smd")],
               (size, size), 0.2, courtyard_margin=0.3, tags=["testpoint"])


def fiducial(size: float = 1.0) -> FootprintDef:
    p = Pad("1", 0, 0, size, size, "round", 0, "smd")
    p.mask_margin = size * 0.5
    return _fp("FIDUCIAL-1.0", [p], (size, size), 0.1, courtyard_margin=0.5, tags=["fiducial"])


def mount_hole(d: float = 3.2, pad_d: float = 6.0, plated: bool = False) -> FootprintDef:
    if plated:
        pads = [Pad("1", 0, 0, pad_d, pad_d, "round", drill=d, pad_type="thru")]
    else:
        pads = [Pad("1", 0, 0, d, d, "round", drill=d, pad_type="npth")]
    return _fp(f"MH-{d:g}", pads, (pad_d, pad_d), 1.6, courtyard_margin=0.5, tags=["mount"])


def battery_holder() -> FootprintDef:
    pads = [Pad("1", -9.0, 0, 4.0, 5.0, "roundrect"),
            Pad("2", 9.0, 0, 4.0, 5.0, "roundrect")]
    return _fp("BAT-18650", pads, (20.0, 22.0), 21.0, courtyard_margin=1.0, tags=["battery"])


# --------------------------------------------------------------------------- #
# 兜底：任意引脚数的通用封装（保证流程不因缺库中断）
# --------------------------------------------------------------------------- #
def generic(n: int, name: str | None = None) -> FootprintDef:
    """按引脚数生成一个四周排布的通用封装。

    * n ≤ 4：排成 1 行（2.54 mm 间距）；
    * 5 ≤ n ≤ 24：双列（1.27 mm 间距）；
    * n > 24：四边（0.5 mm 间距，QFN 风格）。
    """
    n = max(1, int(n))
    pads: list[Pad] = []
    if n <= 4:
        pitch = 2.54
        for i in range(n):
            pads.append(Pad(str(i + 1), (i - (n - 1) / 2) * pitch, 0, 1.6, 1.6, "oval",
                            drill=0.8, pad_type="thru"))
        body = (n * pitch, 2.54)
        nm = name or f"GEN-1x{n}"
    elif n <= 24:
        per = (n + 1) // 2
        pitch = 1.27
        half = (per - 1) * pitch / 2
        for i in range(per):
            pads.append(Pad(str(i + 1), -3.0, half - i * pitch, 0.6, 1.5, "roundrect"))
        for i in range(n - per):
            pads.append(Pad(str(per + i + 1), 3.0, half - i * pitch, 0.6, 1.5, "roundrect"))
        body = (6.0, max(2.0, per * pitch))
        nm = name or f"GEN-DIP{n}"
    else:
        per = (n + 3) // 4
        pitch = 0.5
        half = (per - 1) * pitch / 2
        edge = 5.0
        for i in range(per):
            pads.append(Pad(str(i + 1), -half + i * pitch, -edge - 0.4, 0.3, 0.8, "roundrect"))
        for i in range(per):
            pads.append(Pad(str(per + i + 1), edge + 0.4, -half + i * pitch, 0.8, 0.3, "roundrect"))
        for i in range(per):
            pads.append(Pad(str(2 * per + i + 1), half - i * pitch, edge + 0.4, 0.3, 0.8, "roundrect"))
        for i in range(n - 3 * per):
            pads.append(Pad(str(3 * per + i + 1), -edge - 0.4, half - i * pitch, 0.8, 0.3, "roundrect"))
        body = (10.0, 10.0)
        nm = name or f"GEN-QFN{n}"
    d = _fp(nm, pads, body, 1.2, courtyard_margin=0.4, tags=["generic"])
    return d


# --------------------------------------------------------------------------- #
# 库
# --------------------------------------------------------------------------- #
class Library:
    def __init__(self, footprints: dict[str, FootprintDef] | None = None):
        self._fps: dict[str, FootprintDef] = dict(footprints or {})
        self.problems: list[str] = []

    # ---- 注册 -------------------------------------------------------------
    def add(self, fp: FootprintDef) -> FootprintDef:
        self._fps[fp.name.upper()] = fp
        return fp

    def get(self, name: str) -> FootprintDef:
        key = str(name).upper()
        if key in self._fps:
            return self._fps[key]
        raise KeyError(f"封装未找到：{name}")

    def has(self, name: str) -> bool:
        return str(name).upper() in self._fps

    def names(self) -> list[str]:
        return sorted(self._fps)

    def __len__(self) -> int:
        return len(self._fps)

    # ---- 解析（名字 → 定义，带别名与兜底） --------------------------------
    def resolve(self, name: str, pin_count: int | None = None) -> FootprintDef:
        key = str(name or "").strip()
        up = key.upper()
        if up in self._fps:
            return self._fps[up]
        # 别名归一
        alias = _ALIAS(up)
        if alias and alias in self._fps:
            return self._fps[alias]
        # 参数化名字：PIN-1x4 / QFN-32 / LQFP-48 / SOIC-8 ...
        fp = _try_parametric(up)
        if fp:
            return self.add(fp)
        if pin_count:
            d = generic(pin_count, name=str(name))
            self.problems.append(f"封装 {name} 不在库中，已生成通用封装 {d.name}（引脚数 {pin_count}），"
                                 f"请人工核对焊盘与手册")
            return self.add(d)
        raise KeyError(f"封装未找到且无法生成：{name}")

    def merge_json(self, path: str) -> int:
        import json
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        items = data if isinstance(data, list) else [data]
        n = 0
        for item in items:
            if not isinstance(item, dict) or "name" not in item:
                continue
            self.add(FootprintDef.from_dict(item))
            n += 1
        return n

    def load_dir(self, path: str) -> int:
        import os
        n = 0
        if not os.path.isdir(path):
            return 0
        for fn in sorted(os.listdir(path)):
            if fn.endswith(".json"):
                try:
                    n += self.merge_json(os.path.join(path, fn))
                except Exception as e:  # noqa: BLE001
                    self.problems.append(f"{fn}: {e}")
        return n


def _ALIAS(up: str) -> str | None:
    chip_map = {
        "R_0402": "C_0402", "R_0603": "C_0603", "R_0805": "C_0805", "R_1206": "C_1206",
        "R_1210": "C_1210", "R_2512": "C_2512", "L_0402": "C_0402", "L_0603": "C_0603",
        "LED_0603": "LED-0603", "TP": "TP-1.5", "TESTPOINT": "TP-1.5",
        "FIDUCIAL": "FIDUCIAL-1.0", "USB-C": "USB-C-16P", "USB_C_16": "USB-C-16P",
        "XTAL3225": "XTAL-3225", "XTAL_3225": "XTAL-3225", "C3225": "XTAL-3225",
        "SW_PUSH": "SW-6x6", "SW-SMD": "SW-6x6", "SOT23": "SOT-23-3", "SOT-23": "SOT-23-3",
        "SOT23-6": "SOT-23-6", "SOT-223": "SOT-223", "SOD123": "SOD-123",
    }
    return chip_map.get(up)


def _try_parametric(up: str) -> FootprintDef | None:
    import re
    m = re.fullmatch(r"(?:R|C|L)_?(\d{4})", up)
    if m and m.group(1) in LAND:
        return chip(m.group(1), "C")
    m = re.fullmatch(r"(\d{4})", up)
    if m and m.group(1) in LAND:
        return chip(m.group(1), "C")
    m = re.fullmatch(r"SOIC-(\d+)", up)
    if m and int(m.group(1)) % 2 == 0 and 4 <= int(m.group(1)) <= 28:
        return soic(int(m.group(1)))
    m = re.fullmatch(r"TSSOP-(\d+)", up)
    if m and int(m.group(1)) % 2 == 0 and 8 <= int(m.group(1)) <= 48:
        return tssop(int(m.group(1)))
    m = re.fullmatch(r"DIP-(\d+)", up)
    if m and int(m.group(1)) % 2 == 0 and 4 <= int(m.group(1)) <= 40:
        return dip(int(m.group(1)))
    m = re.fullmatch(r"QFN-?(\d+)", up)
    if m and int(m.group(1)) % 4 == 0:
        n = int(m.group(1))
        size = 5.0 if n <= 32 else 7.0
        return qfn(n, 0.5 if n <= 32 else 0.5, size)
    m = re.fullmatch(r"LQFP-?(\d+)", up)
    if m and int(m.group(1)) % 4 == 0:
        n = int(m.group(1))
        size = 7.0 if n <= 48 else 10.0
        return lqfp(n, size)
    m = re.fullmatch(r"PIN-?1X(\d+)", up)
    if m and 1 <= int(m.group(1)) <= 40:
        return pin_header(int(m.group(1)))
    m = re.fullmatch(r"PIN-?2X(\d+)", up)
    if m and 2 <= int(m.group(1)) <= 40:
        return pin_header(int(m.group(1)), rows=2)
    m = re.fullmatch(r"(?:JST-?PH|PH)-?(\d+)", up)
    if m and 1 <= int(m.group(1)) <= 12:
        return jst_ph(int(m.group(1)))
    m = re.fullmatch(r"MH-?(\d+(?:\.\d+)?)", up)
    if m:
        return mount_hole(float(m.group(1)))
    m = re.fullmatch(r"GEN-?(\d+)", up)
    if m:
        return generic(int(m.group(1)))
    return None


def builtin() -> Library:
    lib = Library()
    for imp, prefix in (("0201", "C"), ("0402", "C"), ("0603", "C"), ("0805", "C"),
                        ("1206", "C"), ("1210", "C"), ("2010", "C"), ("2512", "C")):
        lib.add(chip(imp, prefix))
    # 电阻别名与电容共用同一焊盘（片式元件焊盘只与尺寸有关）
    for imp in ("0201", "0402", "0603", "0805", "1206", "1210", "2010", "2512"):
        lib.add(chip(imp, "R"))
        lib.add(chip(imp, "L"))
    lib.add(sot23(3))
    lib.add(sot23(6))
    lib.add(sot223())
    lib.add(sod123())
    lib.add(sma())
    lib.add(smb())
    for n in (8, 14, 16):
        lib.add(soic(n))
    lib.add(soic(8, wide=True))
    for n in (8, 16, 20):
        lib.add(tssop(n))
    for n in (8, 14, 16, 28):
        lib.add(dip(n))
    lib.add(qfn(32, 0.5, 5.0))
    lib.add(qfn(48, 0.5, 7.0))
    lib.add(lqfp(32, 7.0))
    lib.add(lqfp(48, 7.0))
    lib.add(lqfp(64, 10.0))
    for n in (2, 3, 4, 5, 6, 8, 10):
        lib.add(pin_header(n))
    lib.add(pin_header(8, rows=2))
    lib.add(jst_ph(2))
    lib.add(jst_ph(3))
    lib.add(jst_ph(4))
    lib.add(usb_c_16())
    lib.add(tact_switch())
    lib.add(crystal_3225())
    lib.add(crystal_hc49())
    lib.add(led_0603())
    lib.add(testpoint())
    lib.add(fiducial())
    lib.add(mount_hole(3.2))
    lib.add(mount_hole(2.2))
    lib.add(mount_hole(3.2, plated=True))
    lib.add(battery_holder())
    return lib


def load_library(extra_dir: str | None = None) -> Library:
    lib = builtin()
    if extra_dir:
        lib.load_dir(extra_dir)
    return lib
