# FAQ：工程师会问的 26 个问题

> 答案都尽量落到代码：函数名 + 文件，能算的给数字。版本 `pcbforge 1.0.0`。
> 如果代码与本文不一致，以代码为准并提 issue——文档不替代码背锅。

## 1. 为什么每个导出都要「写回读」？

因为「文件写成功」和「内容正确」是两件事。导出器可能在没校验的地方丢对象：库没 attach 时
`definition()` 直接抛 KeyError（应在 P5 拦住）、铺铜没 fill 时 Gerber 只有外框、过孔层别
写错。三个导出器都
自带回读：`emit_kicad.verify_export` 比网络/封装/焊盘/线段/过孔/铺铜/板框点数；
`emit_gerber.verify_gerber` 统计每个文件的 `flashes/draws/regions` 与坐标包围盒，空图形或
空钻孔表直接报 `issues`；`emit_easyeda.verify_epcb` 逐行校验 `type||inner|` 结构并数
`DOCHEAD/LINE/VIA/COMPONENT`。回读是从磁盘重新解析，不是「再跑一遍导出」；
`Board.load(dump)` 的逐字段等价也是同一纪律（`model.py` 模块注释第 3 条）。

## 2. 为什么铺铜要自己填充，不让 EDA 打开时重算？

因为 Gerber 是**现在**要交付的，EDA 重算是**别人打开工程时**才发生。`pour.fill_zone` 用
`res=0.15 mm` 栅格化铺铜外框，扣掉异网铜的「间距+余量」，同网焊盘保留直连，再用边界跟踪
拼闭合轮廓、Douglas-Peucker 简化到 0.05 mm；`pour.pour_all` 负责 GND 铜皮、孤岛和缝合孔。
`emit_gerber.write_gerber` 输出的是 `z.filled`，不是只输出 `z.points` 外框。若不做填充，
别人拿到的 Gerber 里就没有铜，或者铜连到别的网络——这是事故，不是风格问题。

## 3. 为什么细间距要降宽？

0.5 mm 间距的 QFN，焊盘之间塞不下「网络类线宽 + 2×间距」。`Router.route_net` 第一次失败后
会做一次 neckdown：`_width_ov[net]=max(fab.min_track, width*0.6)`，
`_clr_ov[net]=fab.min_clearance`，`build()` 重建距离场再试；成功则把该网络记进
`neckdown_nets`，`Track.neckdown=True`。

DRC 对降宽段不直接判 error：`drc._check_copper` 里 `track_width_min` 在
`t.width >= fab.min_track` 时降为 **info**；`track_width_current` 在降宽段也降为 info。
这不是「偷偷违规」，是把「板厂能做但载流可能不够」的事实留给工程师确认：
`checks/route.json` 的 `neckdown_nets` 要逐个看，电流大的网络加宽/加层/铺铜。

## 4. 为什么过孔不能打在焊盘上？

三个原因：焊料会沿孔壁吸走（wicking）、SMT 贴片时锡膏量不可控、非 POFV 工艺孔内不进树脂会
藏助焊剂。`drc._check_copper` 的 `via_in_pad` 分两种：

- 过孔落在**异网** SMD 焊盘上 → error，直接短路；
- 过孔落在**同网** SMD 焊盘上 → warn，需要塞孔/盘中孔（POFV）工艺，成本与良率都变。

布线器本身也不让打：`Router.via_ok` 对同网所有焊盘做 `shape.distance(Disk)==0` 检查，命中
就返回 false。所以正常自动布线不会出现 via-in-pad；出现了就是手工编辑或导入的板。

## 5. 为什么 DRC 对「同封装 pad-pad」豁免？

`drc._clip_clear(a,b,c)`：如果两个焊盘 `a.ref == b.ref`，返回 `-1`，`_check_copper` 直接
`continue`。理由是封装内焊盘间距由器件手册/land pattern 决定，不该拿板厂最小间距去判器件
本身（0.4 mm 间距的 QFN 会被全判错）。

