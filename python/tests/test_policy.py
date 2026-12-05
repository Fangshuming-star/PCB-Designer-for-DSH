"""策略引擎 + 板框解析 + 分段布线的回归测试（v1.4.0）。"""
import json
import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import footprints, model, policy, route, rules

LIB = footprints.builtin()
_TMP_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tmp")
os.makedirs(_TMP_ROOT, exist_ok=True)


def tmp_dir(name):
    d = os.path.join(_TMP_ROOT, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    return d


def make_board(size=(40, 30)):
    w, h = size
    b = model.Board(name="policy", stackup=model.Stackup.simple(2, 1.6),
                    outline=[(0, 0), (w, 0), (w, h), (0, h)])
    b.add_footprint("U1", "SOIC-8", w * 0.3, h * 0.5, value="MCU", lib=LIB)
    b.add_footprint("J1", "PIN-1x4-2.54", w * 0.8, h * 0.5, value="HDR", lib=LIB)
    b.add_footprint("Q1", "SOT-23-3", w * 0.5, h * 0.2, value="MOSFET", lib=LIB)
    b.fp("U1").pads = {"1": "3V3", "2": "GND", "3": "SCK", "4": "A0",
                       "5": "USB_DP", "6": "USB_DN", "7": "MOT_L", "8": "GPIO1"}
    b.fp("J1").pads = {"1": "3V3", "2": "SCK", "3": "USB_DP", "4": "GPIO1"}
    b.fp("Q1").pads = {"1": "MOT_L", "2": "GND", "3": "GPIO1"}
    b.nets = {"3V3": 2, "GND": 2, "SCK": 2, "A0": 1, "USB_DP": 2,
              "USB_DN": 1, "MOT_L": 2, "GPIO1": 3}
    return b


class TestOutlineParsing(unittest.TestCase):
    def test_points_dict(self):
        b = model.Board.from_dict({"outline": {"points": [[0, 0], [12.5, 0], [12.5, 8], [0, 8]]}})
        self.assertEqual(b.outline_size(), (12.5, 8.0, "outline"))

    def test_bare_list_and_strings(self):
        b = model.Board.from_dict({"outline": [["0", "0"], ["20", "0"], ["20", "10"], ["0", "10"]]})
        self.assertEqual(b.outline_size(), (20.0, 10.0, "outline"))

    def test_xy_objects(self):
        b = model.Board.from_dict({"outline": {"points": [
            {"x": 0, "y": 0}, {"x": 30, "y": 0}, {"x": 30, "y": 20}, {"x": 0, "y": 20}]}})
        self.assertEqual(b.outline_size(), (30.0, 20.0, "outline"))

    def test_degenerate_outline_falls_back_to_footprints(self):
        # 真实事故回归：outline 的 x 全部为 0（宽=0）时，不能把板宽报成 0
        b = make_board()
        b.outline = [(0.0, 0.0), (0.0, 0.0), (0.0, 30.0), (0.0, 30.0)]
        w, h, src = b.outline_size()
        self.assertEqual(src, "footprints")
        self.assertGreater(w, 10)
        self.assertGreater(h, 10)

    def test_invalid_points_are_skipped_not_fatal(self):
        b = model.Board.from_dict({"outline": {"points": [
            [0, 0], ["bad", 1], [10, 0], [10, 5], [0, 5]]}})
        self.assertEqual(len(b.outline), 4)
        self.assertEqual(b.outline_size()[0], 10.0)

    def test_project_repairs_degenerate_outline_from_spec(self):
        from pcbforge.project import Project
        td = tmp_dir("outline-repair")
        with open(os.path.join(td, "spec.yaml"), "w", encoding="utf-8") as f:
            f.write("name: t\nmechanical:\n  size_mm: [50, 30]\n")
        b = make_board()
        b.outline = [(0, 0), (0, 0), (0, 20), (0, 20)]
        b.save(os.path.join(td, "board.json"))
        p = Project(td)
        loaded = p.read_board()
        self.assertEqual(loaded.outline_size()[0], 50.0)
        self.assertEqual(loaded.outline_size()[1], 30.0)
        self.assertTrue(any("outline" in x for x in loaded.problems))


class TestPolicyNormalize(unittest.TestCase):
    def test_defaults(self):
        p = policy.normalize(None)
        self.assertIn("astar", p["methods"])
        self.assertEqual(p["order"]["nets"], policy.NET_ORDER)

    def test_unknown_methods_and_weights_filtered(self):
        p = policy.normalize({"methods": ["astar", "warp", "ripup", "astar"],
                              "weights": {"via": 99, "nope": 5}})
        self.assertEqual(p["methods"], ["astar", "ripup"])
        self.assertEqual(p["weights"]["via"], 10.0)
        self.assertNotIn("nope", p["weights"])

    def test_order_is_permutation(self):
        p = policy.normalize({"order": {"nets": ["gpio", "gpio", "power"],
                                        "place": ["io", "power"]}})
        self.assertEqual(sorted(p["order"]["nets"]), sorted(policy.NET_ORDER))
        self.assertEqual(sorted(p["order"]["place"]), sorted(policy.PLACE_ORDER))
        self.assertEqual(p["order"]["nets"][0], "gpio")


class TestScore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.board = make_board()
        cls.rs = rules.RuleSet.default("jlc-2l")
        cls.pol = policy.normalize(None)

    def test_category_lanes(self):
        scored = policy.score_nets(self.board, self.rs, self.pol)
        cats = [r["category"] for r in scored["queue"]]
        # 车道顺序必须单调（同分才允许相邻车道交错；这里只检查前 3 条属于合理类别）
        self.assertEqual(scored["summary"]["nets"], 8)
        self.assertEqual(scored["queue"][0]["rank"], 1)
        self.assertTrue(all(c in policy.NET_ORDER for c in cats))

    def test_unpaired_n_suffix_is_not_diffpair(self):
        # BZ_N 这类「负端」没有 _P 对应，不应被当成差分对
        b = make_board()
        b.nets["BZ_N"] = 1
        b.add_footprint("BZ1", "PIN-1x2-2.54", 5, 5, value="BUZZER", lib=LIB)
        b.fp("BZ1").pads = {"1": "BZ_N", "2": "GND"}
        scored = policy.score_nets(b, self.rs, self.pol)
        row = next(r for r in scored["queue"] if r["net"] == "BZ_N")
        self.assertNotEqual(row["category"], "diffpair")

    def test_paired_diffpair_is_diffpair(self):
        b = make_board()
        b.nets["USB_DP"] = 2
        b.nets["USB_DN"] = 2
        b.fp("U1").pads["6"] = "USB_DN"
        b.fp("J1").pads["5"] = "USB_DN"
        scored = policy.score_nets(b, self.rs, self.pol)
        row = next(r for r in scored["queue"] if r["net"] == "USB_DP")
        self.assertEqual(row["category"], "diffpair")

    def test_weights_change_priority(self):
        low = policy.normalize({"weights": {k: 0 for k in policy.WEIGHTS}})
        high = policy.normalize({"weights": {k: 10 for k in policy.WEIGHTS}})
        q1 = policy.score_nets(self.board, self.rs, low)["queue"]
        q2 = policy.score_nets(self.board, self.rs, high)["queue"]
        self.assertNotEqual([r["priority"] for r in q1], [r["priority"] for r in q2])

    def test_placement_order_category(self):
        po = policy.placement_order(self.board, self.rs, self.pol)
        self.assertEqual(len(po["order"]), 3)
        self.assertEqual(po["rows"][0]["category"], "power")  # Q1 先放
        self.assertTrue(any(r["category"] == "io" for r in po["rows"]))

    def test_policy_roundtrip_in_board_json(self):
        td = tmp_dir("policy-roundtrip")
        b = make_board()
        b.route = {"policy": {"methods": ["astar", "via_min"], "weights": {"via": 7}}}
        path = os.path.join(td, "board.json")
        b.save(path)
        back = model.Board.load(path)
        again = policy.load_board_policy(back)
        self.assertEqual(again["methods"], ["astar", "via_min"])
        self.assertEqual(again["weights"]["via"], 7.0)
        self.assertEqual(json.loads(back.dumps())["route"]["policy"]["methods"],
                         ["astar", "via_min"])


class TestChunkedRoute(unittest.TestCase):
    def _board(self):
        b = model.Board(name="chunk", stackup=model.Stackup.simple(2, 1.6),
                        outline=[(0, 0), (30, 0), (30, 18), (0, 18)])
        b.add_footprint("U1", "SOIC-8", 8, 9, value="MCU", lib=LIB)
        b.add_footprint("J1", "PIN-1x4-2.54", 22, 9, value="HDR", lib=LIB)
        b.fp("U1").pads = {"6": "PWR", "7": "SIG", "8": "IO"}
        b.fp("J1").pads = {"2": "PWR", "3": "SIG", "4": "IO"}
        b.nets = {"PWR": 2, "SIG": 2, "IO": 2}
        return b

    def test_partial_progress_and_resume(self):
        rs = rules.RuleSet.default("jlc-2l")
        b = self._board()
        td = tmp_dir("route-chunk")
        progress = os.path.join(td, "route-progress.json")
        st1 = route.route_board(b, rs, route.RouteOptions(
            res=0.25, max_nets=1, progress_path=progress))
        self.assertTrue(st1["partial"])
        self.assertEqual(st1["stopped_reason"], "chunk_limit")
        self.assertTrue(os.path.exists(progress))
        with open(progress, encoding="utf-8") as f:
            done1 = json.load(f)["done"]
        self.assertEqual(done1, 1)
        remaining = st1["remaining"]
        self.assertEqual(len(remaining), 2)
        st2 = route.route_board(b, rs, route.RouteOptions(
            res=0.25, only_nets=tuple(remaining), progress_path=progress,
            progress_base=1, progress_total=3))
        self.assertFalse(st2["partial"])
        self.assertTrue(st2["ok"])
        with open(progress, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["percent"], 100.0)

    def test_cancel_file_stops(self):
        rs = rules.RuleSet.default("jlc-2l")
        b = self._board()
        td = tmp_dir("route-cancel")
        cancel = os.path.join(td, "route.cancel")
        progress = os.path.join(td, "route-progress.json")
        with open(cancel, "w", encoding="utf-8") as f:
            f.write("stop")
        st = route.route_board(b, rs, route.RouteOptions(
            res=0.25, cancel_file=cancel, progress_path=progress))
        self.assertTrue(st["partial"])
        self.assertEqual(st["stopped_reason"], "cancelled")
        self.assertEqual(st["nets_routed"], 0)

    def test_suggest_res_large_board(self):
        b = make_board(size=(122, 80))
        self.assertGreaterEqual(route.suggest_res(b), 0.2)


if __name__ == "__main__":
    unittest.main()
