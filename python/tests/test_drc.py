"""DRC 测试：好板 0 error；短路/间距不足/未布通/线宽/孔环/封装重叠等反例命中对应规则。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import drc, footprints, model, rules

LIB = footprints.builtin()


def make_rules():
    return rules.RuleSet.default("jlc-2l")


def base_board(w=20, h=20, name="drc"):
    return model.Board(name=name, stackup=model.Stackup.simple(2, 1.6),
                       outline=[(0, 0), (w, 0), (w, h), (0, h)])


def single_pad(ref, num, net, shape="round", size=0.54):
    d = model.FootprintDef(name=f"PAD-{ref}",
                           pads=[model.Pad(num, 0, 0, size, size, shape, 0, "smd")],
                           courtyard=(size, size))
    return model.Footprint(ref=ref, fp=d.name, x=0, y=0, pads={num: net}).attach(d)


def hits(report):
    return {f["rule"] for f in report["findings"]}


class TestGoodBoard(unittest.TestCase):
    def test_zero_errors(self):
        b = base_board(name="good")
        b.add_footprint("C1", "C_0603", 10, 10, lib=LIB)
        b.fp("C1").pads = {"1": "SIG", "2": "SIG"}
        p1, p2 = b.all_pads()
        b.tracks.append(model.Track("SIG", "F.Cu", 0.25,
                                    [(p1.x, p1.y), (p2.x, p2.y)]))
        b.nets = {"SIG": 2}
        report = drc.run(b, make_rules())
        self.assertEqual(report["counts"]["error"], 0, report["findings"])
        self.assertTrue(report["ok"])
        self.assertIsInstance(report["summary"], str)
        self.assertIn("error 0", report["summary"])


class TestShort(unittest.TestCase):
    def test_overlapping_pads_different_nets(self):
        b = base_board(name="short")
        b.add_footprint("U1", "C_0603", 10, 10, lib=LIB)
        b.fp("U1").pads = {"1": "A", "2": "B"}
        b.add_footprint("U2", "C_0603", 10.1, 10.1, lib=LIB)
        b.fp("U2").pads = {"1": "C", "2": "D"}
        b.nets = {"A": 1, "B": 1, "C": 1, "D": 1}
        report = drc.run(b, make_rules())
        self.assertIn("clearance_pad_pad", hits(report))
        self.assertFalse(report["ok"])


class TestClearance(unittest.TestCase):
    def test_near_miss_pads_with_overlapping_bboxes(self):
        # 两个圆焊盘间隙 0.026 mm（< 板厂 0.127 mm）但外形不相交
        b = base_board(name="gap")
        for ref, net, x, y in (("U1", "A", 10, 10), ("U2", "B", 10.4, 10.4)):
            f = single_pad(ref, "1", net)
            f.x, f.y = x, y
            b.footprints.append(f)
        b.nets = {"A": 1, "B": 1}
        d = b.footprints[0].place_pads()[0].shape_geom().distance(
            b.footprints[1].place_pads()[0].shape_geom())
        self.assertGreater(d, 0.0)          # 不是短路，是间距不足
        report = drc.run(b, make_rules())
        self.assertIn("clearance_pad_pad", hits(report))

    def test_crossing_tracks(self):
        b = base_board(name="cross")
        b.tracks.append(model.Track("A", "F.Cu", 0.25, [(5, 10), (12, 10)]))
        b.tracks.append(model.Track("B", "F.Cu", 0.25, [(8, 7), (8, 13)]))
        b.nets = {"A": 1, "B": 1}
        report = drc.run(b, make_rules())
        self.assertIn("clearance_track_track", hits(report))

    def test_parallel_track_near_miss_is_reported(self):
        b = base_board(name="near")
        b.tracks.append(model.Track("A", "F.Cu", 0.25, [(5, 10.0), (12, 10.0)]))
        b.tracks.append(model.Track("B", "F.Cu", 0.25, [(5, 10.3), (12, 10.3)]))
        b.nets = {"A": 1, "B": 1}
        self.assertIn("clearance_track_track", hits(drc.run(b, make_rules())))

    def test_pad_gap_uses_netclass_clearance(self):
        b = base_board(name="netclass-gap")
        for ref, net, x, y in (("U1", "A", 10, 10), ("U2", "B", 10.49, 10.49)):
            f = single_pad(ref, "1", net)
            f.x, f.y = x, y
            b.footprints.append(f)
        b.nets = {"A": 1, "B": 1}
        d = b.footprints[0].place_pads()[0].shape_geom().distance(
            b.footprints[1].place_pads()[0].shape_geom())
        self.assertLess(d, 0.2)
        # 0.15 mm：低于网络类 0.2，但 ≥ 板厂 0.127 → 记 warning（clearance_below_class）；
        # 若低于板厂下限才会记 clearance_pad_pad error。两种都算「被检出」。
        rules_hit = hits(drc.run(b, make_rules()))
        self.assertTrue({"clearance_pad_pad", "clearance_below_class"} & set(rules_hit), rules_hit)


class TestOtherRules(unittest.TestCase):
    def test_unrouted_net(self):
        b = base_board(name="unrouted")
        b.add_footprint("C1", "C_0603", 8, 10, lib=LIB)
        b.fp("C1").pads = {"1": "N1", "2": "N2"}
        b.add_footprint("C2", "C_0603", 14, 10, lib=LIB)
        b.fp("C2").pads = {"1": "N1", "2": "N2"}
        b.nets = {"N1": 2, "N2": 2}
        report = drc.run(b, make_rules())
        self.assertIn("net_not_routed", hits(report))
        self.assertFalse(report["ok"])

    def test_track_too_narrow(self):
        b = base_board(name="narrow")
        b.tracks.append(model.Track("SIG", "F.Cu", 0.08, [(5, 10), (12, 10)]))
        b.nets = {"SIG": 1}
        report = drc.run(b, make_rules())
        self.assertIn("track_width_min", hits(report))
        self.assertFalse(report["ok"])

    def test_annular_ring_too_small(self):
        b = base_board(name="annular")
        b.vias.append(model.Via("GND", 10, 10, drill=0.4, size=0.42))
        b.nets = {"GND": 1}
        report = drc.run(b, make_rules())
        self.assertIn("annular_ring", hits(report))
        self.assertFalse(report["ok"])

    def test_footprint_overlap(self):
        b = base_board(name="overlap")
        b.add_footprint("C1", "C_0603", 10, 10, lib=LIB)
        b.fp("C1").pads = {"1": "A", "2": "B"}
        b.add_footprint("C2", "C_0603", 10.2, 10, lib=LIB)
        b.fp("C2").pads = {"1": "C", "2": "D"}
        b.nets = {"A": 1, "B": 1, "C": 1, "D": 1}
        report = drc.run(b, make_rules())
        self.assertIn("fp_overlap", hits(report))
        self.assertFalse(report["ok"])

    def test_first_finding_has_chapter_and_fix(self):
        b = base_board(name="meta")
        b.vias.append(model.Via("GND", 10, 10, drill=0.4, size=0.42))
        b.nets = {"GND": 1}
        report = drc.run(b, make_rules())
        finding = next(f for f in report["findings"] if f["rule"] == "annular_ring")
        self.assertTrue(finding["chapter"])
        self.assertTrue(finding["fix"])


if __name__ == "__main__":
    unittest.main()
