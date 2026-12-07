"""原生直画（eda_build）：坐标/层号/焊盘网络计划的纯计算单测（不连 EDA）。"""
import json
import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import eda_build, footprints, model


def _board(layers: int = 4):
    lib = footprints.builtin()
    b = model.Board(name="t", stackup=model.Stackup.simple(layers, 1.6),
                    outline=[(0, 0), (40, 0), (40, 60), (0, 60)])
    b.add_footprint("U1", "SOIC-8", 10.0, 20.0, angle=90, lib=lib)
    b.add_footprint("R1", "R_0402", 5.0, 5.0, side="bottom", lib=lib)
    b.footprints[0].pads["1"] = "V3V3"
    b.tracks.append(model.Track(net="V3V3", layer="In1.Cu", width=0.2,
                                points=[(1.0, 2.0), (3.0, 2.0)]))
    b.tracks.append(model.Track(net="GND", layer="B.Cu", width=0.3,
                                points=[(1.0, 1.0), (1.0, 4.0)]))
    b.vias.append(model.Via(net="GND", x=2.0, y=3.0, drill=0.3, size=0.6))
    return b


class TestLayerIds(unittest.TestCase):
    def test_mapping_matches_epcb_layerid(self):
        self.assertEqual(eda_build.layer_id("F.Cu"), 1)
        self.assertEqual(eda_build.layer_id("B.Cu"), 2)
        self.assertEqual(eda_build.layer_id("In1.Cu"), 15)
        self.assertEqual(eda_build.layer_id("In2.Cu"), 16)
        self.assertEqual(eda_build.layer_id("In4.Cu"), 18)
        self.assertEqual(eda_build.BOARD_OUTLINE_LAYER, 11)

    def test_mil_roundtrip(self):
        self.assertAlmostEqual(eda_build.mil(25.4), 1000.0, places=3)
        self.assertAlmostEqual(eda_build.mil(1000.0 / eda_build.MIL), 1000.0, places=1)


class TestPlanBuild(unittest.TestCase):
    def test_y_is_negated_for_jlc_canvas(self):
        plan = eda_build.plan_build(_board())
        comps = {c["ref"]: c for c in plan["components"]}
        self.assertAlmostEqual(comps["U1"]["x"], eda_build.mil(10.0), places=3)
        self.assertAlmostEqual(comps["U1"]["y"], eda_build.mil(-20.0), places=3)
        self.assertEqual(comps["U1"]["rot"], 90.0)
        self.assertEqual(comps["U1"]["layer"], 1)
        self.assertEqual(comps["R1"]["layer"], 2)

    def test_outline_uses_mil_and_negative_y(self):
        plan = eda_build.plan_build(_board())
        self.assertEqual(len(plan["outline"]), 4)
        self.assertAlmostEqual(plan["outline"][2][0], eda_build.mil(40.0), places=3)
        self.assertAlmostEqual(plan["outline"][2][1], eda_build.mil(-60.0), places=3)

    def test_tracks_split_and_layers(self):
        plan = eda_build.plan_build(_board())
        by_net = {}
        for t in plan["tracks"]:
            by_net.setdefault(t["net"], []).append(t)
        self.assertEqual(len(plan["tracks"]), 2)
        self.assertEqual(by_net["V3V3"][0]["layer"], 15)   # In1.Cu
        self.assertEqual(by_net["GND"][0]["layer"], 2)      # B.Cu
        self.assertAlmostEqual(by_net["GND"][0]["y1"], eda_build.mil(-1.0), places=3)

    def test_pads_and_vias(self):
        plan = eda_build.plan_build(_board())
        comps = {c["ref"]: c for c in plan["components"]}
        self.assertEqual(comps["U1"]["pads"].get("1"), "V3V3")
        self.assertEqual(plan["vias"][0]["net"], "GND")
        self.assertEqual(plan["counts"]["components"], 2)
        self.assertEqual(plan["units"], "mil")

    def test_counts_match_plan(self):
        plan = eda_build.plan_build(_board())
        c = plan["counts"]
        self.assertEqual(c["components"], len(plan["components"]))
        self.assertEqual(c["tracks"], len(plan["tracks"]))
        self.assertEqual(c["vias"], len(plan["vias"]))


class TestResolveContext(unittest.TestCase):
    def setUp(self):
        self.root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tmp", "edactx")
        shutil.rmtree(self.root, ignore_errors=True)
        os.makedirs(os.path.join(self.root, "checks"), exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_reads_schematic_record(self):
        with open(os.path.join(self.root, "checks", "eda-schematic.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"eda_project": {"uuid": "P1", "friendlyName": "PCBForge-x"},
                       "schematic": {"uuid": "S1"}}, f)
        ctx = eda_build.resolve_context(self.root)
        self.assertEqual(ctx["project_uuid"], "P1")
        self.assertEqual(ctx["schematic_uuid"], "S1")
        self.assertTrue(ctx["schematic_record"])

    def test_empty_project(self):
        ctx = eda_build.resolve_context(self.root)
        self.assertEqual(ctx["project_uuid"], "")
        self.assertFalse(ctx["schematic_record"])


if __name__ == "__main__":
    unittest.main()


class TestEnetParser(unittest.TestCase):
    SAMPLE = """{
      "version": "2.0.0",
      "components": {
        "gge1": {"props": {"Designator": "C1"},
                 "pins": {"1": {"net": "VBAT_IN"}, "2": {"net": "GND"}}},
        "gge2": {"props": {"Designator": "R1"},
                 "pins": [{"pinNumber": "1", "net": "VBAT_IN"},
                          {"pinNumber": "2", "net": "RESET"}]}
      }
    }"""

    def test_parses_pin_maps(self):
        r = eda_build.parse_enet(self.SAMPLE)
        self.assertTrue(r["ok"])
        self.assertEqual(r["components"]["C1"], {"1": "VBAT_IN", "2": "GND"})
        self.assertEqual(r["components"]["R1"]["2"], "RESET")
        self.assertEqual(r["counts"]["components"], 2)
        self.assertEqual(r["counts"]["nets"], 3)
        self.assertEqual(r["counts"]["pins"], 4)

    def test_bad_json(self):
        r = eda_build.parse_enet("not json")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "netlist_not_json")

    def test_netlist_overrides_board_pads(self):
        """from_schematic 时网络以网表为准，而不是本地 board.json。"""
        b = _board()
        b.footprints[0].pads["1"] = "OLD_NET"
        plan = eda_build.plan_build(b)
        comps = {c["ref"]: c for c in plan["components"]}
        self.assertEqual(comps["U1"]["pads"].get("1"), "OLD_NET")
        parsed = eda_build.parse_enet(self.SAMPLE)
        pinmap = parsed["components"].get("C1") or {}
        self.assertEqual(pinmap["1"], "VBAT_IN")