代价是：**同封装内不同网络的真实短路，DRC 间距检查抓不到**。兜底在别处：
`Netlist.validate()` 会查「同一引脚属于多个网络」；P5 封装核对要逐脚对网表；评审要看
`reviews/pcb.json` 的焊盘/钢网项。别把同封装豁免当成「随便画」。

## 6. 为什么单位用 mm、角度用度，坐标保留 4 位小数？

`model.py` 的板级模型只存 mm 和度，封装内部坐标才在 `FootprintDef` 里；板上每个焊盘都是绝对
坐标，避免旋转/镜像/翻面三套变换在检查器里重现。`round4()` 统一保留 4 位（0.1 μm），
`Board.to_dict` 写 JSON 前逐点 round4。

这样做的好处：布局、布线、DRC、Gerber、KiCad、EasyEDA 全用同一套数，不会出现「DRC 按 mil、
导出按 mm」的 0.0254 倍误差；`freeze` 的 SHA-256 也才有可复现的基础。角度用度是因为
KiCad/EasyEDA 的 API 和文件都用度，内部再转弧度只在 `geom.rotate` 里发生。

## 7. EasyEDA 导入 KiCad 要注意什么？

`emit_kicad` 输出 **KiCad 6 语法**（`(version 20211014)`，`fp_text`/`tstamp`，不是 7/8 的
`property`/`uuid`），因为嘉立创EDA 官方支持 KiCad v4.06+，且第三方解析器对 6 的兼容性更好。

注意事项：①只导 PCB 时把 `.kicad_pcb` 打成 zip 再导入（官方说法）；②过孔只写
`(layers "F.Cu" "B.Cu")`，本工具只做通孔，导入后不要改成盲埋孔；③铺铜同时写 `polygon`
外框与 `filled_polygon`，EDA 可能重算，导入后目视铜和网络；④网络用整数 code，封装用
`fp_text`，导入后先对网络数/封装数；⑤`.epcb` 是 beta，优先用 KiCad 文件。

## 8. 生成的文件到底在哪？

工程目录由 `Project.ensure()` 建：`req/`、`datasheets/`、`checks/`、`reports/`、`reviews/`、
`renders/`、`release/`、`checkpoints/`、`export/`、`journal/`。常用：

- 机器结果：`checks/drc.json`、`checks/dfm.json`、`checks/route.json`、`checks/place.json`、
  `checks/gate-P*.json`、`checks/export.json`；
- 人读报告：`reports/last.md`、`reports/last.html`、`reports/plan.md`、`reports/bom.md`、
  `reports/footprint-audit.md`；
- 评审：`reviews/pcb.json`、`reviews/manufacturing.json`、`reviews/project.json`、
  `reviews/merged.json`；
- 出图/渲染/发行：`export/<name>.kicad_pcb`、`export/gerber/`、`export/<name>.epcb`、
  `export/bom.csv`、`export/cpl.csv`、`renders/net-*.svg/png`、`release/SHA256-files.json`。

仓库里的 `build/t1/` 是一次手工试跑的样例（只有 board/gerber/render），`examples/demo-buck/`
是 `demo` 命令生成的工程样例。

## 9. 如何复现同一次结果？

代码侧固定了：网络顺序（`Router._all_nets` 排序）、布线顺序（`RuleSet.routing_order`）、
方向尝试顺序（`D8` 固定）、uuid（`uuid5`，`emit_kicad._u` / `emit_easyeda._u`）、坐标精度
（`round4`）。布局没有随机数：`PlaceOptions.seed` 字段存在但当前未参与计算，顺序由 ref 排序/
固定迭代决定。同一 `board.json` + 同一 `RuleSet` 两次 `route` 应得到同样的 tracks/vias。

校验侧：`freeze` 把每个文件的 SHA-256 写进 `release/SHA256-files.json`，
`verify` 重算对比。注意**时间戳字段**（`project.json.updated`、gate 的 `at`、reports 的
生成时间、manifest 的 `generated`）会让整文件哈希变；`board.json` 与导出几何本身不变。
要严格复现，比较 `board.json` 的 `tracks/vias/zones` 与 `export/gerber/*` 的哈希，不要拿
`project.json` 的哈希当基准。

