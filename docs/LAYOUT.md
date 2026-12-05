# 布局规则与 P6 门控（1.4.1）

本文对应 `pcb_place` 与 `pcb_gate P6`。目标不是「看起来摆了」，而是**每一颗器件都能被机器核对**：
在板内、不重叠、接口朝外、电感投影区禁布、板太密时明确失败而不是硬塞。

## 1. 布局顺序

1. **功能块**：工程根目录有 `blockmap.json` 时按 `pwr / usbc / mcu / emi / mot / fan / io` 分区；
   没有则按网络连通性聚类。
2. **模块座**：`PIN-2X40` 这类 2×N 核心板座先落位。它是板内模块座，**不参与接口贴边**；
   否则 50.8 mm 的长条会被错误地推到底边，随后与 Type-C/电感 keepout 相撞。
3. **接口**：`J/USB/CON/BAT/P` 连接器按类型分配板边（Type-C 优先长边，电机/编码器/舵机/IMU/TOF
   各自占边），目标边距 1.0 mm，最大 3.0 mm；放不下会明确报 `connector_edge_unmet`。
4. **电感**：`L1` 等电感先落位，再按投影区生成 keepout zone；其他器件避让，最后再按最终坐标
   刷新一次 keepout。
5. **其余器件**：块内 BFS + 货架，再做力导向/方向/交换，最后统一合法化。

## 2. 板内与接口判据

- `outside`：courtyard 四角必须在 **真实板框** 内；margin 只是布局留白，不再把 0.705 mm 误判成板外。
- `unplaced`：只统计最终真的板外/重叠的器件；legalize 过程中的临时失败不直接算未放置。
- `connector_edges`：每个连接器的边、距离、`ok`；`module_socket` 的 `ok=true` 且不要求贴边。
- `overlaps`：courtyard 两两检查，0 才通过。
- `keepout_conflicts`：器件与电感 keepout 相交只记 warning（J2 这类模块座可以邻接），
  真正禁的是**走线**，由 DRC/route 管。
- `density`：courtyard 面积 / 可用板面积；默认超过 85% 直接 `board_too_dense`，
  70%–85% 提示换 0402/加大板框/四层。

## 3. 重新布局会清掉旧铜

`pcb_place` 默认清空 `tracks`/`vias` 和铺铜填充，并写 journal `place-cleared-routing`。
不清就会出现「器件已挪走、铜还停在原地」的鬼铜；这不是可选优化，是布局正确性的一部分。
需要保留旧铜请先 `pcb_export`/checkpoint，不要直接重排。

## 4. 确定性重试

密板上布局对初始位置/参数敏感。`pcb_place` 用同一份输入最多跑 3 个确定性变体
（用户参数 → 0.8/0.15 → 0.6/0.25），取第一个严格通过的结果；全部失败则**恢复原板**并返回
`layout_failed`，绝不把「2 重叠/3 个未放置」写盘。

## 5. P6 检查项

`pcb_gate P6` 读 `checks/place.json`，至少包含：

| id | 判据 |
|---|---|
| `board_present` / `footprints` / `placed` | 板与器件存在且不是全部同一点 |
| `place_ok` | 布局报告 `ok=true` |
| `no_overlap` | `overlaps=0` |
| `all_inside` | `outside=[]` |
| `unplaced` | `unplaced=[]` |
| `connector_edge` | 所有非模块座连接器 `ok=true` |
| `inductor_keepout` | `inductor_missing_keepout=[]` |

## 6. 失败排查

- `board_too_dense`：先看 `density.ratio`；>85% 只能加大板框/换小封装/四层，不要继续硬布。
- `connector_edge_unmet`：板边总长不够或安装孔占位；改侧插/缩小间距/换边。
- `outside`：检查 `locked` 器件和封装 courtyard 是否比板框大。
- 渲染有鬼铜：确认 `place` 报告 `cleared_routing>0`，不要用旧 `board.json` 直接覆盖。
