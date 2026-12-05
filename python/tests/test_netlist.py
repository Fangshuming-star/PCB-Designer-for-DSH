"""网表测试：KiCad .net XML、EasyEDA .enet（components 为 dict）、CSV、validate 校验。"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pcbforge import netlist

KICAD_NET = """<?xml version="1.0" encoding="UTF-8"?>
<export version="D">
 <components>
  <comp ref="U1"><value>MCU</value><footprint>Package_QFP:LQFP-48</footprint>
   <property name="MPN" value="STM32F103"/></comp>
  <comp ref="C1"><value>100n</value><footprint>Capacitor_SMD:C_0603</footprint></comp>
 </components>
 <nets>
  <net code="1" name="GND"><node ref="U1" pin="1"/><node ref="C1" pin="2"/></net>
  <net code="2" name="3V3"><node ref="U1" pin="2"/><node ref="C1" pin="1"/></net>
 </nets>
</export>"""

CSV_TEXT = """ref,value,footprint,mpn,net,pin
U1,MCU,LQFP-48,STM32,3V3,1
U1,,,,GND,2
R1,10k,R_0603,RC0603,3V3,1
R1,,,,GND,2
"""


def enet_json():
    return json.dumps({"components": {
        "U1": {"designator": "U1", "value": "MCU", "footprint": "LQFP-48",
               "pinInfoMap": {"1": {"net": "GND"}, "2": {"net": "3V3"}}},
        "R1": {"designator": "R1", "value": "10k", "footprint": "R_0603",
               "pinInfoMap": {"1": {"net": "3V3"}, "2": {"net": "GND"}}},
    }}, ensure_ascii=False)


class TestKicadNet(unittest.TestCase):
    def test_parse_components_and_nets(self):
        nl = netlist.from_kicad_net(KICAD_NET)
        self.assertEqual(nl.refs(), ["C1", "U1"])
        self.assertEqual(nl.components["U1"].value, "MCU")
        self.assertEqual(nl.components["U1"].footprint, "Package_QFP:LQFP-48")
        self.assertEqual(nl.components["U1"].mpn, "STM32F103")
        self.assertEqual(nl.nets["GND"], [("U1", "1"), ("C1", "2")])
        self.assertEqual(nl.nets["3V3"], [("U1", "2"), ("C1", "1")])
        self.assertEqual(nl.net_of("C1", "1"), "3V3")
        self.assertEqual(nl.pins("U1"), ["1", "2"])
        self.assertEqual(nl.meta["source"], "kicad-net")
        self.assertEqual([p for p in nl.validate() if p["level"] == "error"], [])


class TestEasyEdaEnet(unittest.TestCase):
    def test_components_dict(self):
        nl = netlist.from_easyeda_enet(enet_json())
        self.assertEqual(sorted(nl.components), ["R1", "U1"])
        self.assertEqual(nl.components["U1"].value, "MCU")
        self.assertEqual(nl.components["U1"].footprint, "LQFP-48")
        self.assertEqual(nl.nets["GND"], [("U1", "1"), ("R1", "2")])
        self.assertEqual(nl.nets["3V3"], [("U1", "2"), ("R1", "1")])
        self.assertEqual(nl.meta["source"], "easyeda-enet")
        # 从 components 反查每个器件的引脚归属
        self.assertEqual(nl.pin_map()["R1"], {"1": "3V3", "2": "GND"})


class TestCsvNet(unittest.TestCase):
    def test_parse_csv(self):
        nl = netlist.from_csv(CSV_TEXT)
        self.assertEqual(sorted(nl.components), ["R1", "U1"])
        self.assertEqual(nl.components["U1"].value, "MCU")
        self.assertEqual(nl.components["U1"].footprint, "LQFP-48")
        self.assertEqual(nl.components["U1"].mpn, "STM32")
        self.assertEqual(nl.components["R1"].value, "10k")
        self.assertEqual(nl.nets["3V3"], [("U1", "1"), ("R1", "1")])
        self.assertEqual(nl.nets["GND"], [("U1", "2"), ("R1", "2")])
        self.assertEqual(nl.meta["source"], "csv")


class TestValidate(unittest.TestCase):
    def test_single_pin_short_and_missing_footprint(self):
        nl = netlist.Netlist(
            components={
                "U1": netlist.Component("U1", "MCU", ""),           # 缺封装
                "U2": netlist.Component("U2", "MCU", "SOIC-8"),
            },
            nets={
                "N1": [("U1", "1")],                                # 单引脚
                "N2": [("U2", "1"), ("U2", "2")],
                "N3": [("U2", "2")],                                # U2.2 同时属于 N2/N3 -> 短路
            },
        )
        probs = nl.validate()
        levels = [p["level"] for p in probs]
        msgs = " ".join(p["msg"] for p in probs)
        self.assertIn("warn", levels)
        self.assertIn("error", levels)
        self.assertIn("单引脚网络 N1", msgs)
        self.assertIn("短路", msgs)
        self.assertIn("缺封装", msgs)
        # 短路条目必须指明位号与引脚
        short = [p for p in probs if "短路" in p["msg"]]
        self.assertEqual(short[0]["ref"], "U2")
        self.assertEqual(short[0]["pin"], "2")

    def test_power_nets(self):
        nl = netlist.Netlist(nets={"GND": [], "3V3": [], "VDD_IO": [], "SIG": []})
        self.assertEqual(nl.power_nets(), ["3V3", "GND"])

    def test_summary(self):
        nl = netlist.from_kicad_net(KICAD_NET)
        self.assertEqual(nl.summary(), "2 器件 / 2 网络 / 4 引脚")


if __name__ == "__main__":
    unittest.main()
