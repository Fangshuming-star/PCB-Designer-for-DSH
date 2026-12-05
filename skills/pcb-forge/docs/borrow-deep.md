# 成熟项目机制对照：我们采纳什么、不采纳什么、落在哪个函数

> 目的不是「致敬开源」，而是把别人的**可验证机制**翻译成本仓库可执行的判据。每条都指到
> `pcbforge/*.py` 里真实存在的模块/函数；标「部分」的条目，写清已落地的一半和还缺的一半，
> 不用「参考了」糊过去。
>
> 版本基线：`pcbforge 1.0.0`（2026-12）。图例：**采纳** = 有对应实现且进入门控/报告；
> **部分** = 关键骨架在，但少一条硬约束；**不采纳** = 明确不做，并给出替代判据。

## 1. Freerouting 2.x（Java，GPL）

| 机制 | 决定 | 本仓库落点 | 差异与边界 |
|---|---|---|---|
| `build_rooms` 膨胀障碍 | 采纳（等价改写） | `pcbforge/route.py::Field.stamp_shape`、`Field.relax`、`Router.build`、`Router.passable` | Freerouting 把障碍按「半线宽 + 自身半宽 + 间距」膨胀成房间；我们用每网络类的距离场，`passable` 里比较 `r + clearance + res/2`。不预膨胀几何，省内存，误差 ≤0.5 格（`relax` 注释） |
| `search_wave` A* 波前 | 采纳 | `pcbforge/route.py::Router._astar`、`_heuristic`、`D8` | 八方向代价 1/√2；启发式用「到目标包围盒的八方向距离」；换层边代价 `via_cost=9.0` 格；单连接上限 `max_iter=900_000` |
| `rip_remaining` 拆线重布 | 采纳（简化） | `pcbforge/route.py::Router.route_all`、`Router._rip_for` | 失败时拆包围盒内异网走线，最多 3 条、优先最宽、跳过 GND/VCC 等电源名；不做 Freerouting 的 6 组候选评估；同一网络最多试 `ripup_tries=3` 次 |
| `chamfer_routes` 45° 后处理 | 采纳，但强制复核 | `pcbforge/route.py::to_45`、`Router._try_45`、`Router._seg_clear` | `to_45` 只折 L/Z；`_try_45` 对折后每段逐格采样复核，任一段碰障碍就保留原角度（宁可难看，不能短路） |
| postroute 改进保留 | 不采纳 | 对照入口 `pcbforge/route.py::route_board` | 当前只有一次 `route_all` + 最终 `simplify_collinear`，没有 postroute 优化轮。理由：没有可信的全局代价函数时，「改进」很容易把已布通网络改坏——与 KiCadRoutingTools 的 improvement_gate 同因 |
| 确定性 | 采纳 | `Router._all_nets`（排序）、`RuleSet.routing_order`、`RouteOptions` 固定默认值 | 网络顺序、起点、方向顺序固定；同一 `board.json` + 同一 `RuleSet` 两次布线结果一致，`freeze` 的 SHA-256 才能复现 |

**为什么把「房间」换成距离场**：Freerouting 的 room 是按矩形切分的，斜向/圆形障碍要拆很多块；
`Field` 是 O(N) 两趟倒角距离变换，查一次是 O(1)。代价是「到铜边距离 ≈ 场值 − res/2」的
半格误差，已在 `Field.relax` 的 docstring 写明，DRC 仍用精确几何复核，不靠场值下结论。

## 2. KiCadRoutingTools（Python，KiCad 布线实验）

| 机制 | 决定 | 本仓库落点 | 差异与边界 |
|---|---|---|---|
| `improvement_gate`：任一轴变差即回滚 | **部分** | `pcbforge/route.py::Router.route_net`、`Router._route_net_once` | 已落地「失败回滚」：`route_net` 把本次新增的 `Track/Via` 记在 `added`，失败时从 `board.tracks/vias` 删除并 `build()` 重建；`_route_net_once` 的 `added_tracks/added_vias` 也会清理。**未落地**：docstring 说的「连通性 + 过孔数 + 总长」三轴比较，当前没有在提交前后取值。补法：提交前记 `drc.connectivity_report` 的簇数、`len(board.vias)`、`board.track_length()`，任一变差则删 `added` 回滚 |