## 10. 失败怎么回滚？

分三层：**单网络**由 `Router.route_net` 把本次新增的 `Track/Via` 放进 `added`，失败时从
`board.tracks/vias` 删除并 `build()` 重建；`_route_net_once` 里也有 `added_tracks/added_vias`
清理，rip-up 拆掉的异网走线会重新入队，不是永久删除。**整板**用
`python -m pcbforge checkpoint <proj> --label before-route` 备份核心输入，失败后
`checkpoint <proj> --restore <时间戳>`；它只恢复
`project.json/spec.yaml/parts.csv/design.json/board.json/netlist.json/datasheets/manifest.json`，
不含 `checks/` 和 `export/`。**门控**没有 `--force`；越门只能人工改 `project.json` 并在
`reports/` 留痕。注意 `route` 失败后 CLI 仍会 `p.save_board(b)`，部分走线会落盘——布大板前
先 checkpoint。

## 11. 为什么布局 HPWL 反而变差，G6 还能过？

`place.auto_place` 的 `hpwl_before` 是初摆后的值，`hpwl_after` 是合法化/去耦/方向/交换后的值；
合法化和去耦会为了「不重叠、电容贴电源脚」牺牲一点线长。`checks/place.json` 的
`delta_pct` 可能为正（示例 `examples/demo-buck` 是 339.89 → 350.345，+3.08%），但
`overlaps=0`。G6 的硬条件是 board 存在、器件分散、`overlaps==0`，**不看 HPWL**。

这是有意的：HPWL 是连续优化指标，重叠是硬约束；不能为了 HPWL 好看把两个器件叠在一起。
如果 HPWL 大幅变差（比如 >20%），要查聚类/板框/连接器锚点，而不是改门。

## 12. 为什么 DRC 0 error 仍然不能发板？

G8 的硬门只是 `counts.error==0` + 三评审 pass；DRC 证明不了：封装朝向、参考平面连续性、
测试点够不够、BOM 可配齐、阻抗/叠层是否真按板厂做、表面处理是否声明。DFM 的
`dfm_summary.ok` 也只判最小线宽和最小焊盘间距，不判阻焊桥/板边/孔环/钻孔种类；`_gate_p8`
甚至没有把 `dfm.ok` 当硬门。

所以 P8 是「脚本证据 + 三个人按清单判」。`review.EXTRA_ITEMS` 里那些脚本查不到的项
（`reference_plane`、`thermal`、`panel`、`surface` 等）就是给人判的；评审人不能只复述 DRC。

## 13. 为什么 2 层板别承诺 50 Ω 阻抗？

按 `Stackup.simple(2, 1.6)`，F.Cu 到 B.Cu 的介质是 1.53 mm；`stackup.microstrip_z0` 反算
50 Ω 需要约 **2.85 mm** 线宽（`solve_width(50,"microstrip",1.53)` ≈ 2.8528）。普通信号
放不下这么宽的线，而且 2 层没有完整参考平面，阻抗沿走线变化，板厂也不会给 2 层做阻抗控制
（`FabProfile.impedance=False`）。4 层 1.6 mm 的介质约 0.4867 mm，50 Ω 微带约 0.878 mm，
才进入可布范围；嘉立创阻抗控制也是 4 层起、±10%。

## 14. 电源线宽怎么定？1.5 A 为什么是 0.6 mm？

`RuleSet.width("GND")` 取三者最大：Power 类 `track_width=0.6`、IPC-2221 反算值、板厂下限。
1 oz 外层、ΔT=10 ℃、1.5 A 的反算值是 **0.526 mm**（`width_for_current_a(1.5)`），所以 0.6 mm
够；1 A 只要 0.300 mm。内层 k 从 0.048 降到 0.024，同样电流要更宽，`RuleSet.width` 目前用
外层系数，内层电源要走宽/多层并联。

