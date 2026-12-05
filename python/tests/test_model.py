"""板级模型测试：Board/Track/Via/Zone 序列化往返、place_pads 旋转与翻面、courtyard_bbox。"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import footprints
from pcbforge import model


def make_board():
    lib = footprints.builtin()
    b = model.Board(name="model-test", stackup=model.Stackup.simple(2, 1.6),
                    outline=[(0, 0), (40, 0), (40, 30), (0, 30)], corners_radius=1.5)
    b.add_footprint("U1", "SOIC-8", 12.34, 15.67, angle=45, value="OPA", mpn="X1",
                    pads={"1": "IN", "2": "GND", "8": "V+"}, lib=lib)
    b.add_footprint("C1", "C_0603", 3.21, 4.56, angle=90, side="bottom",
                    value="100n", pads={"1": "V+", "2": "GND"}, lib=lib)
    b.tracks.append(model.Track("GND", "B.Cu", 0.35,
                                [(1.2345, 2.3456), (5.6789, 9.8765)]))
    b.tracks.append(model.Track("IN", "F.Cu", 0.25, [(0.1, 0.2), (1.1, 1.2)], neckdown=True))
    b.vias.append(model.Via("GND", 10.123, 11.456, 0.3, 0.6))
    b.vias.append(model.Via("IN", 5.5, 6.5, 0.4, 0.8,
                            layers=("F.Cu", "In1.Cu"), stitch=True))
    b.zones.append(model.Zone("GND", "F.Cu",
                              points=[(0, 0), (10, 0), (10, 10), (0, 10)],
                              clearance=0.25,
                              filled=[[(0, 0), (1, 0), (1, 1), (0, 1)]]))
    b.texts.append(model.BoardText("HELLO", "F.SilkS", 5, 5, size=1.2, angle=90, mirror=False))
    b.holes.append(model.Hole(2, 2, 3.2, plated=False, role="mount"))
    b.nets = {"GND": 3, "IN": 2, "V+": 2}
    b.rules = {"profit": "jlc-2l", "netclasses": {"Default": {"track_width": 0.25}}}
    b.meta = {"created": "2026-01-01", "generator": "pcbforge"}
    return b


class TestSerialization(unittest.TestCase):
    def test_board_roundtrip_equivalent(self):
        b = make_board()
        d1 = b.to_dict()
        # 过一遍 JSON 文本，确保只含可序列化类型
        d2 = model.Board.from_dict(json.loads(json.dumps(d1))).to_dict()
        self.assertEqual(d1, d2)
        self.assertEqual(d1["schema"], model.SCHEMA)
        self.assertEqual(d1["outline"]["corners_radius"], 1.5)
        self.assertEqual([f["ref"] for f in d1["footprints"]], ["C1", "U1"])

    def test_board_copy_matches_dumps(self):
        b = make_board()
        self.assertEqual(b.copy().dumps(), b.dumps())

    def test_track_roundtrip(self):
        for t in (model.Track("GND", "B.Cu", 0.35, [(1.5, 2.5), (3.5, 4.5)]),
                  model.Track("IN", "F.Cu", 0.25, [(0.1, 0.2), (1.1, 1.2)], neckdown=True)):
            self.assertEqual(model.Track.from_dict(t.to_dict()).to_dict(), t.to_dict())
        self.assertTrue(model.Track.from_dict(
            model.Track("IN", "F.Cu", 0.25, [(0, 0), (1, 1)], neckdown=True).to_dict()).neckdown)

    def test_via_roundtrip(self):
        for v in (model.Via("GND", 1.5, 2.5),
                  model.Via("IN", 3.5, 4.5, 0.4, 0.8, layers=("F.Cu", "In1.Cu"), stitch=True)):
            self.assertEqual(model.Via.from_dict(v.to_dict()).to_dict(), v.to_dict())

    def test_zone_roundtrip(self):
        z = model.Zone("GND", "F.Cu", points=[(0, 0), (10, 0), (10, 10), (0, 10)],
                       priority=2, clearance=0.25, thermal=False, keep_islands=True,
                       filled=[[(0, 0), (1, 0), (1, 1), (0, 1)],
                               [(0.2, 0.2), (0.2, 0.4), (0.4, 0.4)]])
        back = model.Zone.from_dict(z.to_dict())
        self.assertEqual(back.to_dict(), z.to_dict())
        self.assertFalse(back.thermal)
        self.assertTrue(back.keep_islands)
        self.assertEqual(len(back.filled), 2)


class TestPlacePads(unittest.TestCase):
    def setUp(self):
        self.defn = model.FootprintDef(
            name="T", pads=[model.Pad("1", 1, 0, 0.5, 0.5),
                            model.Pad("2", 0, 1, 0.5, 0.5)],
            courtyard=(4.0, 2.0))

    def test_rotate_90_and_net(self):
        f = model.Footprint("U9", "T", 10, 10, angle=90,
                            pads={"1": "N1"}).attach(self.defn)
        pads = {p.num: p for p in f.place_pads()}
        # 局部 (1,0) 逆时针 90° -> (0,1)，再平移到 (10,10) -> (10,11)
        self.assertAlmostEqual(pads["1"].x, 10.0)
        self.assertAlmostEqual(pads["1"].y, 11.0)
        self.assertAlmostEqual(pads["2"].x, 9.0)
        self.assertAlmostEqual(pads["2"].y, 10.0)
        self.assertAlmostEqual(pads["1"].angle, 90.0)
        self.assertEqual(pads["1"].net, "N1")
        self.assertEqual(pads["2"].net, "NO_NET")
        self.assertEqual(pads["1"].layers, ["F.Cu"])

    def test_bottom_mirror_and_angle(self):
        f = model.Footprint("U8", "T", 10, 10, angle=90, side="bottom",
                            pads={"1": "N1"}).attach(self.defn)
        pads = {p.num: p for p in f.place_pads()}
        # 翻面：以 y=10 为镜像轴，角度取反
        self.assertAlmostEqual(pads["1"].x, 10.0)
        self.assertAlmostEqual(pads["1"].y, 9.0)
        self.assertAlmostEqual(pads["2"].x, 9.0)
        self.assertAlmostEqual(pads["2"].y, 10.0)
        self.assertAlmostEqual(pads["1"].angle, -90.0)
        self.assertEqual(pads["1"].side, "bottom")

    def test_bottom_smd_pad_should_be_on_bcu(self):
        f = model.Footprint("U8", "T", 10, 10, angle=90, side="bottom").attach(self.defn)
        self.assertEqual(f.place_pads()[0].layers, ["B.Cu"])


class TestCourtyardBBox(unittest.TestCase):
    def setUp(self):
        self.defn = model.FootprintDef(
            name="T", pads=[model.Pad("1", 1, 0, 0.5, 0.5)],
            courtyard=(4.0, 2.0))

    def test_rotation_swaps_width_height(self):
        f = model.Footprint("U1", "T", 10, 10, angle=0).attach(self.defn)
        self.assertEqual(f.courtyard_bbox(), model.BBox(8, 9, 12, 11))
        f.angle = 90
        b = f.courtyard_bbox()
        self.assertAlmostEqual(b.w, 2.0)
        self.assertAlmostEqual(b.h, 4.0)
        self.assertAlmostEqual(b.cx, 10.0)
        self.assertAlmostEqual(b.cy, 10.0)

    def test_fallback_from_pads_and_bottom_mirror(self):
        d = model.FootprintDef(name="A", pads=[model.Pad("1", 0, 0, 1, 1),
                                               model.Pad("2", 3, 3, 1, 1)])
        top = model.Footprint("U1", "A", 10, 10).attach(d)
        self.assertEqual(top.courtyard_bbox(), model.BBox(9.5, 9.5, 12.5, 12.5))
        bottom = model.Footprint("U2", "A", 10, 10, side="bottom").attach(d)
        # 翻面以器件 y 为轴镜像
        self.assertEqual(bottom.courtyard_bbox(), model.BBox(9.5, 7.5, 12.5, 10.5))


if __name__ == "__main__":
    unittest.main()
