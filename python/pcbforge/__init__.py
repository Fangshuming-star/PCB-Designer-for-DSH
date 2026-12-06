"""pcb-forge：嘉立创EDA 生态里的「能画、能查、能出图」的 PCB 智能体工具包。

模块地图
--------
* :mod:`pcbforge.geom`      几何内核（距离/包含/空间索引），全系统同一口径
* :mod:`pcbforge.model`     板级规范化模型（board.json）
* :mod:`pcbforge.stackup`   叠层、阻抗、载流、SI 计算
* :mod:`pcbforge.footprints`封装库（参数化 + 自定义）
* :mod:`pcbforge.netlist`   网表导入（KiCad/EasyEDA/CSV/design.json）
* :mod:`pcbforge.rules`     网络类与规则目录
* :mod:`pcbforge.place`     自动布局
* :mod:`pcbforge.route`     自动布线（A* + rip-up + 45°）
* :mod:`pcbforge.pour`      铺铜与回流孔
* :mod:`pcbforge.drc`       DRC 引擎
* :mod:`pcbforge.dfm`       DFM / 成本
* :mod:`pcbforge.emit_kicad`  / :mod:`pcbforge.emit_easyeda` / :mod:`pcbforge.emit_gerber`
* :mod:`pcbforge.render`    SVG/PNG 渲染（视觉核对）
* :mod:`pcbforge.project`   阶段门控 / journal / checkpoint / freeze
* :mod:`pcbforge.review`    三评审
* :mod:`pcbforge.rulebook`  内置手册检索与引用
* :mod:`pcbforge.bridge`    嘉立创EDA Pro 桥接（PC）
* :mod:`pcbforge.mcp_server` MCP stdio 服务
"""
from __future__ import annotations

__version__ = "1.5.2"
__all__ = ["__version__"]