过孔载流别只看钻孔：`stackup.via_current_a(0.3)` 按孔壁面积 `π·d·t` 算约 1.8 A，但手册
经验值 0.3 mm/25 μm 是 0.7–0.9 A。载流吃紧按经验值取小，或并孔/铺铜。

## 15. 为什么板厚只给 0.8–2.0，最大板只给 500×500？

这是**工程保守档**，不是嘉立创上限。嘉立创 FR4 支持 0.4–4.5 mm（常用 0.4/0.6/0.8/1.0/1.2/
1.6/2.0，2.5 mm 以上仅 12+ 层），2 层最大 670×600 mm；本仓库
`FabProfile.thickness_options` 只列 0.8–2.0，`max_board=(500,500)`。超出不会立刻做不了，
但会报 `board_thickness` warn / `board_size` error，逼你先确认板厂档位和拼板方案。

要放宽：改 `stackup.FAB_PROFILES["jlc-2l"]` 或在 `spec.targets` 选 `jlc-4l`，并在制造评审
写清依据；不要直接改 `board.json` 绕过 DRC。

## 16. V-CUT 旁边到底留 1.0 还是 2.5 mm？

设计按 **2.5 mm** 留。`rules.RULES["dfm_vcut_device"]` 的标题是「器件距 V-CUT 不足
2.5 mm」，但 `drc._check_dfm` 实际阈值是 `<1.0 mm`（代码里写死 1.0）。1.0 只是最低报警线，
不是设计标准；V-CUT 的铣刀/应力会影响 1.5–2 mm 内的器件，`dfm.panelize` 的 `vcut_note` 也写
「两侧 1.5–2 mm 不放器件」。这是已知不一致，发板前按 2.5 mm 人查。

## 17. 为什么 Mark 点要 2 个对角？什么时候要 3 个？

`dfm.panelize(mark=True)` 在拼板对角放 2 个 Φ1.0 mm 的 `fiducials`，坐标是
`(rail/2, ph-rail/2)` 与 `(pw-rail/2, rail/2)`。SMT 贴片机用 2 个对角点就能定平移+旋转+
缩放；3 个点可以做局部/全局校正，对 0.4/0.5 mm 间距、长板、拼板更稳。代码只生成 2 个，
精细间距板建议在制造评审里加第 3 个全局 Mark，并保证 Mark 周围 2 mm 无铜/无丝印。

## 18. 为什么评审必须三个人？

`review.REQUIRED = {"pcb":40, "manufacturing":35, "project":30}`，`review.merge` 要求三份
评审都存在、每项 `verdict=pass`、`evidence` 非空且 ≥6 字符、三个 `reviewer` 互不相同；同一人
签两份直接 fail。原因是三种视角会互相遮蔽：PCB 评审看信号/布局，制造评审看工艺/拼板，
项目评审看需求追溯/风险/发行；一个人签三份等于没评审。

DRC 有 error 时 `review.validate_payload` 也会拒绝通过——评审人不能否决脚本的 error。

## 19. 为什么不能 `--force` 越门？

`pcbforge/project.py` 的纪律：没有产出物 = blocked；每个 gate 记录输入 SHA-256；越门只能
人工改 `project.json` 并在 `reports/` 留痕，CLI 不提供 `--force`。这样任何人想跳过 G6/G7，
都得在版本库里留下一份 `project.json` 的 diff 和报告，事后能追。

`Project.is_stale(phase)` 会在输入变化时返回 true；发布前用
`python -m pcbforge gate <proj> all` 逐个看，不要只看最后一个门。

## 20. 为什么截图全黑也算失败？

`render.check_png` 不只看文件大小：<1 KB、<200×120、unique colors ≤8、内容占比 ≤2%、
`max(mean_rgb) ≤5`，任一命中就判 `ok=False`，错误信息是「图像近乎单色/全黑，不能作为核对证据」。
`bridge.shot` 拿到 EDA 截图后也过这个函数；屏幕休眠/窗口最小化时截图会全黑，base64 非空
不代表图有效。视觉核对要的是「能看见铜/丝印/板框」，不是「有个 PNG 文件」。

## 21. 为什么 EasyEDA 返回 ok 还要 dump？

