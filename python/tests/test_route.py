"""自动布线测试：3 网络全布通、线宽符合网络类、无越界、确定性、0.5mm pitch neckdown。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import footprints, geom, model, route, rules
from pcbforge.rules import NetClass

LIB = footprints.builtin()


def make_rules():
    rs = rules.RuleSet.default("jlc-2l")
    rs.netclasses["Wide"] = NetClass("Wide", track_width=0.5, clearance=0.25,
                                     priority=15, pattern=r"^PWR$")
    return rs


def make_board():
    b = model.Board(name="route3", stackup=model.Stackup.simple(2, 1.6),
                    outline=[(0, 0), (30, 0), (30, 18), (0, 18)])
    b.add_footprint("U1", "SOIC-8", 8, 9, value="MCU", lib=LIB)
    b.add_footprint("J1", "PIN-1x4-2.54", 22, 9, value="HDR", lib=LIB)
    b.fp("U1").pads = {"6": "PWR", "7": "SIG", "8": "IO"}
    b.fp("J1").pads = {"2": "PWR", "3": "SIG", "4": "IO"}
    b.nets = {"PWR": 2, "SIG": 2, "IO": 2}
    return b


def signature(board):
    return (
        [(t.net, t.layer, round(t.width, 4), t.neckdown,
          [(round(p[0], 4), round(p[1], 4)) for p in t.points]) for t in board.tracks],
        [(v.net, round(v.x, 4), round(v.y, 4), v.drill, v.size) for v in board.vias],
    )


class TestRouteSmallBoard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rs = make_rules()
        cls.board = make_board()
        cls.stats = route.route_board(cls.board, cls.rs, route.RouteOptions(res=0.25))

    def test_all_nets_routed(self):
        self.assertTrue(self.stats["ok"], self.stats["nets_failed"])
        self.assertEqual(self.stats["nets_failed"], [])
        self.assertEqual(self.stats["nets_total"], 3)
        self.assertEqual(self.stats["nets_routed"], 3)
        self.assertGreater(len(self.board.tracks), 0)
        self.assertEqual({t.net for t in self.board.tracks}, {"PWR", "SIG", "IO"})

    def test_widths_follow_netclass(self):
        for t in self.board.tracks:
            if t.neckdown:
                self.assertGreaterEqual(t.width, self.rs.fab.min_track)
            else:
                self.assertAlmostEqual(t.width, self.rs.width(t.net), places=6,
                                       msg=f"{t.net} 线宽 {t.width} 不符合网络类")

    def test_no_out_of_bounds(self):
        poly = geom.Poly(tuple(self.board.outline))
        for t in self.board.tracks:
            for p in t.points:
                self.assertTrue(poly.contains_point(p), f"{t.net} 点 {p} 越界")
        for v in self.board.vias:
            self.assertTrue(poly.contains_point((v.x, v.y)), f"{v.net} 过孔越界")

    def test_deterministic(self):
        board2 = make_board()
        stats2 = route.route_board(board2, self.rs, route.RouteOptions(res=0.25))
        self.assertEqual(stats2["nets_failed"], self.stats["nets_failed"])
        self.assertEqual(signature(board2), signature(self.board))


class TestNeckdown(unittest.TestCase):
    def make_pitch_board(self, pads):
        b = model.Board(name="nd", stackup=model.Stackup.simple(2, 1.6),
                        outline=[(0, 0), (20, 0), (20, 20), (0, 20)])
        b.add_footprint("U2", "LQFP-48", 10, 10, value="MCU", lib=LIB)
        b.fp("U2").pads = dict(pads)
        b.nets = {net: len([n for n in pads.values() if n == net]) for net in set(pads.values())}
        return b

    def test_05mm_pitch_neckdown(self):
        # 0.5 mm pitch：3V3 网络类要求 0.5 mm 线宽，直接出不来，应触发降宽重试且能布通。
        # 分辨率必须够细（0.35 mm 栅格在 0.5 mm 间距下物理上无解），这里用 0.12 mm。
        b = self.make_pitch_board({"1": "3V3", "2": "GND", "3": "3V3", "4": "SIG"})
        rs = make_rules()
        router = route.Router(b, rs, route.RouteOptions(res=0.12))
        router.build()
        res = router.route_net("3V3")
        self.assertIn("ok", res)
        self.assertIn("3V3", router._width_ov)          # 触发过降宽重试
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("neckdown"))
        self.assertIn("3V3", router.neckdown_nets)
        self.assertGreater(len(b.tracks), 0)
        for t in b.tracks:
            self.assertTrue(t.neckdown)
            self.assertGreaterEqual(t.width, rs.fab.min_track)
            self.assertLess(t.width, rs.width("3V3"))
            self.assertAlmostEqual(t.width, router._width_ov["3V3"], places=6)
        # 单焊盘网络直接跳过，不报错
        self.assertTrue(router.route_net("GND").get("skipped"))

    def test_build_with_unconnected_pads(self):
        b = self.make_pitch_board({"1": "3V3", "2": "GND"})
        route.Router(b, make_rules(), route.RouteOptions(res=0.35)).build()


if __name__ == "__main__":
    unittest.main()
