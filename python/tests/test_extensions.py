"""嘉立创扩展探测/清理回归：不依赖真实 EDA。"""
import json
import os
import shutil
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import eda

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tmp", "extensions")


class TestExtensionRegistry(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(ROOT, ignore_errors=True)
        os.makedirs(ROOT, exist_ok=True)

    def test_installed_but_not_callable(self):
        apis = {"ok": True, "result": {"available": True, "namespaces": {}, "help": {}}}
        idx = {"ok": True, "result": {"items": [
            {"uuid": "u1", "name": "rubberband-autorouter", "displayName": "橡皮筋布线器",
             "version": "0.0.207", "enabled": True, "menus": []},
            {"uuid": "u2", "name": "easyeda-agent-connector", "displayName": "EDA Agent Connector",
             "version": "1.24.0", "enabled": True, "menus": []},
        ]}}
        with mock.patch.object(eda.bridge, "external_apis", return_value=apis), \
                mock.patch.object(eda.bridge, "extension_index", return_value=idx):
            res = eda.extensions(ROOT)
        self.assertTrue(res["ok"])
        rb = next(k for k in res["known"] if k["id"] == "rubberband")
        self.assertTrue(rb["available"])
        self.assertFalse(rb["callable"])
        self.assertEqual(rb["installed"][0]["version"], "0.0.207")

    def test_cleanup_only_prefix(self):
        with open(os.path.join(ROOT, "PCBForge-Test.eprj2"), "w", encoding="utf-8") as f:
            f.write("x")
        with open(os.path.join(ROOT, "RealUserBoard.eprj2"), "w", encoding="utf-8") as f:
            f.write("x")
        old = os.environ.get("PCB_FORGE_EDA_PROJECTS")
        os.environ["PCB_FORGE_EDA_PROJECTS"] = ROOT
        try:
            listed = eda.cleanup_test_projects(yes=False)
            self.assertEqual([x["name"] for x in listed["found"]], ["PCBForge-Test.eprj2"])
            done = eda.cleanup_test_projects(yes=True)
            self.assertEqual(done["deleted"], ["PCBForge-Test.eprj2"])
            self.assertTrue(os.path.exists(os.path.join(ROOT, "RealUserBoard.eprj2")))
        finally:
            if old is None:
                os.environ.pop("PCB_FORGE_EDA_PROJECTS", None)
            else:
                os.environ["PCB_FORGE_EDA_PROJECTS"] = old


if __name__ == "__main__":
    unittest.main()
