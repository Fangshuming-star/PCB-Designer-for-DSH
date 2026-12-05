"""嘉立创EDA 接入的回归测试：不依赖真实 EDA / bridge / 桌面窗口。

覆盖：
* bridge 候选路径查找、ensure 快路径、execute 回包归一化；
* lib/index.js 的 pcb_gateway 必须调 `bridge ensure`（不能是已不存在的 `gateway`），
  并新增 pcb_eda；
* eda 计划生成（design.json / parts.csv / BOM）、dry-run 不写 EDA；
* import/shot/status 在 mock HTTP 下的数据形状与失败诊断；
* CLI 位置参数顺序（action 在前、project 在后）。
"""
import base64
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import bridge, cli, eda  # noqa: E402

_HERE = os.path.dirname(os.path.abspath(__file__))
_TMP_ROOT = os.path.join(_HERE, "_tmp", "eda")
ROOT = os.path.dirname(os.path.dirname(_HERE))


def tmp_dir(name: str) -> str:
    d = os.path.join(_TMP_ROOT, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    return d


def write_json(path: str, data, encoding: str = "utf-8") -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding=encoding) as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def design_fixture(tmp: str, extra: int = 0) -> None:
    comps = [
        {"ref": "U1", "value": "5V/3A Buck", "mpn": "TPS54331DR", "footprint": "SOIC-8",
         "pins": [{"number": "1", "net": "VIN"}, {"number": "2", "net": "SW"},
                  {"number": "7", "net": "GND"}]},
        {"ref": "R1", "value": "10k", "mpn": "RC0402JR-0710KL", "footprint": "R0402",
         "pins": [{"number": "1", "net": "VOUT"}, {"number": "2", "net": "FB"}]},
    ]
    for i in range(extra):
        comps.append({"ref": f"C{i + 1}", "value": "100nF", "mpn": "C0402",
                      "footprint": "C0402", "pins": [{"number": "1", "net": "VIN"},
                                                     {"number": "2", "net": "GND"}]})
    write_json(os.path.join(tmp, "design.json"),
               {"components": comps, "nets": ["VIN", "SW", "GND", "VOUT", "FB"]})
    with open(os.path.join(tmp, "parts.csv"), "w", encoding="utf-8", newline="\n") as f:
        f.write("ref,mpn,value,footprint,datasheet,qty,risk,alternates,note\n")
        f.write("U1,TPS54331DR,5V-3A-Buck,SOIC-8,https://x/tps.pdf,1,high,,\n")
        f.write("R1,RC0402JR-0710KL,10k,R0402,https://x/r.pdf,1,low,,\n")


class TestBridgeCandidates(unittest.TestCase):
    def tearDown(self):
        bridge.reset_candidate_cache()

    def test_env_var_wins(self):
        root = tmp_dir("env")
        server = os.path.join(root, "my-bridge-server.mjs")
        with open(server, "w", encoding="utf-8") as f:
            f.write("// fake\n")
        with mock.patch.dict(os.environ, {"PCB_FORGE_BRIDGE_SERVER": server}, clear=False):
            cands = bridge.bridge_server_candidates(roots=[root], scan=False, use_cache=False)
        self.assertIn(os.path.abspath(server), cands)

    def test_repo_scripts_layout(self):
        root = tmp_dir("scripts")
        server = os.path.join(root, "scripts", "bridge-server.mjs")
        os.makedirs(os.path.dirname(server), exist_ok=True)
        with open(server, "w", encoding="utf-8") as f:
            f.write("// fake\n")
        cands = bridge.bridge_server_candidates(roots=[root], scan=False, use_cache=False)
        self.assertIn(server, cands)

    def test_easyeda_api_skill_layout(self):
        root = tmp_dir("skill")
        server = os.path.join(root, "easyeda-api-skill", "scripts", "bridge-server.mjs")
        os.makedirs(os.path.dirname(server), exist_ok=True)
        with open(server, "w", encoding="utf-8") as f:
            f.write("// fake\n")
        cands = bridge.bridge_server_candidates(roots=[root], scan=False, use_cache=False)
        self.assertIn(server, cands)

    def test_bounded_walk_finds_deep_resource_pack(self):
        root = tmp_dir("walk")
        server = os.path.join(root, "资源包", "资料", "02-EDA", "原始资料",
                              "easyeda-api-skill", "scripts", "bridge-server.mjs")
        os.makedirs(os.path.dirname(server), exist_ok=True)
        with open(server, "w", encoding="utf-8") as f:
            f.write("// fake\n")
        # node_modules 里的同名文件不能被误选
        junk = os.path.join(root, "node_modules", "x", "scripts", "bridge-server.mjs")
        os.makedirs(os.path.dirname(junk), exist_ok=True)
        with open(junk, "w", encoding="utf-8") as f:
            f.write("// junk\n")
        cands = bridge.bridge_server_candidates(roots=[root], scan=True, use_cache=False)
        self.assertIn(server, cands)
        self.assertNotIn(junk, cands)


