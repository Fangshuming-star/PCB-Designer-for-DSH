/**
 * dsh-pcb-forge —— DeepSeek Harness Host 插件
 *
 * 做两件事：
 *  1. 把随包分发的 `skills/pcb-forge/SKILL.md` 注册成技能（含 prompts/ 与 docs/ 资源目录）；
 *  2. 注册 `pcb_*` 工具，全部转调随包分发的 Python 引擎 `python/pcbforge`
 *     （`python -m pcbforge <cmd>`，输出 JSON）；其中 `pcb_gateway` / `pcb_eda` 负责
 *     嘉立创EDA 联调（自动启动 bridge、只读工程、原理图落图、KiCad 导入、截图）。
 *
 * 设计约束：
 *  - 工具**只暴露确定性动作**，不提供任意 shell / 任意 Python 执行入口；
 *  - 每次调用都带超时与输出上限，失败一律返回 `{ ok:false, error }`，绝不抛给会话；
 *  - Python 解释器可被 `PCB_FORGE_PYTHON` 覆盖（打包机与用户机可能不同）；
 *  - 工程目录相对「会话 cwd」解析，与 DSH 里其它工具的习惯一致。
 */
import { spawn } from 'node:child_process'
import { existsSync, readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { appendFile, mkdir, readFile, unlink, writeFile } from 'node:fs/promises'
import os from 'node:os'

const PACKAGE_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const PY_ROOT = path.join(PACKAGE_ROOT, 'python')
const SKILL_DIR = path.join(PACKAGE_ROOT, 'skills', 'pcb-forge')
const SKILL_FILE = path.join(SKILL_DIR, 'SKILL.md')

export const name = 'pcb-forge'
export const inject = ['tools', 'skills', 'sessions', 'connection', 'subagents']

const MAX_OUTPUT = 4 * 1024 * 1024
const DEFAULT_TIMEOUT = 180_000

function log(ctx, ...args) {
  try {
    ctx?.logger?.info?.(`[pcb-forge]`, ...args)
  } catch {
    /* 日志不可用时静默 */
  }
}

function warn(ctx, ...args) {
  try {
    ctx?.logger?.warn?.(`[pcb-forge]`, ...args)
  } catch {
    /* 同上 */
  }
}

// ---------------------------------------------------------------------------
// 会话工作目录与 Python 调用
// ---------------------------------------------------------------------------
function sessionCwd(exec, ctx) {
  const id = exec?.agent?.session?.id
  const sessions = ctx?.sessions ?? exec?.sessions
  if (typeof sessions?.get === 'function' && typeof id === 'string' && id) {
    const cwd = sessions.get(id)?.header?.cwd
    if (typeof cwd === 'string' && cwd) return cwd
  }
  // 兜底：exec 上直接带 cwd 的宿主版本
  if (typeof exec?.cwd === 'string' && exec.cwd) return exec.cwd
  return process.cwd()
}

let pythonProbe = null

function pythonCandidates() {
  const explicit = process.env.PCB_FORGE_PYTHON
  if (explicit) return [{ cmd: explicit, args: [] }]
  if (process.platform === 'win32') {
    return [
      { cmd: 'python', args: [] },
      { cmd: 'py', args: ['-3'] },
      { cmd: 'python3', args: [] },
    ]
  }
  return [
    { cmd: 'python3', args: [] },
    { cmd: 'python', args: [] },
  ]
}

function spawnCapture(cmd, args, opts) {
  return new Promise((resolve) => {
    let stdout = ''
    let stderr = ''
    let timedOut = false
    let child
    try {
      child = spawn(cmd, args, {
        cwd: opts.cwd,
        env: opts.env,
        windowsHide: true,
        stdio: ['ignore', 'pipe', 'pipe'],
      })
    } catch (err) {
      resolve({ code: -1, stdout: '', stderr: String(err?.message ?? err), timedOut: false })
      return
    }
    const timer = setTimeout(() => {
      timedOut = true
      try {
        child.kill('SIGKILL')
      } catch {
        /* ignore */
      }
    }, opts.timeoutMs)
    child.stdout?.on('data', (buf) => {
      if (stdout.length < MAX_OUTPUT) stdout += buf.toString('utf8')
    })
    child.stderr?.on('data', (buf) => {
      if (stderr.length < MAX_OUTPUT) stderr += buf.toString('utf8')
    })
    child.on('error', (err) => {
      clearTimeout(timer)
      resolve({ code: -1, stdout, stderr: `${stderr}${String(err?.message ?? err)}`, timedOut })
    })
    child.on('close', (code) => {
      clearTimeout(timer)
      resolve({ code: code ?? -1, stdout, stderr, timedOut })
    })
  })
}

async function resolvePython(ctx) {
  if (pythonProbe) return pythonProbe
  for (const cand of pythonCandidates()) {
    const probe = await spawnCapture(cand.cmd, [...cand.args, '-c', 'import sys;print(sys.version_info[0])'], {
      cwd: PY_ROOT,
      env: process.env,
      timeoutMs: 15_000,
    })
    if (probe.code === 0 && probe.stdout.trim() === '3') {
      pythonProbe = cand
      log(ctx, 'python resolved:', cand.cmd, cand.args.join(' '))
      return pythonProbe
    }
  }
  pythonProbe = null
  return null
}

function parseJson(text) {
  const trimmed = String(text ?? '').trim()
  if (!trimmed) return null
  try {
    return JSON.parse(trimmed)
  } catch {
    /* 继续尝试截取 */
  }
  const first = trimmed.indexOf('{')
  const last = trimmed.lastIndexOf('}')
  if (first >= 0 && last > first) {
    try {
      return JSON.parse(trimmed.slice(first, last + 1))
    } catch {
      return null
    }
  }
  return null
}

/**
 * 调 `python -m pcbforge ...`，返回结构化结果。
 * 非零退出码不会抛异常，而是并进 `{ ok:false, exit }`，方便模型读到诊断。
 */
async function runPcb(ctx, args, { cwd, timeoutMs = DEFAULT_TIMEOUT } = {}) {
  const workdir = cwd || process.cwd()
  const py = await resolvePython(ctx)
  if (!py) {
    return {
      ok: false,
      error: {
        code: 'PythonMissing',
        message:
          '未找到 Python 3。装 Python 3.10+ 并保证 python/python3 在 PATH，或设置环境变量 PCB_FORGE_PYTHON 指向解释器。',
      },
    }
  }
  const env = {
    ...process.env,
    PYTHONPATH: PY_ROOT + (process.env.PYTHONPATH ? path.delimiter + process.env.PYTHONPATH : ''),
    PYTHONIOENCODING: 'utf-8',
    PYTHONUTF8: '1',
    PYTHONDONTWRITEBYTECODE: '1',
  }
  const res = await spawnCapture(py.cmd, [...py.args, '-m', 'pcbforge', ...args], {
    cwd: workdir,
    env,
    timeoutMs,
  })
  const payload = parseJson(res.stdout)
  if (res.timedOut) {
    return {
      ok: false,
      error: { code: 'Timeout', message: `命令超时（${Math.round(timeoutMs / 1000)}s）：pcbforge ${args.join(' ')}` },
      stdout: res.stdout.slice(-4000),
    }
  }
  if (payload && typeof payload === 'object') {
    if (res.code !== 0) payload.exit = res.code
    if (payload.ok === undefined) payload.ok = res.code === 0
    return payload
  }
  return {
    ok: false,
    error: {
      code: 'EngineOutput',
      message: `引擎未返回 JSON（exit=${res.code}）`,
      stderr: (res.stderr || '').slice(-4000),
      stdout: (res.stdout || '').slice(-4000),
    },
    exit: res.code,
  }
}

function resolveProject(raw, cwd) {
  const value = typeof raw === 'string' && raw.trim() ? raw.trim() : '.'
  return path.isAbsolute(value) ? value : path.resolve(cwd, value)
}

/**
 * 分段布线：每次给引擎一个时间预算，未布完就保存现场；下一次带 `--resume`
 * 从 remaining 继续。这样即使 85 个网络的真实工程单次要跑几分钟，也不会
 * 撞上 900 s 的工具超时，面板还能看到 checks/route-progress.json 的实时进度。
 */
async function runRouteChunks(ctx, project, args = {}) {
  const budget = Math.max(10, Number(args.time_budget) || 240)
  const chunks = Math.max(1, Math.min(6, Number(args.chunks) || 3))
  let last = null
  for (let i = 0; i < chunks; i += 1) {
    const argv = ['route', project]
    if (typeof args.res === 'number') argv.push('--res', String(args.res))
    if (typeof args.max_iter === 'number') argv.push('--max-iter', String(args.max_iter))
    if (args.no_ripup) argv.push('--no-ripup')
    // 分段模式默认跳过 DRC 自修复：修复轮会再次整板重布，容易把一段 240 s
    // 拖过工具超时；布通后由 pcb_drc 单独检查/修复，职责更清楚。
    if (args.no_repair !== false) argv.push('--no-repair')
    if (args.no_45) argv.push('--no-45')
    if (args.nets) argv.push('--nets', String(args.nets))
    if (args.policy) argv.push('--policy', typeof args.policy === 'string' ? args.policy : JSON.stringify(args.policy))
    argv.push('--time-budget', String(budget))
    if (i > 0 || args.resume) argv.push('--resume')
    else if (args.keep) argv.push('--keep')
    if (args.cancel_file) argv.push('--cancel-file', String(args.cancel_file))
    last = await runPcb(ctx, argv, { cwd: project, timeoutMs: Math.min(900_000, budget * 1000 + 120_000) })
    if (!last || last.ok !== false || !last.route?.partial) break
    if (last.route?.stopped_reason === 'cancelled') break
  }
  return last
}

// ---------------------------------------------------------------------------
// 动作日志：面板的「AI 在干什么」就来自这里；不依赖 DSH 内部事件
// ---------------------------------------------------------------------------
async function appendAction(projectDir, entry) {
  try {
    const dir = path.join(projectDir, '.pcbforge')
    await mkdir(dir, { recursive: true })
    await appendFile(path.join(dir, 'actions.jsonl'), `${JSON.stringify(entry)}\n`, 'utf8')
  } catch {
    /* 日志失败不能影响工具执行 */
  }
  try {
    // 记住最近一次操作的工程，面板据此自动显示「AI 正在画的板」
    const home = process.env.DSH_HOME || path.join(os.homedir(), '.dsh')
    const dir = path.join(home, 'pcb-forge')
    await mkdir(dir, { recursive: true })
    await writeFile(path.join(dir, 'last-project.json'), JSON.stringify({ project: projectDir, ts: entry.ts }), 'utf8')
  } catch {
    /* ignore */
  }
}

async function lastProject() {
  try {
    const home = process.env.DSH_HOME || path.join(os.homedir(), '.dsh')
    const doc = JSON.parse(await readFile(path.join(home, 'pcb-forge', 'last-project.json'), 'utf8'))
    return typeof doc.project === 'string' ? doc.project : null
  } catch {
    return null
  }
}

function safeLogDir(p) {
  const abs = path.resolve(p)
  // 只把日志写进普通工程目录；拒绝系统目录，避免被当成任意写盘通道
  if (/^[a-z]:[\\/](windows|program files|programdata)([\\/]|$)/i.test(abs)) return null
  return abs
}

function summarizeArgs(args) {
  const out = {}
  for (const [k, v] of Object.entries(args ?? {})) {
    if (typeof v === 'string') out[k] = v.length > 120 ? `${v.slice(0, 120)}…` : v
    else if (typeof v === 'number' || typeof v === 'boolean') out[k] = v
  }
  return out
}

// ---------------------------------------------------------------------------
// HTTP 路由（同源，供右侧栏面板读取）
// ---------------------------------------------------------------------------
const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj), { status, headers: { 'content-type': 'application/json; charset=utf-8' } })

