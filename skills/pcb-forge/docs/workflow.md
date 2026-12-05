# PCB 自动绘制流程：P0 → P9（门控 G0 → G9）

> 适用版本：`pcbforge 1.0.0`（2026-12）。本文所有命令都在仓库根目录执行，`<proj>` 是工程目录（例如
> `examples/demo-buck`）。统一入口为 `python -m pcbforge <cmd> <proj>`，入口文件是
> `pcbforge/__main__.py`，子命令表在 `pcbforge/cli.py::build_parser`。
>
> 门控不是「脚本跑完就算过」：每个门把输入文件的 SHA-256 记进 `project.json`，输入一变该门即
> `stale`；没有 `--force`，越门只能人工改 `project.json` 并在 `reports/` 留痕
> （`pcbforge/project.py` 模块注释、`Project.gate` / `Project.is_stale`）。退出码约定：
> `0` 通过、`1` 有失败、`2` 参数/前置条件错、`3` 需要人工确认。

## 0. 总览

| 门 | 阶段 | 名称 | 主命令 | 硬门（G 判据摘要） | 失败回退 |
|---|---|---|---|---|---|
| G0 | P0 | 需求与设计规则 | `python -m pcbforge plan <proj>` | 8 节齐全、TBD≤3、每条规则有 source | P0 补 spec |
| G1 | P1 | 功能分块 | `python -m pcbforge plan <proj>` | 块字段/接口/供电/归属全闭合 | G0 |
| G2 | P2 | 器件选型 | `python -m pcbforge select <proj>` | parts.csv 四件套齐全 | G1 / P2 补料 |
| G3 | P3 | 数据手册 | `python -m pcbforge datasheet <proj> add ...` | 中高风险器件有手册证据 | G2 |
| G4 | P4 | 原理图 | `python -m pcbforge netlist <proj> --from ...` | design.json 有器件和网络 | G2 / G4 |
| G5 | P5 | 封装核对 | `python -m pcbforge gate <proj> P5` | 有封装核对报告且逐脚对上 | G2 / G4 |
| G6 | P6 | 布局 | `python -m pcbforge board <proj>` + `place` | 器件分散、courtyard 重叠 0 | G5 |
| G7 | P7 | 布线 | `python -m pcbforge route <proj>` | 所有网络布通、有走线 | G6 |
| G8 | P8 | DRC/DFM/评审 | `python -m pcbforge drc <proj>` 等 | DRC error=0、三评审 pass | G6 / G7 / G4 |
| G9 | P9 | 冻结出图 | `python -m pcbforge export <proj>` + `freeze` | 发行清单存在且校验通过 | G8 |

阶段表与门控输入表以代码为准：`pcbforge/project.py::PHASES`、`PHASE_NAMES`、`GATE_INPUTS`、
`_GATES`。门控 id 在代码里写作 `P0..P9`，本文标题同时标 `G0..G9`，两者一一对应；
命令参数用代码里的 `P0..P9`。

---

## G0 / P0 需求与设计规则

- **负责角色**：需求工程师（主笔）、硬件系统工程师、成本/采购代表、评审人。
- **输入**：产品需求、使用环境、接口清单、目标板厂与成本上限、已有的企业/项目规则。
- **动作**：
  1. 用 `plan.spec_template()` 生成骨架（`python -m pcbforge init <proj>` 默认写入模板），补齐
     `goal / functions / electrical / interfaces / mechanical / environment / cost / acceptance`
     八节；模板见 `pcbforge/plan.py::spec_template`。
  2. 把每条设计规则写成 `{id, rule, source}`。`source` 必须是可回链的章号或板厂能力页，
     不能写「经验」；门控只认非空，不认质量，质量由评审兜底。
  3. 定 `targets.layers / thickness_mm / fab / impedance` 与 `cost.qty`。`fab` 决定
     `RuleSet` 用哪一档 `FAB_PROFILES`（`pcbforge/stackup.py`）。
  4. 有意的豁免写 `waivers`，格式见 `pcbforge/drc.py::run` 的 `waivers` 形参；不要用
     改 `project.json` 的方式绕过门。
