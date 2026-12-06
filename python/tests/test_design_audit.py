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
