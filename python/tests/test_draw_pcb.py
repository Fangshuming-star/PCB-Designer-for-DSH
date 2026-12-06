"""JLC 原生直画 dry-run：不写 EDA，验证坐标/器件/板框计划。"""
import os
import shutil
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import eda, footprints, model
from pcbforge.project import Project

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tmp", "drawpcb")


class TestDrawPcbPlan(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(ROOT, ignore_errors=True)
        os.makedirs(ROOT, exist_ok=True)
        p = Project(ROOT)
        lib = footprints.builtin()
        b = model.Board(name="draw", stackup=model.Stackup.simple(2, 1.6),
                        outline=[(0, 0), (30, 0), (30, 20), (0, 20)])
        b.add_footprint("U1", "SOIC-8", 10, 10, lib=lib)
        b.add_footprint("R1", "R_0402", 5, 5, angle=90, lib=lib)
        b.tracks.append(model.Track(net="A", layer="F.Cu", width=0.25,
                                    points=[(1, 1), (4, 1)]))
        b.vias.append(model.Via(net="A", x=4, y=1, drill=0.3, size=0.6))
        p.save_board(b)

    def test_plan_uses_current_project_and_mil(self):
        cur = {"ok": True,
               "project": {"uuid": "proj-1", "friendlyName": "JLC"},
               "schematics": [{"uuid": "sch-1", "pages": []}]}
        with mock.patch.object(eda, "project_summary", return_value=cur):
            r = eda.draw_pcb(ROOT, yes=False)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["schematic_uuid"], "sch-1")
        self.assertEqual(r["project_uuid"], "proj-1")
        self.assertEqual(r["components"], 2)
        self.assertEqual(r["outline_segments"], 4)
        self.assertEqual(r["tracks"], 1)
        self.assertEqual(r["vias"], 1)
        self.assertEqual(r["units"], "mil")
        self.assertAlmostEqual(eda._mm_to_pcb(25.4), 1000.0, places=3)


if __name__ == "__main__":
    unittest.main()
