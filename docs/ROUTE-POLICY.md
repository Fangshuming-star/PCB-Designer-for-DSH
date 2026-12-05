# 布线策略引擎（route.policy）

> v1.4.0 起，布线不再是「写死一个顺序 + 几个开关」，而是 `board.json` 里一份可校验、
> 可复现、可被面板编辑的 JSON。引擎、CLI、面板读的是同一份数据，不存在两套口径。

## 1. 数据结构

```json
{
  "route": {
    "policy": {
      "schema": "pcbforge/route-policy/1",
      "methods": ["astar", "ripup", "neckdown", "via_min"],
      "weights": {
        "via": 4.0, "length": 3.0, "layer": 2.0,
        "congestion": 2.0, "cross_talk": 1.0, "thermal": 1.0
      },
      "order": {
        "place": ["power", "high_speed", "analog", "digital", "io"],
        "nets": ["diffpair", "clock", "power", "high_current", "analog", "gpio"]
      },
      "limits": { "via_cost": 9.0, "time_budget_s": 0.0, "max_vias_per_net": 0 },
      "diffpair": { "gap_mm": 0.0, "length_tolerance_mm": 1.0 }
    }
  }
}
```

校验规则（`policy.normalize`）：

- `methods` 只保留已知项并去重；空集合回退到 `["astar"]`；
- `weights` 缺失键用默认值，数值夹到 `0–10`；
- `order.place` / `order.nets` 必须是规范列表的一个排列：去重、丢弃未知项、把缺失类别补到末尾；
- 未知键直接丢弃，**不会**把脏数据带进布线器。

## 2. 方法（可多选组合）

| 方法 | 作用 | 关掉之后 |
|---|---|---|
| `astar` | 距离场 + 八方向 A* 波前 | 退回直线/L 折线快速布线，只适合简单板 |
| `ripup` | 失败时拆挡路异网、被拆网络重排队 | 失败就算失败，不拆线 |
| `neckdown` | 失败后降线宽重试（间距仍按网络类） | 不做细间距降宽 |
| `diffpair` | 成对网络相邻排队（`X_P`/`X_N`、`X+`/`X-`），配对存在才算 | 按普通网络排队 |
| `length_first` | 同车道内长线提前，长度项加权 ×1.5 | 按类内 priority 排 |
| `via_min` | 提高换层代价，过孔项加权 ×1.0 | 用过孔代价 9 格 |

`diffpair` 的配对识别要求 **两半都在板上**：只有 `BZ_N` 而没有 `BZ_P` 时不会被误判为差分对
（真实工程里的蜂鸣器负端就踩过这个坑）。

## 3. 六轴权重

| 轴 | 特征（归一化 0–1） | 来源 |
|---|---|---|
| `via` | 最少过孔：同层可达=0，必须换层=1 | 焊盘层集合 |
| `length` | 预估长度 HPWL / 板对角线 | 同网焊盘包围盒 |
| `layer` | 跨层数 / 总层数 | 焊盘层集合 |
| `congestion` | 焊盘所在 5 mm 网格的拥挤度 | 全板焊盘密度 |
| `cross_talk` | 4 mm 内高速/时钟网络焊盘密度 | 网络名 + 网络类 |
| `thermal` | 6 mm 内功率/磁性/开关器件密度 | 器件位号 + 外框面积 |

权重同时用于两处：

1. **网络排队分数**（见下节）；
2. **布线代价**：`via` 放大换层代价，`layer` 增加额外层代价，`length` 轻微放大步长代价。

拥挤/串扰/热目前主要作用于排队顺序（先布谁），不改变单条 A* 的几何最短性——这是有意的：
把尚未验证的几何启发式塞进 A* 会降低布通率，而排队顺序是成熟布线器验证过的杠杆。

## 4. 优先级公式与排序

```
priority = class_base
         + w.length     * feature.length
         + w.via        * feature.via
         + w.layer      * feature.layer
         + w.congestion * feature.congestion
         + w.cross_talk * feature.cross_talk
         + w.thermal    * feature.thermal
```

