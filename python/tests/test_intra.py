"""块内布局（intra.py）单测：模板匹配与摆放、SA 兜底、确定性、边界、CLI 落盘。
"""
import argparse
import json
import os
import sys
import unittest

try:  # 既能被 `-m unittest tests.x` 当包导入，也能被 discover 当顶层模块导入
    from . import _tmp
except ImportError:  # pragma: no cover - discover -s tests 时没有父包
    import _tmp

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import footprints, geom, intra, model

DCDC = [
    {"ref": "U1", "fp": "SOIC-8", "value": "TPS5430", "mpn": "TPS5430",
     "w": 5.0, "h": 4.0, "nets": {"VIN", "SW", "VOUT", "FB", "GND"}},
    {"ref": "L1", "fp": "L_0603", "value": "10uH", "w": 2.0, "h": 1.5,
     "nets": {"SW", "VOUT"}},
    {"ref": "C1", "fp": "C_0603", "value": "10uF", "w": 1.6, "h": 0.8,
     "nets": {"VIN", "GND"}},
    {"ref": "C2", "fp": "C_0603", "value": "10uF", "w": 1.6, "h": 0.8,
     "nets": {"VOUT", "GND"}},
    {"ref": "D1", "fp": "SOD-123", "value": "SS34", "w": 2.0, "h": 1.2,
     "nets": {"SW", "GND"}},
    {"ref": "R1", "fp": "R_0603", "value": "10k", "w": 1.6, "h": 0.8,
     "nets": {"VOUT", "FB"}},
    {"ref": "R2", "fp": "R_0603", "value": "3k3", "w": 1.6, "h": 0.8,
     "nets": {"FB", "GND"}},
]

GENERIC = [
    {"ref": "R1", "fp": "R_0603", "value": "10k", "w": 1.6, "h": 0.8,
     "nets": {"N1", "N2"}},
    {"ref": "R2", "fp": "R_0603", "value": "1k", "w": 1.6, "h": 0.8,
     "nets": {"N2", "N3"}},
    {"ref": "C1", "fp": "C_0603", "value": "1nF", "w": 1.6, "h": 0.8,
     "nets": {"N3", "N4"}},
    {"ref": "U1", "fp": "SOT-23-3", "value": "TL431", "w": 2.9, "h": 1.6,
     "nets": {"N1", "N4"}},
]


def _nets(members):
    out = set()
    for m in members:
        out |= m["nets"]
    return out


def _no_overlap(members, placements):
    dims = {m["ref"]: (m["w"], m["h"]) for m in members}
    boxes = []
    for ref, p in placements.items():
        w, h = dims[ref]
        boxes.append((p["dx"] - w / 2, p["dy"] - h / 2,
                      p["dx"] + w / 2, p["dy"] + h / 2))
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            a, b = boxes[i], boxes[j]
            if (min(a[2], b[2]) - max(a[0], b[0]) > 1e-6 and
                    min(a[3], b[3]) - max(a[1], b[1]) > 1e-6):
                return False
    return True


class TestTemplates(unittest.TestCase):
    def test_template_library_has_ten(self):
        ids = intra.template_ids()
        self.assertEqual(len(ids), 10)
        for expect in ("dcdc", "ldo", "crystal", "usb", "can",
                       "decoupling", "opamp", "led", "tvs", "reset"):
            self.assertIn(expect, ids)

    def test_match_dcdc(self):
        name, score, reasons = intra.match_template(DCDC, _nets(DCDC))
        self.assertEqual(name, "dcdc")
        self.assertGreater(score, 0.5)
        self.assertGreaterEqual(len(reasons), 1)

    def test_match_requires_not_met(self):
        # 只有电阻电容，不可能匹配需要电感的 DCDC
        name, _score, _reasons = intra.match_template(GENERIC, _nets(GENERIC))
        self.assertIsNone(name)

    def test_template_layout_no_overlap(self):
        res = intra.place_block(DCDC, iters=200, seed=0)
        self.assertEqual(res["template"], "dcdc")
        self.assertEqual(res["overlaps"], 0)
        self.assertEqual(set(res["placements"]), {m["ref"] for m in DCDC})
        self.assertTrue(_no_overlap(DCDC, res["placements"]))
        self.assertGreater(res["width"], 0.0)
        self.assertGreater(res["height"], 0.0)


