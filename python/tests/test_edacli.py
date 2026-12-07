"""嘉立创 EDA 官方 CLI 适配器（edacli）的离线回归测试。

纪律：**不联网、不开真实 EDA、不依赖 /bin/sh**。
假客户端是「python 解释器 + 临时 .py 脚本」：`PCB_FORGE_EDA_EXE` 写成
``"<sys.executable> <fake.py>"``（edacli 支持这种「解释器+脚本」形式），脚本按
命令回放固定 JSON 信封，并把自己收到的 argv 记进 `_fake_calls.jsonl` 供断言。

覆盖：可执行发现（含缺失）、doctor、invoke 的 value/业务失败/超时/参数非法、
format validate 的 value.ok=false、dry-run 不 spawn、--yes 真执行、
build-sch 分批生成、build-pcb 的 api/file 两种模式、workflow。
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shlex
import shutil
import sys
import unittest

try:  # 既能被 `-m unittest tests.x` 当包导入，也能被 discover 当顶层模块导入
    from . import _tmp
except ImportError:  # pragma: no cover - discover -s tests 时没有父包
    import _tmp
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import edacli  # noqa: E402

_HERE = os.path.dirname(os.path.abspath(__file__))
_TMP_ROOT = os.path.join(_HERE, "_tmp", "edacli")

FAKE_SCRIPT = '''import json
import os
import sys
import time

# 真实 CLI 是 Node，stdout 一律 UTF-8；显式对齐，别让 Windows 控制台代码页
# （cp936）把中文错误信息写坏——父进程按 UTF-8 解码会得到 U+FFFD。
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:  # pragma: no cover
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "_fake_spec.json"), encoding="utf-8") as fh:
    SPEC = json.load(fh)
ARGV = sys.argv[1:]
with open(os.path.join(HERE, "_fake_calls.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps(ARGV, ensure_ascii=False) + "\\n")


def reply(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    sys.stdout.flush()
    return 0


if not ARGV:
    sys.exit(reply(SPEC.get("default", {"ok": False,
                                        "error": {"code": "NO_ARGS", "message": "no args"}})))
cmd = ARGV[0]
if cmd == "--help":
    sys.stdout.write(SPEC.get("help_line", "EasyEDA Pro 4.1.9.fake01\\n"))
    sys.exit(0)
if cmd == "doctor":
    sys.exit(reply(SPEC.get("doctor", {"ok": False,
                                       "error": {"code": "NO_STUB", "message": "doctor"}})))
if cmd == "open":
    sys.exit(reply(SPEC.get("open", {"ok": False,
                                     "error": {"code": "NO_STUB", "message": "open"}})))
if cmd == "session":
    sub = ARGV[1] if len(ARGV) > 1 else ""
    sys.exit(reply(SPEC.get("session_" + sub, {"ok": True, "value": []})))
if cmd == "mode":
    sys.exit(reply(SPEC.get("mode_query", {"ok": True, "value": {"mode": "half_offline"}})))
if cmd == "format":
    sys.exit(reply(SPEC.get("validate", {"ok": True, "value": {"ok": True, "problems": []}})))
if cmd == "invoke":
    delay = int(SPEC.get("invoke_sleep_ms", 0) or 0)
    if delay > 0:
        time.sleep(delay / 1000.0)
    payload = SPEC.get("invoke", {"ok": True, "value": {}})
    if isinstance(payload, list):
        index = int(SPEC.get("_invoke_index", 0))
        SPEC["_invoke_index"] = index + 1
        payload = payload[min(index, len(payload) - 1)]
    sys.exit(reply(payload))
sys.exit(reply(SPEC.get("default", {"ok": False,
                                    "error": {"code": "UNKNOWN", "message": cmd}})))
'''


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
def tmp_dir(name: str) -> str:
    path = os.path.join(_TMP_ROOT, name)
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path, exist_ok=True)
    return path


def write_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)


def write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def make_fake(tmp: str, **spec: object) -> str:
    """写假客户端脚本 + 回放规格；返回脚本路径（用解释器启动，不需要 chmod）。"""
    fake = os.path.join(tmp, "_fake_eda.py")
    write_text(fake, FAKE_SCRIPT)
    write_json(os.path.join(tmp, "_fake_spec.json"), spec)
    return fake


def exe_cmd(fake: str) -> str:
    return f"{shlex.quote(sys.executable)} {shlex.quote(fake)}"


@contextlib.contextmanager
def fake_env(fake: str):
    with mock.patch.dict(os.environ, {"PCB_FORGE_EDA_EXE": exe_cmd(fake)}, clear=False):
        with mock.patch.object(edacli.shutil, "which", return_value=None):
            yield


def fake_calls(tmp: str) -> list[list[str]]:
    path = os.path.join(tmp, "_fake_calls.jsonl")
    if not os.path.isfile(path):
        return []
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                out.append(json.loads(line))
    return out


def make_args(**kwargs) -> argparse.Namespace:
    base = {
        "project": None, "sub": "doctor", "yes": False, "path": None,
        "headless": False, "code": None, "code_file": None, "stdin": False,
        "json_args": None, "timeout": None, "file": None, "session": None,
        "destroy": False, "mode": None,
    }
    base.update(kwargs)
    return argparse.Namespace(**base)


def run_cmd(args: argparse.Namespace) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = edacli.cmd_edacli(args)
    text = buf.getvalue().strip()
    return code, json.loads(text) if text else {}


def design_project(tmp: str, count: int = 4) -> str:
    """建一个含 design.json / parts.csv / netlist.json 的工程。"""
    os.makedirs(os.path.join(tmp, "checks"), exist_ok=True)
    components = []
    net_vcc, net_gnd = [], []
    for index in range(1, count + 1):
        ref = f"R{index}"
        components.append({
            "ref": ref, "value": "10k", "mpn": "RC0402FR-0710KL", "footprint": "R0402",
            "pins": [{"number": "1", "net": "VCC"}, {"number": "2", "net": "GND"}],
        })
        net_vcc.append([ref, "1"])
        net_gnd.append([ref, "2"])
    write_json(os.path.join(tmp, "design.json"),
               {"components": components, "nets": ["VCC", "GND"]})
    rows = ["ref,mpn,value,footprint,datasheet,qty,risk,alternates,note"]
    for index in range(1, count + 1):
        rows.append(f"R{index},RC0402FR-0710KL,10k,R0402,,1,low,,")
    write_text(os.path.join(tmp, "parts.csv"), "\n".join(rows) + "\n")
    write_json(os.path.join(tmp, "netlist.json"), {"nets": {"VCC": net_vcc, "GND": net_gnd}})
    write_json(os.path.join(tmp, "project.json"),
               {"schema": "pcbforge/project/1", "name": "Demo Board", "phase": "P4"})
    return tmp


def board_project(tmp: str) -> str:
    write_json(os.path.join(tmp, "board.json"), {
        "schema": "pcbforge/board/1", "name": "demo",
        "outline": {"points": [[0, 0], [80, 0], [80, 60], [0, 60]], "corners_radius": 0},
        "footprints": [
            {"ref": "R1", "fp": "R0402", "x": 10.0, "y": 10.0, "angle": 0.0,
             "side": "top", "value": "10k", "mpn": "RC0402FR-0710KL",
             "pads": {"1": "VCC", "2": "GND"}},
            {"ref": "R2", "fp": "R0402", "x": 20.0, "y": 10.0, "angle": 90.0,
             "side": "top", "value": "10k", "mpn": "RC0402FR-0710KL",
             "pads": {"1": "VCC", "2": "GND"}},
        ],
        "tracks": [{"net": "VCC", "layer": "F.Cu", "width": 0.25,
                    "points": [[1.0, 1.0], [5.0, 1.0], [5.0, 5.0]]}],
        "vias": [{"net": "GND", "x": 3.0, "y": 3.0, "drill": 0.3, "size": 0.6}],
        "nets": {"VCC": 2, "GND": 2},
    })
    return tmp


def doctor_ok() -> dict:
    return {"ok": True, "value": {"endpoint": "EasyEDAProfake", "connected": True,
                                  "bridgeVersion": "4.1.9", "versionMatch": True,
                                  "resultChannel": "ws"}, "logs": [], "durationMs": 5}


def open_ok(session: str = "S-1") -> dict:
    return {"ok": True, "value": {"sessionId": session, "renderId": 1, "path": "",
                                  "headless": True}, "logs": [], "durationMs": 9}


# --------------------------------------------------------------------------- #
# 可执行发现
# --------------------------------------------------------------------------- #
class TestDiscover(unittest.TestCase):
    def test_exe_missing_gives_chinese_error(self):
        tmp = tmp_dir("missing")
        with mock.patch.dict(os.environ, {"PCB_FORGE_EDA_EXE": ""}, clear=False), \
                mock.patch.object(edacli.shutil, "which", return_value=None), \
                mock.patch.object(edacli, "_install_candidates", return_value=[]), \
                mock.patch.object(edacli.subprocess, "run") as run:
            found = edacli.discover_exe()
            run.assert_not_called()
        self.assertFalse(found["ok"])
        self.assertIn("装桌面版客户端或设 PCB_FORGE_EDA_EXE", found["error"])
        self.assertTrue(any("不要自动下载安装" in h for h in found["hint"]))
        self.assertEqual(found["candidates"], [])
        self.assertFalse(os.path.exists(os.path.join(tmp, "nope")))

    def test_env_var_wins_and_reports_help_version(self):
        tmp = tmp_dir("probe")
        fake = make_fake(tmp)
        with fake_env(fake):
            found = edacli.discover_exe()
        self.assertTrue(found["ok"])
        self.assertIn(fake, found["display"])
        self.assertTrue(found["version"].startswith("EasyEDA Pro"))
        self.assertEqual(found["source"], "PCB_FORGE_EDA_EXE")

    def test_probe_skipped_in_dry_run_does_not_spawn(self):
        tmp = tmp_dir("noprobe")
        fake = make_fake(tmp)
        with fake_env(fake), mock.patch.object(edacli.subprocess, "run") as run:
            found = edacli.discover_exe(probe=False)
            run.assert_not_called()
        self.assertTrue(found["ok"])
        self.assertIsNone(found["version"])
        self.assertEqual(found["probe"], "skipped")

    def test_candidate_order_lceda_before_easyeda(self):
        with mock.patch.dict(os.environ, {"PCB_FORGE_EDA_EXE": ""}, clear=False), \
                mock.patch.object(edacli.shutil, "which",
                                  side_effect=lambda name: f"/opt/{name}"), \
                mock.patch.object(edacli, "_install_candidates", return_value=[]):
            specs = edacli._candidate_specs()
        self.assertEqual([s["source"] for s in specs],
                         ["PATH:lceda-pro", "PATH:easyeda-pro"])

    def test_exe_argv_accepts_interpreter_and_script(self):
        tmp = tmp_dir("exeargv")
        fake = make_fake(tmp)
        argv = edacli._exe_argv(exe_cmd(fake))
        self.assertEqual(argv[0], os.path.abspath(sys.executable))
        self.assertEqual(os.path.abspath(argv[1]), os.path.abspath(fake))
        self.assertEqual(edacli._exe_argv(fake), [os.path.abspath(fake)])

    def test_env_var_can_be_a_path_command_name(self):
        """BUG 1：env 只写命令名（靠 PATH 解析）时也必须发现成功。"""
        bin_dir = _tmp.mkdtemp(prefix="edacli-bin-")
        self.addCleanup(shutil.rmtree, bin_dir, True)
        make_fake(bin_dir, doctor=doctor_ok())
        # POSIX 用 shebang 脚本；Windows 不能直接跑无扩展名的 shebang 文件，
        # 用一个 ``lceda-pro.cmd``（shutil.which 会按 PATHEXT 找到它），
        # 这同时也是 Windows 用户把命令名挂上 PATH 的真实写法。
        if os.name == "nt":
            wrapper = os.path.join(bin_dir, "lceda-pro.cmd")
            with open(wrapper, "w", encoding="utf-8", newline="\r\n") as fh:
                fh.write('@echo off\n"{0}" "%~dp0_fake_eda.py" %*\n'.format(sys.executable))
        else:
            wrapper = os.path.join(bin_dir, "lceda-pro")
            write_text(wrapper, f"#!{sys.executable}\n" + FAKE_SCRIPT)
            os.chmod(wrapper, 0o755)
        old_path = os.environ.get("PATH", "")
        env = {"PATH": bin_dir + os.pathsep + old_path,
               "PCB_FORGE_EDA_EXE": "lceda-pro"}
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(edacli, "_install_candidates", return_value=[]):
            found = edacli.discover_exe()
            self.assertTrue(found["ok"], found.get("candidates"))
            self.assertEqual(found["source"], "PCB_FORGE_EDA_EXE")
            self.assertTrue(found["version"].startswith("EasyEDA Pro"))
            code, out = run_cmd(make_args(sub="doctor", yes=True))
        self.assertEqual(code, 0, out.get("errors"))
        self.assertTrue(out["ok"])


# --------------------------------------------------------------------------- #
# doctor
# --------------------------------------------------------------------------- #
class TestDoctor(unittest.TestCase):
    def test_exe_arg_wins_without_env(self):
        tmp = tmp_dir("doctor_exe_arg")
        project = tmp_dir("doctor_exe_arg_proj")
        fake = make_fake(tmp, doctor=doctor_ok())
        with mock.patch.dict(os.environ, {"PCB_FORGE_EDA_EXE": ""}, clear=False), \
                mock.patch.object(edacli.shutil, "which", return_value=None), \
                mock.patch.object(edacli, "_install_candidates", return_value=[]):
            code, out = run_cmd(make_args(project=project, sub="doctor", yes=True,
                                          exe=exe_cmd(fake)))
        self.assertEqual(code, 0, out.get("errors"))
        self.assertIn(fake, out["exe"])

    def test_doctor_ok_and_state_contract(self):
        tmp = tmp_dir("doctor_ok")
        project = tmp_dir("doctor_ok_proj")
        fake = make_fake(tmp, doctor=doctor_ok())
        with fake_env(fake):
            code, out = run_cmd(make_args(project=project, sub="doctor", yes=True))
        self.assertEqual(code, 0)
        self.assertTrue(out["ok"])
        self.assertEqual(out["mode"], "half_offline")
        self.assertTrue(out["doctor"]["connected"])
        self.assertEqual([s["step"] for s in out["steps"]][:2], ["doctor", "mode-query"])
        state_path = os.path.join(project, "checks", "edacli.json")
        self.assertTrue(os.path.isfile(state_path))
        with open(state_path, encoding="utf-8") as fh:
            state = json.load(fh)
        for key in ("ok", "exe", "version", "mode", "session", "project",
                    "steps", "artifacts", "warnings"):
            self.assertIn(key, state)
        for step in state["steps"]:
            self.assertIn("step", step)
            self.assertIn("ok", step)
            self.assertIn("durationMs", step)
            self.assertIn("envelope", step)
        self.assertTrue(os.path.isfile(os.path.join(project, "reports", "edacli.md")))

    def test_doctor_not_connected_is_failure_with_hint(self):
        tmp = tmp_dir("doctor_down")
        fake = make_fake(tmp, doctor={"ok": True, "value": {
            "endpoint": "e", "connected": False, "bridgeVersion": None,
            "versionMatch": None}, "logs": []})
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="doctor", yes=True))
        self.assertEqual(code, 1)
        self.assertFalse(out["ok"])
        self.assertTrue(any("编辑器" in h for h in out["hints"]))

    def test_doctor_dry_run_never_spawns(self):
        tmp = tmp_dir("doctor_dry")
        project = tmp_dir("doctor_dry_proj")
        fake = make_fake(tmp, doctor=doctor_ok())
        with fake_env(fake), mock.patch.object(edacli.subprocess, "run") as run:
            code, out = run_cmd(make_args(project=project, sub="doctor", yes=False))
            run.assert_not_called()
        self.assertEqual(code, 3)
        # BUG 4：exe 已解析成功时，dry-run 的 doctor 是「可用」而不是「失败」
        self.assertTrue(out["ok"])
        self.assertIn("dry-run：未真正执行", out["warnings"])
        self.assertTrue(any("未探测版本" in w for w in out["warnings"]))
        self.assertTrue(out["steps"][0]["dry_run"])
        self.assertIsNone(out["version"])

    def test_doctor_dry_run_without_exe_is_not_ready(self):
        tmp = tmp_dir("doctor_dry_missing")
        project = tmp_dir("doctor_dry_missing_proj")
        with mock.patch.dict(os.environ, {"PCB_FORGE_EDA_EXE": ""}, clear=False), \
                mock.patch.object(edacli.shutil, "which", return_value=None), \
                mock.patch.object(edacli, "_install_candidates", return_value=[]), \
                mock.patch.object(edacli.subprocess, "run") as run:
            code, out = run_cmd(make_args(project=project, sub="doctor", yes=False))
            run.assert_not_called()
        self.assertEqual(code, 3)
        self.assertFalse(out["ok"])
        self.assertIn("装桌面版客户端或设 PCB_FORGE_EDA_EXE", " ".join(out["errors"]))


# --------------------------------------------------------------------------- #
# invoke / validate / close
# --------------------------------------------------------------------------- #
class TestInvoke(unittest.TestCase):
    def test_invoke_reads_value(self):
        tmp = tmp_dir("invoke_ok")
        project = tmp_dir("invoke_ok_proj")
        fake = make_fake(tmp, invoke={"ok": True, "value": 2, "logs": [],
                                      "durationMs": 4})
        with fake_env(fake):
            code, out = run_cmd(make_args(project=project, sub="invoke", yes=True,
                                          session="S-1", code="return 1 + 1"))
        self.assertEqual(code, 0)
        self.assertTrue(out["ok"])
        self.assertEqual(out["invoke"]["value"], 2)
        calls = fake_calls(tmp)
        self.assertTrue(any(c[:2] == ["invoke", "--session"] for c in calls))
        evidence = os.path.join(project, "checks", "edacli")
        self.assertTrue(os.path.isdir(evidence))
        self.assertTrue(any(name.endswith(".result.json")
                            for name in os.listdir(evidence)))

    def test_invoke_business_failure_is_failure(self):
        tmp = tmp_dir("invoke_fail")
        fake = make_fake(tmp, invoke={"ok": False, "error": {
            "code": "EXECUTION_ERROR", "message": "ReferenceError: nope"}})
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="invoke", yes=True, session="S-1",
                                          code="throw new Error('nope')"))
        self.assertEqual(code, 1)
        self.assertFalse(out["ok"])
        self.assertIn("ReferenceError", " ".join(out["errors"]))
        self.assertTrue(out["hints"])

    def test_invoke_dry_run_does_not_spawn(self):
        tmp = tmp_dir("invoke_dry")
        fake = make_fake(tmp)
        with fake_env(fake), mock.patch.object(edacli.subprocess, "run") as run:
            code, out = run_cmd(make_args(sub="invoke", yes=False, code="return 1"))
            run.assert_not_called()
        self.assertEqual(code, 3)
        self.assertFalse(out["ok"])
        self.assertIn("dry-run：未真正执行", out["warnings"])
        planned = out["steps"][0]["planned_argv"]
        self.assertIn("--code", planned)

    def test_invoke_code_file_uses_code_file(self):
        tmp = tmp_dir("invoke_file")
        src = os.path.join(tmp, "probe.js")
        write_text(src, "return 1;\n")
        fake = make_fake(tmp, invoke={"ok": True, "value": {"ok": True}})
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="invoke", yes=True, session="S-1",
                                          code_file=src))
        self.assertEqual(code, 0)
        argv = out["steps"][0]["argv"]
        self.assertIn("--code-file", argv)
        self.assertIn(src, argv)

    def test_invoke_fn_dry_run_plans_fn(self):
        tmp = tmp_dir("invoke_fn")
        fake = make_fake(tmp, invoke={"ok": True, "value": {"ok": True}})
        with fake_env(fake), mock.patch.object(edacli.subprocess, "run") as run:
            code, out = run_cmd(make_args(sub="invoke", yes=False, session="S-1",
                                          fn="probe"))
            run.assert_not_called()
        self.assertEqual(code, 3)
        planned = out["steps"][0]["planned_argv"]
        self.assertIn("--fn", planned)
        self.assertIn("probe", planned)

    def test_invoke_rejects_bad_json_args(self):
        tmp = tmp_dir("invoke_args")
        fake = make_fake(tmp)
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="invoke", yes=True, session="S-1",
                                          code="return 1", json_args="{bad"))
        self.assertEqual(code, 2)
        self.assertTrue(out.get("usage_error"))
        self.assertIn("非法 --args", " ".join(out["errors"]))

    def test_invoke_rejects_non_object_args(self):
        tmp = tmp_dir("invoke_args2")
        fake = make_fake(tmp)
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="invoke", yes=True, session="S-1",
                                          code="return 1", json_args="[1,2]"))
        self.assertEqual(code, 2)
        self.assertIn("JSON 对象", " ".join(out["errors"]))

    def test_invoke_timeout_is_structured(self):
        # 直接打 call_cli 的超时路径：进程必须被终止并给出结构化错误
        cand = {"argv": [sys.executable, "-c",
                         "import time; time.sleep(5)"]}
        res = edacli.call_cli(cand, [], timeout_ms=150)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "TIMEOUT")
        self.assertLess(res["durationMs"], 3000)
        self.assertTrue(any("提高 --timeout" in h for h in res["hint"]))

    def test_business_ok_reads_value(self):
        ok, err = edacli._business_ok({"ok": True, "value": {"ok": False,
                                                             "error": "落位失败"}})
        self.assertFalse(ok)
        self.assertEqual(err, "落位失败")
        ok, err = edacli._business_ok({"ok": True, "value": {"ok": True}})
        self.assertTrue(ok)
        self.assertIsNone(err)


class TestValidate(unittest.TestCase):
    def test_validate_value_ok_false_is_failure(self):
        tmp = tmp_dir("validate_bad")
        target = os.path.join(tmp, "P1.esch2")
        write_text(target, "{}\n")
        fake = make_fake(tmp, validate={"ok": True, "value": {
            "ok": False, "summary": "1 error", "problems": [
                {"line": 1, "field": "zIndex", "message": "required"}]}})
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="validate", yes=True, file=target))
        self.assertEqual(code, 1)
        self.assertFalse(out["ok"])
        self.assertFalse(out["validation"]["ok"])
        self.assertEqual(out["validation"]["problem_count"], 1)
        self.assertTrue(any("value.ok=false" in w for w in out["warnings"]))
        calls = fake_calls(tmp)
        self.assertTrue(calls[-1][:2] == ["format", "validate"])

    def test_validate_ok(self):
        tmp = tmp_dir("validate_ok")
        target = os.path.join(tmp, "P1.esch2")
        write_text(target, "{}\n")
        fake = make_fake(tmp, validate={"ok": True, "value": {"ok": True,
                                                              "problems": []}})
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="validate", yes=True, file=target))
        self.assertEqual(code, 0)
        self.assertTrue(out["validation"]["ok"])

    def test_validate_missing_file_is_usage_error(self):
        tmp = tmp_dir("validate_missing")
        fake = make_fake(tmp)
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="validate", yes=True,
                                          file=os.path.join(tmp, "nope.esch2")))
        self.assertEqual(code, 2)
        self.assertIn("不存在", " ".join(out["errors"]))


class TestCloseSessions(unittest.TestCase):
    def test_close_passes_destroy(self):
        tmp = tmp_dir("close")
        fake = make_fake(tmp, session_close={"ok": True, "value": {}})
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="close", yes=True, session="S-9",
                                          destroy=True))
        self.assertEqual(code, 0)
        argv = out["steps"][0]["argv"]
        self.assertIn("--destroy", argv)
        self.assertIn("S-9", argv)

    def test_sessions_lists_items(self):
        tmp = tmp_dir("sessions")
        fake = make_fake(tmp, session_list={"ok": True, "value": [
            {"sessionId": "S-1", "status": "alive", "origin": "cli",
             "path": None, "title": "EasyEDA Pro"}]})
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="sessions", yes=True))
        self.assertEqual(code, 0)
        self.assertEqual(out["sessions"][0]["sessionId"], "S-1")


# --------------------------------------------------------------------------- #
# build-sch
# --------------------------------------------------------------------------- #
class TestBuildSch(unittest.TestCase):
    def test_dry_run_without_client_still_generates_scripts(self):
        """BUG 2：客户端没装也要能出脚本（dry-run 的价值）。"""
        project = design_project(tmp_dir("sch_no_exe_proj"), count=2)
        with mock.patch.dict(os.environ, {"PCB_FORGE_EDA_EXE": ""}, clear=False), \
                mock.patch.object(edacli.shutil, "which", return_value=None), \
                mock.patch.object(edacli, "_install_candidates", return_value=[]), \
                mock.patch.object(edacli.subprocess, "run") as run:
            code, out = run_cmd(make_args(project=project, sub="build-sch", yes=False))
            run.assert_not_called()
        self.assertEqual(code, 3)
        self.assertTrue(out["ok"], out.get("errors"))
        self.assertTrue(out["steps"])
        self.assertTrue(any("未安装" in w for w in out["warnings"]))
        js_dir = os.path.join(project, "checks", "edacli")
        self.assertTrue(any(name.endswith(".js") for name in os.listdir(js_dir)))
        self.assertTrue(os.path.isfile(os.path.join(project, "checks", "edacli.json")))

    def test_dry_run_generates_batched_js_without_spawn(self):
        tmp = tmp_dir("sch_dry")
        project = design_project(tmp_dir("sch_dry_proj"), count=25)
        fake = make_fake(tmp)
        with fake_env(fake), mock.patch.object(edacli.subprocess, "run") as run:
            code, out = run_cmd(make_args(project=project, sub="build-sch",
                                          yes=False, timeout=120000))
            run.assert_not_called()
        self.assertEqual(code, 3)
        # BUG 2：dry-run 生成了脚本就算干成了活（ok:true），但退出码仍是 3（未执行）
        self.assertTrue(out["ok"])
        self.assertEqual(out["design"]["components"], 25)
        self.assertIn("dry-run：未真正执行", out["warnings"])
        js_dir = os.path.join(project, "checks", "edacli")
        files = sorted(os.listdir(js_dir))
        self.assertIn("step00_create_project.js", files)
        # 25 颗 / 每批 20 → 2 个落位文件
        place = [f for f in files if "_place_" in f]
        self.assertEqual(len(place), 2)
        with open(os.path.join(js_dir, place[0]), encoding="utf-8") as fh:
            place_js = fh.read()
        self.assertIn("sch_SourcePin.getGeometry", place_js)
        wire_files = [f for f in files if "_wire_" in f]
        self.assertEqual(len(wire_files), 1)
        with open(os.path.join(js_dir, wire_files[0]), encoding="utf-8") as fh:
            wire_js = fh.read()
        self.assertIn("sch_SourcePin.getGeometry", wire_js)
        self.assertIn("sch_SourcePrimitiveWire.add", wire_js)
        self.assertIn("addNetLabel", wire_js)
        state_file = os.path.join(project, "checks", "edacli.json")
        self.assertTrue(os.path.isfile(state_file))
        with open(state_file, encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertTrue(state["ok"])          # 脚本已落盘：dry-run 目标达成
        self.assertTrue(any(s.get("dry_run") for s in state["steps"]))

    def test_yes_runs_whole_workflow(self):
        tmp = tmp_dir("sch_yes")
        project = design_project(tmp_dir("sch_yes_proj"), count=3)
        fake = make_fake(tmp, doctor=doctor_ok(), open=open_ok(),
                         session_close={"ok": True, "value": {}},
                         invoke={"ok": True, "value": {"ok": True}})
        with fake_env(fake):
            code, out = run_cmd(make_args(project=project, sub="build-sch", yes=True))
        self.assertEqual(code, 0, out.get("errors"))
        self.assertTrue(out["ok"])
        names = [s["step"] for s in out["steps"]]
        for expected in ("open", "create-project", "place-01", "wire-01", "persist",
                         "consistent", "sch-drc", "netlist", "bom", "png", "close"):
            self.assertIn(expected, names)
        self.assertTrue(all(s["ok"] for s in out["steps"]))
        self.assertEqual(out["session"], "S-1")
        self.assertEqual(len(out["artifacts"]), 0)   # 空的 invoke value 不带产物
        calls = fake_calls(tmp)
        self.assertTrue(any(c[:2] == ["session", "close"] for c in calls))
        self.assertIn("--destroy", calls[-1])

    def test_step_failure_stops_and_reads_value_ok(self):
        tmp = tmp_dir("sch_value_fail")
        project = design_project(tmp_dir("sch_value_fail_proj"), count=2)
        fake = make_fake(tmp, open=open_ok(), session_close={"ok": True, "value": {}},
                         invoke=[{"ok": True, "value": {"ok": False,
                                                        "error": "落位场景失败"}}])
        with fake_env(fake):
            code, out = run_cmd(make_args(project=project, sub="build-sch", yes=True))
        self.assertEqual(code, 1)
        self.assertFalse(out["ok"])
        names = [s["step"] for s in out["steps"]]
        self.assertEqual(names[:2], ["open", "create-project"])
        self.assertTrue(any("落位场景失败" in e for e in out["errors"]))


# --------------------------------------------------------------------------- #
# build-pcb
# --------------------------------------------------------------------------- #
class TestBuildPcb(unittest.TestCase):
    def test_api_dry_run_generates_scripts(self):
        tmp = tmp_dir("pcb_api_dry")
        project = board_project(tmp_dir("pcb_api_dry_proj"))
        fake = make_fake(tmp)
        with fake_env(fake), mock.patch.object(edacli.subprocess, "run") as run:
            code, out = run_cmd(make_args(project=project, sub="build-pcb",
                                          yes=False, mode="api"))
            run.assert_not_called()
        self.assertEqual(code, 3)
        files = sorted(os.listdir(os.path.join(project, "checks", "edacli")))
        self.assertTrue(any("pcb_outline" in f for f in files))
        self.assertTrue(any("pcb_import" in f for f in files))
        self.assertTrue(any("pcb_place_" in f for f in files))
        self.assertTrue(any("pcb_tracks_" in f for f in files))
        self.assertTrue(any("pcb_vias_" in f for f in files))
        self.assertTrue(any("pcb_save_drc" in f for f in files))
        with open(os.path.join(project, "checks", "edacli",
                               [f for f in files if "pcb_outline" in f][0]),
                  encoding="utf-8") as fh:
            outline_js = fh.read()
        self.assertIn("createPolygon", outline_js)
        self.assertIn(", 11,", outline_js)          # BOARD_OUTLINE layerId = 11
        self.assertIn("importChanges", "".join(
            open(os.path.join(project, "checks", "edacli", f), encoding="utf-8").read()
            for f in files if "pcb_import" in f))

    def test_api_yes_runs_with_given_session(self):
        tmp = tmp_dir("pcb_api_yes")
        project = board_project(tmp_dir("pcb_api_yes_proj"))
        fake = make_fake(tmp, invoke={"ok": True, "value": {"ok": True}})
        with fake_env(fake):
            code, out = run_cmd(make_args(project=project, sub="build-pcb", yes=True,
                                          mode="api", session="S-42"))
        self.assertEqual(code, 0, out.get("errors"))
        self.assertTrue(out["ok"])
        names = [s["step"] for s in out["steps"]]
        self.assertEqual(names[0], "pcb-outline")
        self.assertIn("pcb-import-changes", names)
        self.assertIn("pcb-save-drc", names)
        self.assertNotIn("open", names)             # 复用给定会话，不自己开窗
        self.assertEqual(out["session"], "S-42")

    def test_file_mode_generates_valid_records(self):
        tmp = tmp_dir("pcb_file_dry")
        project = board_project(tmp_dir("pcb_file_dry_proj"))
        fake = make_fake(tmp)
        with fake_env(fake), mock.patch.object(edacli.subprocess, "run") as run:
            code, out = run_cmd(make_args(project=project, sub="build-pcb",
                                          yes=False, mode="file"))
            run.assert_not_called()
        self.assertEqual(code, 3)
        build_dir = os.path.join(project, "checks", "edacli", "build")
        records = [f for f in os.listdir(build_dir) if f.endswith(".epcb2")]
        self.assertEqual(len(records), 1)
        with open(os.path.join(build_dir, records[0]), encoding="utf-8") as fh:
            text = fh.read()
        lines = [ln for ln in text.splitlines() if ln]
        self.assertTrue(lines)
        for line in lines:
            self.assertTrue(line.endswith("|"))
            self.assertIn("||", line)
        self.assertIn('"POLY"', text)
        self.assertIn('"layerId":11', text)
        self.assertIn('"NET"', text)
        self.assertIn('"LINE"', text)
        self.assertTrue(out["validation"]["local_ok"])

    def test_file_mode_yes_validates_then_keeps_when_fail(self):
        tmp = tmp_dir("pcb_file_yes")
        project = board_project(tmp_dir("pcb_file_yes_proj"))
        target = tmp_dir("pcb_file_yes_eprj3")
        fake = make_fake(tmp, validate={"ok": True, "value": {
            "ok": False, "summary": "missing DOCHEAD", "problems": [
                {"line": 1, "message": "template missing"}]}})
        with fake_env(fake):
            code, out = run_cmd(make_args(project=project, sub="build-pcb", yes=True,
                                          mode="file", path=target))
        self.assertEqual(code, 1)
        self.assertFalse(out["ok"])
        self.assertFalse(os.path.isdir(os.path.join(target, "pcb")))
        self.assertEqual(out["validation"]["stage"], "client")

    def test_build_pcb_requires_board(self):
        tmp = tmp_dir("pcb_no_board")
        project = tmp_dir("pcb_no_board_proj")
        fake = make_fake(tmp)
        with fake_env(fake):
            code, out = run_cmd(make_args(project=project, sub="build-pcb", yes=True))
        self.assertEqual(code, 2)
        self.assertIn("board.json", " ".join(out["errors"]))

    def test_io_mode_alias_maps_to_file(self):
        # Host 侧 --io-mode 是 --mode 的别名；两者并存时非默认值优先
        self.assertEqual(edacli._pcb_mode(make_args(mode="api", io_mode="file")), "file")
        self.assertEqual(edacli._pcb_mode(make_args(mode="file", io_mode="api")), "file")
        self.assertEqual(edacli._pcb_mode(make_args(mode="api", io_mode="api")), "api")
        self.assertEqual(edacli._pcb_mode(make_args(mode="pcb", io_mode="api")), "api")

    def test_build_pcb_rejects_unknown_mode(self):
        tmp = tmp_dir("pcb_bad_mode")
        project = board_project(tmp_dir("pcb_bad_mode_proj"))
        fake = make_fake(tmp)
        with fake_env(fake):
            code, out = run_cmd(make_args(project=project, sub="build-pcb", yes=True,
                                          mode="magic"))
        self.assertEqual(code, 2)
        self.assertIn("--mode", " ".join(out["errors"]))


# --------------------------------------------------------------------------- #
# workflow / 通用
# --------------------------------------------------------------------------- #
class TestWorkflow(unittest.TestCase):
    def test_dry_run_plans_four_steps(self):
        tmp = tmp_dir("workflow_dry")
        project = tmp_dir("workflow_dry_proj")
        fake = make_fake(tmp)
        with fake_env(fake), mock.patch.object(edacli.subprocess, "run") as run:
            code, out = run_cmd(make_args(project=project, sub="workflow", yes=False))
            run.assert_not_called()
        self.assertEqual(code, 3)
        self.assertEqual([s["step"] for s in out["steps"]],
                         ["doctor", "open", "sessions", "close"])

    def test_yes_runs_end_to_end(self):
        tmp = tmp_dir("workflow_yes")
        project = tmp_dir("workflow_yes_proj")
        fake = make_fake(tmp, doctor=doctor_ok(), open=open_ok(),
                         session_list={"ok": True, "value": []},
                         session_close={"ok": True, "value": {}})
        with fake_env(fake):
            code, out = run_cmd(make_args(project=project, sub="workflow", yes=True))
        self.assertEqual(code, 0, out.get("errors"))
        self.assertTrue(out["ok"])
        names = [s["step"] for s in out["steps"]]
        self.assertIn("doctor", names)
        self.assertIn("open", names)
        self.assertIn("close", names)


class TestGeneric(unittest.TestCase):
    def test_unknown_subcommand_is_usage_error(self):
        tmp = tmp_dir("unknown")
        fake = make_fake(tmp)
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="launch-rocket", yes=True))
        self.assertEqual(code, 2)
        self.assertIn("未知子命令", " ".join(out["errors"]))

    def test_missing_project_dir_is_usage_error(self):
        tmp = tmp_dir("bad_project")
        fake = make_fake(tmp)
        with fake_env(fake):
            code, out = run_cmd(make_args(project=os.path.join(tmp, "no-such-dir"),
                                          sub="doctor", yes=True))
        self.assertEqual(code, 2)
        self.assertIn("工程目录不存在", " ".join(out["errors"]))

    def test_project_filled_with_subcommand_name_is_ignored(self):
        """Host 侧归一化可能把 project 填成子命令名：不能因此报「工程目录不存在」。"""
        tmp = tmp_dir("proj_is_sub")
        fake = make_fake(tmp, doctor=doctor_ok())
        with fake_env(fake):
            code, out = run_cmd(make_args(project="doctor", sub="doctor", yes=True))
        self.assertEqual(code, 0, out.get("errors"))

    def test_import_has_no_side_effects(self):
        # 模块顶层不允许 spawn/读网络：import 过（本文件已 import）即可，这里再确认
        # 没有因导入而写出状态文件或留下子进程句柄。
        self.assertFalse(hasattr(edacli, "_bridge_proc"))
        self.assertEqual(edacli.MAX_COMMAND_LINE, 32000)
        self.assertEqual(edacli.BATCH_COMPONENTS, 20)


class TestExitCodeContract(unittest.TestCase):
    """Host 侧按退出码判成败：ok:false / usage / dry-run 的映射必须是 1 / 2 / 3。"""

    def test_zero_on_success(self):
        tmp = tmp_dir("code_0")
        fake = make_fake(tmp, doctor=doctor_ok())
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="doctor", yes=True))
        self.assertEqual(code, 0)
        self.assertTrue(out["ok"])

    def test_one_on_business_failure(self):
        tmp = tmp_dir("code_1")
        fake = make_fake(tmp, doctor={"ok": True, "value": {
            "endpoint": "e", "connected": False, "versionMatch": None}})
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="doctor", yes=True))
        self.assertEqual(code, 1)
        self.assertFalse(out["ok"])

    def test_two_on_usage_error(self):
        tmp = tmp_dir("code_2")
        fake = make_fake(tmp)
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="no-such-sub", yes=True))
        self.assertEqual(code, 2)
        self.assertTrue(out.get("usage_error"))

    def test_three_on_dry_run(self):
        tmp = tmp_dir("code_3")
        fake = make_fake(tmp, doctor=doctor_ok())
        with fake_env(fake):
            code, out = run_cmd(make_args(sub="doctor", yes=False))
        self.assertEqual(code, 3)
        self.assertTrue(out.get("dry_run"))

    def test_ok_false_never_maps_to_zero(self):
        """穷举：ok:false 的每个组合都不能是 0（BUG 3 的回归断言）。"""
        for state in ({"ok": False}, {"ok": False, "dry_run": False},
                      {"ok": False, "dry_run": False, "usage_error": False}):
            self.assertNotEqual(edacli._exit_code(state), 0)
        self.assertEqual(edacli._exit_code({"ok": False}), 1)
        self.assertEqual(edacli._exit_code({"ok": True}), 0)
        self.assertEqual(edacli._exit_code({"ok": False, "dry_run": True}), 3)
        self.assertEqual(edacli._exit_code({"ok": False, "usage_error": True}), 2)


if __name__ == "__main__":
    unittest.main()
