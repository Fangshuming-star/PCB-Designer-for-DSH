# 嘉立创EDA 接入（EasyEDA Pro / Run API Gateway）

本文写清 **pcb-forge 怎么连上嘉立创EDA专业版、怎么只读看工程、怎么真正把原理图落进 EDA**，
以及当前安装版本（**EDA V3.2.186，全离线模式**）实测到的边界。所有结论都来自本机实测，
不确定的 API 在文末单列，不写成“应该可以”。

> 一句话：`pcb_gateway` 会**自己找并拉起 bridge**；`pcb_eda` 负责只读工程、
> 生成落图计划、在新工程里放器件/网络短线、导入 KiCad、截图。写入默认 dry-run。

---

## 1. 前置条件

| 条件 | 说明 |
|---|---|
| 桌面版嘉立创EDA专业版 | **浏览器版、手机版不支持 Run API**。当前实测版本 V3.2.186（全离线）。 |
| Run API Gateway 扩展 | `run-api-gateway.eext`，装好后要勾选**允许外部交互**；EDA 窗口保持打开。下载：<https://jlc-ext.com/item/oshwhub/run-api-gateway> |
| Node.js 18+ | `node --version`。也可用 `PCB_FORGE_NODE` 指定解释器。 |
| `bridge-server.mjs` | 依赖同目录 `node_modules/ws`。查找顺序见下。 |
| Python 3.10+ | 引擎本身；`pcb-forge` 插件会自动找解释器（`PCB_FORGE_PYTHON` 优先）。 |

`bridge-server.mjs` 查找顺序（`python -m pcbforge bridge ensure` 实际执行）：

1. 环境变量 `PCB_FORGE_BRIDGE_SERVER` / `EASYEDA_BRIDGE_SERVER`（文件或目录）；
2. `<仓库>/scripts/bridge-server.mjs`；
3. `<仓库>/easyeda-api-skill/scripts/bridge-server.mjs`；
4. `<DSH_HOME>/.pcbforge/bridge-server.mjs`；
5. 从当前目录、仓库、仓库父目录、DSH_HOME、用户目录、Desktop、Documents
   **有界遍历**（深度 ≤8、目录数 ≤6000、时间 ≤3 s，跳过 `node_modules/.git/__pycache__` 等）；
6. 常见资源包路径（如
   `...\PCB-AI-资源包-v2-完整高压缩\资料\02-嘉立创EDA专业版-AI生态\原始资料\easyeda-api-skill\scripts\bridge-server.mjs`）
   就在第 5 步被找到。

---

## 2. 自动启动 bridge

```powershell
python -m pcbforge bridge ensure
```

行为：

1. 先扫 `127.0.0.1:49620–49629` 的 `/health`，只认 `service == "easyeda-bridge"`；
2. 找不到就 `node bridge-server.mjs` **后台启动**（`DETACHED_PROCESS`，不阻塞父进程），
   日志写 `<工程>/.pcbforge/bridge.log` → 否则 `$DSH_HOME/.pcbforge/bridge.log` → 临时目录；
3. 最多等 15 s（`--wait` 可调）读 `/health`；
4. 返回真实状态，例如：

```json
{
  "ok": true,
  "ready": true,
  "bridge": {
    "port": 49620,
    "status": "ok",
    "edaConnected": true,
    "edaWindowCount": 1,
    "activeWindowId": "beafcdf9-..."
  },
  "started": false,
  "next": []
}
```

`pcb_gateway` 工具现在就是调 `bridge ensure`（源码里不再有已不存在的 `gateway` 子命令），
并可选 `launch_eda=true`：按 `PCB_FORGE_EDA_EXE`、`%LOCALAPPDATA%`、`%ProgramFiles%`、
开始菜单快捷方式找 EasyEDA Pro 启动；**找不到就返回 next，不假装成功**。

旧入口仍可用：

```powershell
python -m pcbforge bridge health      # 只查，不启动
python -m pcbforge bridge windows     # GET /eda-windows
python -m pcbforge bridge select --window <id>
python -m pcbforge bridge probe       # 反射 EDA 模块（只读）
```

---

## 3. `pcb_eda` 命令 / 工具

工具参数：`project`、`action`、`yes`、`file`、`name`、`type`、`stub`、`max_components`、`launch_eda`。
CLI 动作在前、工程在后：