function registerRoutes(ctx) {
  const register = ctx.connection?.fetch?.register
  if (typeof register !== 'function') return () => {}
  const offs = []
  const guard = (fn) => async (request) => {
    try {
      return await fn(request)
    } catch (err) {
      return json({ ok: false, error: { message: String(err?.message ?? err) } }, 500)
    }
  }

  // GET /pcb-forge/api/state?project=<abs>  → 面板一次性数据
  offs.push(register({
    path: '/api/pcb-forge/state',
    methods: ['GET'],
    requestBody: 'buffered',
    fetch: guard(async (request) => {
      const url = new URL(request.url, 'http://localhost')
      const asked = url.searchParams.get('project')
      const project = asked && asked.trim() ? resolveProject(asked, process.cwd())
        : (await lastProject()) ?? resolveProject('.', process.cwd())
      const out = await runPcb(ctx, ['panel', project], { cwd: project, timeoutMs: 120_000 })
      return json(out)
    }),
  }))

  // GET /pcb-forge/api/render?project=<abs>&view=composite|front|back → PNG
  offs.push(register({
    path: '/api/pcb-forge/render',
    methods: ['GET'],
    requestBody: 'buffered',
    fetch: guard(async (request) => {
      const url = new URL(request.url, 'http://localhost')
      const asked = url.searchParams.get('project')
      const project = asked && asked.trim() ? resolveProject(asked, process.cwd())
        : (await lastProject()) ?? resolveProject('.', process.cwd())
      const view = url.searchParams.get('view') ?? 'composite'
      if (!['composite', 'front', 'back'].includes(view)) return json({ ok: false, error: 'bad view' }, 400)
      const file = path.join(project, 'renders', `net-${view}.png`)
      try {
        const bytes = await readFile(file)
        return new Response(bytes, { headers: { 'content-type': 'image/png', 'cache-control': 'no-store' } })
      } catch {
        return json({ ok: false, error: 'render not found; run pcb_render first' }, 404)
      }
    }),
  }))

  // GET /pcb-forge/api/progress?project=<abs> → 布线进度（直接读 JSON，够快）
  offs.push(register({
    path: '/api/pcb-forge/progress',
    methods: ['GET'],
    requestBody: 'buffered',
    fetch: guard(async (request) => {
      const url = new URL(request.url, 'http://localhost')
      const asked = url.searchParams.get('project')
      const project = asked && asked.trim() ? resolveProject(asked, process.cwd())
        : (await lastProject()) ?? resolveProject('.', process.cwd())
      try {
        const text = await readFile(path.join(project, 'checks', 'route-progress.json'), 'utf8')
        const data = JSON.parse(text)
        return json({ ok: true, project, progress: data })
      } catch {
        return json({ ok: true, project, progress: null })
      }
    }),
  }))

  // /pcb-forge/api/policy：GET 读、POST 写。
  // DSH 的路由注册按「路径」唯一：同一 path 注册两次会抛
  // "exact Fetch route already registered"，并让后面的 run/cancel 全部丢失。
  // 所以一个路径只注册一次，用 request.method 分派。
  offs.push(register({
    path: '/api/pcb-forge/policy',
    methods: ['GET', 'POST'],
    requestBody: 'buffered',
    fetch: guard(async (request) => {
      if (request.method === 'POST') {
        const body = await request.json().catch(() => ({}))
        const project = body.project && String(body.project).trim()
          ? resolveProject(body.project, process.cwd())
          : (await lastProject()) ?? resolveProject('.', process.cwd())
        const pol = body.policy
        if (!pol || typeof pol !== 'object') return json({ ok: false, error: '缺少 policy 对象' }, 400)
        const dir = path.join(project, '.pcbforge')
        await mkdir(dir, { recursive: true })
        const tmp = path.join(dir, `policy-request-${process.pid}-${Date.now()}.json`)
        try {
          await writeFile(tmp, JSON.stringify({ policy: pol }), 'utf8')
          const out = await runPcb(ctx, ['policy', project, 'set', '--file', tmp],
            { cwd: project, timeoutMs: 90_000 })
          return json(out)
        } finally {
          try { await unlink(tmp) } catch { /* ignore */ }
        }
      }
      const url = new URL(request.url, 'http://localhost')
      const asked = url.searchParams.get('project')
      const project = asked && asked.trim() ? resolveProject(asked, process.cwd())
        : (await lastProject()) ?? resolveProject('.', process.cwd())
      const out = await runPcb(ctx, ['policy', project, 'get'], { cwd: project, timeoutMs: 90_000 })
      return json(out)
    }),
  }))

  // POST /pcb-forge/api/cancel {project} → 写取消哨兵；引擎在 A* 检查点/网络边界停下
  offs.push(register({
    path: '/api/pcb-forge/cancel',
    methods: ['POST'],
    requestBody: 'buffered',
    fetch: guard(async (request) => {
      const body = await request.json().catch(() => ({}))
      const project = body.project && String(body.project).trim()
        ? resolveProject(body.project, process.cwd())
        : (await lastProject()) ?? resolveProject('.', process.cwd())
      const dir = path.join(project, '.pcbforge')
      await mkdir(dir, { recursive: true })
      const file = path.join(dir, 'route.cancel')
      await writeFile(file, new Date().toISOString(), 'utf8')
      return json({ ok: true, project, cancel_file: file })
    }),
  }))

  // POST /pcb-forge/api/run {project, task} → 触发一次 CLI 任务（drc/render/export/place/route/pour）
  offs.push(register({
    path: '/api/pcb-forge/run',
    methods: ['POST'],
    requestBody: 'buffered',
    fetch: guard(async (request) => {
      const body = await request.json().catch(() => ({}))
      const task = String(body.task ?? '')
      const allowed = ['drc', 'render', 'export', 'place', 'route', 'pour', 'graph', 'eda-status', 'eda-extensions', 'eda-shot', 'eda-draw-pcb', 'eda-schematic', 'eda-jlc-auto', 'eda-workflow', 'eda-config', 'eda-close', 'team-status']
      if (!allowed.includes(task)) return json({ ok: false, error: 'bad task' }, 400)
      const project = body.project && String(body.project).trim()
        ? resolveProject(body.project, process.cwd())
        : (await lastProject()) ?? resolveProject('.', process.cwd())
      if (task === 'route') {
        const cancelFile = path.join(project, '.pcbforge', 'route.cancel')
        try { await unlink(cancelFile) } catch { /* ignore */ }
        const out = await runRouteChunks(ctx, project, {
          time_budget: body.time_budget || 240,
          chunks: body.chunks || 3,
          res: body.res,
          policy: body.policy,
          resume: body.resume,
          no_repair: body.no_repair,
          cancel_file: cancelFile,
        })
        return json(out)
      }
      const edaTask = task === 'eda-status' ? ['eda', 'status', project]
        : task === 'eda-extensions' ? ['eda', 'extensions', project]
        : task === 'eda-shot' ? ['eda', 'shot', project]
        : task === 'eda-draw-pcb' ? ['eda', 'draw-pcb', project, ...(body.yes ? ['--yes'] : []),
            ...(body.from_schematic ? ['--from-schematic'] : [])]
        : task === 'eda-schematic' ? ['eda', 'schematic', project]
        : task === 'eda-jlc-auto' ? ['eda', 'jlc-auto', project, ...(body.yes ? ['--yes'] : [])]
        : task === 'eda-config' ? ['eda', 'config', project,
            ...(body.backend ? ['--backend', String(body.backend)] : []),
            ...(body.auto_close === undefined ? [] : [body.auto_close ? '--auto-close' : '--no-auto-close'])]
        : task === 'eda-close' ? ['eda', 'close', project, ...(body.restore ? ['--restore', String(body.restore)] : [])]
        : task === 'eda-workflow' ? ['eda', 'workflow', project, '--mode', String(body.mode || 'both'),
            ...(body.yes ? ['--yes'] : [])]
        : task === 'team-status' ? ['team', 'status', project]
        : null
      const out = await runPcb(ctx, edaTask || [task, project], { cwd: project, timeoutMs: 900_000 })
      return json(out)
    }),
  }))

  return () => {
    for (const off of offs) {
      try {
        off()
      } catch {
        /* ignore */
      }
    }
  }
}