- **产出物**：`spec.yaml`、`reports/plan.md`、`checks/plan.json`、`checks/gate-P0.json`。
- **门控判据（可机检）**：
  ```bash
  python -m pcbforge plan <proj>
  python -m pcbforge gate <proj> P0
  ```
  `checks/gate-P0.json` 的 `checks` 必须全为 `true`：
  - `spec_sections`：上述 8 个键都存在且非空；
  - `tbd_limit`：`TBD` 字面量 ≤3 处（中文「待定」不计数，别玩文字游戏）；
  - `rules_have_source`：至少 1 条规则，且每条都是 dict 并带非空 `source`。
- **失败回退**：回到 P0 改 `spec.yaml`。`plan` 会同时跑 G0/G1，任一失败都会以非 0 退出；
  不要先往下走再补需求。

## G1 / P1 功能分块

- **负责角色**：系统架构师（主笔）、硬件/固件接口人。
- **输入**：G0 的 `spec.yaml`。
- **动作**：把系统拆成 3–8 个块，每块写 `purpose / inputs / outputs / key_parts / power`；
  写块间接口 `{from, from_net, to, to_net, signal_class}`；确保每个器件只属于一个块、每个块
  声明供电来源。检查器在 `pcbforge/plan.py::check_blocks`，规则常量是 `BLOCK_FIELDS`。
- **产出物**：`reports/plan.md`（人读的分块与接口表）、`checks/plan.json`（机读）、
  `checks/gate-P1.json`。
- **门控判据（可机检）**：
  ```bash
  python -m pcbforge plan <proj>
  python -m pcbforge gate <proj> P1
  ```
  `checks/plan.json` 的 `checks` 必须全为 `true`：
  - `blocks_present`：`functions` 非空；
  - `block_fields`：每块四件套齐全；
  - `block_ids_unique`：块 id 不重复；
  - `interface_closed`：每条接口的 `from`/`to` 都指向已存在块；
  - `power_domain`：每块有 `power`；
  - `parts_unique`：`key_parts` 不跨块重复。
- **失败回退**：回到 G0 改分块/接口；如果发现是需求没写清，回 P0，不要在 P1 猜。

## G2 / P2 器件选型

- **负责角色**：器件工程师（主笔）、采购/供应链、硬件评审人。
- **输入**：`spec.yaml` 的电气/机械/成本约束，候选器件手册与库存信息。
- **动作**：
  1. 写 `parts.csv`，列见 `pcbforge/netlist.py::PARTS_COLUMNS`：
     `ref,mpn,value,footprint,datasheet,qty,risk,alternates,note`。
  2. `risk` 用 `high/medium/low`（中文「高/中」也认）。中高风险器件会触发 G3 的手册证据要求。
  3. 封装名必须能被 `pcbforge/footprints.py::Library.resolve` 解析，或准备 `footprints/*.json`
     自定义库（`Library.load_dir`）。
- **产出物**：`parts.csv`、`checks/parts.json`、`reports/bom.md`、`checks/gate-P2.json`。
- **门控判据（可机检）**：
  ```bash
  python -m pcbforge select <proj>
  python -m pcbforge gate <proj> P2
  ```
  - `parts_present`：至少 1 行；
  - `atomic_parts`：`netlist.parts_contract` 无 error。四件套是
    `mpn + footprint + value + datasheet`；`datasheet` 还必须是 `http(s)://` 链接，否则是 warn。
  - 反例：`examples/demo-buck` 的 `TP1/TP2` 没填 datasheet，`select` 会明确报
    「缺字段：datasheet（atomic-parts 契约）」。测试点也要给链接，或改契约并说明理由。
- **失败回退**：回到 G1 调整块/器件归属，或在本阶段补料；封装解析不了就回 G1 换器件方案。

## G3 / P3 数据手册核查