```powershell
python -m pcbforge eda status    <proj>          # bridge/EDA/能力矩阵 + 当前工程
python -m pcbforge eda ensure    <proj>          # 确保 bridge/EDA，返回能力矩阵
python -m pcbforge eda project   <proj>          # 只读：工程/Board/Schematic/PCB/Page/当前文档
python -m pcbforge eda schematic <proj>          # 默认 dry-run：器件/网络/坐标计划 + 库搜索结果
python -m pcbforge eda schematic <proj> --yes    # 真正写入新 EDA 工程
python -m pcbforge eda import    <proj> --file x.zip        # 默认 dry-run
python -m pcbforge eda import    <proj> --file x.zip --yes  # 导入为“新工程”
python -m pcbforge eda shot      <proj>          # 截当前渲染区 → renders/eda-*.png
```

### 3.1 `status` / `ensure`

`status` 会顺带把 bridge 拉起来（不启动 EDA，除非 `--launch-eda`），返回：

- `bridge`：`{port, status, edaConnected, edaWindowCount, activeWindowId}`；
- `capabilities`：`canvas_api / source_api / save / netlist / drc / import / project_create ...`；
- `unsupported`：当前版本真实缺失的 API（见 §6）；
- `project`：只读工程快照（有工程打开时）。

### 3.2 `project`（只读）

返回 `project.{uuid,friendlyName,name,teamUuid}`、`boards[]`、`schematics[]`、`pages[]`、
`pcbs[]`、`currentDocument.{documentType,type,uuid,tabId}` 与计数。
**不打开、不保存、不改任何文档**。

### 3.3 `schematic`（写入有边界）

计划来源：`design.json`（优先）→ `parts.csv` → `netlist.json`（网络合并）。
坐标单位 **0.01 inch（10 mil）**，所有坐标是 10 的倍数；每页 20 个器件，超出自动分页。

dry-run（默认）会：

- 用 `lib_Device.search(mpn)` **只读**搜库，逐个校验 `name / manufacturerId /
  otherProperty["Manufacturer Part"] / supplierId`，**不做近似件替换**；
- 找到的列 `devices.found`（含 device uuid、libraryUuid、symbolUuid、footprintUuid），
  找不到的列 `devices.missing`（含前 3 个候选名），计划写 `checks/eda-plan.json`。

`--yes` 才会：

1. 新建 EDA 工程 `PCBForge-<工程名>-<时间戳>`（见 §4 的离线兜底）；
2. 打开新工程的原理图图页（`openDocument` + 轮询 `getCurrentDocumentInfo` 确认
   `documentType == 1 (SCHEMATIC_PAGE)`）；
3. 按 4 个器件/批 `lib_Device.search` + `sch_PrimitiveComponent.create`
   （显式 `{libraryUuid, uuid}`），用 `sch_PrimitiveComponent.modify` 写
   `designator` 与 `otherProperty.{MPN,Value,Footprint}`；
4. 用 `getAllPinsByPrimitiveId` 读**引脚真实坐标**，对每个网络引脚加一段
   `stub` 个原理图单位（默认 1 = 10 mil）的短线：
   `sch_PrimitiveWire.create([x, y, x±1, y], net)`；方向按器件锚点朝外，避免压住符号；
5. 每页 `sch_Document.save()`；最后用
   `sch_ManufactureData.getNetlistFile(...)` 读网表、`sch_Drc.check(true,false,true)` 取 DRC；
6. 写 `checks/eda-schematic.json`（计划、已放器件、失败器件、缺失引脚、线段数、网表、DRC、恢复现场）。

**边界**：

- 只写**新建工程**，不往当前用户工程里放任何图元；新建工程会切换 EDA 前台工程，
  结束后会 `openProject(原工程 uuid)` 恢复焦点（原工程不保存）；
- 找不到的器件不会拿近似型号顶替，进 `missing_devices`；
- 引脚号在器件里不存在时进 `missing_pins`（附该器件可用引脚号），不编造坐标；
- 器件多时按 4 个/批，避免 bridge `/execute` 30 s 固定超时；批次超时后按位号/锚点
  **对账**（`getAllPrimitiveId` + `get`）认领已落器件，不重放、不重复放件；
- 网表里 `expected_missing` 不为空 = 有网络没带上，必须补线，不能当成功。

### 3.4 `import`

