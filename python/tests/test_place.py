"""自动布局测试：10 器件小板无重叠、在板框内、HPWL 不变差、连接器贴边、确定性。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import footprints, geom, model, place, rules
from pcbforge.geom import BBox

NETS = {
    "3V3": [("U1", "1"), ("C1", "1"), ("C2", "1"), ("J1", "1")],
    "GND": [("U1", "2"), ("C1", "2"), ("C2", "2"), ("C3", "2"), ("C4", "2"), ("J1", "2")],
    "SIG": [("U1", "3"), ("J1", "3"), ("R1", "1")],
    "NRST": [("U1", "4"), ("R2", "1")],
    "XTAL": [("U1", "5"), ("Y1", "1")],
    "XTAL2": [("U1", "6"), ("Y1", "2")],
    "VDD": [("U1", "7"), ("C3", "1")],
    "IO": [("U1", "8"), ("J1", "4"), ("R3", "1")],
    "R1B": [("R1", "2"), ("R2", "2")],
    "R3B": [("R3", "2"), ("C4", "1")],
}
DEVICES = [("U1", "SOIC-8", "MCU"), ("J1", "PIN-1x4-2.54", "HDR"),
           ("C1", "C_0603", "100n"), ("C2", "C_0603", "100n"),
           ("C3", "C_0603", "1u"), ("C4", "C_0603", "100n"),
           ("R1", "R_0603", "10k"), ("R2", "R_0603", "1k"),
           ("R3", "R_0603", "4k7"), ("Y1", "XTAL-3225", "8M")]


def make_board():
    lib = footprints.builtin()
    b = model.Board(name="place10", stackup=model.Stackup.simple(2, 1.6),
                    outline=[(0, 0), (40, 0), (40, 30), (0, 30)])
    for ref, fp, value in DEVICES:
        b.add_footprint(ref, fp, 20, 15, value=value, lib=lib)
    for ref, _fp, _value in DEVICES:
        f = b.fp(ref)
        f.pads = {pin: net for net, nodes in NETS.items() for (r, pin) in nodes if r == ref}
    b.nets = {name: len(nodes) for name, nodes in NETS.items()}
    return b


class TestAutoPlace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rs = rules.RuleSet.default("jlc-2l")
        cls.board = make_board()
        cls.report = place.auto_place(cls.board, cls.rs)

    def test_no_overlap(self):
        self.assertEqual(self.report["overlaps"], 0)
        self.assertTrue(self.report["ok"])
        boxes = [(f.ref, f.courtyard_bbox()) for f in self.board.footprints]
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                self.assertFalse(boxes[i][1].intersects(boxes[j][1], 0.05),
                                 f"{boxes[i][0]} 与 {boxes[j][0]} 重叠")

    def test_all_inside_outline(self):
        poly = geom.Poly(tuple(self.board.outline))
        for f in self.board.footprints:
            b = f.courtyard_bbox()
            corners = [(b.x0, b.y0), (b.x1, b.y0), (b.x1, b.y1), (b.x0, b.y1)]
            self.assertTrue(all(poly.contains_point(p) for p in corners), f.ref)
            self.assertGreaterEqual(geom.dist_bbox_boundary(b, self.board.outline), 0.5, f.ref)

    def test_hpwl_not_worse(self):
        before, after = self.report["hpwl_before"], self.report["hpwl_after"]
        self.assertGreater(before, 0.0)
        # 1.6.x 起允许为「整齐/同向」付出最多 3% 线长代价（见 CHANGELOG 1.6.1）
        self.assertLessEqual(after, before * 1.03 + 1e-6,
                             f"改进门失效：HPWL {before} -> {after}")
        self.assertAlmostEqual(place.hpwl(self.board), after, places=2)

    def test_connector_snapped_to_edge(self):
        j1 = self.board.fp("J1")
        d = geom.dist_bbox_boundary(j1.courtyard_bbox(), self.board.outline)
        self.assertLessEqual(d, 3.5, f"连接器距板边 {d:.2f} mm，没有贴边")

    def test_deterministic(self):
        board2 = make_board()
        report2 = place.auto_place(board2, self.rs)
        first = {f.ref: (round(f.x, 3), round(f.y, 3), f.angle) for f in self.board.footprints}
        second = {f.ref: (round(f.x, 3), round(f.y, 3), f.angle) for f in board2.footprints}
        self.assertEqual(second, first)
        self.assertEqual(report2["hpwl_after"], self.report["hpwl_after"])
        self.assertEqual(report2["overlaps"], 0)


if __name__ == "__main__":
    unittest.main()


class TestPassiveRows(unittest.TestCase):
    """「阻容摆整齐」的单元验收：等间距成行、同向、无重叠。"""

    def _board(self):
        b = model.Board(name="rows", stackup=model.Stackup.simple(2, 1.6),
                        outline=[(0, 0), (60, 0), (60, 40), (0, 40)])
        lib = footprints.builtin()
        for i in range(18):
            b.add_footprint(f"R{i+1}", "R_0603", 3 + (i % 6) * 4, 5 + (i // 6) * 4, lib=lib)
        for i in range(6):
            b.add_footprint(f"C{i+1}", "C_0603", 3 + i * 4, 25, lib=lib)
        return b

    def test_rows_are_aligned_and_uniform(self):
        b = self._board()
        occ = place._Occupancy(place._outline_bbox(b, 1.0), None,
                               place._keepouts(b, place.PlaceOptions()), 0.35)
        refs = [f.ref for f in b.footprints]
        ok = place._pack_passive_rows(b, occ, refs, BBox(2, 2, 58, 38), 0.35)
        self.assertTrue(ok)
        for f in b.footprints:
            self.assertAlmostEqual(f.angle % 180, 0.0, places=6)
        ys = sorted({round(f.y, 3) for f in b.footprints})
        rows = {}
        for f in b.footprints:
            rows.setdefault(round(f.y, 3), []).append(f)
        # 每行内 x 间距应一致（同一 cell 宽度）
        for y, fs in rows.items():
            xs = sorted(f.x for f in fs)
            gaps = [round(xs[i + 1] - xs[i], 3) for i in range(len(xs) - 1)]
            if gaps:
                self.assertLess(max(gaps) - min(gaps), 0.02, f"row y={y} gaps={gaps}")
        # 无重叠
        boxes = [f.courtyard_bbox() for f in b.footprints]
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                self.assertFalse(boxes[i].intersects(boxes[j], 0.05),
                                 f"{b.footprints[i].ref} 与 {b.footprints[j].ref} 重叠")

    def test_falls_back_when_region_too_small(self):
        b = self._board()
        occ = place._Occupancy(place._outline_bbox(b, 1.0), None,
                               place._keepouts(b, place.PlaceOptions()), 0.35)
        ok = place._pack_passive_rows(b, occ, [f.ref for f in b.footprints],
                                      BBox(2, 2, 6, 6), 0.35)
        self.assertFalse(ok)


class TestBlockArrayBench(unittest.TestCase):
    """块级阵列基准板：60×40、6 个功能块 × 17 器件，阵列必须整块铺完且零重叠。"""

    def _build(self):
        lib = footprints.builtin()
        b = model.Board(name="bench", stackup=model.Stackup.simple(2, 1.6),
                        outline=[(0, 0), (60, 0), (60, 40), (0, 40)])
        blocks = {}
        for bi in range(6):
            ref = f"U{bi + 1}"
            b.add_footprint(ref, "SOIC-8", 5 + bi * 9, 20, lib=lib)
            blocks[f"blk{bi}"] = [ref]
            for k in range(8):
                r = f"R{bi * 10 + k + 1}"
                c = f"C{bi * 10 + k + 1}"
                b.add_footprint(r, "R_0603", 5 + bi * 9 + (k % 4) * 2, 12 + (k // 4) * 2, lib=lib)
                b.add_footprint(c, "C_0603", 5 + bi * 9 + (k % 4) * 2, 8 + (k // 4) * 2, lib=lib)
                blocks[f"blk{bi}"] += [r, c]
        for i, (x, y) in enumerate([(2, 2), (2, 38), (58, 2), (58, 38)]):
            b.add_footprint(f"J{i + 1}", "PIN-1x4-2.54", x, y, lib=lib)
        return b, blocks

    def test_all_blocks_pack_into_arrays(self):
        b, blocks = self._build()
        r = place.auto_place(b, None, place.PlaceOptions(grid_layout=True),
                             outline=list(b.outline), blockmap={"blocks": blocks})
        self.assertTrue(r.get("ok"), r.get("error"))
        self.assertEqual(r.get("overlaps"), 0)
        self.assertEqual(r.get("unplaced") or [], [])
        packed = [k for k, v in (r.get("blocks") or {}).items()
                  if (v or {}).get("grid", {}).get("placed")]
        self.assertEqual(len(packed), 6, f"只有 {packed} 铺进阵列")

    def test_default_falls_back_to_shelf_without_error(self):
        b, blocks = self._build()
        r = place.auto_place(b, None, place.PlaceOptions(), outline=list(b.outline),
                             blockmap={"blocks": blocks})
        self.assertTrue(r.get("ok"))
        self.assertEqual(r.get("overlaps"), 0)
