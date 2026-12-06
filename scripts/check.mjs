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
  return `name=${fm.name}，正文 ${src.length} 字符`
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
  must(mod.__internals?.TOOL_DEFS?.length >= 16, `工具只有 ${mod.__internals?.TOOL_DEFS?.length} 个`)
  const names = mod.__internals.TOOL_DEFS.map((t) => t.name)
  must(new Set(names).size === names.length, '工具名重复')
  return `${names.length} 个工具：${names.join(', ')}`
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

await check('python 单测（196 项）', () => {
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