`sys_FileManager.importProjectByProjectFile(File, 'KiCad', ...)` 需要浏览器 `File`，
所以写入时把 zip 以 base64 传到 EDA 页面内构造 `File`，再以
`saveTo.operation = 'New Project'` 导入为新工程；返回工程 uuid、文档列表、截图。
默认 dry-run；非 zip 直接拒绝；导入超过 bridge 30 s 超时会**只读轮询工程列表**确认是否其实
已经建好（`completed_after_timeout`）。

### 3.5 `shot`

`dmt_EditorControl.getCurrentRenderedAreaImage(tabId)` → `renders/eda-*.png`，再用
`render.check_png` 检查尺寸/颜色/内容占比。**EDA 窗口被遮挡或最小化时，渲染区可能整张透明
（RGBA 全 0），此时返回 `ok:false` 并说明原因**，不会把空图当证据。

---

## 4. 全离线模式的坑：`createProject` 返回 undefined

实测（V3.2.186，全离线，工程在本地目录）：

```javascript
await eda.dmt_Project.createProject(name, name, team, undefined, 'probe', undefined, 'eprj3')
// -> undefined，且不抛异常；三种参数组合都一样，工程列表没有新增
await eda.dmt_Folder.createFolder(name, team)
// -> Error: [object Object]
```

因此 `schematic --yes` / `import --yes` 在 `createProject` 返回空时，会走 **EDA 自带的导入路径**
创建新工程：先生成一个最小 KiCad 工程 zip（`.kicad_pro/.kicad_sch/.kicad_pcb`），
再 `importProjectByProjectFile(file, 'KiCad', ..., {operation:'New Project'})`。
实测这条路径能建出新工程并给出一个原理图图页 + PCB，然后画布 API 正常工作。

返回里用 `eda_project.creation` 标明实际路径：

- `createProject`：在线/半离线，直接建工程；
- `import_minimal_kicad`：全离线兜底，导入最小 KiCad 工程。

如果两条都失败，返回 `needs_probe` + 原始 attempts，不写任何东西。

> 注意：离线导入出来的工程，文档 UUID 可能与之前导入的测试工程相同（实测两个测试工程
> 的 schematic/page uuid 一样）。EDA 用工程上下文寻址，因此不影响本工具；
> 但如果外部脚本只拿 uuid 跨工程访问，需要同时带 project uuid。

---

## 5. 只读 vs 写入

| 动作 | 是否写 EDA | 说明 |
|---|---|---|
| `bridge ensure/health/windows/select/probe` | 否 | 只 HTTP/WS 与反射 |
| `eda status/ensure/project` | 否 | 不 open/save 文档 |
| `eda shot` | 否 | 只读渲染区，写本地 PNG |
| `eda schematic`（默认） | 否 | 只搜库 + 写本地 `checks/eda-plan.json` |
| `eda schematic --yes` | **是** | 新建工程 + 放器件/短线 + save |
| `eda import`（默认） | 否 | 只校验 zip |
| `eda import --yes` | **是** | 导入并打开新工程 |

原则：**默认 dry-run；写入只进新工程；当前工程不落任何图元。**

---

## 6. 当前版本缺失 / 不确定的 API（实测）

| API | 状态 | 处理 |
|---|---|---|
| `sch_SourcePrimitiveComponent.add` | **不存在**（`typeof === "undefined"`；文档标注 ADD since EDA v4.1.83） | 落图改走 canvas API `sch_PrimitiveComponent.create`，必须打开图页 |
| `sch_SourcePrimitiveWire.add` | **不存在** | 同上，用 `sch_PrimitiveWire.create(line, net)`；实测 net 生效 |
| `sch_Document.waitForAllDocsConsistent` | **文档中查不到，模块上也没有** | 不调用；改为逐页 `save()` + 轮询文档状态 |
| `dmt_Project.waitForReady` | 不存在 | 固定等待 + 轮询 `getSchematicInfo` |
| `dmt_EditorControl.waitForDocumentReady` | 不存在 | `openDocument` 后轮询 `getCurrentDocumentInfo` 直到 uuid/类型匹配 |
| `LIB_Symbol.getGeometry` | 不存在 | 放置后用 `getAllPinsByPrimitiveId` 读引脚绝对坐标 |
| `dmt_Workspace.*` / `dmt_Team.*` | 文档写“仅在线模式”，但离线仍返回本地路径团队 | 只当只读信息用 |
| `sys_FileManager.importProjectByProjectFile` | 需要 `File` + `saveTo.teamUuid` | base64 页面内构造 File；团队用当前工程 `teamUuid`（离线是目录路径） |
| `sch_Document.renderRegion` | 文档标注 ADD since v4.1.83，当前未提供 | 不用；截图走 `getCurrentRenderedAreaImage` |
| `createProject` 离线 | 返回 undefined、不抛错 | 最小 KiCad 工程导入兜底（§4） |