- **负责角色**：器件/资料工程师（主笔）、硬件评审人。
- **输入**：G2 的 `parts.csv`（`risk` 为中高的器件优先）。
- **动作**：
  1. 用 CLI 登记/下载手册：
     ```bash
     python -m pcbforge datasheet <proj> add --part U1 --url https://example.com/ds.pdf
     python -m pcbforge datasheet <proj> list
     ```
     `cli.cmd_datasheet` 会把 PDF 存到 `datasheets/U1.pdf`，并在
     `datasheets/manifest.json` 写 `url/status/sha256/bytes`。
  2. 人读手册核对：引脚定义、封装尺寸、焊盘推荐、极限参数、上电时序。把结论写进
     `reports/` 或评审证据，不要只写「已下载」。
  3. 换版检测靠 `sha256`：同一 URL 内容变了哈希就变；当前不解析 PDF 版本号，版本判断仍需人看
     封面/修订记录。
- **产出物**：`datasheets/*.pdf`、`datasheets/manifest.json`、`checks/gate-P3.json`。
- **门控判据（可机检）**：
  ```bash
  python -m pcbforge gate <proj> P3
  ```
  `datasheets` 检查：所有 `risk` 为 high/medium 的器件，都必须在 `manifest.parts` 中存在，且
  `status` 为 `ok` 或 `parsed`。**已知不一致**：`cmd_datasheet` 落盘写的是
  `downloaded/added/needs_vision`，G3 只认 `ok/parsed`，所以下载成功后门仍会 fail；需要在
  manifest 里把已人工核对的条目标成 `ok`（或在后续版本统一状态枚举）。这是当前代码的真实
  行为，不要按「下载了就等于过了」写报告。
- **失败回退**：回 G2 换有手册的器件/替代料；手册拿不到就标 `needs_vision` 并让评审人给
  替代证据，不能空着进 P4。

## G4 / P4 原理图

- **负责角色**：原理图工程师（主笔）、器件工程师、评审人。
- **输入**：`parts.csv`、器件手册、接口定义；原理图源文件（EasyEDA Pro / KiCad）。
- **动作**：
  1. 在 EDA 中画原理图，按功能块组织；网络命名与 `spec.yaml` 的接口一致。
  2. 导出网表并归一化：
     ```bash
     python -m pcbforge netlist <proj> --from path/to/design.net
     ```
     `netlist.load_netlist` 支持 KiCad `.net`、嘉立创 `.enet`、`design.json`、CSV；统一成
     `Netlist` 后写 `netlist.json`，并用 `Netlist.validate()` 查单引脚网络、重复引脚、
     缺封装、位号不规范。
  3. 产出 `design.json`：至少含 `components` 与 `nets`（P4 门只看这两个非空）；真实项目应由
     原理图导出，而不是手搓。`demo.py::_make_design_evidence` 是示例用的最小证据。
- **产出物**：`netlist.json`、`checks/netlist.json`、`design.json`、`checks/gate-P4.json`。
- **门控判据（可机检）**：
  ```bash
  python -m pcbforge gate <proj> P4
  ```
  - `design_present`：`design.json` 存在；
  - `has_components`：`components` ≥1；
  - `has_nets`：`nets` ≥1。
  这是**结构门**，不证明原理图正确；电气正确性靠评审与后续 DRC 网表一致性检查
  （`drc._check_consistency`）。
- **失败回退**：缺设计文件回 P4 重导；缺封装/引脚对不上回 G2；网络名与接口不一致回 G1。

## G5 / P5 封装核对

- **负责角色**：封装/库工程师（主笔）、工艺工程师、评审人。
- **输入**：`parts.csv` 的封装名、`netlist.json` 的引脚映射、`pcbforge/footprints.py::Library`。
- **动作**：
  1. 逐个器件 `Library.resolve(fp)`，核对：焊盘号与网表引脚一一对应、焊盘尺寸/间距、
     courtyard、1 脚方向、极性、阻焊/钢网开窗。
  2. 生成 `reports/footprint-audit.md`，至少列「位号 | 封装 | 网表引脚 | 封装焊盘 | 缺失」。
     可参考 `demo.py::_make_footprint_audit` 的表结构；真实项目要附手册页码/图号。
  3. 对参数化/兜底封装（`Library.resolve` 生成 `generic`）单独标红：这类封装只能做占位，
     不能直接发板。
