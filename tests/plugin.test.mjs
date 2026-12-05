/**
 * 插件 JS 侧测试：不启动 DSH，用假 ctx 验证注册行为与工具表。
 *   node --test tests/
 */
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath, pathToFileURL } from 'node:url'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const mod = await import(pathToFileURL(path.join(ROOT, 'lib/index.js')).href)

function fakeCtx() {
  const tools = []
  const skills = []
  const effects = []
  return {
    tools: { register: (def) => { tools.push(def); return () => {} } },
    skills: { register: (def) => { skills.push(def); return () => {} } },
    effect: (fn) => { effects.push(fn) },
    logger: { info() {}, warn() {} },
    sessions: { get: () => ({ header: { cwd: ROOT } }) },
    _tools: tools,
    _skills: skills,
    _effects: effects,
  }
}

test('导出 name/inject/apply', () => {
  assert.equal(mod.name, 'pcb-forge')
  assert.ok(mod.inject.includes('tools'))
  assert.ok(mod.inject.includes('skills'))
  assert.equal(typeof mod.apply, 'function')
})

test('apply 注册 16+ 个 pcb_* 工具且参数完整', () => {
  const ctx = fakeCtx()
  mod.apply(ctx)
  assert.ok(ctx._tools.length >= 16, `只注册了 ${ctx._tools.length} 个`)
  for (const t of ctx._tools) {
    assert.match(t.name, /^pcb_/)
    assert.ok(t.description && t.description.length > 10)
    assert.equal(t.parameters?.type, 'object')
    assert.equal(typeof t.execute, 'function')
    assert.equal(t.output?.schema?.type, 'object')
    assert.equal(typeof t.output?.render, 'function')
  }
  const names = new Set(ctx._tools.map((t) => t.name))
  for (const need of ['pcb_status', 'pcb_place', 'pcb_route', 'pcb_drc', 'pcb_export', 'pcb_gate']) {
    assert.ok(names.has(need), `缺 ${need}`)
  }
})

test('技能注册带 frontmatter 与资源目录', () => {
  const ctx = fakeCtx()
  mod.apply(ctx)
  assert.equal(ctx._skills.length, 1)
  const skill = ctx._skills[0]
  assert.equal(skill.name, 'pcb-forge')
  assert.ok(skill.description.length > 20)
  assert.ok(skill.whenToUse, '缺 whenToUse')
  assert.equal(skill.source, 'bundled')
  assert.equal(skill.resourceBase.kind, 'directory')
  assert.ok(skill.content.includes('P0'))
  assert.ok(!skill.content.startsWith('---'), '正文不应带 frontmatter')
})

test('apply 返回清理函数', () => {
  const ctx = fakeCtx()
  mod.apply(ctx)
  assert.equal(ctx._effects.length, 1)
  const cleanup = ctx._effects[0]()
  assert.equal(typeof cleanup, 'function')
  cleanup() // 不应抛异常
})

test('工具在缺少 Python 时返回错误而不是抛异常', async () => {
  const ctx = fakeCtx()
  mod.apply(ctx)
  const status = ctx._tools.find((t) => t.name === 'pcb_status')
  const saved = process.env.PCB_FORGE_PYTHON
  process.env.PCB_FORGE_PYTHON = 'definitely-not-a-python-binary'
  try {
    const res = await status.execute({ project: '.' }, { agent: { session: { id: 's1' } } })
    assert.equal(res.ok, false)
    assert.ok(res.error?.message || res.error?.code)
  } finally {
    if (saved === undefined) delete process.env.PCB_FORGE_PYTHON
    else process.env.PCB_FORGE_PYTHON = saved
  }
})

test('引擎可执行：pcbforge version 返回 JSON', { skip: process.env.CI_SKIP_PY === '1' }, (t) => {
  const py = process.env.PCB_FORGE_PYTHON || (process.platform === 'win32' ? 'python' : 'python3')
  const r = spawnSync(py, ['-m', 'pcbforge', 'version'], {
    cwd: path.join(ROOT, 'python'),
    env: { ...process.env, PYTHONPATH: path.join(ROOT, 'python'), PYTHONUTF8: '1' },
    encoding: 'utf8',
    timeout: 60_000,
  })
  if (r.error?.code === 'EPERM' || r.status === null) {
    t.skip('沙箱不允许带管道的子进程（EPERM）；在 CI 或正常 shell 里会真实执行')
    return
  }
  assert.equal(r.status, 0, r.stderr)
  const out = JSON.parse(r.stdout.trim())
  assert.ok(out.version)
  assert.ok(Array.isArray(out.fab_profiles) && out.fab_profiles.length >= 3)
})

test('parseJson 容忍前后噪声', () => {
  const { parseJson } = mod.__internals
  assert.deepEqual(parseJson('{"a":1}'), { a: 1 })
  assert.deepEqual(parseJson('log line\n{"a":2}\n'), { a: 2 })
  assert.equal(parseJson('not json'), null)
  assert.equal(parseJson(''), null)
})

test('readFrontmatter 解析 name/description/whenToUse', () => {
  const { readFrontmatter } = mod.__internals
  const src = readFileSync(path.join(ROOT, 'skills/pcb-forge/SKILL.md'), 'utf8')
  const fm = readFrontmatter(src)
  assert.equal(fm.name, 'pcb-forge')
  assert.ok(fm.description.length > 20)
  assert.ok(fm.whenToUse)
})