class TestSAFallback(unittest.TestCase):
    def test_generic_uses_sa(self):
        res = intra.place_block(GENERIC, iters=1200, seed=0)
        self.assertIsNone(res["template"])
        self.assertEqual(set(res["placements"]), {m["ref"] for m in GENERIC})
        self.assertEqual(res["overlaps"], 0)
        self.assertTrue(any("模拟退火" in r for r in res["reasons"]))
        self.assertTrue(_no_overlap(GENERIC, res["placements"]))

    def test_deterministic(self):
        r1 = intra.place_block(GENERIC, iters=600, seed=7)
        r2 = intra.place_block(GENERIC, iters=600, seed=7)
        self.assertEqual(r1["placements"], r2["placements"])
        self.assertEqual(r1["hpwl"], r2["hpwl"])
        self.assertEqual(r1["width"], r2["width"])

    def test_empty_block(self):
        res = intra.place_block([], [], iters=50, seed=0)
        self.assertEqual(res["placements"], {})
        self.assertEqual(res["overlaps"], 0)

    def test_single_member(self):
        res = intra.place_block([{"ref": "R1", "fp": "R_0603", "value": "1k",
                                  "w": 1.6, "h": 0.8, "nets": {"A", "B"}}],
                                iters=100, seed=0)
        self.assertEqual(set(res["placements"]), {"R1"})
        self.assertEqual(res["overlaps"], 0)


def make_board():
    lib = footprints.builtin()
    b = model.Board(name="intra-demo")
    b.outline = [(0, 0), (60, 0), (60, 40), (0, 40)]
    devs = [("U1", "SOIC-8", "TPS5430"), ("L1", "L_0603", "10uH"),
            ("C1", "C_0603", "10uF"), ("C2", "C_0603", "100nF"),
            ("D1", "SOD-123", "SS34"), ("R1", "R_0603", "10k"),
            ("R2", "R_0603", "1k"), ("R3", "R_0603", "2k"), ("C3", "C_0603", "1nF")]
    for ref, fp, value in devs:
        b.add_footprint(ref, fp, 30, 20, value=value, lib=lib)
    pads = {
        "U1": {"1": "VIN", "2": "SW", "3": "VOUT", "4": "FB", "5": "GND"},
        "L1": {"1": "SW", "2": "VOUT"},
        "C1": {"1": "VIN", "2": "GND"},
        "C2": {"1": "VOUT", "2": "GND"},
        "D1": {"1": "SW", "2": "GND"},
        "R1": {"1": "VOUT", "2": "FB"},
        "R2": {"1": "FB", "2": "GND"},
        "R3": {"1": "N1", "2": "N2"},
        "C3": {"1": "N2", "2": "N3"},
    }
    for ref, mp in pads.items():
        b.fp(ref).pads = mp
    return b


def write_modules(project: str) -> None:
    data = {"version": "0.1", "blocks": [
        {"id": "power", "role": "power",
         "members": ["U1", "L1", "C1", "C2", "D1", "R1", "R2"]},
        {"id": "misc", "role": "misc", "members": ["R3", "C3"]},
    ]}
    with open(os.path.join(project, "modules.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


class TestCmdIntra(unittest.TestCase):
    def test_cmd_apply(self):
        with _tmp.tempdir() as tmp:
            make_board().save(os.path.join(tmp, "board.json"))
            write_modules(tmp)
            args = argparse.Namespace(project=tmp, iters=600, seed=0, apply=False)
            self.assertEqual(intra.cmd_intra(args), 0)
            self.assertTrue(os.path.exists(os.path.join(tmp, "checks", "intra.json")))
            self.assertTrue(os.path.exists(os.path.join(tmp, "reports", "intra.md")))
            with open(os.path.join(tmp, "checks", "intra.json"), encoding="utf-8") as f:
                rep = json.load(f)
            self.assertEqual(rep["summary"]["blocks"], 2)
            self.assertGreaterEqual(rep["summary"]["template_matched"], 1)
            # 非 apply：坐标不动
            with open(os.path.join(tmp, "board.json"), encoding="utf-8") as f:
                saved = json.load(f)
            self.assertTrue(all(fp["x"] == 30.0 for fp in saved["footprints"]))

            args.apply = True
            self.assertEqual(intra.cmd_intra(args), 0)
            lib = footprints.builtin()
            board2 = model.Board.load(os.path.join(tmp, "board.json"), lib=lib)
            self.assertTrue(board2.modules)
            poly = geom.Poly(tuple(board2.outline))
            for f in board2.footprints:
                bb = f.courtyard_bbox()
                corners = [(bb.x0, bb.y0), (bb.x1, bb.y0), (bb.x1, bb.y1), (bb.x0, bb.y1)]
                self.assertTrue(all(poly.contains_point(c) for c in corners),
                                f"{f.ref} 应用后越界")

    def test_cmd_missing_board(self):
        with _tmp.tempdir() as tmp:
            code = intra.cmd_intra(argparse.Namespace(project=tmp, iters=10))
            self.assertEqual(code, 2)

    def test_cmd_missing_modules(self):
        with _tmp.tempdir() as tmp:
            make_board().save(os.path.join(tmp, "board.json"))
            code = intra.cmd_intra(argparse.Namespace(project=tmp, iters=10))
            self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