// ---------------------------------------------------------------------------
// 工具定义
// ---------------------------------------------------------------------------
const OBJECT = (properties, required = []) => ({
  type: 'object',
  additionalProperties: false,
  required,
  properties,
})
const STR = (description, extra = {}) => ({ type: 'string', description, ...extra })
const NUM = (description, extra = {}) => ({ type: 'number', description, ...extra })
const BOOL = (description) => ({ type: 'boolean', description })

const PROJECT = STR('工程目录（相对会话工作目录，或绝对路径）；缺省为当前目录', { minLength: 1 })

const TOOL_DEFS = [
  {
    name: 'pcb_status',
    description: '查看 PCB 工程状态：阶段、P0–P9 门控（哪几个没过）、统计、检查点数量。第一次接触一个工程先调它。',
    parameters: OBJECT({ project: PROJECT }, ['project']),
    build: (a, cwd) => ['status', resolveProject(a.project, cwd)],
    summary: (r) => {
      const failing = (r.failing_gates ?? []).join(', ')
      return `阶段 ${r.phase ?? '?'}；${failing ? `未过门：${failing}` : '所有已跑门控通过'}`
    },
  },
  {
    name: 'pcb_init',
    description: '新建 PCB 工程：生成 spec.yaml（需求 8 节 + 功能分块模板）、parts.csv 模板与目录骨架。',
    parameters: OBJECT({ project: PROJECT, name: STR('工程名'), empty: BOOL('只建目录，不写 spec 模板') }, ['project']),
    build: (a, cwd) => {
      const argv = ['init', resolveProject(a.project, cwd)]
      if (a.name) argv.push('--name', a.name)
      if (a.schematic) argv.push('--schematic', a.schematic)
      if (a.mode) argv.push('--mode', a.mode)
      if (a.reuse_current) argv.push('--reuse-current')
      if (a.empty) argv.push('--empty')
      return argv
    },
    summary: (r) => (r.ok ? `已建工程 ${r.project ?? ''}` : '创建失败'),
  },
  {
    name: 'pcb_demo',
    description: '生成并跑通示例工程（P0→P9 全链路，约 15–30 秒）：用于验证环境是否可用、或作为新工程的参照。',
    parameters: OBJECT({ dir: STR('目标目录（相对会话 cwd），默认 examples/demo-buck') }),
    build: (a, cwd) => ['demo', resolveProject(a.dir || 'examples/demo-buck', cwd)],
    timeoutMs: 600_000,
    summary: (r) => (r.ok ? `示例完成：${r.project ?? ''}` : '示例失败（看 results/gates）'),
  },
  {
    name: 'pcb_plan',
    description: 'P0/P1：校验 spec.yaml 的需求 8 节与功能分块（字段/唯一性/接口闭合/供电），写 reports/plan.md 并跑 G0/G1。',
    parameters: OBJECT({ project: PROJECT }, ['project']),
    build: (a, cwd) => ['plan', resolveProject(a.project, cwd)],
    summary: (r) => (r.ok ? 'P0/P1 通过' : 'P0/P1 未通过（看 gates）'),
  },
  {
    name: 'pcb_select',
    description: 'P2：校验选型表 atomic-parts 契约（mpn/footprint/datasheet/value），生成 reports/bom.md 与 G2 门控。',
    parameters: OBJECT({ project: PROJECT }, ['project']),
    build: (a, cwd) => ['select', resolveProject(a.project, cwd)],
    summary: (r) => (r.ok ? `选型通过（${r.parts ?? 0} 行）` : '选型有问题（看 problems）'),
  },
  {
    name: 'pcb_netlist',
    description: '导入网表（KiCad .net / EasyEDA .enet / CSV / design.json），统一成 netlist.json 并校验短路、单引脚网络、缺封装。',
    parameters: OBJECT({ project: PROJECT, source: STR('网表文件路径（相对会话 cwd 或绝对路径）', { minLength: 1 }) }, ['project', 'source']),
    build: (a, cwd) => ['netlist', resolveProject(a.project, cwd), '--from', resolveProject(a.source, cwd)],
    summary: (r) => (r.ok ? `导入 ${r.summary ?? ''}` : '导入失败（看 problems）'),
  },
  {
    name: 'pcb_board',
    description: '由 spec + parts + netlist 生成 board.json：叠层、板框（spec 尺寸或按器件估算）、安装孔、器件与网络。',
    parameters: OBJECT({ project: PROJECT }, ['project']),
    build: (a, cwd) => ['board', resolveProject(a.project, cwd)],
    summary: (r) => (r.ok ? `板 ${r.size?.join('×')} mm，${r.footprints} 器件` : '生成失败'),
  },
  {
    name: 'pcb_place',
    description: '自动布局（严格模式）：功能块/聚类 → 模块座先落位 → 接口贴边 → 电感 keepout → 货架/力导向 → 板内/重叠/未放置/接口/keepout 复核。会清空旧走线/过孔（布局后它们已失效），默认 3 个确定性变体，全失败恢复原板。写 checks/place.json，P6 门控同步变严。',
    parameters: OBJECT({
      project: PROJECT,
      margin: NUM('板边留白 mm（默认 1.0）'),
      gap: NUM('器件最小间隙 mm（默认 0.35）'),
    }, ['project']),
    build: (a, cwd) => {
      const argv = ['place', resolveProject(a.project, cwd)]
      if (typeof a.margin === 'number') argv.push('--margin', String(a.margin))
      if (typeof a.gap === 'number') argv.push('--gap', String(a.gap))
      return argv
    },
    timeoutMs: 300_000,
    summary: (r) => {
      if (!r?.ok) {
        const p = r?.place || {}
        const bad = p.unplaced?.length ? `未放置 ${p.unplaced.slice(0, 4).join(',')}` :
          p.error || (p.outside?.length ? `板外 ${p.outside.length}` : '未通过')
        return `布局未通过：${bad}`
      }
      const p = r.place || {}
      const c = p.cleared_routing ? `，清旧铜 ${p.cleared_routing}` : ''
      return `布局通过：重叠 ${p.overlaps ?? 0}，接口 ${Object.keys(p.connector_edges || {}).length} 个贴边${c}`
    },
  },
  {
    name: 'pcb_route',
    description: '自动布线：距离场 + A* + rip-up + 细间距降宽；按 board.json.route.policy 的方法/权重/顺序排队，默认先清空原有走线。分段跑：未布完会保存现场并自动续跑，进度写 checks/route-progress.json。写 checks/route.json。',
    parameters: OBJECT({
      project: PROJECT,
      res: NUM('栅格分辨率 mm（缺省按板面积/网络数自动 0.1–0.25；越大越快越粗）'),
      policy: STR('本次布线策略：JSON 字符串或策略文件路径（缺省用 board.json.route.policy）'),
      time_budget: NUM('每段秒数（默认 240；到点保存现场后自动续跑）'),
      resume: BOOL('从 checks/route-progress.json 的 remaining 续跑'),
      nets: STR('只布这些网络（逗号分隔；调试/修复用）'),
      no_ripup: BOOL('关闭拆线重布'),
      no_repair: BOOL('关闭 DRC 自修复重布'),
    }, ['project']),
    build: (a, cwd) => {
      const argv = ['route', resolveProject(a.project, cwd)]
      if (typeof a.res === 'number') argv.push('--res', String(a.res))
      if (typeof a.policy === 'string' && a.policy) argv.push('--policy', a.policy)
      if (typeof a.time_budget === 'number') argv.push('--time-budget', String(a.time_budget))
      if (a.resume) argv.push('--resume')
      if (a.nets) argv.push('--nets', String(a.nets))
      if (a.no_ripup) argv.push('--no-ripup')
      if (a.no_repair) argv.push('--no-repair')
      return argv
    },
    timeoutMs: 900_000,
    summary: (r) => {
      const rt = r?.route || {}
      if (rt.debug_nets) return `调试布线：指定 ${rt.debug_nets.length} 个网络，布通 ${rt.nets_routed ?? 0}`
      if (rt.partial) {
        return `分段布线中：${rt.nets_routed ?? '?'}/${rt.nets_total ?? '?'} 已布通，剩余 ${(rt.remaining || []).length}（${rt.stopped_reason || 'paused'}）`
      }
      return r?.ok ? `布线全部布通（${rt.nets_routed ?? '?'}/${rt.nets_total ?? '?'}）` : `未布通：${(rt.nets_failed ?? []).slice(0, 8).join(', ')}`
    },
  },
  {
    name: 'pcb_pour',
    description: '给外层铺 GND 铜皮、按网格补缝合过孔、填充铜面（栅格 + 边界跟踪 + 孤岛删除）。',
    parameters: OBJECT({ project: PROJECT, spacing: NUM('缝合孔间距 mm（默认 4.0）') }, ['project']),
    build: (a, cwd) => {
      const argv = ['pour', resolveProject(a.project, cwd)]
      if (typeof a.spacing === 'number') argv.push('--spacing', String(a.spacing))
      return argv
    },
    timeoutMs: 300_000,
    summary: (r) => (r.ok ? '铺铜完成' : '铺铜失败'),
  },
  {
    name: 'pcb_drc',
    description: 'DRC + DFM：76 条规则（板级/布局/几何/差分/铜面/一致性/DFM），每条带手册章号与修法；同时写 reports/last.md 与 last.html。',
    parameters: OBJECT({ project: PROJECT }, ['project']),
    build: (a, cwd) => ['drc', resolveProject(a.project, cwd)],
    timeoutMs: 600_000,
    summary: (r) => (r.ok ? 'DRC 0 error' : `DRC 有 ${r.drc?.counts?.error ?? '?'} 个 error`),
  },
  {
    name: 'pcb_render',
    description: '渲染 front/back/composite 三视图（SVG+PNG），并对图片做有效性检查（全黑/单色判不可用）。',
    parameters: OBJECT({ project: PROJECT }, ['project']),
    build: (a, cwd) => ['render', resolveProject(a.project, cwd)],
    timeoutMs: 300_000,
    summary: (r) => (r.ok ? '三视图有效' : '渲染图未通过有效性检查'),
  },
  {
    name: 'pcb_export',
    description: '导出制造文件：KiCad .kicad_pcb（可导入嘉立创EDA）、原生 .epcb（beta）、Gerber/Excellon、BOM+CPL；写完逐个回读校验。',
    parameters: OBJECT({
      project: PROJECT,
      what: STR('要导出的类型，逗号分隔：kicad,gerber,easyeda,bom', { default: 'kicad,gerber,easyeda,bom' }),
    }, ['project']),
    build: (a, cwd) => ['export', resolveProject(a.project, cwd), '--what', a.what || 'kicad,gerber,easyeda,bom'],
    timeoutMs: 600_000,
    summary: (r) => (r.ok ? '导出并通过回读校验' : '导出有问题（看 export）'),
  },
  {
    name: 'pcb_review',
    description: '三评审：init 生成 PCB/可制造性/项目总体三份清单（40/35/30 项），merge 合并判定（必须三个不同评审人、fail-closed）。',
    parameters: OBJECT({
      project: PROJECT,
      action: { type: 'string', description: 'init / merge / checklist / submit', enum: ['init', 'merge', 'checklist', 'submit'] },
      role: { type: 'string', description: 'all / pcb / manufacturing / project', enum: ['all', 'pcb', 'manufacturing', 'project'] },
      reviewer: STR('评审人标识（init 时填）'),
      file: STR('submit 时评审 JSON 路径'),
    }, ['project', 'action']),
    build: (a, cwd) => {
      const argv = ['review', resolveProject(a.project, cwd), a.action]
      if (a.role) argv.push('--role', a.role)
      if (a.reviewer) argv.push('--reviewer', a.reviewer)
      if (a.file) argv.push('--file', resolveProject(a.file, cwd))
      return argv
    },
    summary: (r) => (r.ok ? (r.summary || '评审通过') : '评审未通过（看 problems）'),
  },
  {
    name: 'pcb_gate',
    description: '阶段门控 P0–P9（fail-closed）：读该阶段的证据文件并判定 pass/fail/blocked/stale；缺产出物直接 blocked。',
    parameters: OBJECT({
      project: PROJECT,
      phase: STR('阶段：P0…P9，或 all', { default: 'all' }),
    }, ['project']),
    build: (a, cwd) => ['gate', resolveProject(a.project, cwd), a.phase || 'all'],
    summary: (r) => (r.ok ? '门控全部通过' : '存在未通过的门'),
  },
  {
    name: 'pcb_report',
    description: '重新生成人读报告：reports/last.md 与 last.html（结论/问题表/连通性/评审/可复现性）。drc 会自动写，这个用于只更新报告。',
    parameters: OBJECT({ project: PROJECT }, ['project']),
    build: (a, cwd) => ['report', resolveProject(a.project, cwd)],
    summary: (r) => (r.ok ? '报告已生成' : '报告生成失败'),
  },
  {
    name: 'pcb_gateway',
    description: '确保嘉立创EDA 联调链路：扫描 49620–49629 的 bridge，找不到就自动启动 bridge-server.mjs（环境变量 PCB_FORGE_BRIDGE_SERVER / 仓库 scripts / easyeda-api-skill / DSH 目录，日志写 .pcbforge/bridge.log），返回真实 bridge 状态与下一步；可选启动桌面版 EDA。',
    parameters: OBJECT({
      launch_eda: BOOL('EDA 未连接时尝试自动启动桌面版（找不到安装路径会明确返回 next）'),
      wait: NUM('等待 /health 的秒数（默认 15）'),
    }),
    build: (a) => {
      const argv = ['bridge', 'ensure']
      if (a.launch_eda) argv.push('--launch-eda')
      if (typeof a.wait === 'number') argv.push('--wait', String(a.wait))
      return argv
    },
    timeoutMs: 90_000,
    summary: (r) => {
      const b = r?.bridge || {}
      if (!r?.ok) {
        return `联调未就绪：bridge ${b.status ?? 'down'}${b.port ? `:${b.port}` : ''}，EDA ${b.edaConnected ? '已连' : '未连'}（按 next 的步骤做）`
      }
      return `联调就绪：端口 ${b.port}，EDA 窗口 ${b.edaWindowCount ?? 0}`
    },
  },
  {
    name: 'pcb_eda',
    description: '嘉立创EDA 读写：status 看 bridge/EDA/能力矩阵；project 只读工程与 Board/Schematic/PCB/Page；schematic 默认 dry-run 出落图计划，yes 才在新建工程里放器件与网络短线并 save + 网表/DRC 证据；import 导入 KiCad 工程 zip 为新工程（默认 dry-run）；draw-pcb 在 checks/eda-schematic.json 记录的 JLC 工程里新建 PCB 并**原生直画**：库器件按 MPN 摆放、逐焊盘挂网络、画板框/走线/过孔，save 后回读核对（不依赖 importChanges、不走 KiCad 导入；默认 dry-run）；import-board 仅旧版兜底；drc 跑嘉立创原生 pcb_Drc.check 并写 checks/eda-drc.json；jlc-auto-status 继续收 autoRouting 结果；shot 截当前渲染区到 renders/eda-*.png；extensions/extension 列出嘉立创已装扩展与 external API/UI 菜单；cleanup 清理 PCBForge-* 测试工程；invoke 调用扩展已注册 API。默认不动当前工程。',
    parameters: OBJECT({
      project: PROJECT,
      action: {
        type: 'string',
        description: 'status / ensure / project / schematic / draw-pcb / jlc-auto / jlc-auto-status / drc / workflow / import / import-board / shot / extensions / extension / cleanup / invoke',
        enum: ['status', 'ensure', 'project', 'schematic', 'draw-pcb', 'jlc-auto', 'jlc-auto-status', 'drc', 'config', 'close', 'workflow', 'import', 'import-board', 'shot', 'extensions', 'extension', 'cleanup', 'invoke'],
      },
      yes: BOOL('真正写入（默认 dry-run；schematic/import 需要）'),
      file: STR('import 的 KiCad 工程 zip 路径'),
      name: STR('新工程名 / 截图文件名'),
      type: STR('import 的文件类型（默认 KiCad）'),
      stub: NUM('每个网络引脚加的短线长度（原理图单位，1=10mil，默认 1）'),
      max_components: NUM('只落前 N 个器件（0=全部）'),
      launch_eda: BOOL('EDA 未连接时尝试自动启动桌面版'),
      backend: { type: 'string', description: 'config：默认 EDA 后端（jlc 首选嘉立创 / kicad 只出 KiCad+Gerber / none 禁用嘉立创）', enum: ['jlc', 'kicad', 'none'] },
      auto_close: BOOL('config/写入动作：用完是否关闭自己打开的 EDA 标签页并回到原工程'),
      from_schematic: BOOL('draw-pcb：网络以嘉立创原理图导出的网表为准（先原理图再 PCB）'),
      name: STR('extension 查询的扩展 id/名称'),
      schematic: STR('draw-pcb 绑定的 JLC 原理图 UUID（缺省用当前工程第一个原理图）'),
      mode: { type: 'string', description: 'workflow 组合：schematic / pcb / both', enum: ['schematic', 'pcb', 'both'] },
      reuse_current: BOOL('schematic 复用当前 JLC 工程，不新建工程'),
      namespace: STR('invoke 的扩展 namespace'),
      api: STR('invoke 的扩展 API 名'),
      args: STR('invoke 参数 JSON 数组，如 [1,"x"]'),
    }, ['project', 'action']),
    build: (a, cwd) => {
      const argv = ['eda', a.action, resolveProject(a.project, cwd)]
      if (a.yes) argv.push('--yes')
      if (a.file) argv.push('--file', resolveProject(a.file, cwd))
      if (a.type) argv.push('--type', a.type)
      if (typeof a.stub === 'number') argv.push('--stub', String(a.stub))
      if (typeof a.max_components === 'number') argv.push('--max-components', String(a.max_components))
      if (a.launch_eda) argv.push('--launch-eda')
      if (a.name) argv.push('--name', a.name)
      if (a.schematic) argv.push('--schematic', a.schematic)
      if (a.mode) argv.push('--mode', a.mode)
      if (a.reuse_current) argv.push('--reuse-current')
      if (a.namespace) argv.push('--namespace', a.namespace)
      if (a.api) argv.push('--api', a.api)
      if (a.args) argv.push('--args', a.args)
      return argv
    },
    timeoutMs: 600_000,
    summary: (r) => {
      if (r?.planned?.components !== undefined) {
        return `JLC PCB 直画${r.dry_run ? '（dry-run）' : '完成'}：器件 ${r.placed ?? r.planned.components}，走线 ${r.tracks ?? r.planned.tracks}，过孔 ${r.vias ?? r.planned.vias}`
      }
      if (r?.yes_required && r?.pcbs !== undefined) {
        return `JLC 自动布局/布线（45°）dry-run：当前工程 PCB ${r.pcbs} 块；确认后加 yes`
      }
      if (r?.mode && r?.steps) {
        return `JLC 工作流（${r.mode}）${r.dry_run ? 'dry-run' : '完成'}：${r.steps.map((s) => `${s.step}:${s.ok ? 'ok' : 'fail'}`).join(' → ')}`
      }
      if (r?.summary?.corner) {
        return `JLC 自动布局/布线（${r.summary.corner}°）：${r.summary.successNets}/${r.summary.totalNets} 网络，失败 ${r.summary.failedNets?.length || 0}`
      }
      if (r?.yes_required && r?.components !== undefined) {
        return `JLC PCB 直画（dry-run）：器件 ${r.components}，板框 ${r.outline_segments} 段，走线 ${r.tracks}，过孔 ${r.vias}；确认后加 yes`
      }
      if (r?.dry_run) {
        if (r?.file && !r?.plan) {
          return `dry-run：导入 ${r.file_type ?? 'KiCad'} 工程（${Math.round((r.bytes ?? 0) / 1024)} KB）；确认后加 yes`
        }
        const plan = r?.plan || {}
        return `dry-run：${plan?.counts?.components ?? '?'} 器件 / ${plan?.counts?.nets ?? '?'} 网络；确认后加 yes 写入新工程`
      }
      if (r?.board_export) {
        return `JLC PCB 导入${r.dry_run ? '（dry-run）' : '完成'}：${r.file || r.board_export.zip}`
      }
      if (r?.extension) {
        const e = r.extension
        const ins = (e.installed || [])[0]
        return `扩展：${ins?.displayName || e.title} ${ins?.version || ''}，callable=${r.callable}${r.callable ? '' : '（UI-only，无 external API）'}`
      }
      if (r?.found && r?.prefix) {
        return `测试工程：${r.found.length} 个${r.deleted?.length ? `，已删 ${r.deleted.length}` : '（确认后加 yes 删除）'}`
      }
      if (r?.known) {
        const installed = (r.known || []).filter((x) => (x.installed || []).length).map((x) => x.title)
        const callable = (r.known || []).filter((x) => x.callable).map((x) => x.title)
        return `扩展探测：已装 ${installed.length} 个；可直接调用 ${callable.length} 个${callable.length ? '（' + callable.join('、') + '）' : '（当前 EDA 无 external API，UI-only）'}`
      }
      if (r?.capabilities) {
        return `EDA 联调就绪：${r.capabilities.backend ?? '?'} 后端，${r.capabilities.canvas_api ? '可落图' : '写入 API 不可用'}`
      }
      if (Array.isArray(r?.placed)) {
        const missing = r?.missing_devices?.length ?? 0
        const foundNets = r?.netlist?.expected_found?.length ?? 0
        const totalNets = r?.netlist?.expected_nets ?? '?'
        return `EDA 落图${r?.partial ? '（部分）' : ''}：${r.placed.length} 器件，缺 ${missing} 个库型号，${r?.wires?.created ?? 0} 网络短线，网表 ${foundNets}/${totalNets} 网络命中`
      }
      if (r?.path && r?.valid) return r.valid.ok ? `截图有效：${r.path}` : `截图无效：${r.valid.error ?? '图像不可用'}`
      if (r?.project?.uuid) return `EDA 工程：${r.project.friendlyName ?? r.project.uuid}（${r?.counts?.pages ?? 0} 页）`
      if (r?.ok) return r?.note || 'EDA 操作完成'
      return r?.error || r?.next?.[0] || 'EDA 操作未完成（看 next / unsupported）'
    },
  },
  {
    name: 'pcb_team',
    description: 'PCB 多子智能体检查/规划：plan 先跑确定性审计并派 4 个规划审查子智能体（requirements/layout/routing/datasheet）；review 派 PCB/可制造性/项目总体 3 个独立评审子智能体，收集 reviews/*.json 后 fail-closed 合并；status 看最近团队结果。任何画板/改板先 plan，P6/P8 前必须 review；主 AI 自评不算。',
    parameters: OBJECT({
      project: PROJECT,
      action: {
        type: 'string',
        description: 'plan（多智能体规划审查）/ review（三独立评审）/ status',
        enum: ['plan', 'review', 'status'],
      },
      integrated: BOOL('目标是集成 MCU（如 STC32G LQFP48）；检查 J2 核心板座是否该删'),
      roles: STR('review 限定角色，逗号分隔：pcb,manufacturing,project；缺省全部'),
    }, ['project', 'action']),
    build: (a, cwd) => ['team', a.action === 'status' ? 'status' : 'plan',
      resolveProject(a.project, cwd)],
    timeoutMs: 900_000,
    summary: (r) => {
      if (r?.action === 'plan' || r?.tasks) {
        const errs = r?.errors?.length ?? 0
        return `团队规划：${r?.tasks?.length ?? 0} 个角色，${errs} 个阻塞 findings；${r?.merged?.ok ? '已合并' : '待评审'}`
      }
      if (r?.merged) {
        return r.merged.ok ? `三评审通过（${Object.keys(r.reviews || {}).length} 份）`
          : `三评审未通过：${(r.merged.problems || []).slice(0, 2).join('；')}`
      }
      if (r?.plan?.ok === false) return `团队检查：${r.plan.errors?.length ?? '?'} 个阻塞项`
      return r?.ok === false ? (r?.error || '团队任务未完成') : '团队状态已读取'
    },
  },
  {
    name: 'pcb_edit',
    description: '人工微调单颗器件：move/rotate/lock/unlock/list。移动/旋转会清空旧走线/过孔（布局变了旧铜失效），并先做板内/重叠复核；锁住的器件后续 pcb_place 不动。',
    parameters: OBJECT({
      project: PROJECT,
      action: { type: 'string', description: 'move / rotate / lock / unlock / list', enum: ['move', 'rotate', 'lock', 'unlock', 'list'] },
      ref: STR('器件位号，如 J20/U4'),
      x: NUM('move 的 X（mm）'),
      y: NUM('move 的 Y（mm）'),
      angle: NUM('rotate 的角度（度）'),
      lock: BOOL('lock 时是否锁定；缺省 true'),
      keep_routing: BOOL('保留旧走线（默认 false，移动后旧铜失效）'),
    }, ['project', 'action']),
    build: (a, cwd) => {
      const argv = ['edit', a.action, resolveProject(a.project, cwd)]
      if (a.ref) argv.push('--ref', a.ref)
      if (typeof a.x === 'number') argv.push('--x', String(a.x))
      if (typeof a.y === 'number') argv.push('--y', String(a.y))
      if (typeof a.angle === 'number') argv.push('--angle', String(a.angle))
      if (a.lock) argv.push('--lock')
      if (a.keep_routing) argv.push('--keep-routing')
      return argv
    },
    timeoutMs: 60_000,
    summary: (r) => r.ok
      ? (r.action === 'list' ? `器件 ${r.footprints?.length ?? 0} 颗` : `${r.ref} → (${r.x},${r.y}) ${r.angle}°${r.cleared_routing ? '，清旧铜 ' + r.cleared_routing : ''}`)
      : (r.error || '人工微调未完成'),
  },
  {
    name: 'pcb_rulebook',
    description: '检索内置《PCB Layout 设计规则手册》（943 页/44 章）：search 关键词、chapter 读整章、ack 签收、integrity 校验。手册需另置（PCB_FORGE_RULEBOOK）。',
    parameters: OBJECT({
      project: PROJECT,
      action: { type: 'string', description: 'search / chapter / ack / integrity', enum: ['search', 'chapter', 'ack', 'integrity'] },
      keyword: STR('search 关键词'),
      chapter: { type: 'integer', description: 'chapter 章号（1–47，缺 19/34/39）', minimum: 1, maximum: 47 },
    }, ['project', 'action']),
    build: (a, cwd) => {
      const argv = ['rulebook', resolveProject(a.project, cwd), a.action]
      if (a.keyword) argv.push('--keyword', a.keyword)
      if (typeof a.chapter === 'number') argv.push('--chapter', String(a.chapter))
      return argv
    },
    summary: (r) => {
      if (r.ok === false) return r.error?.message ? `手册不可用：${r.error.message}` : '手册不可用'
      if (Array.isArray(r.hits)) return `手册命中 ${r.hits.length} 条`
      if (typeof r.chars === 'number') return `已读第 ${r.chapter ?? '?'} 章（${r.chars} 字符）`
      if (Array.isArray(r.chapters)) return `手册完整：${r.chapters.length} 章`
      return r.acked ? '已签收' : '手册可用'
    },
  },
]