class TestBridgeEnsure(unittest.TestCase):
    def test_fast_path_when_bridge_alive(self):
        health = {"port": 49620, "service": "easyeda-bridge", "status": "ok",
                  "edaConnected": True, "edaWindowCount": 1,
                  "activeWindowId": "w1", "pendingRequests": 0}
        with mock.patch.object(bridge, "find_bridge", return_value=health), \
             mock.patch.object(bridge, "eda_windows",
                               return_value={"ok": True, "windows": [{"windowId": "w1"}],
                                             "count": 1, "activeWindowId": "w1"}), \
             mock.patch.object(bridge, "_spawn_bridge",
                               side_effect=AssertionError("不应启动 bridge")):
            res = bridge.ensure(wait=1)
        self.assertTrue(res["ok"])
        self.assertTrue(res["ready"])
        self.assertFalse(res["started"])
        self.assertEqual(res["bridge"]["port"], 49620)
        self.assertEqual(res["bridge"]["edaWindowCount"], 1)
        self.assertEqual(res["next"], [])

    def test_no_bridge_no_candidate_returns_next_steps(self):
        with mock.patch.object(bridge, "find_bridge", return_value=None), \
             mock.patch.object(bridge, "bridge_server_candidates", return_value=[]):
            res = bridge.ensure(wait=1)
        self.assertFalse(res["ok"])
        self.assertFalse(res["ready"])
        self.assertTrue(res["next"])
        self.assertIn("searched_roots", res)
        self.assertEqual(res["bridge"]["status"], "down")

    def test_bridge_alive_but_eda_offline(self):
        health = {"port": 49621, "service": "easyeda-bridge", "status": "ok",
                  "edaConnected": False, "edaWindowCount": 0}
        with mock.patch.object(bridge, "find_bridge", return_value=health), \
             mock.patch.object(bridge, "eda_windows",
                               return_value={"ok": True, "windows": [], "count": 0}):
            res = bridge.ensure(wait=1)
        self.assertFalse(res["ok"])
        self.assertTrue(any("EDA" in x for x in res["next"]))


class TestBridgeExecute(unittest.TestCase):
    def test_success_envelope_is_normalized(self):
        raw = {"success": True, "result": {"answer": 42}, "windowId": "w1"}
        with mock.patch.object(bridge, "_http", return_value=raw):
            res = bridge.execute(49620, "return 42")
        self.assertTrue(res["ok"])
        self.assertEqual(res["result"], {"answer": 42})
        self.assertEqual(res["windowId"], "w1")

    def test_error_envelope_is_not_ok(self):
        with mock.patch.object(bridge, "_http",
                               return_value={"success": False, "error": "boom"}):
            res = bridge.execute(49620, "throw 1")
        self.assertFalse(res["ok"])
        self.assertIn("boom", res["error"])


class TestLibTools(unittest.TestCase):
    def test_gateway_calls_bridge_ensure_and_eda_tool_exists(self):
        with open(os.path.join(ROOT, "lib", "index.js"), encoding="utf-8") as f:
            src = f.read()
        start = src.index("name: 'pcb_gateway'")
        end = src.index("name: 'pcb_rulebook'")
        gateway = src[start:end]
        self.assertIn("'bridge', 'ensure'", gateway)
        self.assertNotIn("'gateway'", gateway)
        eda_start = src.index("name: 'pcb_eda'")
        eda_block = src[eda_start:end]
        self.assertIn("'schematic'", eda_block)
        self.assertIn("'import'", eda_block)
        self.assertIn("'shot'", eda_block)
        self.assertIn("resolveProject(a.project, cwd)", eda_block)

    def test_cli_action_before_project(self):
        ap = cli.build_parser()
        a = ap.parse_args(["bridge", "ensure"])
        self.assertEqual(a.action, "ensure")
        self.assertIsNone(a.project)
        b = ap.parse_args(["eda", "schematic", "/tmp/proj", "--yes"])
        self.assertEqual(b.action, "schematic")
        self.assertEqual(b.project, "/tmp/proj")
        self.assertTrue(b.yes)