- **产出物**：`reports/footprint-audit.md`、`checks/gate-P5.json`；必要时
  `footprints/*.json` 自定义库。
- **门控判据（可机检）**：
  ```bash
  python -m pcbforge gate <proj> P5
  ```
  G5 当前只检查报告文件存在（`project._gate_p5`），**存在不等于正确**；评审人必须抽查
  报告里的「缺失=0」是否真为 0，并用 `netlist.pin_map()` 与 `FootprintDef.pads` 复核。
- **失败回退**：封装画错回 P2 换封装/改自定义库；引脚映射错回 P4 改网表；两者都别带进布局。

## G6 / P6 布局

- **负责角色**：布局工程师（主笔）、SI/EMC/热设计、工艺工程师。
- **输入**：`board.json` 的叠层/板框/器件、`parts.csv`、`netlist.json`、机械约束。
- **动作**：
  1. 建板：
     ```bash
     python -m pcbforge board <proj>
     ```
     `cli.cmd_board` 按 `spec.targets` 选叠层（`stackup.preset_stackup` 或
     `model.Stackup.simple`），按 `mechanical.size_mm` 建矩形板框；没给尺寸就用
     `place.suggest_board_size` 估。默认四角放 3.2 mm 安装孔，`board.rules` 写 fab 与阻抗表。
  2. 自动布局：
     ```bash
     python -m pcbforge place <proj> --margin 1.0 --gap 0.35 --iterations 240
     ```
     `place.auto_place` 的流程：连通性聚类 → treemap 分区 → 货架初摆 → 力导向 → 合法化 →
     方向/交换优化；连接器贴边、去耦电容贴电源脚。算法细节见 `pcbforge/place.py` 模块注释。
  3. 人工复核：连接器方向、晶振/复位/BOOT、热源、测试点、安装孔禁布区。自动布局只保证
     几何合法，不保证电气最优。
- **产出物**：`board.json`、`checks/place.json`、`checks/board-build.json`、
  `checks/gate-P6.json`。
- **门控判据（可机检）**：
  ```bash
  python -m pcbforge board <proj>
  python -m pcbforge place <proj>
  python -m pcbforge gate <proj> P6
  ```
  `checks/place.json` 的 `ok` 必须为 true 且 `overlaps=0`；G6 还检查 `board.json` 存在、
  器件数 >0、器件坐标不是全部相同。注意 `hpwl_after` 可能比 `hpwl_before` 略差
  （合法化/去耦优先），G6 不以 HPWL 作为通过条件。
- **失败回退**：重叠/放不下回 P5（封装 courtyard 太大）或 P6 改板框/间距；连接器位置错回
  P1 接口定义。不要用缩小 courtyard 的方式骗过重叠检查。

## G7 / P7 布线

- **负责角色**：布线工程师（主笔）、SI/EMC、工艺工程师。
- **输入**：`board.json`（已布局）、`RuleSet`（由 `spec.targets.fab/netclasses` 合成）、
  `spec` 的电流/阻抗目标。
- **动作**：
  1. 布线：
     ```bash
     python -m pcbforge route <proj> --res 0.1
     ```
     `route.route_board` → `Router.route_all`：按网络类优先级排序，A* 八方向搜索，失败时
     rip-up 挡路异网（最多 3 条、优先最宽、跳过电源），细间距降宽重试（`neckdown`），
     最后 `to_45` + 逐段复核。算法与边界见 `pcbforge/route.py` 模块注释。
  2. 铺铜/缝合孔：
     ```bash
     python -m pcbforge pour <proj> --spacing 4.0
     ```
     `pour.pour_all` 生成 GND 铜皮、删孤岛、按间距打缝合孔；铺铜必须在布线后做，否则新走线
     会把铜切开。
  3. 人工复核：电源路径/载流、差分对、时钟、晶振包地、过孔回流、板边间距。`route.json`
     的 `neckdown_nets` 要逐个确认载流是否够。
- **产出物**：`board.json`（含 tracks/vias/zones）、`checks/route.json`、
  `checks/pour.json`、`checks/gate-P7.json`。