function resultSchema() {
  return {
    type: 'object',
    required: ['ok'],
    additionalProperties: true,
    properties: { ok: { type: 'boolean' } },
  }
}

/** 把结果压成「摘要 + 关键诊断」，避免模型只看到一句话却拿不到失败原因。 */
function describe(result) {
  const r = result ?? {}
  const lines = []
  const err = r.error
  if (typeof err === 'string' && err) lines.push(`错误：${err}`)
  else if (err?.message) lines.push(`错误：${err.message}`)
  for (const key of ['problems', 'issues', 'nets_failed', 'failing_gates', 'mismatch', 'missing']) {
    const v = r[key]
    if (Array.isArray(v) && v.length) {
      const items = v.slice(0, 5).map((x) => (typeof x === 'string' ? x : JSON.stringify(x)))
      lines.push(`${key}：${items.join(' | ')}${v.length > 5 ? ` …共 ${v.length} 条` : ''}`)
    }
  }
  const gates = r.gates
  if (gates && typeof gates === 'object') {
    const bad = Object.entries(gates)
      .filter(([, v]) => v && typeof v === 'object' && v.status && v.status !== 'pass')
      .map(([k, v]) => `${k}=${v.status}`)
    if (bad.length) lines.push(`门控：${bad.join(', ')}`)
  }
  const st = r.stats
  if (st && typeof st === 'object') {
    lines.push(
      `统计：${st.footprints ?? '?'} 器件 / ${st.nets ?? '?'} 网络 / ${st.tracks ?? '?'} 段走线 / ${st.vias ?? '?'} 过孔`,
    )
  }
  const route = r.route
  if (route && typeof route === 'object') {
    lines.push(`布线：${route.nets_routed ?? '?'}/${route.nets_total ?? '?'} 网络，${route.vias_added ?? 0} 孔`)
    if (route.partial) {
      lines.push(`分段：已停（${route.stopped_reason ?? 'paused'}），剩余 ${(route.remaining || []).length} 个网络；用 --resume 继续`)
    }
    if (Array.isArray(route.priority_top) && route.priority_top.length) {
      const top = route.priority_top.slice(0, 5).map((x) => `${x.net}(${x.category}:${x.priority})`)
      lines.push(`策略优先级：${top.join(' | ')}`)
    }
  }
  if (r.policy && typeof r.policy === 'object' && r.policy.methods) {
    lines.push(`策略方法：${r.policy.methods.join('+')}`)
  }
  const place = r.place
  if (place && typeof place === 'object') {
    lines.push(
      `布局：重叠 ${place.overlaps ?? '?'}，去耦 ${place.decoupled ?? 0}，HPWL ${place.hpwl_before ?? '?'}→${place.hpwl_after ?? '?'}`,
    )
  }
  const drc = r.drc?.counts
  if (drc) lines.push(`DRC：error ${drc.error ?? '?'} / warn ${drc.warn ?? '?'} / info ${drc.info ?? '?'}`)
  if (r.root && r.hits) {
    lines.push(`手册：${r.root.split(/[\\/]/).slice(-2).join('/')}`)
    for (const hit of (r.hits ?? []).slice(0, 3)) {
      lines.push(`- ${hit.file}:${hit.line} ${String(hit.text ?? '').slice(0, 80)}`)
    }
  }
  if (Array.isArray(r.chapters) && r.chapters.length) lines.push(`手册章节：${r.chapters.length} 章`)
  if (typeof r.chars === 'number') lines.push(`字符数 ${r.chars}`)
  if (r.independent !== undefined) lines.push(`评审独立性：${r.independent ? '是' : '否'}`)
  if (typeof r.summary === 'string' && r.summary && (r.reviews || r.independent !== undefined)) {
    lines.push(`评审：${r.summary}`)
  }
  const text = lines.join('\n')
  return text.length > 1200 ? `${text.slice(0, 1200)}…` : text
}