**已验证可用的关键签名**（V3.2.186）：

```javascript
// 器件：搜索结果里取 libraryUuid + uuid，显式对象最稳
await eda.sch_PrimitiveComponent.create(
  { libraryUuid: dev.libraryUuid, uuid: dev.uuid },
  x, y, undefined, 0, false, true, true
);
await eda.sch_PrimitiveComponent.modify(id, {
  designator: 'U1', addIntoBom: true, addIntoPcb: true,
  otherProperty: { MPN: 'TPS54331DR', Value: '5V/3A' }
});
const pins = await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(id);
// 每脚：getState_PinNumber/Name/X/Y

// 短线带网络：实测线段的 net 会进网表 pinInfoMap.net
await eda.sch_PrimitiveWire.create([pinX, pinY, pinX + 1, pinY], 'VIN');

await eda.sch_Document.save();                       // true
await eda.sch_ManufactureData.getNetlistFile(name);  // File，await f.text() 得到 .enet JSON
await eda.sch_Drc.check(true, false, true);          // [{type,count}, ...] 分组树
```

实测证据（2026-12-06，测试工程 `PCBForge-EDA-Test-*`）：

- 3 个器件（TPS54331DR / RC0402JR-0710KL / CL21A106KAYNNNE）放置成功，位号改为 C1/R1/U1；
- 12 个网络引脚各加 1 单位（10 mil）短线，`sch_PrimitiveWire.create(..., net)` 返回 net 正确；
- `save()` 返回 true；网表 `expected_found` = VIN/SW/GND/FB/EN/BOOT/VOUT（7/7）；
- 同一网络跨器件合并成功（GND 同时出现在 C1.2 与 U1.3 的 `pinInfoMap.net`）；
- DRC 返回分组树（2 组 warn），截图在 EDA 前台时 `check_png` 通过（107 色，内容占比 4.9%）。

---

## 7. 失败诊断

| 现象 | 原因 | 处理 |
|---|---|---|
| `pcb_gateway` 返回 `bridge.status=down` | 没装 node / 找不到 `bridge-server.mjs` | 看返回的 `next` 与 `searched_roots`；设 `PCB_FORGE_BRIDGE_SERVER`；`bridge ensure` |
| bridge 在跑、`edaWindowCount=0` | EDA 没开 / 扩展没装 / 没勾“允许外部交互” | 打开桌面版 EDA，启用 `run-api-gateway.eext`，重开窗口 |
| `/execute` 返回 `EDA window ... not connected` | 扩展重连后窗口 id 变了 | `bridge windows` 看新 id；`bridge select --window` |
| `needs_probe: true` + `createProject_returned_undefined` | 全离线模式建工程被限制 | 用本工具的 import 兜底；或在 EDA 手动建空工程 |
| `sch_PrimitiveComponent.create` 返回 `undefined` | 目标页没打开/不是当前页；器件库查不到 | 看 `needs_probe` 与 `missing_devices`；确认 `openDocument` 后 `documentType===1` |
| `missing_pins` 非空 | 网表里的引脚号在符号里不存在 | 按 `available` 修正网表/封装映射，不猜坐标 |
| 网表 `expected_missing` 非空 | 短线没带上网络或器件未放 | 看 `wires.failed` / `missing_devices`，补线或换器件 |
| 截图 `valid.ok=false`、图像全透明 | EDA 被遮挡/最小化（渲染区未绘制） | 把 EDA 窗口置前再 `eda shot`；不要用空图当证据 |
| `/execute` `timed out after 30000ms` | 单批操作过多 | 工具已按 4 器件/批、25 线/批、超时后对账；不要手写大循环 |
| 所有 API 都报权限/`null` | 客户端权限或离线许可限制 | 换有权限的工程/账号；记录原始错误，不要假成功 |

---