- **门控判据（可机检）**：
  ```bash
  python -m pcbforge route <proj>
  python -m pcbforge gate <proj> P7
  ```
  - `route_report`：`checks/route.json` 存在；
  - `all_routed`：`route.ok=true`（`nets_failed` 为空）；
  - `has_tracks`：走线段数 >0。
  G7 **不检查间距/线宽**，这些在 G8 的 DRC；布通不等于可制造。
- **失败回退**：布不通回 P6 调布局/板框/层数；降宽后载流不够回 P7 加宽/加层/铺铜；电源
  网络优先手工布或加铜皮。`--no-ripup`/`--no-45` 只用于定位问题，不用于出板。

## G8 / P8 检查、DFM 与三评审

- **负责角色**：PCB 评审人、可制造性评审人、项目总体评审人（**三个不同的人**），脚本只提供
  证据，不代替评审。
- **输入**：`board.json`、`netlist.json`、`parts.csv`、`checks/route.json`、
  `checks/place.json`、规则目录 `pcbforge/rules.py::RULES`。
- **动作**：
  1. DRC + DFM + 报告：
     ```bash
     python -m pcbforge drc <proj>
     ```
     `drc.run` 跑板级/布局/铜几何/差分等长/铜面/一致性/DFM 七组检查（75 条规则：41 error、
     29 warn、5 info）；同时 `dfm.dfm_summary`、`dfm.cost_estimate`、`dfm.panelize` 写
     `checks/dfm.json`，`report.write_reports` 写 `reports/last.md` 与 `last.html`。
  2. 渲染核对：
     ```bash
     python -m pcbforge render <proj>
     ```
     `render.render_views` 出 front/back/composite 的 SVG+PNG；`render.check_png` 会拒绝
     全黑/纯白/单色/过小的图（「文件非零 ≠ 截图有效」）。
  3. 三评审：
     ```bash
     python -m pcbforge review <proj> init --role all
     # 填 reviews/pcb.json、reviews/manufacturing.json、reviews/project.json 的逐项证据
     python -m pcbforge review <proj> submit --role pcb --file reviews/pcb.json
     python -m pcbforge review <proj> merge
     ```
     必答项下限见 `review.REQUIRED`（PCB 40、制造 35、项目 30）；每项必须
     `verdict=pass` 且 `evidence` 非空且 ≥6 字符；三角色评审人必须不同
     （`review.validate_payload` / `review.merge`）。
- **产出物**：`checks/drc.json`、`checks/dfm.json`、`checks/render.json`、
  `reports/last.md/html`、`renders/net-*.svg/png`、`reviews/{pcb,manufacturing,project}.json`、
  `reviews/merged.json`、`checks/gate-P8.json`。
- **门控判据（可机检）**：
  ```bash
  python -m pcbforge drc <proj>
  python -m pcbforge render <proj>
  python -m pcbforge review <proj> merge
  python -m pcbforge gate <proj> P8
  ```
  G8 的硬检查：`checks/drc.json` 存在且 `counts.error == 0`；三份评审都存在且
  `verdict == "pass"`。`checks/dfm.json` 只作为门控输入哈希和报告内容，`_gate_p8` 当前
  **没有**把 `dfm.ok` 作为硬门；DFM 的 error/warn 要在评审里逐条消化。DRC 有 error 时
  `review.validate_payload` 也会拒绝任何评审通过。
- **失败回退**：几何/间距错回 P7（或 P6 调布局）；网表不一致回 P4；封装/焊盘错回 P5；
  DFM 超能力回 P2/P6；评审证据不足回评审人补证，不能改 DRC 结果或代签。豁免必须走
  `spec.waivers` 并进 `reports/last.md` 的「已豁免」清单。

## G9 / P9 冻结出图

