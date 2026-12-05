"""铺铜测试：矩形板 GND 填充面积/外轮廓方向、孤岛删除。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import geom, model, pour, rules

BOARD_W, BOARD_H = 30.0, 20.0


def base_board(name="pour"):
    return model.Board(name=name, stackup=model.Stackup.simple(2, 1.6),
                       outline=[(0, 0), (BOARD_W, 0), (BOARD_W, BOARD_H), (0, BOARD_H)])


def ring_tracks(board, half=0.8, width=0.3, cx=15.0, cy=10.0):
    square = [(cx - half, cy - half), (cx + half, cy - half),
              (cx + half, cy + half), (cx - half, cy + half)]
    for i in range(4):
        board.tracks.append(model.Track("SIG", "F.Cu", width,
                                        [square[i], square[(i + 1) % 4]]))
    board.nets = {"SIG": 1, "GND": 1}


def ring_zone(keep_islands):
    return model.Zone("GND", "F.Cu",
                      points=[(0.4, 0.4), (29.6, 0.4), (29.6, 19.6), (0.4, 19.6)],
                      clearance=0.2, keep_islands=keep_islands)


class TestRectangularPour(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rs = rules.RuleSet.default("jlc-2l")
        cls.board = base_board()
        cls.zones = pour.add_gnd_zones(cls.board, cls.rs)

    def test_filled_nonempty_and_area_ratio(self):
        self.assertGreaterEqual(len(self.zones), 1)
        board_area = BOARD_W * BOARD_H
        for z in self.zones:
            self.assertTrue(z.filled, z.layer)
            areas = [geom.poly_area(ring) for ring in z.filled]
            net_area = sum(areas)
            ratio = net_area / board_area
            self.assertGreaterEqual(ratio, 0.50, f"{z.layer} 覆盖率 {ratio:.3f}")
            self.assertLessEqual(ratio, 0.95, f"{z.layer} 覆盖率 {ratio:.3f}")

    def test_outer_contours_positive_area(self):
        for z in self.zones:
            areas = [geom.poly_area(ring) for ring in z.filled]
            self.assertTrue(areas)
            self.assertTrue(any(a > 0 for a in areas))       # 外轮廓必须是正面积
            self.assertAlmostEqual(sum(1 for a in areas if a > 0), 1)
            for a in areas:
                self.assertNotAlmostEqual(a, 0.0, places=6)

    def test_zone_filled_matches_return(self):
        b = base_board("pour2")
        z = ring_zone(False)
        b.zones.append(z)
        out = pour.fill_zone(b, z, self.rs)
        self.assertEqual(out, z.filled)


class TestIslandRemoval(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rs = rules.RuleSet.default("jlc-2l")

    def _fill(self, keep_islands):
        b = base_board()
        ring_tracks(b)
        z = ring_zone(keep_islands)
        b.zones.append(z)
        out = pour.fill_zone(b, z, self.rs)
        return [geom.poly_area(ring) for ring in out]

    def test_island_dropped_by_default(self):
        areas = self._fill(False)
        # 主铜皮 + 环槽（负面积孔），中心小岛（<1 mm² 且无过孔/焊盘）必须被删
        self.assertTrue(any(a > 100 for a in areas))
        self.assertTrue(any(a < 0 for a in areas))
        self.assertEqual([a for a in areas if 0 < a < 1.5], [])

    def test_keep_islands_retains_island(self):
        areas = self._fill(True)
        self.assertTrue(any(0 < a < 1.5 for a in areas),
                        f"keep_islands=True 时应保留小岛，实际 {areas}")


if __name__ == "__main__":
    unittest.main()