class TestPlan(unittest.TestCase):
    def test_design_json_and_parts(self):
        root = tmp_dir("plan_design")
        design_fixture(root)
        plan = eda.plan_schematic(root)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["units"], "0.01inch (10mil)")
        self.assertEqual(plan["counts"]["components"], 2)
        self.assertIn("design.json", plan["source"])
        self.assertIn("parts.csv", plan["source"])
        refs = {c["ref"]: c for c in plan["components"]}
        self.assertEqual(set(refs), {"R1", "U1"})
        for c in plan["components"]:
            self.assertEqual(c["x"] % 10, 0)
            self.assertEqual(c["y"] % 10, 0)
        names = {n["name"] for n in plan["nets"]}
        self.assertTrue({"VIN", "SW", "GND", "VOUT", "FB"} <= names)
        vin = next(n for n in plan["nets"] if n["name"] == "VIN")
        self.assertIn({"ref": "U1", "pin": "1"}, vin["nodes"])

    def test_bom_design_json_tolerated(self):
        root = tmp_dir("plan_bom")
        design_fixture(root)
        # PowerShell 5.1 写出的 UTF-8 带 BOM；不能因此丢掉网络
        write_json(os.path.join(root, "design.json"),
                   {"components": [{"ref": "U1", "mpn": "TPS54331DR",
                                    "pins": [{"number": "1", "net": "VIN"}]}],
                    "nets": ["VIN"]}, encoding="utf-8-sig")
        plan = eda.plan_schematic(root)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["counts"]["nets"], 1)

    def test_parts_csv_only(self):
        root = tmp_dir("plan_parts")
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "parts.csv"), "w", encoding="utf-8") as f:
            f.write("ref,mpn,value,footprint,datasheet,qty,risk,alternates,note\n")
            f.write("R9,RC0402JR-0710KL,10k,R0402,,1,low,,\n")
        plan = eda.plan_schematic(root)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["counts"]["components"], 1)
        self.assertEqual(plan["counts"]["nets"], 0)
        self.assertEqual(plan["unresolved"], ["R9"])

    def test_pagination(self):
        root = tmp_dir("plan_pages")
        design_fixture(root, extra=22)  # 2 + 22 = 24 → 2 页（每页 20）
        plan = eda.plan_schematic(root)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["layout"]["pages_needed"], 2)
        self.assertEqual(plan["pages"][1]["index"], 1)
        self.assertTrue(plan["pages"][1]["components"])

    def test_missing_inputs(self):
        root = tmp_dir("plan_empty")
        plan = eda.plan_schematic(root)
        self.assertFalse(plan["ok"])
        self.assertIn("design.json", plan["error"])
        self.assertTrue(plan["next"])


class TestSchematicDryRun(unittest.TestCase):
    def test_dry_run_never_executes(self):
        root = tmp_dir("dry")
        design_fixture(root)
        fake = {"ok": False, "error": "bridge 未运行", "next": ["先 bridge ensure"]}
        with mock.patch.object(eda, "_exec", return_value=fake) as ex:
            res = eda.schematic(root, yes=False)
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertTrue(res["yes_required"])
        self.assertIn("U1", {c["ref"] for c in res["plan"]["components"]})
        self.assertTrue(res["devices"]["errors"])
        # 只允许只读 search（_exec），不允许出现任何 create/wire 的代码
        for call in ex.call_args_list:
            code = call.args[0]
            self.assertNotIn("sch_PrimitiveComponent.create", code)
            self.assertNotIn("sch_PrimitiveWire.create", code)
        self.assertTrue(os.path.exists(os.path.join(root, "checks", "eda-plan.json")))

    def test_yes_requires_bridge(self):
        root = tmp_dir("yes_nobridge")
        design_fixture(root)
        with mock.patch.object(eda.bridge, "ensure",
                               return_value={"ok": False, "ready": False,
                                             "error": "bridge 未运行",
                                             "bridge": bridge.bridge_dict(None),
                                             "next": ["先启动"]}), \
             mock.patch.object(eda, "_exec",
                               side_effect=AssertionError("未连接时不应执行任何 JS")):
            res = eda.schematic(root, yes=True)
        self.assertFalse(res["ok"])
        self.assertIn("bridge", res["error"])

    def test_wire_direction(self):
        self.assertEqual(eda._wire_direction({"x": 100, "y": 200}, {"x": 150, "y": 200}),
                         ("x", -1))
        self.assertEqual(eda._wire_direction({"x": 200, "y": 200}, {"x": 150, "y": 200}),
                         ("x", 1))
        self.assertEqual(eda._wire_direction({"x": 150, "y": 200}, {"x": 150, "y": 100}),
                         ("y", 1))