// ---------------------------------------------------------------------------
// 多子智能体：规划审查 / 三独立评审
// ---------------------------------------------------------------------------
const TEAM_REVIEW_ROLES = ['pcb', 'manufacturing', 'project']
const TEAM_CRITIC_ROLES = ['requirements', 'layout', 'routing', 'datasheet']

function rolePromptFile(role) {
  if (TEAM_REVIEW_ROLES.includes(role)) {
    return path.join(SKILL_DIR, 'prompts', `reviewer-${role === 'pcb' ? 'pcb' : role === 'manufacturing' ? 'manufacturing' : 'project'}.md`)
  }
  return path.join(SKILL_DIR, 'prompts', role === 'requirements' ? 'planner.md'
    : role === 'layout' ? 'placement-engineer.md'
    : role === 'routing' ? 'router.md' : 'datasheet-analyst.md')
}

function teamPrompt(role, project, cwd, kind) {
  const promptFile = rolePromptFile(role)
  const common = [
    `你是 DSH 的独立子智能体，角色：${role}。`,
    `工程目录：${project}`,
    `你的 cwd 是 ${cwd}；工程路径可直接读取。`,
    `先读角色说明：${promptFile}`,
    '再读工程事实文件：spec.yaml、parts.csv、board.json、checks/place.json、checks/drc.json、checks/route.json、reviews/*.json（只读自己的模板）。',
    '严禁修改 board.json、parts.csv、netlist.json、布局/布线结果；你只允许写自己的评审/审查 JSON。',
    '所有结论必须有证据：文件 + 位置/位号/坐标/规则号；没有证据就写 fail 或 findings，不许猜、不许伪造 pass。',
    '不要读其他评审人的 reviews/<role>.json，也不要互相商量；三份评审必须独立。',
  ].join('\n')
  if (kind === 'reviewer') {
    const n = role === 'pcb' ? 40 : role === 'manufacturing' ? 35 : 30
    return `${common}

任务：对 reviews/${role}.json 的每一项逐项给 verdict 和 evidence。
- 必答至少 ${n} 项；模板已由 pcb_team plan 生成。
- 只允许 verdict=pass；任何一项做不到 pass 就保留 fail 并在 problems 里说明，不要硬填 pass。
- 填完后把 reviewer 设为 "review-${role}"，summary 写一句结论，直接覆盖 reviews/${role}.json。
- 返回一段 JSON：{"role":"${role}","reviewer":"review-${role}","verdict":"pass|fail","problems":[]}。
`
  }
  return `${common}

任务：做 ${role} 规划审查，不改任何工程文件；只输出 findings。
- 检查范围：${role === 'requirements' ? '需求硬约束、接口闭合、核心板 vs 集成 MCU 是否自洽、缺失 datasheet/BOM' : role === 'layout' ? '大器件屏障、接口贴边、网络包络中的无关器件、keepout、板内/重叠、可布线性' : '失败网络是否留铜、进度是否真实、DRC/DFT、GND 铺铜、布线策略'}。
- 把结果写入 reviews/team-plan-${role}.json，格式：{"role":"${role}","findings":[{"id":"","severity":"error|warn","ref":"","msg":"","evidence":"文件:位置"}],"verdict":"pass|fail","summary":""}。
- 返回同样 JSON 摘要（不要贴大段文件）。
`
}