## 8. 测试工程与清理

实测生成的工程名形如 `PCBForge-EDA-Test-<时间戳>`，位于 EDA 当前团队目录
（本机为 `E:\嘉立创文件夹\Documents\LCEDA-Pro\projects`），**可以手动删除**。
工具不会自动删除工程（删除属于破坏性操作，`dmt_Project` 也没有 deleteProject）。
测试用临时工程在 `%TEMP%\pcbforge-eda-dry`，可随时删除。

---

## 9. 跑测试

```powershell
cd python
python -m unittest tests.test_eda -v     # 27 项，全部 mock，不连 EDA
cd python && python3 -m unittest discover -s tests     # 全量（当前 296 项）
```

`tests/test_eda.py` 覆盖：候选路径（env / 仓库 scripts / easyeda-api-skill / 有界遍历）、
`bridge ensure` 快路径与“无 bridge”返回值、`/execute` 回包归一化、`lib/index.js` 的
`pcb_gateway` 必须调 `bridge ensure`、`pcb_eda` 存在、CLI 位置参数顺序、计划生成
（design.json / parts.csv / BOM / 分页）、dry-run 不执行写 JS、import dry-run/非 zip 拒绝、
status/project/shot 的数据形状与空文档诊断。

## 官方命令行客户端（CLI）通道：`pcb_edacli`

> 1.6.0 新增的**第三条**通道。嘉立创EDA专业版桌面客户端自带命令行客户端（`lceda-pro` 国内版 /
> `easyeda-pro` 国际版），官方专门给 AI 写了指南：
> <https://prodocs.lceda.cn/storage/texts/api/guide/cli-for-ai.md>。
> 本文只写**本插件怎么用它**，命令细节以官方指南和本机 `lceda-pro --help` 为准。

### 三条通道别混

| 通道 | 工具 | 需要什么 | 适合 |
|---|---|---|---|
| 扩展 API + 本机 bridge | `pcb_gateway` / `pcb_eda` | 客户端里装 Run API Gateway 扩展并勾「允许外部交互」+ 桥进程 | 当前 GUI 会话的读写、截图 |
| **官方 CLI** | `pcb_edacli` | 只装桌面客户端本身（**不用装扩展**） | 批量建原理图/PCB、跑 JS、导网表/BOM/图 |
| 本地引擎 | `pcb_place` / `pcb_route` / … | 什么都不用 | 离线计算、校验、断网兜底 |

> CLI 通道的优势是不用装扩展、不用开外部交互端口；劣势是它同样要求**客户端在跑**（除了
> `--help` / `doctor` / `doc api` / `format validate` 这些不需要编辑器窗口的命令）。

### 环境准备（在装了客户端的机器上）

```bash
lceda-pro --help            # 有输出就说明装好了；Windows 是 C:/Program Files/easyeda-pro/easyeda-pro.exe
lceda-pro doctor            # connected:true 表示有编辑器窗口在跑
lceda-pro mode query        # 建议 half_offline（半离线）+ 本地 .eprj3 工程
```

找不到可执行文件时，用环境变量指过去（本插件会自动探测 `lceda-pro` → `easyeda-pro` → 该变量）：

```bash
# Windows（Git Bash）
export PCB_FORGE_EDA_EXE="C:/Program Files/easyeda-pro/easyeda-pro.exe"
# macOS / Linux
export PCB_FORGE_EDA_EXE="/Applications/easyeda-pro.app/Contents/MacOS/easyeda-pro"
```

### 子命令

```bash
pcbforge edacli <proj> doctor               # 探测可执行文件/版本/连接状态
pcbforge edacli <proj> open [--path X.eprj3] [--headless]
pcbforge edacli <proj> sessions
pcbforge edacli <proj> invoke --code-file run.js --args '{"a":1}' [--timeout 600000]
pcbforge edacli <proj> validate --file P1.esch2
pcbforge edacli <proj> build-sch            # 生成 9 步原理图 JS 并（可选）执行
pcbforge edacli <proj> build-pcb [--mode api|file]
pcbforge edacli <proj> close --destroy
pcbforge edacli <proj> workflow --mode schematic|pcb|both
```

> 参数顺序：`edacli <proj> <sub>` 和 `edacli <sub> <proj>` **两种写法都支持**（Host 侧工具按子命令在前拼）。

### 安全性：默认 dry-run

