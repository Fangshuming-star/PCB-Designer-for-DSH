"""布局审计回归：J20 板外、连接器贴边、电感 keepout、P6 fail-closed。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import audit, model


def make_board():
    b = model.Board(name="audit", stackup=model.Stackup.simple(2, 1.6),
                    outline=[(0, 0), (40, 0), (40, 60), (0, 60)])
    b.add_footprint("J20", "USB-C-16P", 0, 0, value="USB-C")
    b.fp("J20").attach(model.FootprintDef(
        name="USB-C-16P",
        pads=[model.Pad(str(i), -3 + i * 0.5, 0, 0.6, 1.2) for i in range(1, 17)],
        courtyard=(10.4, 8.0), tags=["connector", "usb"]))
    b.add_footprint("J1", "PIN-1x2-2.54", 20, 30, value="BAT")
    b.fp("J1").attach(model.FootprintDef(
        name="PIN-1x2-2.54",
        pads=[model.Pad("1", -1.27, 0, 1.7, 1.7, drill=1.0),
              model.Pad("2", 1.27, 0, 1.7, 1.7, drill=1.0)],
        courtyard=(5.0, 5.0), tags=["connector", "header"]))
    b.add_footprint("L1", "IND-5040", 25, 20, value="4.7uH")
    b.fp("L1").attach(model.FootprintDef(
        name="IND-5040",
        pads=[model.Pad("1", -2, 0, 1.8, 1.3), model.Pad("2", 2, 0, 1.8, 1.3)],
        courtyard=(7.0, 6.0), tags=["inductor"]))
    b.footprints[0].pads = {"1": "VBUS"}
    return b


class TestLayoutAudit(unittest.TestCase):
    def test_j20_outside_and_unplaced_fail(self):
        b = make_board()
        a = audit.layout_audit(b)
        self.assertFalse(a["ok"])
        self.assertEqual(a["counts"]["outside"], 1)
        self.assertEqual(a["counts"]["unplaced"], 1)
        self.assertEqual(a["outside"][0]["ref"], "J20")
        self.assertTrue(any("板外" in r for r in a["recommendations"]))

    def test_connector_edge_and_keepout(self):
        b = make_board()
        b.fp("J20").x, b.fp("J20").y = 38.0, 30.0  # 贴右边（courtyard 中心）
        a = audit.layout_audit(b)
        j20 = next(c for c in a["connectors"] if c["ref"] == "J20")
        self.assertLessEqual(j20["edge_mm"], 3.0)
        self.assertTrue(any(x["ref"] == "L1" for x in a["inductor_missing_keepout"]))
        b.zones.append(model.Zone("", "*.Cu", kind="keepout",
                                  points=[(20, 16), (30, 16), (30, 24), (20, 24)]))
        a2 = audit.layout_audit(b)
        self.assertFalse(any(x["ref"] == "L1" for x in a2["inductor_missing_keepout"]))

    def test_density_guard(self):
        b = make_board()
        # 把三个器件都塞进 10x10 区域，密度超过 85%
        for ref, x, y in (("J20", 5, 5), ("J1", 12, 5), ("L1", 5, 12)):
            b.fp(ref).x, b.fp(ref).y = x, y
        a = audit.layout_audit(b, density_limit=0.01)
        self.assertTrue(any(i["kind"] == "density" for i in a["issues"]))


if __name__ == "__main__":
    unittest.main()