这条要单独说清楚：`route.py` 模块注释第 13 行确实写了「改坏即回滚」，但代码只实现了失败回滚，
不是三轴门。文档不能把「注释承诺」当成「已经做到」；`route_net` 是补这个门的正确位置，
因为它是单个网络提交的唯一入口。

## 3. kicad-happy（KiCad 检查/报告工具）

| 机制 | 决定 | 本仓库落点 | 差异与边界 |
|---|---|---|---|
| 确定性检测器（同输入同输出、无 LLM） | 采纳 | `pcbforge/drc.py::DrcContext`、`run`、`_check_*`；所有距离走 `pcbforge/geom.py::Shape.distance` | 检查器不调用模型、不读网络；同一 `board.json` 两次 `drc` 的 `findings` 顺序由检查函数固定。LLM 只允许在评审里给证据，不允许改 DRC 结论 |
| `SpecValue`（值 + 证据） | 部分 | `pcbforge/netlist.py::Component`、`pcbforge/project.py::GateCheck`、`pcbforge/review.py::validate_payload` | 我们有「值」：`Component` 的 `mpn/value/footprint/datasheet`，`GateCheck.evidence` 是字符串指针；但没有 typed 的 `SpecValue{value, unit, source, page}`。评审项要求 `evidence ≥6` 字符且必须指文件，算轻量替代 |
| 质量分（单一分数） | 不采纳 | 替代判据：`pcbforge/drc.py::run` 的 `counts/by_rule`、`project.py::_gate_p8` | 一个 0–100 分会把 error 平均掉。这里只报 error/warn/info 计数，G8 硬门是 `counts.error == 0`；"85 分"不能发板 |
| 信任门 | 采纳 | `pcbforge/review.py::merge`、`validate_payload`；`project.py::_gate_p0` 的 `rules_have_source` | 评审必须三角色独立、逐项 `pass` + 证据、脚本 error 时评审不能通过；规则必须有 `source`，没来源的经验值进不了默认规则 |
| PDF 换版检测 | 部分 | `pcbforge/cli.py::cmd_datasheet`（`sha256/bytes` 写 `datasheets/manifest.json`）、`pcbforge/rulebook.py::Rulebook.integrity` | 字节级换版能抓到：同一 URL 内容变了哈希就变；但**不解析 PDF 版本号/日期/页码**，版本判断仍要人看封面。`Rulebook.integrity` 只对手册章节做哈希，不管器件手册 |

## 4. PCB-Agent-Teams（多角色 Agent 编排）

| 机制 | 决定 | 本仓库落点 | 差异与边界 |
|---|---|---|---|
| phase × skill 路由 | 采纳 | `pcbforge/project.py::PHASES`、`PHASE_NAMES`、`GATE_INPUTS`；`pcbforge/cli.py::build_parser`；`pcbforge/review.py::REQUIRED` | 代码侧按阶段选命令、按角色选清单；角色提示词是另一条产物线（`prompts/`），但门控不依赖提示词写得好不好，只依赖 `checks/` 里的机检结果 |
| BOM 哨兵 | 采纳 | `pcbforge/netlist.py::parts_contract`、`load_parts_csv`；`project.py::_gate_p2`；`drc.py::_check_consistency`；`dfm.py::bom_rows` | P2 就拦「缺 mpn/footprint/value/datasheet」；P8 再查「选型封装 ≠ PCB 封装」（`footprint_mismatch`）与 BOM 聚合。哨兵不是一次性的，前后两道 |
| L2/L3 视觉验证 | 采纳 | L2：`pcbforge/render.py::render_views`、`check_png`；L3：`pcbforge/bridge.py::shot` + `check_png` | L2 是本地几何渲染（SVG/PNG，检查全黑/单色）；L3 是嘉立创EDA 实屏截图，必须桌面版 + Run API Gateway；两者都要求 `valid.ok`，不拿「文件存在」当证据 |

## 5. eda-agent（带 journal 的 EDA 自动化）