async function spawnTeamAgent(ctx, { role, kind, project, cwd, exec, label }) {
  if (!ctx?.subagents || typeof ctx.subagents.startActivation !== 'function') {
    throw new Error('subagents 服务不可用：无法派独立子智能体；请主 AI 用 subagent 工具按团队任务派发')
  }
  const parent = exec?.agent
  if (!parent) throw new Error('无法获取当前 agent：pcb_team 必须在会话工具调用里运行')
  const signal = exec?.signal ?? new AbortController().signal
  const name = `${kind === 'reviewer' ? 'review' : 'critic'}-${role}-${Date.now().toString(36).slice(-5)}`
  const activation = await ctx.subagents.startActivation({
    provider: 'spawn',
    name,
    label: label || `PCB ${kind} ${role}`,
    parent,
    cwd,
    signal,
    delivery: 'caller',
    prompt: [{ type: 'text', text: teamPrompt(role, project, cwd, kind) }],
  })
  try {
    const result = await activation.result
    return {
      name: activation.name,
      role,
      kind,
      stopReason: result?.stopReason,
      structured: result?.structured,
      text: typeof result?.text === 'string' ? result.text.slice(0, 4000)
        : typeof result?.finalText === 'string' ? result.finalText.slice(0, 4000) : undefined,
    }
  } finally {
    try { await activation.dispose?.() } catch { /* ignore */ }
  }
}