**不加 `--yes` 就只生成脚本 + 证据，不调用客户端**：

- 生成的 JS 落在 `<proj>/checks/edacli/stepNN_*.js`，可以人工审阅、改完再 `invoke`；
- `checks/edacli.json` 记录每一步的计划 argv、真实信封、警告与排障提示；
- `reports/edacli.md` 是人读报告。

加 `--yes` 才真正执行；执行前后由插件自己管会话：用完 `close --destroy`，不会给用户留一堆窗口。

### `build-sch` 生成什么（遵守官方指南 §9.5）

9 个步骤，顺序和依赖都是官方工作流要求的：

| 步骤 | 做什么 |
|---|---|
| `step00_create_project` | `dmt_Project.createProject` → `openProject` → `waitForReady` → 建原理图/页/PCB/板 |
| `step01_place_NN` | **SCH Source API** `sch_SourcePrimitiveComponent.add` 分批落位（20–25 件/批）→ `get` 回读 → `sch_SourcePin.getGeometry()` 取引脚 |
| `step02_wire_NN` | 用上一步读到的**真实引脚几何**画线（`sch_SourcePrimitiveWire.add`） |
| `step03_persist` | `SCH_SourceDocument.waitForPersistReady`（60 s，超时升到 120 s 重试一次） |
| `step04_consistent` | `SCH_Document.waitForAllDocsConsistent()`（画布重建屏障） |
| `step05_sch_drc` | `sch_Drc.check(true,false,false)` |
| `step06_netlist` / `step07_bom` / `step08_png` | 导出网表 / BOM / 原理图 PNG |

**硬规则**：引脚坐标一律从 `getGeometry()` 读，**不许自己算**（官方指南 §2.4 明确禁止）；这也是
本插件「不许凭几何猜连接」的一贯纪律。批大小 20–25 件/次是为了不超过单次 invoke 的超时预算。

### 常见故障（官方指南 §13）

| 现象 | 处理 |
|---|---|
| `doctor` 返回 `connected:false` | 客户端没开编辑器窗口：先启动客户端，或 `open --yes` 自己建一个会话 |
| `versionMatch:false` | 重启编辑器；仍不行就升级客户端 |
| `--code` 报 `ENAMETOOLONG` | 用 `--code-file`（插件生成脚本一律走文件，不会踩） |
| 写文件被拒 | 目标不在 `APP_PROJECT_DIR` 白名单：先 `SYS_FileSystem.getProjectsPaths()` 看允许的根 |
| `invoke` 超时 | `--timeout` 调大（上限 86400000 ms），并把大批次拆小 |
| 文档与 `--help` 不一致 | **以本机 `--help` 为准**，官方文档会滞后 |

## JLC 主工作流：原理图 + PCB 都在嘉立创（原生直画）

```text
pcb_eda action=schematic yes=true     # 新建 PCBForge-<工程>-<时间戳> 并落原理图，记录 project/schematic uuid
pcb_eda action=project                 # 读回图页/器件
pcb_eda action=draw-pcb yes=true      # 按 board.json 原生直画：板框 + 库器件 + 焊盘网络 + 走线/过孔
pcb_eda action=jlc-auto yes=true      # 嘉立创原生 autoRouting(45°)
pcb_eda action=workflow mode=both yes=true  # 原理图 → PCB 直画 → 45° 布线
pcb_eda action=shot                   # 截 JLC 画布
```

### 为什么不用 `importChanges`（2026-12-06 实测，EDA V3.2.186）

`pcb_Document.importChanges()` 在这个版本里**返回 `true` 但一个器件都不导**：

- `createPcb` → `createBoard(sch, pcb)` → `openDocument` → `importChanges()` /
  `importChanges(sch)` / `importChanges(sch, true)` 四种写法都返回 `true`，
  回读 `pcb_PrimitiveComponent.getAll()` 仍是 0，`pcb_PrimitivePad` 也是 0；
- 同一工程里 `sch_ManufactureData.getNetlistFile` 能导出 3 器件 + 3 网络的正常网表，
  说明原理图本身没问题，是导入这一步静默不生效；
- 旧 `draw_pcb` 还把 125 器件 + 222 走线 + 97 过孔塞进**一次** `/execute`，
  桥固定 30 s 超时，必然超时丢结果 —— 这是“画了 125 器件、回读 0 图元”的第二个原因。

