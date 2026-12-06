"""人工微调回归：越界/重叠拒绝、合法移动清旧铜、锁器件。"""
import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import edit, footprints, model
from pcbforge.project import Project

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tmp", "edit")


def make_project():
    shutil.rmtree(ROOT, ignore_errors=True)
    os.makedirs(ROOT, exist_ok=True)
    p = Project(ROOT)
    lib = footprints.builtin()
    b = model.Board(name="edit", stackup=model.Stackup.simple(2, 1.6),
                    outline=[(0, 0), (20, 0), (20, 20), (0, 20)])
    b.add_footprint("U1", "SOIC-8", 10, 10, lib=lib)
    b.add_footprint("R1", "R_0402", 5, 5, lib=lib)
    b.tracks.append(model.Track(net="A", layer="F.Cu", width=0.2,
                                points=[(4, 4), (6, 4)]))
    b.vias.append(model.Via(net="A", x=6, y=4, drill=0.3, size=0.6))
    p.save_board(b)
    return p


class TestEdit(unittest.TestCase):
    def test_move_rejects_outside_and_overlap(self):
        make_project()
        r = edit.edit(ROOT, "move", ref="R1", x=100, y=100)
        self.assertFalse(r["ok"])
        self.assertIn("超出板框", r["error"])
        r = edit.edit(ROOT, "move", ref="R1", x=10, y=10)  # 与 U1 重叠
        self.assertFalse(r["ok"])
        self.assertIn("重叠", r["error"])

    def test_legal_move_clears_routing_and_lock(self):
        p = make_project()
        r = edit.edit(ROOT, "move", ref="R1", x=15, y=15)
        self.assertTrue(r["ok"], r)
        self.assertGreaterEqual(r["cleared_routing"], 2)
        b = p.read_board(footprints.builtin())
        self.assertEqual(len(b.tracks), 0)
        self.assertEqual(len(b.vias), 0)
        r = edit.edit(ROOT, "lock", ref="R1")
        self.assertTrue(r["ok"])
        b = p.read_board(footprints.builtin())
        self.assertTrue(b.fp("R1").locked)


if __name__ == "__main__":
    unittest.main()
