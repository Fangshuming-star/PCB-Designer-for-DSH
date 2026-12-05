"""内置手册测试：自动发现、完整性、检索、整章、签收（找不到手册时跳过，不假装通过）。"""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge.project import create_project
from pcbforge.rulebook import get_rulebook

_TMP_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tmp")
os.makedirs(_TMP_ROOT, exist_ok=True)


def _mk(prefix: str) -> str:
    """固定名字的临时工程目录（沙箱下 mkdtemp 的 ACL 异常，且固定名字不会越跑越多）。"""
    d = os.path.join(_TMP_ROOT, prefix.rstrip("-"))
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    return d


class TestRulebook(unittest.TestCase):
    def setUp(self):
        self.rb = get_rulebook()
        if not self.rb.available:
            self.skipTest("未找到 rulebook（设置 PCB_FORGE_RULEBOOK 或解压资源包后重试）")
        self.tmp = _mk("rb-")

    def tearDown(self):
        shutil.rmtree(getattr(self, "tmp", ""), ignore_errors=True)

    def test_integrity(self):
        integ = self.rb.integrity()
        self.assertTrue(integ["ok"], integ)
        self.assertGreaterEqual(integ["chapters"], 40)
        self.assertEqual(integ["missing"], [])           # 19/34/39 不存在，其余都要在

    def test_search_returns_hits_with_line_numbers(self):
        hits = self.rb.search("去耦", 5)
        self.assertTrue(hits)
        for h in hits:
            self.assertTrue(h["file"].endswith(".md"))
            self.assertGreater(h["line"], 0)
            self.assertTrue(h["text"])

    def test_chapter_read(self):
        ch = self.rb.chapter(17)
        self.assertTrue(ch["ok"])
        self.assertGreater(ch["chars"], 1000)
        self.assertIn("第 17 章", self.rb.cite(17))

    def test_missing_chapter_reports_missing(self):
        self.assertFalse(self.rb.chapter(19)["ok"])      # 原书没有 19 章

    def test_ack_written(self):
        p = create_project(self.tmp, "rb", None)
        rec = self.rb.ack(p)
        self.assertTrue(rec["ok"])
        self.assertTrue(self.rb.acked(p))
        self.assertTrue(os.path.exists(p.path("checks", "rulebook-ack.json")))


if __name__ == "__main__":
    unittest.main()