所以 `draw-pcb` 改成**完全原生直画**，不依赖 `importChanges`：

1. `checks/eda-schematic.json` 记住落图工程（`eda_project.uuid`）与原理图 uuid；
   `draw-pcb` 按这条记录 `openProject`，不再用“当前打开的工程”（旧实现会把板画进用户工程）；
2. `dmt_Pcb.createPcb()`（已有非空 PCB 时新建一块，不覆盖旧板）；
3. 4 层板用 `pcb_Layer.setTheNumberOfCopperLayers(4)` 打开内层（INNER_1=15、INNER_2=16）；
4. 板框：`pcb_MathPolygon.createPolygon` + `pcb_PrimitivePolyline.create('', 11, ...)`；
5. 器件：`lib_Device.search(mpn)` → `pcb_PrimitiveComponent.create(dev, layer, x, y)`，
   再 `toAsync().setState_Designator/Rotation.done()`；
6. 网络：`comp.getAllPins()` → 逐个 `pin.toAsync().setState_Net(net).done()`；
7. 走线/过孔：`pcb_PrimitiveLine.create(net, layer, ...)` / `pcb_PrimitiveVia.create(net, x, y, drill, size)`；
8. `pcb_Document.save()` 后**回读计数**，`verified` 不通过就 `ok=false`。

### 单位与坐标

- JLC PCB API 用 **mil**；`board.json` 用 mm 且 y 向上，画布 y 向下 ⇒ `y_jlc = -y_mm × 39.3701`。
  实测校验：导入板 C1 在 EDA 为 `(762, -799)` mil，`board.json` 为 `(19.36, 20.29)` mm。
- 层号：`TOP=1 / BOTTOM=2 / INNER_n = 14+n`（In1=15、In2=16）/ `BOARD_OUTLINE=11`。

### 分批与超时

桥的 `/execute` **固定 30 s** 超时，所有批量都按 25 s 预算切块：
器件 6 个/批、走线 45 段/批、过孔 40 个/批、库搜索 12 个 MPN/批。
`jlc-auto` 的 `autoRouting` 是长任务（文档 900 s 上限），因此用
「启动不 await + 轮询 `window.__pf.route`」收集结果，而不是同步等。

其余约定不变：

- 本地 `pcb_board/place/route/pour/drc` 是**规划与校验**，不是最终画布；最终以 JLC 为准。
- `import-board` 仅保留为旧版兜底；用户明确说“不要导入”时禁止使用。
- 默认 dry-run；`yes=true` 才写 JLC。测试工程用 `pcb_eda action=cleanup` 清掉。

## 嘉立创扩展生态（EDA Agent Connector / 橡皮筋 / 原理图助手 / 电子工具箱）

插件不假设“装了扩展就能 API 调用”，分三层：

1. **直接 API**：扩展若注册 `external.<namespace>.<api>`，可：
   ```text
   pcb_eda action=extensions
   pcb_eda action=invoke namespace=... api=... args=[...] yes=true
   ```
   默认 dry-run；只调用已注册的 namespace/api，不拼接任意 JS。
2. **已安装但无 external API**：`pcb_eda action=extensions` 读取 EDA 本地
   `extensionsIndex`（IndexedDB），返回扩展版本、启用状态、顶部菜单路径。
   `pcb_eda action=extension name=rubberband` 会返回：
   - `橡皮筋布线器 → 开始布线...`
   - `原理图助手 → 查询选中器件`
   - `电子工具箱 → 计算工具箱`
   - `EDA Agent Connect → Reconnect / Stop`
   这些只能按菜单路径在 EDA 里手动操作；**不会伪造程序化调用**。
3. **Run API Gateway**：桥接本身（49620–49629）已由 `pcb_gateway` / `bridge ensure` 使用。

当前实测（EDA V3.2.186）9 个扩展已装，`external` 命名空间为空，所以橡皮筋/原理图助手/
电子工具箱/EDA Agent Connector 均为 `callable=false`，只能 UI 操作；这是版本限制，
不是插件假装失败。升级到支持 external API 的 EDA 后，`extensions`/`invoke` 会自动可用。

测试工程清理：
```text
pcb_eda action=cleanup            # 只列 PCBForge-* 测试工程
pcb_eda action=cleanup yes=true   # 删除（只删前缀 PCBForge-，不碰用户工程）
```