class TestImport(unittest.TestCase):
    def test_import_dry_run(self):
        root = tmp_dir("import_dry")
        zpath = os.path.join(root, "demo.zip")
        with open(zpath, "wb") as f:
            f.write(eda._minimal_kicad_zip("demo"))
        with mock.patch.object(eda, "_exec",
                               side_effect=AssertionError("dry-run 不应执行 JS")):
            res = eda.import_project(root, file=zpath, yes=False)
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertTrue(res["is_zip"])
        self.assertGreater(res["bytes"], 100)

    def test_import_rejects_non_zip_before_touching_eda(self):
        root = tmp_dir("import_bad")
        path = os.path.join(root, "bad.zip")
        with open(path, "w", encoding="utf-8") as f:
            f.write("not a zip")
        with mock.patch.object(eda.bridge, "ensure",
                               side_effect=AssertionError("不该连 bridge")):
            res = eda.import_project(root, file=path, yes=True)
        self.assertFalse(res["ok"])
        self.assertIn("zip", res["error"])

    def test_minimal_kicad_zip_shape(self):
        raw = eda._minimal_kicad_zip("demo-proj")
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            names = z.namelist()
        self.assertEqual(len(names), 3)
        self.assertTrue(any(n.endswith(".kicad_sch") for n in names))
        self.assertTrue(any(n.endswith(".kicad_pcb") for n in names))
        self.assertTrue(any(n.endswith(".kicad_pro") for n in names))


