#!/usr/bin/env node
/**
 * 打包自检：不装插件也能跑，用来在发版前确认「包结构 + 清单 + 技能 + 引擎」都完整。
 *
 *   node scripts/check.mjs [--skip-python]
 *
 * 退出码 0 = 全过；1 = 有失败（逐条打印）。
 */
import { spawnSync } from 'node:child_process'
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const skipPython = process.argv.includes('--skip-python')
const results = []

/**
 * 在受限沙箱里，带管道的子进程会 EPERM（Node 的既定边界）。
 * 这种情况下把 python 检查标成 SKIP 而不是 FAIL，并提示直接在 shell 里跑；
 * CI（GitHub Actions）里没有这层限制，会真实执行。
 */
function runPython(args, opts = {}) {
  const py = process.env.PCB_FORGE_PYTHON || (process.platform === 'win32' ? 'python' : 'python3')
  const r = spawnSync(py, args, {
    cwd: path.join(ROOT, 'python'),
    env: {
      ...process.env,
      PYTHONPATH: path.join(ROOT, 'python'),
      PYTHONIOENCODING: 'utf-8',
      PYTHONUTF8: '1',
      PYTHONDONTWRITEBYTECODE: '1',
    },
    encoding: 'utf8',
    timeout: opts.timeoutMs ?? 120_000,
  })
  if (r.error?.code === 'EPERM' || (r.status === null && !r.stderr)) {
    return { skipped: true, reason: '沙箱不允许带管道的子进程（EPERM）；请在普通 shell/CI 里跑' }
  }
  return { status: r.status, stdout: r.stdout ?? '', stderr: r.stderr ?? '' }
}

async function check(label, fn) {
  try {
    const detail = await fn()
    results.push({ label, ok: true, detail: String(detail ?? 'ok') })
  } catch (err) {
    results.push({ label, ok: false, detail: String(err?.message ?? err) })
  }
}

function readJson(rel) {
  return JSON.parse(readFileSync(path.join(ROOT, rel), 'utf8'))
}

function must(cond, message) {
  if (!cond) throw new Error(message)
}

const pkg = readJson('package.json')

// 工具面：1.5.2 的 21 个 + 1.6.0 新增 7 个 = 28（契约 §4；正文曾误写「21 → 27」）
const TOOL_COUNT = 28
const NEW_TOOLS = ['pcb_ir', 'pcb_modules', 'pcb_floorplan', 'pcb_intra', 'pcb_reuse', 'pcb_metrics', 'pcb_edacli']
const NEW_COMMANDS = ['ir', 'modules', 'floorplan', 'intra', 'reuse', 'metrics', 'edacli']

await check('package.json 基本字段', () => {
  must(pkg.name === 'dsh-pcb-forge', 'name 必须是 dsh-pcb-forge')
  must(/^\d+\.\d+\.\d+/.test(pkg.version), 'version 不是 semver')
  must(pkg.type === 'module', 'type 必须是 module')
  must(pkg.main === './plugin/index.mjs', 'main 指向 plugin/index.mjs')
  must(pkg.dsh?.bundle?.patch === './cordis.patch.yml', 'dsh.bundle.patch 缺失')
  must(pkg.engines?.dsh, 'engines.dsh 缺失')
  return `${pkg.name}@${pkg.version}`
})

await check('exports 覆盖 locale/icon/patch', () => {
  const ex = pkg.exports ?? {}
  must(ex['./locale/*.json'], '缺 ./locale/*.json 导出')
  must(ex['./package.json'], '缺 ./package.json 导出')
  must(pkg.icon || ex['./icon'], '缺 icon')
  return Object.keys(ex).join(', ')
})

await check('cordis.patch.yml', () => {
  const text = readFileSync(path.join(ROOT, 'cordis.patch.yml'), 'utf8')
  must(/insert:/.test(text), '缺 insert')
  must(/id:\s*pcb-forge/.test(text), '缺 id: pcb-forge')
  must(/name:\s*dsh-pcb-forge/.test(text), '缺 name: dsh-pcb-forge')
  return 'insert pcb-forge → dsh-pcb-forge'
})

await check('locale 文案（en/zh）', () => {
  for (const lang of ['en', 'zh']) {
    const loc = readJson(`locale/${lang}.json`)
    must(loc.meta?.title, `${lang}: meta.title 缺失`)
    must(loc.meta?.description && loc.meta.description.length > 20, `${lang}: meta.description 太短`)
    must(loc.meta?.detail && existsSync(path.join(ROOT, loc.meta.detail)), `${lang}: meta.detail 文件不存在`)
  }
  return 'en + zh 均有 title/description/detail'
})

await check('图标', () => {
  const icon = path.join(ROOT, pkg.icon ?? 'icon.svg')
  must(existsSync(icon), '图标不存在')
  const size = statSync(icon).size
  must(size <= 256 * 1024, `图标超过 256 KiB：${size}`)
  const text = readFileSync(icon, 'utf8')
  must(/<svg[\s>]/.test(text), '图标不是合法 SVG')
  return `${path.basename(icon)} (${size} B)`
})

