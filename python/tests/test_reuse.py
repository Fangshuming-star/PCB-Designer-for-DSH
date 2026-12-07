"""布局复用库（reuse.py）单测：子图同构不认位号/网络名、属性过滤、save/search/apply、
以及「器件数不一致就拒绝」的边界。
"""
import argparse
import json
import os
import sys
import unittest

try:  # 既能被 `-m unittest tests.x` 当包导入，也能被 discover 当顶层模块导入
    from . import _tmp
except ImportError:  # pragma: no cover - discover -s tests 时没有父包
    import _tmp

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import footprints, geom, model, reuse

SOURCE = {
    "refs": {"U": "U1", "L": "L1", "C1": "C1", "C2": "C2", "R": "R1"},
    "pos": {"U1": (20, 20), "L1": (30, 20), "C1": (14, 15), "C2": (34, 15),
            "R1": (22, 12)},
    "attrs": {"U1": ("SOIC-8", "TPS5430", "TPS5430"),
              "L1": ("L_0603", "10uH", ""),
              "C1": ("C_0603", "10uF", ""),
              "C2": ("C_0603", "100nF", ""),
              "R1": ("R_0603", "10k", "")},
    "nets": {"VIN": [("U1", "1"), ("C1", "1")],
             "SW": [("U1", "2"), ("L1", "1")],
             "VOUT": [("L1", "2"), ("C2", "1"), ("R1", "1")],
             "FB": [("U1", "4"), ("R1", "2")],
             "GND": [("U1", "5"), ("C1", "2"), ("C2", "2")]},
}

RENAMED = {
    "refs": {"U": "U9", "L": "L9", "C1": "C9", "C2": "C10", "R": "R9"},
    "pos": {"U9": (30, 20), "L9": (30, 20), "C9": (30, 20), "C10": (30, 20),
            "R9": (30, 20)},
    "attrs": {"U9": ("SOIC-8", "TPS5430", "TPS5430"),
              "L9": ("L_0603", "10uH", ""),
              "C9": ("C_0603", "10uF", ""),
              "C10": ("C_0603", "100nF", ""),
              "R9": ("R_0603", "10k", "")},
    # 网络名全部改掉、引脚顺序也换，但拓扑/属性相同
    "nets": {"PWR": [("U9", "1"), ("C9", "1")],
             "SWX": [("U9", "2"), ("L9", "1")],
             "OUTX": [("L9", "2"), ("C10", "1"), ("R9", "1")],
             "FBX": [("U9", "4"), ("R9", "2")],
             "GNDX": [("U9", "5"), ("C9", "2"), ("C10", "2")]},
}


def make_board(spec, name="reuse-demo", extra_tp=False):
    lib = footprints.builtin()
    b = model.Board(name=name)
    b.outline = [(0, 0), (60, 0), (60, 40), (0, 40)]
    for ref, (x, y) in spec["pos"].items():
        fp, value, mpn = spec["attrs"][ref]
        b.add_footprint(ref, fp, x, y, value=value, mpn=mpn, lib=lib)
    for net, nodes in spec["nets"].items():
        for (ref, pin) in nodes:
            b.fp(ref).pads.setdefault(pin, net)
    if extra_tp:
        b.add_footprint("TP1", "TP-1.5", 40, 30, lib=lib)
        b.fp("TP1").pads = {"1": "TPNET"}
    return b


def members_of(spec):
    return sorted(spec["attrs"])


