"""导出测试：.kicad_pcb 写完读回校验；Gerber 文件/包围盒；钻孔表；写盘再读回一致。"""
import hashlib
import os
import shutil
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import dfm, emit_gerber, emit_kicad, footprints, model, pour, rules

LIB = footprints.builtin()


def make_board():
    rs = rules.RuleSet.default("jlc-2l")
    b = model.Board(name="emit", stackup=model.Stackup.simple(2, 1.6),
                    outline=[(0, 0), (30, 0), (30, 20), (0, 20)])
    b.add_footprint("U1", "SOIC-8", 10, 10, value="MCU", mpn="X1", lib=LIB)
    b.add_footprint("C1", "C_0603", 14, 6, value="100n", lib=LIB)
    b.add_footprint("J1", "PIN-1x4-2.54", 26, 10, value="HDR", lib=LIB)
    b.fp("U1").pads = {"1": "3V3", "2": "GND", "3": "SIG"}
    b.fp("C1").pads = {"1": "3V3", "2": "GND"}
    b.fp("J1").pads = {"1": "3V3", "2": "GND", "3": "SIG", "4": "IO"}
    b.tracks.append(model.Track("3V3", "F.Cu", 0.6, [(5.6, 11.905), (13.175, 6.0)]))
    b.tracks.append(model.Track("GND", "F.Cu", 0.6, [(5.6, 10.635), (14.825, 6.0)]))
    b.tracks.append(model.Track("SIG", "F.Cu", 0.25, [(5.6, 9.365), (22.0, 10.0)]))
    b.vias.append(model.Via("GND", 18, 12, 0.3, 0.6))
    b.holes.append(model.Hole(3, 3, 3.2, plated=False, role="mount"))
    b.nets = {"3V3": 2, "GND": 2, "SIG": 2, "IO": 1}
    b.zones.append(model.Zone("GND", "F.Cu",
                              points=[(0.5, 0.5), (29.5, 0.5), (29.5, 19.5), (0.5, 19.5)],
                              clearance=0.25))
    pour.fill_zone(b, b.zones[0], rs)
    return b


class TestEmit(unittest.TestCase):
    def setUp(self):
        self.board = make_board()
        # 不用 TemporaryDirectory：它创建 0o700 目录，在当前沙箱下会被拒绝写入
        self.tmp = os.path.join(tempfile.gettempdir(), "pcbforge-test-" + uuid.uuid4().hex[:10])
        os.makedirs(self.tmp, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_kicad_write_and_verify(self):
        path = os.path.join(self.tmp, "board.kicad_pcb")
        text = emit_kicad.write_kicad(self.board, path)
        self.assertTrue(text.startswith("(kicad_pcb"))
        self.assertIn("Edge.Cuts", text)
        self.assertIn("(segment", text)
        self.assertIn("(via", text)
        self.assertIn("(zone", text)
        report = emit_kicad.verify_export(self.board, path)
        self.assertTrue(report["ok"], report["mismatch"])
        st = emit_kicad.read_kicad(path)
        expect_pads = sum(len(f.definition().pads) for f in self.board.footprints)
        self.assertEqual(st["pads"], expect_pads)
        self.assertEqual(st["segments"], 3)
        self.assertEqual(st["vias"], 1)
        self.assertEqual(st["zones"], 1)
        self.assertEqual(st["outline_points"], 4)
        self.assertEqual(st["filled_polygons"], len(self.board.zones[0].filled))

    def test_gerber_files_nonempty_and_bbox(self):
        outdir = os.path.join(self.tmp, "gerber")
        manifest = emit_gerber.write_gerber(self.board, outdir)
        files = manifest["files"]
        self.assertGreater(len(files), 0)
        stats = {}
        for fn, info in files.items():
            path = os.path.join(outdir, fn)
            self.assertTrue(os.path.exists(path), fn)
            self.assertGreater(os.path.getsize(path), 0, fn)
            with open(path, "rb") as f:
                data = f.read()
            self.assertEqual(len(data), info["bytes"], fn)
            self.assertEqual(hashlib.sha256(data).hexdigest(), info["sha256"], fn)
            if fn.endswith(".gbr"):
                stats[fn] = emit_gerber.read_gerber_stats(path)
        self.assertTrue(any(fn.endswith("F_Cu.gbr") for fn in stats))
        for fn, st in stats.items():
            self.assertIsNotNone(st["bbox"], fn)
            self.assertGreater(st["flashes"] + st["draws"] + st["regions"], 0, fn)
        report = emit_gerber.verify_gerber(self.board, outdir, manifest)
        self.assertTrue(report["ok"], report["issues"])
        self.assertGreaterEqual(report["drill_tools"], 1)

    def test_drill_table_and_file(self):
        outdir = os.path.join(self.tmp, "drill")
        manifest = emit_gerber.write_gerber(self.board, outdir)
        self.assertGreater(len(manifest["drill"]), 0)
        # 4 个 THT 排针 + 1 个过孔 + 1 个安装孔
        self.assertEqual(sum(row["count"] for row in manifest["drill"]), 6)
        drill_files = [fn for fn in manifest["files"] if fn.endswith(".drl")]
        self.assertEqual(len(drill_files), 1)
        with open(os.path.join(outdir, drill_files[0]), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("M48", text)
        self.assertIn("METRIC", text)
        self.assertIn("T01C0.300", text)
        self.assertIn("T02C1.000", text)
        self.assertIn("T03C3.200", text)
        self.assertGreater(len(dfm.drill_table(self.board)), 0)

    def test_mask_gerber_covers_all_pads(self):
        outdir = os.path.join(self.tmp, "mask")
        manifest = emit_gerber.write_gerber(self.board, outdir)
        mask_file = next(fn for fn in manifest["files"] if fn.endswith("F_Mask.gbr"))
        st = emit_gerber.read_gerber_stats(os.path.join(outdir, mask_file))
        expect = len([p for p in self.board.all_pads() if p.pad_type != "npth"])
        self.assertEqual(st["flashes"], expect)


if __name__ == "__main__":
    unittest.main()
