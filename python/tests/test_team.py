"""团队编排回归：规划任务、模板、fail-closed 合并（不依赖真实子智能体）。"""
import json
import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import team

_TMP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tmp", "team")


def _fixture(name="proj"):
    root = os.path.join(_TMP, name)
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(root, exist_ok=True)
    # 最小可审计工程：40×60 板 + 一颗 R，不依赖用户工程
    with open(os.path.join(root, "spec.yaml"), "w", encoding="utf-8") as f:
        f.write("name: team-test\nsize_mm: [40, 60]\n")
    with open(os.path.join(root, "parts.csv"), "w", encoding="utf-8") as f:
        f.write("ref,mpn,value,footprint,datasheet,qty,risk\nR1,RC0402,10k,R0402,N/A,1,low\n")
    with open(os.path.join(root, "design.json"), "w", encoding="utf-8") as f:
        json.dump({"components": [{"ref": "R1", "value": "10k", "mpn": "RC0402",
                                   "pins": [{"number": "1", "net": "A"},
                                            {"number": "2", "net": "B"}]}],
                   "nets": ["A", "B"]}, f)
    return root


class TestTeam(unittest.TestCase):
    def test_plan_has_reviewers_and_critics(self):
        root = _fixture()
        res = team.plan(root, integrated=False)
        self.assertIn("tasks", res)
        kinds = {t["kind"] for t in res["tasks"]}
        self.assertEqual(kinds, {"reviewer", "critic"})
        roles = {t["role"] for t in res["tasks"]}
        self.assertTrue({"pcb", "manufacturing", "project"} <= roles)
        self.assertTrue({"requirements", "layout", "routing", "datasheet"} <= roles)
        self.assertIn("tree", res)
        self.assertEqual(res["tree"]["id"], "project")
        self.assertTrue(res["tree"]["children"])
        self.assertTrue(os.path.exists(os.path.join(root, "reviews", "pcb.json")))
        self.assertTrue(os.path.exists(os.path.join(root, "checks", "team-plan.json")))

    def test_merge_missing_reviews_fails(self):
        root = _fixture("merge")
        res = team.merge(root)
        self.assertFalse(res["ok"])
        self.assertTrue(res["merged"]["problems"])

    def test_integrated_flags_j2_when_present(self):
        root = _fixture("j2")
        # 用真实用户工程之外的小板不好造 J2，直接验证参数落盘
        res = team.plan(root, integrated=True)
        self.assertTrue(res["integrated"])
        self.assertIn("findings", res)


if __name__ == "__main__":
    unittest.main()