- `class_base = 网络类 priority / 100`（电源 0.10、差分 0.15、高速 0.20、Default 0.50）；
- 排序键：`(类别车道, priority, -预估长度, 网络名)`；
- 类别车道由 `order.nets` 决定：默认 `diffpair → clock → power → high_current → analog → gpio`；
- `length_first` 额外把长度项 ×1.5；`via_min` 额外把过孔项 ×1.0；`diffpair` 方法开启时
  差分对优先级 `-0.5`（更早布）。

完整队列写进 `checks/policy.json` 的 `queue`：每个网络都带 `features`、`terms`、`priority`、
`rank`，面板直接画条形图，报告可以直接引用。

## 5. CLI

```bash
# 看当前策略 + 前 12 条队列
python -m pcbforge policy <工程> get

# 写策略（JSON 文件或内联）
python -m pcbforge policy <工程> set --file policy.json
python -m pcbforge policy <工程> set --json '{"methods":["astar","via_min"]}'

# 解释当前策略的完整队列
python -m pcbforge policy <工程> score

# 本次布线临时覆盖策略（不写盘）；加 --save-policy 才写回
python -m pcbforge route <工程> --policy policy.json
python -m pcbforge route <工程> --policy policy.json --save-policy

# 分段 / 可中断 / 可续跑
python -m pcbforge route <工程> --time-budget 240
python -m pcbforge route <工程> --resume
python -m pcbforge route <工程> --cancel-file <工程>/.pcbforge/route.cancel
```

`--res` 缺省时按板面积和网络数自动选：小板 0.1、中板 0.15、大板 0.2、超大板 0.25 mm。
122×80 mm / 85 网络的真实工程选 0.2 mm；单网络 A* 上限按「起终点跨度 × 400」自适应，
下限 60k、上限 300k（跨半块板的长线不会被 60k 误判 no_path）。

## 6. 分段 / 进度 / 取消

- 进度文件：`checks/route-progress.json`
  ```json
  {
    "phase": "routing", "running": true, "net": "VBAT",
    "done": 23, "total": 85, "percent": 27.1,
    "remaining": ["..."], "elapsed_s": 68.2, "eta_s": 180.0,
    "stop_reason": null, "partial": false, "resumable": false,
    "grid": {"nx": 624, "ny": 414, "res": 0.2}
  }
  ```
- 每个网络边界更新一次；A* 内部每 2048 次迭代检查一次时间预算/取消哨兵；
- 到点或取消：保存 `board.json` + `checks/route.json`（`partial: true, resumable: true`），
  下次 `--resume` 从 `remaining` 继续；
- 插件 `pcb_route` 工具默认按 240 s 一段自动续跑最多 3 段，总耗时仍在 900 s 工具超时内；
- 面板「取消布线」写 `<工程>/.pcbforge/route.cancel`，引擎在下一个检查点停下并保留现场。

## 7. 面板

「布线策略」页：

- 6 个方法勾选框（带一句说明）；
- 6 条 0–10 滑条，雷达图随滑条即时变化；
- 网络顺序 / 器件摆放顺序两个拖拽列表（也提供 ↑↓ 按钮）；
- 「保存策略」POST 到 `/api/pcb-forge/policy`，写回 `board.json.route.policy`，下一次
  `pcb_route` 生效；失败的校验会原样返回原因，不写盘。

「总览」页顶部显示布线进度条、当前网络、已用时间、ETA，运行中可取消，暂停后可直接续跑。

## 8. 摆放顺序

`order.place` 默认 `power → high_speed → analog → digital → io`。布局器在货架摆放时按这个
顺序排；连接器例外——结构件必须先贴边（手册第 16 章），否则后放的小器件会把贴边位置挤掉。
`checks/place.json` 的 `placement_order` / `placement_categories` 记录实际顺序，便于复核。