| 机制 | 决定 | 本仓库落点 | 差异与边界 |
|---|---|---|---|
| durable journal 可 resume | **部分** | `pcbforge/project.py::Project.journal`、`journal_read`；`cli.py::cmd_journal` | journal 是 append-only JSONL，事件含 `init/gate/review/freeze/phase/checkpoint`；但**没有自动 resume 状态机**：进程挂了要人看 `journal` 最后事件，再决定从哪个门重跑。`restore` 只恢复文件，不重放事件 |
| measured exit gate | 采纳 | `pcbforge/project.py::GateResult`、`Project.gate`、`_gate_p0.._gate_p9` | 门只看文件/计数/哈希，不看模型自述；结果写 `checks/gate-P*.json`，含每项 `evidence` 与输入 `inputs_sha256` |
| checkpoint | 采纳 | `Project.checkpoint`、`restore`；`cli.py::cmd_checkpoint` | 只备份核心输入（`project.json/spec.yaml/parts.csv/design.json/board.json/netlist.json/datasheets/manifest.json`），不含 `checks/reports/export`；整包发行用 `freeze`，两者别混 |

## 6. pcb-agent-workflow（发行清单与回读）

| 机制 | 决定 | 本仓库落点 | 差异与边界 |
|---|---|---|---|
| `SHA256-files` 发行清单 | 采纳 | `pcbforge/project.py::Project.freeze`、`verify_freeze`；`pcbforge/util.py::sha256_file` | `release/SHA256-files.json` 记录工程文件 + checks/reports/reviews/renders/export 的哈希、字节数、主机指纹、各门状态；`verify` 报 missing/changed。注意清单自身含 `generated` 时间戳，整清单哈希每次都变，校验看 `files` 条目 |
| 写完重开校验 | 采纳 | `pcbforge/emit_kicad.py::verify_export`、`emit_gerber.py::verify_gerber`、`emit_easyeda.py::verify_epcb`、`model.py::Board.load` | KiCad 回读比网络/封装/焊盘/线段/过孔/铺铜/板框点数；Gerber 回读每个文件的 flash/draw/region 与坐标包围盒；EasyEDA 回读逐行 JSON 结构与 LINE/VIA/COMPONENT 计数。不是「写成功」就算完 |

## 7. easyeda-agent（嘉立创EDA 自动化）

| 机制 | 决定 | 本仓库落点 | 差异与边界 |
|---|---|---|---|
| typed action | 采纳（最小集） | `pcbforge/bridge.py::OPS`、`render_op`、`apply_ops` | 目前只有 `add_track` / `add_via` 两个模板；参数按 `LAYER/NET/POINTS/...` 替换为 JSON。模板内先 `pick([...])` 找存在的 API，找不到就返回 `error`，不硬编码版本 |
| 写前守卫 | 采纳（部分） | `bridge.apply_ops(yes=False)`、`bridge.exec_js(yes=False)`、`bridge.probe` | 默认 dry-run 只打印 JS；`--yes` 才执行；执行前 `find_bridge()` 探端口。但没有静态 schema 校验参数，类型/单位错要到 EDA 侧才报 |
| 写后回读 | 部分 | `bridge.dump_pcb`、`bridge.shot` | dump 会拉 `pcb_PrimitiveLine/Via/Pad/Component/Pour/String` 的计数与样本；`shot` 存图后过 `check_png`。但 `apply_ops` 不会自动在每步后 dump，需要人再跑 `bridge dump` |
| `saved:true` 断言 | 不采纳（缺口） | 对照 `bridge.execute`、`apply_ops` | `execute` 只回传 response dict，`apply_ops` 只看 `r.ok`；没有断言 EasyEDA 返回的 `saved`。补法：写操作后 `dump_pcb` 对比计数，或检查返回 `saved === true` |
| 不暴露 `exec_js` | 不采纳（有意） | `bridge.exec_js`、`cli.py::cmd_bridge` 的 `exec --yes` | 保留逃生舱：未知 API 只能用 JS 探。默认 `yes=False` 只回显代码，必须显式 `--yes`；它不是主路径，typed ops 能覆盖的不得用 exec |

## 8. TigerBruce/lceda-operation-notes（嘉立创EDA 实操坑）