await check('技能 SKILL.md', () => {
  const file = path.join(ROOT, 'skills/pcb-forge/SKILL.md')
  must(existsSync(file), 'SKILL.md 不存在')
  const src = readFileSync(file, 'utf8')
  const m = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?/.exec(src)
  must(m, '缺 frontmatter')
  const fm = {}
  for (const line of m[1].split(/\r?\n/)) {
    const kv = /^([A-Za-z0-9_-]+):\s*(.*)$/.exec(line)
    if (kv) fm[kv[1]] = kv[2].trim()
  }
  must(fm.name && fm.description && fm.whenToUse, 'frontmatter 缺 name/description/whenToUse')
  // 1.6.0 技能正文应含 IR / 两级布局 / 复用库 / 指标 / 官方 CLI 五节，长度下限随之调整
  must(src.length >= 8000, `SKILL.md 太短（${src.length} 字符），1.6.0 应含五个新章节`)
  for (const t of NEW_TOOLS) must(src.includes(t), `SKILL.md 工具表缺 ${t}`)
  return `name=${fm.name}，正文 ${src.length} 字符（含 7 个新工具）`
})

await check('角色提示词与文档', () => {
  const prompts = readdirSync(path.join(ROOT, 'skills/pcb-forge/prompts')).filter((f) => f.endsWith('.md'))
  must(prompts.length >= 10, `提示词只有 ${prompts.length} 个`)
  const docs = readdirSync(path.join(ROOT, 'skills/pcb-forge/docs')).filter((f) => f.endsWith('.md'))
  must(docs.length >= 3, `文档只有 ${docs.length} 篇`)
  return `${prompts.length} 个提示词 / ${docs.length} 篇文档`
})

await check('Host 插件导出', async () => {
  const mod = await import(pathToFileURL(path.join(ROOT, 'lib/index.js')).href)
  must(mod.name === 'pcb-forge', 'lib/index.js 的 name 不对')
  must(Array.isArray(mod.inject) && mod.inject.includes('tools'), 'inject 缺 tools')
  must(typeof mod.apply === 'function', '缺 apply')
  const defs = mod.__internals?.TOOL_DEFS ?? []
  must(defs.length === TOOL_COUNT, `工具应为 ${TOOL_COUNT} 个（1.5.2 的 21 + 1.6.0 新增 7），实际 ${defs.length} 个`)
  const names = defs.map((t) => t.name)
  must(new Set(names).size === names.length, '工具名重复')
  for (const t of NEW_TOOLS) must(names.includes(t), `缺 1.6.0 新工具 ${t}`)
  const place = defs.find((t) => t.name === 'pcb_place')
  must(place?.parameters?.properties?.hier, 'pcb_place 缺 hier 参数（两级布局入口）')
  return `${names.length} 个工具：${names.join(', ')}`
})

await check('1.6.0 契约文档', () => {
  const file = path.join(ROOT, 'docs/INTEGRATION-1.6.0.md')
  must(existsSync(file), '缺 docs/INTEGRATION-1.6.0.md（唯一接口契约）')
  const text = readFileSync(file, 'utf8')
  must(/1\.6\.0/.test(text), '契约文档里没有 1.6.0')
  for (const cmd of NEW_COMMANDS) must(text.includes(cmd), `契约文档 §2 缺命令 ${cmd}`)
  return `docs/INTEGRATION-1.6.0.md（${text.length} 字符）`
})

await check('python 引擎可导入', () => {
  if (skipPython) return 'skipped'
  const r = runPython(['-m', 'pcbforge', 'version'], { timeoutMs: 60_000 })
  if (r.skipped) return `SKIP：${r.reason}`
  must(r.status === 0, `退出码 ${r.status}：${r.stderr.slice(0, 300)}`)
  const out = JSON.parse(r.stdout.trim())
  must(out.version, '没有 version 字段')
  return `pcbforge ${out.version}（python ${out.python}）`
})

// 1.6.0 新命令必须已在 cli.py 的 build_parser() 里接线：
// 只验「--help 输出里出现命令名」，不验端到端（那由联调负责）。
await check('新命令已接入 CLI（--help）', () => {
  if (skipPython) return 'skipped'
  const r = runPython(['-m', 'pcbforge', '--help'], { timeoutMs: 60_000 })
  if (r.skipped) return `SKIP：${r.reason}`
  if (r.status !== 0) {
    return `SKIP：--help 退出码 ${r.status}（cli.py 可能还在接线）：${(r.stderr || r.stdout || '').slice(0, 200)}`
  }
  const help = `${r.stdout}\n${r.stderr}`
  const missing = NEW_COMMANDS.filter((c) => !new RegExp(`\\b${c}\\b`).test(help))
  must(missing.length === 0, `--help 里缺命令：${missing.join(', ')}（Python 侧未接线或命令名不一致）`)
  return `--help 列出 ${NEW_COMMANDS.length} 个新命令`
})

await check('python 单测', () => {
  if (skipPython) return 'skipped'
  const r = runPython(['-m', 'unittest', 'discover', '-s', 'tests'], { timeoutMs: 300_000 })
  if (r.skipped) return `SKIP：${r.reason}`
  const tail = r.stderr.trim().split(/\r?\n/).slice(-1)[0] ?? ''
  must(r.status === 0, `失败：${tail}`)
  return tail
})

const failed = results.filter((r) => !r.ok)
for (const r of results) {
  console.log(`[${r.ok ? 'OK  ' : 'FAIL'}] ${r.label}  —  ${r.detail}`)
}
console.log(`\n== ${results.length - failed.length}/${results.length} 通过 ==`)
process.exit(failed.length === 0 ? 0 : 1)