`bridge.execute` 对 HTTP 500 的处理是：「可能已部分生效，先 dump 读回」——嘉立创EDA 的批量
属性读写可能 500 但部分成功。`bridge.dump_pcb` 会拉 Line/Via/Pad/Component/Pour/String 六类的
计数和样本，写 `easyeda-pcb-dump.json`；写操作后要对比计数，不能只看
`ok:true`。`apply_ops` 目前**不会**自动每步回读，这是已知缺口；重要写入后手动
`python -m pcbforge bridge <proj> dump`。

另外 `saved:true` 没有断言（`apply_ops` 只看 `r.ok`），这是和 easyeda-agent 的差异之一。

## 22. 为什么封装库是只读的？

`emit_easyeda.write_easyeda` 把 `FOOTPRINT` 文档和 `PCB` 文档写在同一个 V3 日志里，避免去改
EDA 库；`bridge.OPS` 也只有 `add_track`/`add_via`，没有「改封装」的 typed op。原因是封装是
跨工程资产，写错一个焊盘会影响所有用它的板；封装变更应该走 P5 的核对和库的版本管理，而不是
在某个工程的桥接脚本里改。

`Library.resolve` 找不到时会生成 `generic` 兜底并在 `Library.problems` 里记一条；这种封装
只能占位，P5 必须标红。

## 23. 为什么 Gerber 坐标用 4.6 定点？

`emit_gerber` 用 `%FSLAX46Y46*%` + `%MOMM*%`：4 位整数、6 位小数，单位 mm；坐标值 =
`round(mm × 1e6)`，不用浮点直接拼字符串。4.6 的 1 LSB = 0.000001 mm = 1 nm，够表达 0.1 μm
甚至 1 nm 的板级坐标，又不会像浮点那样出现 `0.30000000000000004`。极性上铺铜先 LPD 画外轮廓、LPC 画孔，之后必须
切回 LPD，否则后续焊盘/走线会被清掉；焊盘旋转非 0/90° 时不能用 flash（矩形光圈不会转），
改画 region。钻孔用 Excellon `METRIC` + 小数坐标 + `FMAT,2`。

## 24. 为什么盲埋孔和 BGA 扇出不自动做？

`route.py` 模块注释的边界写得很明确：只做通孔工艺，盲埋孔/盘中孔不自动打（会在报告里标注）；
不做阻抗驱动的任意角度布线；高密度 BGA 逃逸不做自动扇出（给提示，不假装会做）。原因是这些
需要板厂工艺档、叠层、阻抗/串扰协同，自动做错一次就是报废；当前用 DRC 报 `via_in_pad`、
`annular_ring`、`via_ratio`，把判断交给人。

## 25. 为什么钻孔种类多会加钱？

`dfm.drill_table` 按 `(孔径, 是否镀铜)` 聚合；`cost_estimate` 里钻孔种类 >4 时，
每多 1 种加 8 元（`drill_cost = (drill_types-4)*8`）。每换一种钻头要换刀/调机，打样价里
这种附加比铜面积更敏感。`drc._check_dfm` 在 >6 种时还会报 `dfm_drill_fraction`（info）。
设计时尽量合并孔径（比如 0.3/0.4 统一成 0.4），但别为了省钱把电源孔缩到载流不够。

## 26. 为什么 DRC 有「已豁免」清单，豁免多了会怎样？

`drc.run(..., waivers=...)` 支持按 `(rule, refs)` 豁免；被豁免的 finding 不进 `findings`，
但单独进 `waived`，`reports/last.md` 有「已豁免项」章节，`project.py` 的输入哈希也会覆盖
`spec.yaml` 的 waivers。这样「谁批的、为什么」可追。

`drc.py` 和 `report.py` 的注释都写「同一判据累计 3 次必须改设计」（手册第 17 章），但当前
代码**没有**实现累计计数/第三次升级 error；豁免次数要评审人自己盯。别把 waivers 当消音器：
每次豁免都要在评审证据里写理由，连续豁免同一规则第三次就改设计。