def write_modules(project: str, members, extra_tp=False):
    ms = sorted(members) + (["TP1"] if extra_tp else [])
    data = {"version": "0.1", "blocks": [
        {"id": "buck", "role": "power", "members": ms}]}
    with open(os.path.join(project, "modules.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


class TestGraphMatch(unittest.TestCase):
    def _record(self, board, members):
        graph = reuse.block_graph(board, members)
        return {"id": "buck", "name": "buck", "role": "power",
                "signature": {
                    "components": [{"mpn": c["mpn"], "footprint": c["footprint"],
                                    "value": c["value"]} for c in graph["components"]],
                    "nets": graph["nets"],
                    "topology": graph["topology"],
                },
                "components": [{"ref": c["ref"], "dx": 0, "dy": 0, "rot": 0}
                               for c in graph["components"]]}

    def test_match_ignores_refs_and_net_names(self):
        a = make_board(SOURCE, "a")
        b = make_board(RENAMED, "b")
        rec = self._record(a, members_of(SOURCE))
        target = reuse.block_graph(b, members_of(RENAMED))
        matched = reuse.match_library_block(rec, target, min_score=0.55)
        self.assertIsNotNone(matched)
        assert matched is not None
        self.assertTrue(matched["exact"])
        self.assertGreaterEqual(matched["score"], 0.99)
        pairs = {(p["lib_ref"], p["target_ref"]) for p in matched["pairs"]}
        self.assertIn(("U1", "U9"), pairs)
        self.assertIn(("L1", "L9"), pairs)

    def test_matching_deterministic(self):
        a = make_board(SOURCE, "a")
        b = make_board(RENAMED, "b")
        rec = self._record(a, members_of(SOURCE))
        target = reuse.block_graph(b, members_of(RENAMED))
        m1 = reuse.evaluate_library_block(rec, target)
        m2 = reuse.evaluate_library_block(rec, target)
        self.assertIsNotNone(m1)
        assert m1 is not None and m2 is not None
        self.assertEqual(m1["match_score"], m2["match_score"])
        self.assertEqual(m1["mapping"], m2["mapping"])

    def test_attr_filter_rejects_different_part(self):
        rec_bad = {"id": "x", "signature": {
            "components": [{"mpn": "OTHER", "footprint": "SOIC-8", "value": "OTHER"}],
            "nets": {}, "topology": []},
            "components": [{"ref": "U1", "dx": 0, "dy": 0, "rot": 0}]}
        target = reuse.block_graph(make_board(RENAMED, "b"), members_of(RENAMED))
        self.assertIsNone(reuse.match_library_block(rec_bad, target))

    def test_no_match_when_topology_differs(self):
        a = make_board(SOURCE, "a")
        rec = self._record(a, members_of(SOURCE))
        # 目标块只有 3 件，拓扑规模也对不上
        small = model.Board(name="small")
        small.outline = [(0, 0), (40, 0), (40, 30), (0, 30)]
        lib = footprints.builtin()
        for ref, fp in (("U9", "SOIC-8"), ("L9", "L_0603"), ("C9", "C_0603")):
            small.add_footprint(ref, fp, 20, 15, lib=lib)
        small.fp("U9").pads = {"1": "PWR", "2": "SWX"}
        small.fp("L9").pads = {"1": "SWX", "2": "OUTX"}
        small.fp("C9").pads = {"1": "OUTX", "2": "PWR"}
        target = reuse.block_graph(small, ["U9", "L9", "C9"])
        self.assertIsNone(reuse.match_library_block(rec, target))
        # 属性通配符：库里空属性不阻断匹配
        self.assertTrue(reuse.attr_compatible({"mpn": "", "footprint": "", "value": ""},
                                              {"mpn": "X", "footprint": "Y", "value": "Z"}))


class TestCmdReuse(unittest.TestCase):
    def test_save_list_search_apply_roundtrip(self):
        with _tmp.tempdir() as tmp:
            a = make_board(SOURCE, "a")
            a.save(os.path.join(tmp, "board.json"))
            write_modules(tmp, members_of(SOURCE))

            args = argparse.Namespace(project=tmp, sub="save", block="buck",
                                      query="", name="buck-test", min_score=0.55,
                                      apply=False)
            self.assertEqual(reuse.cmd_reuse(args), 0)
            lib_path = os.path.join(tmp, "reuse", "layouts.json")
            self.assertTrue(os.path.exists(lib_path))
            with open(lib_path, encoding="utf-8") as f:
                libdata = json.load(f)
            self.assertEqual(len(libdata["blocks"]), 1)
            self.assertTrue(libdata["blocks"][0]["signature"]["topology"])

            # 换一块「改了位号/网络名」的板，仍应命中
            b = make_board(RENAMED, "b")
            b.save(os.path.join(tmp, "board.json"))
            # 位号/网络名全换了，分区结果必须跟着更新：否则 checks/modules.json 里的
            # 成员在新板上一个都找不到（target_components 会是 0），search 无从匹配。
            write_modules(tmp, members_of(RENAMED))
            args.sub, args.block, args.name = "search", "buck", ""
            self.assertEqual(reuse.cmd_reuse(args), 0)
            with open(os.path.join(tmp, "checks", "reuse.json"), encoding="utf-8") as f:
                searched = json.load(f)
            self.assertEqual(searched["count"], 1)
            self.assertGreaterEqual(searched["candidates"][0]["score"], 0.99)

            args.sub, args.name, args.apply = "apply", "buck-test", True
            self.assertEqual(reuse.cmd_reuse(args), 0)
            with open(os.path.join(tmp, "checks", "reuse.json"), encoding="utf-8") as f:
                applied = json.load(f)
            self.assertTrue(applied["applied"])
            lib = footprints.builtin()
            board2 = model.Board.load(os.path.join(tmp, "board.json"), lib=lib)
            moved = [f for f in board2.footprints
                     if (round(f.x, 3), round(f.y, 3)) != (30.0, 20.0)]
            self.assertGreater(len(moved), 0, "apply 没有移动任何器件")
            poly = geom.Poly(tuple(board2.outline))
            for f in board2.footprints:
                bb = f.courtyard_bbox()
                corners = [(bb.x0, bb.y0), (bb.x1, bb.y0), (bb.x1, bb.y1), (bb.x0, bb.y1)]
                self.assertTrue(all(poly.contains_point(c) for c in corners), f.ref)

    def test_apply_refuses_member_count_mismatch(self):
        with _tmp.tempdir() as tmp:
            a = make_board(SOURCE, "a")
            a.save(os.path.join(tmp, "board.json"))
            write_modules(tmp, members_of(SOURCE))
            args = argparse.Namespace(project=tmp, sub="save", block="buck",
                                      query="", name="buck-test", min_score=0.55,
                                      apply=False)
            self.assertEqual(reuse.cmd_reuse(args), 0)

            b = make_board(RENAMED, "b", extra_tp=True)
            b.save(os.path.join(tmp, "board.json"))
            write_modules(tmp, members_of(RENAMED), extra_tp=True)
            args.sub, args.name, args.apply = "apply", "buck-test", True
            code = reuse.cmd_reuse(args)
            self.assertEqual(code, 1)
            with open(os.path.join(tmp, "checks", "reuse.json"), encoding="utf-8") as f:
                payload = json.load(f)
            self.assertFalse(payload["ok"])
            self.assertFalse(payload.get("applied"))
            kinds = {c["kind"] for c in payload.get("conflicts") or []}
            self.assertIn("member_count_mismatch", kinds)

    def test_list_empty_library(self):
        with _tmp.tempdir() as tmp:
            args = argparse.Namespace(project=tmp, sub="list", block="",
                                      query="", name="", min_score=0.55, apply=False)
            self.assertEqual(reuse.cmd_reuse(args), 0)
            self.assertTrue(os.path.exists(os.path.join(tmp, "checks", "reuse.json")))
            with open(os.path.join(tmp, "checks", "reuse.json"), encoding="utf-8") as f:
                payload = json.load(f)
            self.assertEqual(payload["count"], 0)

    def test_search_missing_board(self):
        with _tmp.tempdir() as tmp:
            args = argparse.Namespace(project=tmp, sub="search", block="",
                                      query="", name="", min_score=0.55, apply=False)
            self.assertEqual(reuse.cmd_reuse(args), 2)


if __name__ == "__main__":
    unittest.main()