- **负责角色**：发布/质量工程师（主笔）、项目负责人、制造评审人。
- **输入**：G8 通过的 `board.json`、`checks/`、`reviews/`、`renders/`。
- **动作**：
  1. 导出并回读：
     ```bash
     python -m pcbforge export <proj> --what kicad,gerber,easyeda,bom
     ```
     `cli.cmd_export` 写 `export/<name>.kicad_pcb`（`emit_kicad.write_kicad` +
     `verify_export`）、`export/gerber/`（`emit_gerber.write_gerber` + `verify_gerber`）、
     `export/<name>.epcb`（`emit_easyeda.write_easyeda` + `verify_epcb`，beta）、
     `export/bom.csv` 与 `cpl.csv`（`dfm.bom_csv` / `dfm.cpl_csv`）。
  2. 冻结：
     ```bash
     python -m pcbforge freeze <proj>
     python -m pcbforge verify <proj>
     ```
     `Project.freeze` 把工程文件、checks、reports、reviews、renders、export 的 SHA-256 写进
     `release/SHA256-files.json`（含主机指纹与各门状态）；`verify_freeze` 检查缺失/变更。
  3. 人工确认：Gerber 层别/命名、钻孔表、板厚/表面处理/阻抗说明、BOM 可配齐、贴片坐标。
- **产出物**：`release/SHA256-files.json`、`export/` 全套、`checks/export.json`、
  `checks/gate-P9.json`。
- **门控判据（可机检）**：
  ```bash
  python -m pcbforge freeze <proj>
  python -m pcbforge verify <proj>
  python -m pcbforge gate <proj> P9
  ```
  - `release_manifest`：清单存在；
  - `release_intact`：`verify_freeze` 的 `missing` 与 `changed` 都为空。
  导出自身的 `ok` 来自三个 `verify_*`（数量/坐标/图形/结构），任一不匹配 `export` 以非 0
  退出；不要用「文件生成了」代替回读结果。
- **失败回退**：`verify_export` 数量不符回对应的导出器/模型（先查 `Board` 是否有该对象）；
  Gerber 空层/坐标错回 `emit_gerber`；`verify_freeze` 报 changed 先 `checkpoint --restore` 到
  冻结前，再重导出/重冻结；**不要手改 `release/SHA256-files.json`**。

---

## 贯穿纪律

1. **门控 fail-closed**：`GateResult.ok` 只由检查项决定；`blocked/fail` 不写「差不多」。
   G0–G9 的实现都在 `pcbforge/project.py::_gate_p0.._gate_p9`，门控结果落
   `checks/gate-P*.json` 并进 `journal`。
2. **输入哈希与 stale**：`Project.input_hashes` 对 `GATE_INPUTS` 里的文件算 SHA-256；
   `Project.is_stale(phase)` 发现输入变化即返回 true。门不会自动级联标记「之后全 stale」，
   发布前用 `python -m pcbforge gate <proj> all` 逐个看。
3. **journal 与 checkpoint**：所有阶段切换、门控、评审、冻结都写
   `journal/journal.jsonl`（append-only）；`Project.checkpoint(label)` 复制
   `project.json/spec.yaml/parts.csv/design.json/board.json/netlist.json/datasheets/manifest.json`
   到 `checkpoints/<时间戳>/`，`checkpoint --restore <ts>` 恢复。`journal` 不是备份，别拿它
   代替 checkpoint。
4. **评审独立性**：`review.merge` 要求三角色评审人互不相同；同一人签两份直接失败。demo
   生成的评审明确标注「demo 证据，不代表真实评审」，不能当正式签字用。
5. **确定性**：网络顺序、起点、方向尝试顺序排序固定（`Router._all_nets`、
   `RuleSet.routing_order`）；布局按 ref 排序/固定迭代（`PlaceOptions.seed` 当前未参与计算，
   别把它当随机种子）；KiCad/EasyEDA 的 uuid 用 `uuid5`（`emit_kicad._u`、`emit_easyeda._u`）；
   板级 JSON 坐标保留 4 位小数（`model.round4`）。时间戳字段（`project.json.updated`、
   `reports` 生成时间）会让整文件哈希变化，但 `board.json` 与导出内容可复现。
6. **端到端自检**：`python -m pcbforge demo examples/demo-buck` 会从空目录生成
   spec/parts/netlist，跑到 P9 并 freeze；它用 demo 证据过 P4/P5，只用于验证链路和门控，
   不能代替真实项目评审。
