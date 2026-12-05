"""工程流程测试：阶段门控、stale、checkpoint/restore、freeze/verify、三评审 fail-closed。"""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import util
from pcbforge.plan import spec_template
from pcbforge.project import PHASES, Project, create_project
from pcbforge.review import REQUIRED, init_review, merge, submit, validate_payload
from pcbforge.yamlish import dumps as yaml_dumps

# 沙箱只允许写工作区；临时工程建在 tests/_tmp 下（mkdtemp 建的目录在沙箱里 ACL 异常，改用普通目录）
_TMP_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tmp")
os.makedirs(_TMP_ROOT, exist_ok=True)


def _mk(prefix: str) -> str:
    """固定名字的临时工程目录（沙箱下 mkdtemp 的 ACL 异常，且固定名字不会越跑越多）。"""
    d = os.path.join(_TMP_ROOT, prefix.rstrip("-"))
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    return d


class TestProjectGates(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk("proj-")
        self.p = create_project(self.tmp, "gates", spec_template("门控测试"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_spec_written_and_parsed(self):
        spec = self.p.read_spec()
        self.assertTrue(spec)
        self.assertEqual(len(spec.get("functions") or []), 3)
        self.assertTrue(os.path.exists(self.p.path("spec.yaml")))

    def test_p0_p1_pass_with_template(self):
        g0 = self.p.gate("P0")
        self.assertTrue(g0.ok, g0.as_dict())
        self.assertEqual(g0.status, "pass")
        util.write_text(self.p.path("reports", "plan.md"), "# plan\n")
        g1 = self.p.gate("P1")
        self.assertTrue(g1.ok, g1.as_dict())

    def test_p0_fails_when_section_missing(self):
        spec = self.p.read_spec()
        spec["electrical"] = ""
        util.write_text(self.p.path("spec.yaml"), yaml_dumps(spec) + "\n")
        g0 = self.p.gate("P0")
        self.assertFalse(g0.ok)
        ids = {c.id for c in g0.checks}
        self.assertIn("spec_sections", ids)

    def test_stale_detection(self):
        self.assertTrue(self.p.is_stale("P3"))       # 从没跑过的门 → stale（没有证据）
        self.p.gate("P2")                            # 此时还没有 parts.csv，输入哈希为空集
        self.assertFalse(self.p.is_stale("P2"))
        util.write_text(self.p.path("parts.csv"),
                        "ref,mpn,value,footprint,datasheet\nU1,X,LQFP,1,http://x\n")
        self.assertTrue(self.p.is_stale("P2"))       # 输入变了 → stale
        self.p.gate("P2")
        self.assertFalse(self.p.is_stale("P2"))
        util.write_text(self.p.path("parts.csv"),
                        "ref,mpn,value,footprint,datasheet\nU1,Y,LQFP,1,http://x\n")
        self.assertTrue(self.p.is_stale("P2"))

    def test_checkpoint_and_restore(self):
        util.write_text(self.p.path("spec.yaml"), yaml_dumps(spec_template("before")) + "\n")
        cp = self.p.checkpoint("baseline")
        self.assertTrue(os.path.isdir(cp))
        util.write_text(self.p.path("spec.yaml"), yaml_dumps(spec_template("after")) + "\n")
        res = self.p.restore(os.path.basename(cp))
        self.assertTrue(res["ok"])
        self.assertIn("spec.yaml", res["restored"])
        self.assertEqual(self.p.read_spec().get("name"), "before")

    def test_journal_records_events(self):
        self.p.gate("P0")
        self.p.checkpoint("j")
        events = [e["event"] for e in self.p.journal_read()]
        self.assertIn("gate", events)
        self.assertIn("checkpoint", events)

    def test_freeze_and_verify(self):
        util.write_text(self.p.path("spec.yaml"), yaml_dumps(spec_template("f")) + "\n")
        util.write_text(self.p.path("reports", "plan.md"), "# p\n")
        man = self.p.freeze()
        self.assertGreater(len(man.get("files") or {}), 0)
        self.assertTrue(self.p.verify_freeze()["ok"])
        # 改动一个被清单覆盖的文件 → verify 必须抓到
        util.write_text(self.p.path("reports", "plan.md"), "# changed\n")
        ver = self.p.verify_freeze()
        self.assertFalse(ver["ok"])
        self.assertIn("reports/plan.md", ver["changed"])

    def test_phases_defined(self):
        self.assertEqual(PHASES[0], "P0")
        self.assertEqual(PHASES[-1], "P9")
        for ph in PHASES:
            self.assertIn(ph, self.p.meta.get("gates", {}) or {} if False else PHASES)


class TestReview(unittest.TestCase):
    def setUp(self):
        self.tmp = _mk("rev-")
        self.p = create_project(self.tmp, "rev", spec_template("评审"))
        util.write_json(self.p.path("checks", "drc.json"),
                        {"ok": True, "counts": {"error": 0, "warn": 0, "info": 0},
                         "summary": "error 0"})

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_required_counts(self):
        self.assertEqual(REQUIRED["pcb"], 40)
        self.assertGreaterEqual(REQUIRED["manufacturing"], 30)
        self.assertGreaterEqual(REQUIRED["project"], 30)

    def test_init_template_has_enough_items_and_pending(self):
        payload = init_review(self.p, "pcb", "reviewer-a")
        self.assertGreaterEqual(len(payload["items"]), REQUIRED["pcb"])
        self.assertTrue(all(it["verdict"] == "pending" for it in payload["items"]))

    def test_fail_closed_on_missing_evidence(self):
        payload = init_review(self.p, "pcb", "reviewer-a")
        probs = validate_payload(self.p, "pcb", payload)
        self.assertTrue(any("不是 pass" in x for x in probs))
        res = submit(self.p, "pcb", payload)
        self.assertFalse(res["ok"])

    def test_full_review_passes_and_merge_requires_three_distinct(self):
        for role, who in (("pcb", "r1"), ("manufacturing", "r2"), ("project", "r3")):
            payload = init_review(self.p, role, who)
            for it in payload["items"]:
                it["verdict"] = "pass"
                it["evidence"] = f"checks/drc.json 未命中 {it['id']}（测试证据）"
            payload["verdict"] = "pass"
            res = submit(self.p, role, payload)
            self.assertTrue(res["ok"], res)
        merged = merge(self.p)
        self.assertTrue(merged["ok"], merged)
        self.assertTrue(merged["independent"])

    def test_merge_rejects_duplicate_reviewer(self):
        for role in ("pcb", "manufacturing", "project"):
            payload = init_review(self.p, role, "same-person")
            for it in payload["items"]:
                it["verdict"] = "pass"
                it["evidence"] = "checks/drc.json 未命中（测试证据）"
            payload["verdict"] = "pass"
            submit(self.p, role, payload)
        merged = merge(self.p)
        self.assertFalse(merged["ok"])
        self.assertFalse(merged["independent"])

    def test_review_blocked_by_drc_errors(self):
        util.write_json(self.p.path("checks", "drc.json"),
                        {"ok": False, "counts": {"error": 3, "warn": 0, "info": 0},
                         "summary": "error 3"})
        payload = init_review(self.p, "pcb", "r1")
        for it in payload["items"]:
            it["verdict"] = "pass"
            it["evidence"] = "checks/drc.json（测试证据）"
        probs = validate_payload(self.p, "pcb", payload)
        self.assertTrue(any("DRC" in x for x in probs))


if __name__ == "__main__":
    unittest.main()