async function readJsonFile(file, fallback = null) {
  try { return JSON.parse(await readFile(file, 'utf8')) } catch { return fallback }
}

/** 任务树实时状态：面板轮询 reviews/team-status.json，不阻塞子智能体。 */
async function writeTeamStatus(project, data) {
  try {
    await mkdir(path.join(project, 'reviews'), { recursive: true })
    await writeFile(path.join(project, 'reviews', 'team-status.json'),
      JSON.stringify({ ...data, updatedAt: new Date().toISOString() }, null, 2), 'utf8')
  } catch { /* 状态文件写失败不影响主任务 */ }
}

/** Tool results must be lossless JSON: undefined / NaN / Infinity are not. */
function jsonSafe(value) {
  if (value === undefined) return null
  if (typeof value === 'number' && !Number.isFinite(value)) return null
  if (typeof value === 'bigint') return String(value)
  if (Array.isArray(value)) return value.map(jsonSafe)
  if (value && typeof value === 'object') {
    const out = {}
    for (const [k, v] of Object.entries(value)) {
      const safe = jsonSafe(v)
      if (safe !== undefined) out[k] = safe
    }
    return out
  }
  return value
}

async function runPcbTeam(ctx, args, exec, cwd) {
  const rawProject = args?.project ?? '.'
  const project = resolveProject(rawProject, cwd)
  const action = args?.action ?? 'plan'
  if (action === 'status') {
    const out = await runPcb(ctx, ['team', 'status', project], { cwd, timeoutMs: 60_000 })
    return { ...out, action }
  }
  if (action === 'review') {
    const base = await runPcb(ctx, ['team', 'plan', project,
      ...(args?.integrated ? ['--integrated'] : [])], { cwd, timeoutMs: 120_000 })
    if (!ctx?.subagents) {
      return { ok: false, action, error: 'subagents 服务不可用', plan: base,
        next: ['用主 AI 的 subagent 工具按 plan.tasks 分别派 3 个 reviewer'] }
    }
    const requested = String(args?.roles || '').split(',').map((s) => s.trim()).filter(Boolean)
    const roles = (requested.length ? requested : TEAM_REVIEW_ROLES)
      .filter((r) => TEAM_REVIEW_ROLES.includes(r))
    await writeTeamStatus(project, { action: 'review', phase: 'running',
      roles: Object.fromEntries(roles.map((r) => [r, 'running'])), startedAt: new Date().toISOString() })
    const results = await Promise.allSettled(roles.map((role) => spawnTeamAgent(ctx, {
      role, kind: 'reviewer', project, cwd, exec,
      label: `PCB ${role} 独立评审`,
    })))
    const agents = results.map((r, i) => r.status === 'fulfilled' ? r.value
      : { role: roles[i], kind: 'reviewer', error: String(r.reason?.message ?? r.reason) })
    const merged = await runPcb(ctx, ['team', 'merge', project], { cwd, timeoutMs: 120_000 })
    const mergedBody = merged?.merged ?? merged
    await writeTeamStatus(project, { action: 'review', phase: 'done',
      roles: Object.fromEntries(roles.map((r) => [r, merged?.ok ? 'pass' : 'fail'])),
      ok: merged?.ok === true, finishedAt: new Date().toISOString() })
    return { ok: merged?.ok === true, action, plan: base, agents, merged: mergedBody, team: merged }
  }

  // action=plan：先确定性审计，再派 3 个规划审查子智能体
  const base = await runPcb(ctx, ['team', 'plan', project,
    ...(args?.integrated ? ['--integrated'] : [])], { cwd, timeoutMs: 120_000 })
  if (!ctx?.subagents) {
    return { ok: false, action: 'plan', error: 'subagents 服务不可用', plan: base,
      next: ['用主 AI 的 subagent 工具按 plan.tasks 派发'] }
  }
  await writeTeamStatus(project, { action: 'plan', phase: 'running',
    roles: Object.fromEntries(TEAM_CRITIC_ROLES.map((r) => [r, 'running'])),
    startedAt: new Date().toISOString() })
  const results = await Promise.allSettled(TEAM_CRITIC_ROLES.map((role) => spawnTeamAgent(ctx, {
    role, kind: 'critic', project, cwd, exec,
    label: base?.ok ? `PCB ${role} 规划审查` : `PCB ${role} 阻塞项审查`,
  })))
  const agents = []
  const critics = {}
  for (let i = 0; i < results.length; i += 1) {
    const role = TEAM_CRITIC_ROLES[i]
    const r = results[i]
    const agent = r.status === 'fulfilled' ? r.value
      : { name: null, role, kind: 'critic', error: String(r.reason?.message ?? r.reason) }
    agents.push(agent)
    const file = path.join(project, 'reviews', `team-plan-${role}.json`)
    const written = await readJsonFile(file, null)
    critics[role] = written || (agent?.structured ?? null) || {
      ok: false, role, findings: [], verdict: 'fail',
      summary: agent?.error || '子智能体未写出审查文件',
    }
  }
  const plan = {
    ok: Object.values(critics).every((c) => c && c.verdict === 'pass' && !(c.findings || [])
      .some((f) => f.severity === 'error')),
    schema: 'pcbforge/team-critics/1',
    project,
    base,
    critics,
    agents,
  }
  await writeTeamStatus(project, {
    action: 'plan', phase: 'done',
    roles: Object.fromEntries(TEAM_CRITIC_ROLES.map((r) => [r,
      critics[r]?.verdict === 'pass' ? 'pass' : 'fail'])),
    ok: plan.ok, finishedAt: new Date().toISOString(),
  })
  try {
    await mkdir(path.join(project, 'reviews'), { recursive: true })
    await writeFile(path.join(project, 'reviews', 'team-plan.json'),
      JSON.stringify(plan, null, 2), 'utf8')
  } catch { /* 结果仍在返回值里 */ }
  return {
    ok: plan.ok && base?.ok !== false,
    action: 'plan',
    plan: base,
    tasks: base?.tasks || [],
    errors: base?.errors || [],
    findings: base?.findings || [],
    critics,
    agents,
    tree: base?.tree || null,
  }
}

