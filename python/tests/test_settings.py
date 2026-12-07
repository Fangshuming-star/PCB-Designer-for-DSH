"""插件级开关与文档回收：settings 纯逻辑 + eda.close_documents 数据形状。"""
import json
import os
import shutil
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import eda, settings

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tmp", "settings")


class TestSettings(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(ROOT, ignore_errors=True)
        os.makedirs(ROOT, exist_ok=True)
        self.env = mock.patch.dict(os.environ, {"DSH_HOME": ROOT}, clear=False)
        self.env.start()
        os.environ.pop("PCB_FORGE_EDA_BACKEND", None)

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(ROOT, ignore_errors=True)

    def test_default_backend_is_jlc(self):
        cfg = settings.load()
        self.assertEqual(cfg["eda_backend"], "jlc")
        self.assertTrue(cfg["auto_close"])

    def test_save_roundtrip(self):
        settings.save(eda_backend="kicad", auto_close=False)
        cfg = settings.load()
        self.assertEqual(cfg["eda_backend"], "kicad")
        self.assertFalse(cfg["auto_close"])
        with open(settings.path(), encoding="utf-8") as f:
            disk = json.load(f)
        self.assertEqual(disk["eda_backend"], "kicad")

    def test_env_overrides_file(self):
        settings.save(eda_backend="kicad")
        with mock.patch.dict(os.environ, {"PCB_FORGE_EDA_BACKEND": "none"}):
            self.assertEqual(settings.backend(), "none")

    def test_reject_unknown_backend(self):
        with self.assertRaises(ValueError):
            settings.save(eda_backend="altium")


class TestCloseDocuments(unittest.TestCase):
    def test_reads_tab_ids_from_checks(self):
        shutil.rmtree(ROOT, ignore_errors=True)
        os.makedirs(os.path.join(ROOT, "checks"), exist_ok=True)
        with open(os.path.join(ROOT, "checks", "eda-pcb.json"), "w", encoding="utf-8") as f:
            json.dump({"shot": {"currentDocument": {"tabId": "pcb@proj"}}}, f)
        with mock.patch.object(eda, "_tokens_exec",
                               return_value={"ok": True, "result": {"ok": True, "closed": []}}):
            res = eda.close_documents(ROOT)
        self.assertIn("pcb@proj", res.get("tabs") or [])
        self.assertTrue(os.path.exists(os.path.join(ROOT, "checks", "eda-close.json")))
        shutil.rmtree(ROOT, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
