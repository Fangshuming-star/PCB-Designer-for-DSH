"""渲染测试：render_svg 是合法 XML 且含 polygon/path；render_png 通过有效性检查。"""
import os
import shutil
import sys
import tempfile
import unittest
import uuid
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import footprints, model, render

LIB = footprints.builtin()


def make_board():
    b = model.Board(name="render", stackup=model.Stackup.simple(2, 1.6),
                    outline=[(0, 0), (30, 0), (30, 20), (0, 20)])
    b.add_footprint("U1", "SOIC-8", 10, 10, value="MCU", lib=LIB)
    b.add_footprint("C1", "C_0603", 14, 6, value="100n", lib=LIB)
    b.fp("U1").pads = {"1": "3V3", "2": "GND", "3": "SIG"}
    b.fp("C1").pads = {"1": "3V3", "2": "GND"}
    b.tracks.append(model.Track("3V3", "F.Cu", 0.6, [(5.6, 11.905), (13.175, 6.0)]))
    b.tracks.append(model.Track("SIG", "F.Cu", 0.25, [(5.6, 9.365), (22.0, 10.0)]))
    b.vias.append(model.Via("GND", 18, 12, 0.3, 0.6))
    b.holes.append(model.Hole(3, 3, 3.2, plated=False, role="mount"))
    b.texts.append(model.BoardText("PCB", "F.SilkS", 25, 17, size=1.2))
    b.nets = {"3V3": 2, "GND": 2, "SIG": 1}
    return b


class TestRenderSvg(unittest.TestCase):
    def test_valid_xml_with_polygon_and_path(self):
        svg = render.render_svg(make_board())
        root = ET.fromstring(svg)          # 非法 XML 会直接抛异常
        self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertIn('xmlns="http://www.w3.org/2000/svg"', svg)
        self.assertGreater(int(root.get("width")), 0)
        self.assertGreater(float(root.get("height")), 0)
        self.assertIsNotNone(root.get("viewBox"))
        tags = [el.tag.split("}")[-1] for el in root.iter()]
        self.assertIn("polygon", tags)     # 板框/焊盘
        self.assertIn("path", tags)        # 走线/丝印
        self.assertIn("circle", tags)      # 过孔/安装孔
        self.assertGreater(tags.count("polygon"), 1)

    def test_single_layer_option(self):
        svg = render.render_svg(make_board(),
                                render.RenderOptions(layers=["Edge.Cuts"], show_silk=False,
                                                     show_pads=False, show_tracks=False))
        root = ET.fromstring(svg)
        self.assertTrue(root.tag.endswith("svg"))
        self.assertGreaterEqual(
            [el.tag.split("}")[-1] for el in root.iter()].count("polygon"), 1)

    def test_drc_findings_are_marked(self):
        findings = [{"rule": "clearance_track_track", "severity": "error",
                     "message": "test", "location": (10.0, 10.0)}]
        svg = render.render_svg(make_board(),
                                render.RenderOptions(drc_findings=findings))
        root = ET.fromstring(svg)
        self.assertIn("clearance_track_track", svg)
        self.assertIn("circle", [el.tag.split("}")[-1] for el in root.iter()])


class TestRenderPng(unittest.TestCase):
    def setUp(self):
        try:
            import PIL  # noqa: F401
        except Exception:  # noqa: BLE001
            self.skipTest("Pillow 不可用")
        # 不用 TemporaryDirectory：它创建 0o700 目录，在当前沙箱下会被拒绝写入
        self.tmp = os.path.join(tempfile.gettempdir(), "pcbforge-test-" + uuid.uuid4().hex[:10])
        os.makedirs(self.tmp, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_png_passes_validity_check(self):
        path = os.path.join(self.tmp, "net-front.png")
        out = render.render_png(make_board(), path, render.RenderOptions(width_px=1200))
        self.assertTrue(out["ok"], out)
        self.assertTrue(os.path.exists(path))
        chk = render.check_png(path)
        self.assertTrue(chk["ok"], chk)
        self.assertEqual(chk["size"][0], 1200)
        self.assertGreater(chk["unique_colors"], 8)
        self.assertGreater(chk["content_ratio"], 0.02)

    def test_check_png_rejects_blank_image(self):
        from PIL import Image
        path = os.path.join(self.tmp, "blank.png")
        Image.new("RGB", (400, 300), "#101418").save(path)
        chk = render.check_png(path)
        self.assertFalse(chk["ok"])
        self.assertTrue(chk["error"])


if __name__ == "__main__":
    unittest.main()
