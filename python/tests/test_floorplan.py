"""块间 floorplan（floorplan.py）单测：宏单元装箱、SA 合法与确定性、可中断、CLI 落盘。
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

from pcbforge import footprints, geom, model, floorplan


def make_board(outline=True):
    """6 器件小板：U1/C1/C2/R1/J1/Y1，用于 CLI 用例。"""
    lib = footprints.builtin()
    b = model.Board(name="floorplan-demo")
    if outline:
        b.outline = [(0, 0), (60, 0), (60, 40), (0, 40)]
    devs = [("U1", "SOIC-16"), ("C1", "C_0603"), ("C2", "C_0603"),
            ("R1", "R_0603"), ("J1", "PIN-1x2-2.54"), ("Y1", "XTAL-3225")]
    for ref, fp in devs:
        b.add_footprint(ref, fp, 30, 20, lib=lib)
    b.fp("U1").pads = {"1": "3V3", "2": "GND", "3": "SIG"}
    b.fp("C1").pads = {"1": "3V3", "2": "GND"}
    b.fp("C2").pads = {"1": "3V3", "2": "GND"}
    b.fp("R1").pads = {"1": "SIG", "2": "GND"}
    b.fp("J1").pads = {"1": "5V", "2": "GND"}
    b.fp("Y1").pads = {"1": "XI", "2": "XO"}
    return b


def write_modules(project: str) -> None:
    data = {"version": "0.1", "blocks": [
        {"id": "mcu", "role": "digital", "members": ["U1", "C1"]},
        {"id": "clock", "role": "clock", "members": ["Y1", "C2"]},
        {"id": "misc", "role": "misc", "members": ["R1"]},
    ]}
    with open(os.path.join(project, "modules.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


class TestPure(unittest.TestCase):
    def test_block_extent_packs_without_overlap(self):
        dims = {"U1": (8.0, 6.0), "C1": (1.6, 0.8), "R1": (1.6, 0.8),
                "C2": (1.6, 0.8), "Y1": (3.2, 1.6)}
        w, h, rel = floorplan.block_extent(dims, list(dims), gap=0.4)
        self.assertGreater(w, 0.0)
        self.assertGreater(h, 0.0)
        self.assertEqual(set(rel), set(dims))
        boxes = []
        for ref, (dx, dy) in rel.items():
            pw, ph = dims[ref]
            self.assertGreaterEqual(dx - pw / 2, -1e-6, ref)
            self.assertGreaterEqual(dy - ph / 2, -1e-6, ref)
            self.assertLessEqual(dx + pw / 2, w + 1e-6, ref)
            self.assertLessEqual(dy + ph / 2, h + 1e-6, ref)
            boxes.append((dx - pw / 2, dy - ph / 2, dx + pw / 2, dy + ph / 2))
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                self.assertFalse(floorplan._overlap(boxes[i], boxes[j], 0.0) > 0,
                                 f"块内成员重叠：{i},{j}")

    def test_anneal_inside_and_deterministic(self):
        blocks = [
            {"id": "mcu", "w": 18.0, "h": 14.0},
            {"id": "power", "w": 12.0, "h": 10.0},
            {"id": "io", "w": 10.0, "h": 9.0},
            {"id": "clock", "w": 14.0, "h": 8.0},
        ]
        conns = [("mcu", "power", 2.0), ("mcu", "io", 1.0), ("mcu", "clock", 0.5)]
        bounds = (0.0, 0.0, 110.0, 90.0)
        opts = floorplan.FloorOptions(iters=1500, seed=3)
        r1 = floorplan.anneal_floorplan(blocks, conns, bounds, opts)
        r2 = floorplan.anneal_floorplan(blocks, conns, bounds, opts)
        self.assertEqual(r1["positions"], r2["positions"])
        self.assertEqual(r1["block_hpwl"], r2["block_hpwl"])
        self.assertFalse(r1["cancelled"])
        kinds = {v["kind"] for v in r1["violations"]}
        self.assertNotIn("out_of_board", kinds)
        self.assertNotIn("overlap", kinds)

    def test_anneal_empty(self):
        r = floorplan.anneal_floorplan([], [], (0, 0, 10, 10))
        self.assertEqual(r["positions"], {})
        self.assertFalse(r["cancelled"])
        self.assertEqual(r["violations"], [])

    def test_anneal_single_block(self):
        r = floorplan.anneal_floorplan(
            [{"id": "only", "w": 6.0, "h": 4.0}], [], (0, 0, 20, 20),
            floorplan.FloorOptions(iters=50, seed=0))
        p = r["positions"]["only"]
        self.assertGreaterEqual(p["x"], 0.0)
        self.assertGreaterEqual(p["y"], 0.0)
        self.assertEqual(r["violations"], [])

    def test_cancel_check(self):
        calls = {"n": 0}

        def never():
            calls["n"] += 1
            return calls["n"] >= 3

        r = floorplan.anneal_floorplan(
            [{"id": "a", "w": 5.0, "h": 5.0}, {"id": "b", "w": 5.0, "h": 5.0}],
            [("a", "b", 1.0)], (0, 0, 50, 50),
            floorplan.FloorOptions(iters=8000, seed=0, cancel_every=8),
            cancel_check=never)
        self.assertTrue(r["cancelled"])
        self.assertLess(r["iterations"], 8000)

    def test_violations_and_anchor_rule(self):
        blocks = [{"id": "a", "w": 10.0, "h": 8.0, "edge": "left"},
                  {"id": "b", "w": 10.0, "h": 8.0}]
        # a 在板外 + 没贴左边；b 与 a 重叠
        pos = {"a": {"x": -5.0, "y": 10.0, "rot": 0},
               "b": {"x": 0.0, "y": 10.0, "rot": 0}}
        v = floorplan.floorplan_violations(pos, blocks, (0.0, 0.0, 100.0, 80.0))
        kinds = {x["kind"] for x in v}
        self.assertIn("out_of_board", kinds)
        self.assertIn("overlap", kinds)
        self.assertIn("anchor_not_on_edge", kinds)
        # 贴边 + 不重叠时没有违规
        pos2 = {"a": {"x": 0.0, "y": 0.0, "rot": 0},
                "b": {"x": 40.0, "y": 40.0, "rot": 0}}
        v2 = floorplan.floorplan_violations(pos2, blocks, (0.0, 0.0, 100.0, 80.0))
        self.assertEqual(v2, [])


class TestCmdFloorplan(unittest.TestCase):
    def _project(self, tmp, outline=True):
        board = make_board(outline=outline)
        board.save(os.path.join(tmp, "board.json"))
        write_modules(tmp)
        return board

    def test_cmd_apply_writes_positions(self):
        with _tmp.tempdir() as tmp:
            self._project(tmp)
            args = argparse.Namespace(project=tmp, iters=1200, seed=0, margin=0.4,
                                      record=True, cancel_file="", apply=False)
            self.assertEqual(floorplan.cmd_floorplan(args), 0)
            self.assertTrue(os.path.exists(os.path.join(tmp, "checks", "floorplan.json")))
            self.assertTrue(os.path.exists(os.path.join(tmp, "reports", "floorplan.md")))
            self.assertTrue(os.path.exists(os.path.join(tmp, "checks",
                                                        "floorplan-history.jsonl")))
            with open(os.path.join(tmp, "checks", "floorplan.json"), encoding="utf-8") as f:
                rep = json.load(f)
            self.assertEqual(len(rep["blocks"]), 3)
            # 非 apply：board.json 坐标不动
            with open(os.path.join(tmp, "board.json"), encoding="utf-8") as f:
                saved = json.load(f)
            self.assertTrue(all(fp["x"] == 30.0 for fp in saved["footprints"]))

            args.apply = True
            self.assertEqual(floorplan.cmd_floorplan(args), 0)
            lib = footprints.builtin()
            board2 = model.Board.load(os.path.join(tmp, "board.json"), lib=lib)
            poly = geom.Poly(tuple(board2.outline))
            for f in board2.footprints:
                b = f.courtyard_bbox()
                corners = [(b.x0, b.y0), (b.x1, b.y0), (b.x1, b.y1), (b.x0, b.y1)]
                self.assertTrue(all(poly.contains_point(c) for c in corners),
                                f"{f.ref} 应用后越界")

    def test_cmd_missing_modules(self):
        with _tmp.tempdir() as tmp:
            make_board().save(os.path.join(tmp, "board.json"))
            code = floorplan.cmd_floorplan(argparse.Namespace(project=tmp, iters=10))
            self.assertEqual(code, 2)

    def test_cmd_missing_board(self):
        with _tmp.tempdir() as tmp:
            code = floorplan.cmd_floorplan(argparse.Namespace(project=tmp, iters=10))
            self.assertEqual(code, 2)

    def test_cmd_no_outline(self):
        with _tmp.tempdir() as tmp:
            # 空板（无器件、无板框）：floorplan 没有可摆放对象 → 2
            model.Board(name="empty").save(os.path.join(tmp, "board.json"))
            write_modules(tmp)
            code = floorplan.cmd_floorplan(
                argparse.Namespace(project=tmp, iters=10, seed=0, margin=0.4,
                                   record=False, cancel_file="", apply=False))
            self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