class TestStatusAndShot(unittest.TestCase):
    CAPS = {"canvas_api": True, "source_api": False, "component_pins": True,
            "save": True, "waitForAllDocsConsistent": False, "netlist": True,
            "drc": True, "import": True, "project_create": True,
            "open_document": True, "waitForReady": False,
            "waitForDocumentReady": False, "lib_geometry": False,
            "backend": "canvas"}

    def test_status_shapes_unsupported(self):
        root = tmp_dir("status")
        ens = {"ok": True, "ready": True, "started": False,
               "bridge": {"port": 49620, "status": "ok", "edaConnected": True,
                          "edaWindowCount": 1, "activeWindowId": "w"},
               "windows": [{"windowId": "w"}], "next": []}
        proj = {"ok": True, "project": {"uuid": "p1", "friendlyName": "demo"},
                "counts": {"boards": 1, "schematics": 1, "pages": 1, "pcbs": 1}}
        with mock.patch.object(eda.bridge, "ensure", return_value=ens), \
             mock.patch.object(eda, "_capabilities",
                               return_value={"ok": True, "caps": self.CAPS}), \
             mock.patch.object(eda, "project_summary", return_value=proj):
            res = eda.status(root)
        self.assertTrue(res["ok"])
        self.assertEqual(res["bridge"]["port"], 49620)
        self.assertEqual(res["project"]["project"]["uuid"], "p1")
        self.assertTrue(any("Source" in x or "waitFor" in x
                            for x in res["unsupported"]))

    def test_project_summary_shape(self):
        root = tmp_dir("project")
        payload = {
            "project": {"uuid": "p1", "friendlyName": "demo", "name": "/demo",
                        "teamUuid": "team"},
            "boards": [{"name": "Board1", "uuid": "b1", "schematic": {"x": 1},
                        "pcb": {"x": 1}}],
            "schematics": [{"name": "s1", "uuid": "s1", "parentBoardName": "Board1",
                            "page": [{"name": "P1", "uuid": "pg1"}]}],
            "pages": [{"name": "P1", "uuid": "pg1", "parentSchematicUuid": "s1"}],
            "pcbs": [{"name": "PCB1", "uuid": "pcb1", "parentBoardName": "Board1"}],
            "document": {"documentType": 1, "uuid": "pg1", "tabId": "t1"},
            "errors": [],
        }
        ens = {"ok": True, "ready": True,
               "bridge": {"port": 49620, "status": "ok", "edaConnected": True,
                          "edaWindowCount": 1}}
        with mock.patch.object(eda.bridge, "ensure", return_value=ens), \
             mock.patch.object(eda, "_tokens_exec",
                               return_value={"ok": True, "result": payload}):
            res = eda.project_summary(root)
        self.assertTrue(res["ok"])
        self.assertEqual(res["project"]["uuid"], "p1")
        self.assertEqual(res["counts"], {"boards": 1, "schematics": 1,
                                         "pages": 1, "pcbs": 1})
        self.assertEqual(res["currentDocument"]["type"], "schematic_page")
        self.assertEqual(res["pages"][0]["schematicUuid"], "s1")

    def test_shot_rejects_blank_document(self):
        root = tmp_dir("shot_nodoc")
        ens = {"ok": True, "ready": True,
               "bridge": {"port": 1, "status": "ok", "edaConnected": True,
                          "edaWindowCount": 1}}
        payload = {"project": {"uuid": "p"}, "document": {"documentType": 0,
                                                          "uuid": "0", "tabId": "0"}}
        with mock.patch.object(eda.bridge, "ensure", return_value=ens), \
             mock.patch.object(eda, "_tokens_exec",
                               return_value={"ok": True, "result": payload}):
            res = eda.shot(root)
        self.assertFalse(res["ok"])
        self.assertIn("没有打开的文档", res["error"])

    def test_shot_writes_and_checks_png(self):
        root = tmp_dir("shot_png")
        try:
            from PIL import Image, ImageDraw
        except Exception:  # noqa: BLE001
            self.skipTest("缺少 Pillow")
        img = Image.new("RGB", (400, 300), (250, 250, 250))
        d = ImageDraw.Draw(img)
        for i in range(20):
            d.line([(20, 20 + i * 10), (380, 20 + i * 10)], fill=(20, 20, 20), width=2)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        ens = {"ok": True, "ready": True,
               "bridge": {"port": 1, "status": "ok", "edaConnected": True,
                          "edaWindowCount": 1}}
        payload = {"project": {"uuid": "p"}, "document": {"documentType": 1,
                                                          "uuid": "pg", "tabId": "t"}}

        def fake_tokens(code, timeout=30.0):
            if "out.project = await grab" in code:
                return {"ok": True, "result": payload}
            return {"ok": True, "result": b64}

        with mock.patch.object(eda.bridge, "ensure", return_value=ens), \
             mock.patch.object(eda, "_tokens_exec", side_effect=fake_tokens), \
             mock.patch.object(eda, "_exec", return_value={"ok": True, "result": b64}):
            res = eda.shot(root, name="eda-test.png")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["path"], os.path.join(root, "renders", "eda-test.png"))
        self.assertTrue(res["valid"]["ok"])

    def test_import_with_mocked_bridge_returns_docs(self):
        root = tmp_dir("import_mock")
        zpath = os.path.join(root, "demo.zip")
        with open(zpath, "wb") as f:
            f.write(eda._minimal_kicad_zip("demo"))
        ens = {"ok": True, "ready": True,
               "bridge": {"port": 1, "status": "ok", "edaConnected": True,
                          "edaWindowCount": 1}}
        imported = {
            "ok": True,
            "project": {"uuid": "p9", "friendlyName": "demo"},
            "opened": True,
            "boards": [{"name": "B1"}],
            "schematics": [{"uuid": "s1", "name": "s1"}],
            "pages": [{"uuid": "pg1", "name": "P1"}],
            "pcbs": [{"uuid": "pcb1", "name": "PCB1"}],
        }

        def fake_tokens(code, timeout=30.0):
            if "const bin = atob" in code:
                return {"ok": True, "result": imported}
            if "out.opened = await eda.dmt_Project.openProject" in code:
                return {"ok": True, "result": {"opened": True}}
            return {"ok": False, "error": "unexpected"}

        with mock.patch.object(eda.bridge, "ensure", return_value=ens), \
             mock.patch.object(eda, "_capabilities",
                               return_value={"ok": True, "caps": self.CAPS}), \
             mock.patch.object(eda, "_tokens_exec", side_effect=fake_tokens), \
             mock.patch.object(eda, "shot",
                               return_value={"ok": True, "path": "x.png"}), \
             mock.patch.object(eda, "_current_project",
                               return_value={"uuid": "orig", "teamUuid": "team"}):
            res = eda.import_project(root, file=zpath, yes=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["eda_project"]["uuid"], "p9")
        self.assertEqual(res["docs"]["boards"], 1)
        self.assertTrue(res["restored_project"]["ok"])


if __name__ == "__main__":
    unittest.main()
