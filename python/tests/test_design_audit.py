"""工程规范审计回归：无源同向、圆角、调试/测试点、功率过孔、对称。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import design_audit, footprints, geom, model


LIB = footprints.builtin()


def make_board():
    b = model.Board(name="audit", stackup=model.Stackup.simple(2, 1.6),
                    outline=[(0, 0), (40, 0), (40, 60), (0, 60)])
    b.add_footprint("U4", "SOIC-8", 20, 30, value="MCU", lib=LIB)
    b.add_footprint("R1", "R_0402", 10, 10, angle=0, lib=LIB)
    b.add_footprint("R2", "R_0402", 12, 10, angle=0, lib=LIB)
    b.add_footprint("R3", "R_0402", 14, 10, angle=45, lib=LIB)
    b.add_footprint("C1", "C_0402", 16, 12, angle=90, lib=LIB)
    b.add_footprint("Q1", "SOT-23-3", 20, 45, lib=LIB)
    b.add_footprint("Q4", "SOT-23-3", 20, 15, lib=LIB)
    b.nets = {"RESET": 1}
    b.vias.append(model.Via(net="5V", x=5, y=5, drill=0.3, size=0.6))
    return b


class TestDesignAudit(unittest.TestCase):
    def test_rounded_rect(self):
        pts = geom.rounded_rect(40, 60, 1.5)
        self.assertGreater(len(pts), 4)
        bb = geom.BBox.from_points(pts)
        self.assertAlmostEqual(bb.w, 40, places=4)
        self.assertAlmostEqual(bb.h, 60, places=4)

    def test_engineering_checks(self):
        b = make_board()
        a = design_audit.design_audit(b)
        ids = {c["id"]: c for c in a["checks"]}
        self.assertIn("rounded_outline", ids)
        self.assertFalse(ids["rounded_outline"]["ok"])
        self.assertIn("debug_provision", ids)
        self.assertFalse(ids["debug_provision"]["ok"])  # 无复位/BOOT/TP
        self.assertIn("power_via_current", ids)
        self.assertFalse(ids["power_via_current"]["ok"])  # 5V 过孔 drill 0.3
        self.assertIn("symmetric_layout", ids)

    def test_gnd_pour_required(self):
        b = make_board()
        b.fp("U4").pads = {"1": "GND"}
        a = design_audit.design_audit(b)
        g = next(c for c in a["checks"] if c["id"] == "gnd_pour")
        self.assertFalse(g["ok"])
        self.assertEqual(g["severity"], "error")
        b.zones.append(model.Zone("GND", "F.Cu", kind="pour",
                                  points=[(1, 1), (19, 1), (19, 19), (1, 19)]))
        a = design_audit.design_audit(b)
        g = next(c for c in a["checks"] if c["id"] == "gnd_pour")
        self.assertTrue(g["ok"])

    def test_skip_debug_without_mcu(self):
        b = model.Board(name="simple", stackup=model.Stackup.simple(2, 1.6),
                        outline=[(0, 0), (20, 0), (20, 20), (0, 20)])
        b.add_footprint("R1", "R_0402", 5, 5, lib=LIB)
        a = design_audit.design_audit(b)
        d = next(c for c in a["checks"] if c["id"] == "debug_provision")
        self.assertTrue(d["ok"])


if __name__ == "__main__":
    unittest.main()


class TestRulePolicy(unittest.TestCase):
    """2026-12-06 用户规范清单：条目必须进 error 门禁，而不是只提示。"""

    def test_policy_covers_all_checks(self):
        ids = {c["id"] for c in _all_checks()}
        for cid in ids:
            self.assertIn(cid, design_audit.RULE_POLICY, cid)

    def test_passive_alignment_promoted_to_error(self):
        b = make_board()
        # 大量斜放，必定触发
        for i in range(10):
            b.add_footprint(f"R{10 + i}", "R_0402", 5 + i, 40, angle=45, lib=LIB)
        a = design_audit.design_audit(b)
        c = next(x for x in a["checks"] if x["id"] == "passive_alignment")
        self.assertFalse(c["ok"])
        self.assertEqual(c["severity"], "error")
        self.assertIn("布局-1", c["rule"])
        self.assertFalse(a["ok"])

    def test_track_angle_right_angles_error(self):
        b = make_board()
        b.tracks.append(model.Track(net="A", layer="F.Cu", width=0.25,
                                    points=[(1, 1), (5, 1), (5, 5)]))  # 90°
        a = design_audit.design_audit(b)
        c = next(x for x in a["checks"] if x["id"] == "track_angle_style")
        self.assertFalse(c["ok"])
        self.assertEqual(c["severity"], "error")

    def test_silk_over_pad(self):
        b = make_board()
        pad = b.fp("R1").place_pads()[0]
        b.texts.append(model.BoardText(text="R1", layer="F.Silkscreen",
                                       x=pad.x, y=pad.y, size=0.8))
        a = design_audit.design_audit(b)
        c = next(x for x in a["checks"] if x["id"] == "silk_over_pad")
        self.assertFalse(c["ok"])
        self.assertEqual(c["severity"], "error")

    def test_power_test_points(self):
        b = make_board()
        b.nets = {"5V": 2, "3V3": 2}
        b.fp("R1").pads = {"1": "5V", "2": "GND"}
        b.fp("R2").pads = {"1": "3V3", "2": "GND"}
        a = design_audit.design_audit(b)
        c = next(x for x in a["checks"] if x["id"] == "power_test_points")
        self.assertFalse(c["ok"])
        self.assertIn("5V", c["msg"])
        b.add_footprint("TP1", "TP-1.5", 2, 2, lib=LIB)
        b.fp("TP1").pads = {"1": "5V"}
        b.add_footprint("TP2", "TP-1.5", 4, 2, lib=LIB)
        b.fp("TP2").pads = {"1": "3V3"}
        a = design_audit.design_audit(b)
        c = next(x for x in a["checks"] if x["id"] == "power_test_points")
        self.assertTrue(c["ok"])

    def test_footprint_library_flags_custom(self):
        b = make_board()
        b.footprints[0].fp = "MY-CUSTOM-FP"
        a = design_audit.design_audit(b)
        c = next(x for x in a["checks"] if x["id"] == "footprint_library")
        self.assertIn("MY-CUSTOM-FP", " ".join(str(c["msg"]).split()))


def _all_checks():
    b = make_board()
    return design_audit.design_audit(b)["checks"]

