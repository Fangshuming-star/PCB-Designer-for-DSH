"""严格布局回归：J20 板外 / J2 模块座 / L1 keepout / 所有接口贴边。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import model, place


def _fp(name, pads, courtyard, tags):
    return model.FootprintDef(name=name, pads=pads, courtyard=courtyard, tags=tags)


def make_board():
    b = model.Board(name="strict", stackup=model.Stackup.simple(2, 1.6),
                    outline=[(0, 0), (40, 0), (40, 60), (0, 60)])
    b.add_footprint("J20", "USB-C-16P", 0, 0, value="USB-C")
    b.fp("J20").attach(_fp("USB-C-16P",
                           [model.Pad(str(i), -3 + i * 0.5, 0, 0.6, 1.2) for i in range(1, 17)],
                           (10.4, 8.0), ["connector", "usb"]))
    b.add_footprint("J2", "PIN-2X40-2.54", 0, 0, value="CORE-40P")
    b.fp("J2").attach(_fp("PIN-2X40-2.54",
                          [model.Pad(str(i), 0, 0, 1.7, 1.7, drill=1.0) for i in range(1, 41)],
                          (5.68, 51.4), ["connector", "header"]))
    b.add_footprint("L1", "IND-5040", 18, 30, value="4.7uH")
    b.fp("L1").attach(_fp("IND-5040",
                          [model.Pad("1", -2, 0, 1.8, 1.3), model.Pad("2", 2, 0, 1.8, 1.3)],
                          (7.0, 6.0), ["inductor"]))
    for i, (x, y) in enumerate(((8, 8), (30, 8), (8, 50), (30, 50))):
        ref = f"R{i + 1}"
        b.add_footprint(ref, "R0402", x, y, value="10k")
        b.fp(ref).attach(_fp("R0402", [model.Pad("1", -0.5, 0, 0.5, 0.6),
                                      model.Pad("2", 0.5, 0, 0.5, 0.6)], (1.6, 0.8), []))
    return b


class TestStrictPlace(unittest.TestCase):
    def test_j20_inside_and_all_connectors_edge(self):
        b = make_board()
        rep = place.auto_place(b, None, place.PlaceOptions(
            margin=0.7, gap=0.2, iterations=80),
            blockmap=None)
        self.assertTrue(rep.get("ok"), rep.get("hint") or rep.get("error"))
        self.assertEqual(rep["outside"], [])
        self.assertEqual(rep["unplaced"], [])
        self.assertEqual(rep["overlaps"], 0)
        j20 = next(c for c in rep["connector_edges"].values() if c["kind"] == "usb")
        self.assertLessEqual(j20["distance"], 3.0)
        self.assertEqual(rep["connector_edges"]["J2"]["kind"], "module_socket")
        self.assertTrue(rep["connector_edges"]["J2"]["ok"])
        self.assertTrue(any(k["ref"] == "L1" for k in rep["keepouts"]))
        # J20 不再在 (0,0)
        self.assertFalse(abs(b.fp("J20").x) < 1e-9 and abs(b.fp("J20").y) < 1e-9)


if __name__ == "__main__":
    unittest.main()