| 机制 | 决定 | 本仓库落点 | 差异与边界 |
|---|---|---|---|
| UUID 定位 | 部分 | 导出侧：`emit_kicad.py::_u`、`emit_easyeda.py::_u`（`uuid5` 稳定）；bridge 侧无 UUID 查找 | 写文件用稳定 uuid，便于重复导出；但 `bridge` 的操作走「当前文档 + 模块 API」，没有按 uuid 找对象。要精确定位得先 `dump_pcb` 拿 id 再比对 |
| 写入门 | 采纳 | `bridge.exec_js(yes=False)`、`apply_ops(yes=False)`；`Project.gate` 无 `--force`；`review.submit` 先校验 | 所有写操作默认不开火；门控越门只能人工改 `project.json` 并留痕。写文件类操作没有事务，靠 checkpoint 回滚 |
| HTTP 500 半成功 | 采纳 | `bridge.execute` 的 `HTTPError` 分支 | 明确返回「HTTP 500（可能已部分生效，先 dump 读回）」，不把 500 当纯失败；调用方必须 `dump_pcb` 对照计数后再决定重试/回滚 |
| 封装只读 | 采纳 | `emit_easyeda.py::write_easyeda`（封装文档自包含写进日志）、`bridge.OPS`（只有 line/via） | 不修改 EDA 库里的封装；导出时把 `FOOTPRINT` 文档与 `PCB` 文档写同一日志，EDA 不认就重新关联库。封装核对在 P5，不在 EDA 里改库 |
| 网表计数 | 采纳 | `netlist.py::Netlist.summary`；`emit_kicad.py::verify_export`；`drc.py::connectivity_report` | 导出后比 net/footprint/pad/segment/via/zone/outline 计数；DRC 再按网络算连通簇与未连焊盘，两个口径互相兜底 |
| 截图全黑 | 采纳 | `render.py::check_png`；`bridge.py::shot` | `check_png` 拒绝 <1 KB、<200×120、unique≤8、内容占比≤2%、mean≤5 的图；`shot` 返回 `valid`，全黑直接判失败，不拿「base64 非空」当截图成功 |

## 9. salitronic/eda-agent（DesignPlan 与 atomic-parts）

| 机制 | 决定 | 本仓库落点 | 差异与边界 |
|---|---|---|---|
| DesignPlan 中间层 | 部分 | `pcbforge/plan.py::spec_template`、`check_blocks`、`plan_markdown`；P4 的 `design.json`（`project.py::_gate_p4`） | 我们把「需求 → 分块 → 设计」拆成 `spec.yaml`（P0/P1）与 `design.json`（P4）两层，中间没有完整的 typed `DesignPlan`（块/接口/器件/网络的统一对象）。`check_blocks` 只校验结构，不生成原理图 |
| atomic-parts 契约 | 采纳 | `netlist.py::parts_contract`、`load_parts_csv`、`PARTS_COLUMNS`；`project.py::_gate_p2`；`review.py::EXTRA_ITEMS["project"]` 的 `bom_contract` | 四件套 `mpn + footprint + value + datasheet`；缺一即 error；datasheet 必须是 http(s)。P2 门控、P8 评审核对，双保险 |

## 10. 横向结论

1. **能机检的绝不交给 LLM**：DRC、门控、导出回读、哈希都在 Python 里；LLM 只出现在「评审给
   证据」这一层，且证据要落到 `reviews/*.json` 的字符串里。
2. **不追求功能对齐，追求判据对齐**：Freerouting 的 postroute、kicad-happy 的质量分、
   easyeda-agent 的 `saved` 断言都没照搬；替代它们的是「失败回滚 / error 计数 / dump 对照」
   这些能被复核的判据。
3. **每个「采纳」都要有失败路径**：A* 有 `max_iter`，rip-up 有 `ripup_tries`，门控有
   `blocked/fail/stale`，导出有 `verify_*`，桥接有 dry-run。没有失败路径的「智能」不进主流程。
4. **代码与文档不一致时，以代码为准并记缺口**：本文标「部分」的条目就是这种缺口清单，修的时候
   按「落点」列的函数改，不要另起一套。