function registerTools(ctx) {
  const offs = []
  for (const def of TOOL_DEFS) {
    const tool = {
      name: def.name,
      description: def.description,
      parameters: def.parameters,
      output: {
        schema: resultSchema(),
        // DSH 的 output.render 必须返回 ContentBlock[]（不是字符串）；
        // 返回字符串会在结果投影阶段报 `content.some is not a function`。
        render: (_args, result) => {
          let text
          try {
            text = def.summary(result ?? {})
          } catch {
            text = result?.ok === false ? '失败' : '完成'
          }
          const detail = describe(result)
          return [{ type: 'text', text: detail ? `${String(text)}\n${detail}` : String(text) }]
        },
      },
      execute: async (args, exec) => {
        const cwd = sessionCwd(exec, ctx)
        const argv = def.build(args ?? {}, cwd)
        const rawProject = (args ?? {}).project ?? (args ?? {}).dir
        const logDir = rawProject ? safeLogDir(resolveProject(rawProject, cwd)) : null
        const started = Date.now()
        // 先写一条 start：面板据此显示「AI 正在执行什么、已经跑了多久」
        if (logDir) {
          void appendAction(logDir, {
            ts: new Date().toISOString(),
            tool: def.name,
            phase: 'start',
            args: summarizeArgs(args),
          })
        }
        const out = def.name === 'pcb_team'
          ? await runPcbTeam(ctx, args ?? {}, exec, cwd)
          : def.name === 'pcb_route'
          ? await runRouteChunks(ctx, resolveProject((args ?? {}).project ?? '.', cwd), {
            res: (args ?? {}).res,
            policy: (args ?? {}).policy,
            time_budget: (args ?? {}).time_budget ?? 240,
            resume: (args ?? {}).resume,
            nets: (args ?? {}).nets,
            no_ripup: (args ?? {}).no_ripup,
            no_repair: (args ?? {}).no_repair,
          })
          : await runPcb(ctx, argv, { cwd, timeoutMs: def.timeoutMs })
        try {
          if (logDir) {
            void appendAction(logDir, {
              ts: new Date().toISOString(),
              tool: def.name,
              phase: 'end',
              args: summarizeArgs(args),
              ok: out?.ok !== false,
              ms: Date.now() - started,
              // 失败原因：error 可能是字符串/对象，退化用 hint，仍没有就明确写「未返回原因」
              error: (() => {
                const e = out?.error
                const m = typeof e === 'string' ? e : (e && (e.message || e.code)) || null
                return m || out?.hint || (out?.ok === false ? '工具返回 ok=false 但没给 error/hint' : null)
              })(),
              hint: out?.hint ?? null,
            })
          }
        } catch {
          /* 日志失败不影响结果 */
        }
        return def.name === 'pcb_team' ? jsonSafe(out) : out
      },
    }
    try {
      const off = ctx.tools.register(tool)
      if (typeof off === 'function') offs.push(off)
    } catch (err) {
      warn(ctx, `工具 ${def.name} 注册失败：${err?.message ?? err}`)
    }
  }
  return offs
}

// ---------------------------------------------------------------------------
// 技能注册
// ---------------------------------------------------------------------------
function readFrontmatter(source) {
  const match = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?/.exec(source)
  if (!match) return {}
  const out = {}
  for (const line of match[1].split(/\r?\n/)) {
    const kv = /^([A-Za-z0-9_-]+):\s*(.*)$/.exec(line)
    if (kv) out[kv[1]] = kv[2].trim()
  }
  return out
}

function registerSkill(ctx) {
  if (typeof ctx.skills?.register !== 'function') return () => {}
  if (!existsSync(SKILL_FILE)) {
    warn(ctx, `技能文件不存在：${SKILL_FILE}`)
    return () => {}
  }
  try {
    const source = readFileSync(SKILL_FILE, 'utf8')
    const fm = readFrontmatter(source)
    const body = source.replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n?/, '').trim()
    if (!fm.name || !fm.description) {
      warn(ctx, 'SKILL.md frontmatter 缺 name/description，跳过注册')
      return () => {}
    }
    const off = ctx.skills.register({
      name: fm.name,
      description: fm.description,
      ...(fm.whenToUse ? { whenToUse: fm.whenToUse } : {}),
      content: body,
      source: 'bundled',
      resourceBase: { kind: 'directory', path: SKILL_DIR },
    })
    log(ctx, `技能已注册：${fm.name}`)
    return typeof off === 'function' ? off : () => {}
  } catch (err) {
    warn(ctx, `技能注册失败：${err?.message ?? err}`)
    return () => {}
  }
}

// ---------------------------------------------------------------------------
// 入口
// ---------------------------------------------------------------------------
export function apply(ctx) {
  const offs = [registerSkill(ctx)]
  if (ctx.tools) {
    for (const off of registerTools(ctx)) offs.push(off)
  }
  try {
    offs.push(registerRoutes(ctx))
  } catch (err) {
    warn(ctx, `HTTP 路由注册失败（面板不可用）：${err?.message ?? err}`)
  }
  ctx.effect?.(() => () => {
    for (const off of offs.splice(0)) {
      try {
        off()
      } catch {
        /* ignore */
      }
    }
  })
}

// 供测试/诊断使用（不参与加载）
export const __internals = { TOOL_DEFS, readFrontmatter, parseJson, PY_ROOT, SKILL_FILE }
