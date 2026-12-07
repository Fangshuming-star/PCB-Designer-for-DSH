/**
 * 面板纯函数测试（GitHub 风格贡献热力图）。
 *
 * 不启动 DSH、不启动浏览器：用 node:vm 执行 client.js，塞一个假的
 * window.__ModuleLoader__ 捕获 factory，再用极简 react mock 让 factory 真正执行，
 * 最后从 factory 末尾挂出来的 window.__pcbForgePanel 取纯函数做断言。
 *
 *   node --test tests/panel.test.mjs
 */
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import vm from 'node:vm'
import { fileURLToPath } from 'node:url'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const CLIENT = path.join(ROOT, 'client.js')
const SRC = readFileSync(CLIENT, 'utf8')

function loadPanel() {
  let captured = null
  const fakeWindow = {
    __ModuleLoader__: {
      load: (def) => {
        captured = def
      },
    },
  }
  // 极简 React：只需要让 factory 跑到「挂载纯函数」那一步，不渲染组件。
  const react = {
    createElement: (type, props, ...children) => ({ type, props, children }),
    useState: (init) => [typeof init === 'function' ? init() : init, () => {}],
    useEffect: () => {},
    useCallback: (fn) => fn,
  }
  const sandbox = {
    window: fakeWindow,
    console,
    // 面板本身不联网；测试里也不允许意外请求。
    fetch: async () => {
      throw new Error('面板测试不允许联网')
    },
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval: () => {},
  }
  vm.createContext(sandbox)
  vm.runInContext(SRC, sandbox, { filename: CLIENT })
  assert.ok(captured, 'client.js 没有调用 window.__ModuleLoader__.load')
  assert.equal(captured.id, 'dsh-pcb-forge')
  assert.equal(typeof captured.factory, 'function')
  const mod = captured.factory((id) => {
    assert.equal(id, 'react', '客户端只允许 require("react")')
    return react
  })
  assert.ok(fakeWindow.__pcbForgePanel, 'factory 没有挂载 window.__pcbForgePanel')
  return { fns: fakeWindow.__pcbForgePanel, mod }
}

const { fns, mod } = loadPanel()
const { buildHeatmapGrid, levelFor, tooltipText, dateKey } = fns

// vm 里造出来的 Array/Object 原型和宿主 realm 不同，deepStrictEqual 会误判；
// 统一先 JSON 化再比较（只用于结构相等的断言）。
const plain = (v) => JSON.parse(JSON.stringify(v))
function same(actual, expected, msg) {
  assert.deepEqual(plain(actual), plain(expected), msg)
}

// 2026-12-07 是周一；26 周窗口 = 2026-06-15（周一）… 2026-12-13（周日）。
const TODAY = new Date(2026, 11, 7)
const TODAY_KEY = '2026-12-07'

function cellsOf(grid) {
  const map = new Map()
  for (const col of grid.weeks) {
    for (const cell of col) if (cell) map.set(cell.date, cell)
  }
  return map
}

test('网格：7 行 × 26 周，首尾日期与星期行对齐', () => {
  const grid = buildHeatmapGrid([], 26, TODAY)
  assert.equal(grid.weeks.length, 26)
  for (const col of grid.weeks) {
    assert.equal(col.length, 7, '每列必须是周一…周日 7 行')
  }
  assert.equal(grid.weeks[0][0].date, '2026-06-15', '26 周窗口第一天')
  assert.equal(grid.weeks[25][0].date, TODAY_KEY, '最后一周周一是今天')
  // 行号 == 星期（周一 = 0 … 周日 = 6）
  for (const col of grid.weeks) {
    for (let row = 0; row < col.length; row++) {
      const cell = col[row]
      if (!cell) continue
      const [y, m, d] = cell.date.split('-').map(Number)
      assert.equal((new Date(y, m - 1, d).getDay() + 6) % 7, row, `${cell.date} 行号错位`)
    }
  }
  // 今天之后（本周剩余日）不该有格子
  const lastWeek = grid.weeks[25]
  for (let row = 1; row < 7; row++) assert.equal(lastWeek[row], null)
  // today 也接受 'YYYY-MM-DD' 字符串
  const sameGrid = buildHeatmapGrid([], 26, TODAY_KEY)
  assert.equal(sameGrid.weeks[25][0].date, TODAY_KEY)
})

test('周数参数：4 周窗口 = 今天往前 21 天；越界回退 26/53', () => {
  const grid = buildHeatmapGrid([], 4, TODAY)
  assert.equal(grid.weeks.length, 4)
  assert.equal(grid.weeks[0][0].date, '2026-11-16')
  assert.equal(grid.weeks[3][0].date, TODAY_KEY)
  for (const bad of [0, -5, NaN, 'x']) {
    assert.equal(buildHeatmapGrid([], bad, TODAY).weeks.length, 26)
  }
  assert.equal(buildHeatmapGrid([], 60, TODAY).weeks.length, 53)
})

test('色阶边界：0 / 1 / 2 / max，且永远落在 0..4', () => {
  assert.equal(levelFor(0, 10), 0)
  assert.equal(levelFor(0, 0), 0)
  assert.equal(levelFor(-2, 10), 0)
  assert.equal(levelFor(1, 10), 1) // 10% ≤ 25%
  assert.equal(levelFor(2, 10), 1) // 20%
  assert.equal(levelFor(3, 10), 2) // 30% > 25%
  assert.equal(levelFor(5, 10), 2) // 50%
  assert.equal(levelFor(6, 10), 3) // 60%
  assert.equal(levelFor(8, 10), 4) // 80%
  assert.equal(levelFor(10, 10), 4) // max
  assert.equal(levelFor(1, 0), 1) // 没有 max 但有活动：最浅一档
  assert.equal(levelFor('4', '4'), 4)
  for (const v of [-1, 0, 1, 2, 3, 4, 10, 99]) {
    const lv = levelFor(v, 10)
    assert.ok(lv >= 0 && lv <= 4, `level 越界：${lv}`)
  }
})

test('格子色阶跟随最大活动数（0/1/2/max）', () => {
  const days = [
    { date: '2026-12-07', count: 12 },
    { date: '2026-11-30', count: 6 },
    { date: '2026-11-16', count: 1 },
  ]
  const grid = buildHeatmapGrid(days, 4, TODAY)
  assert.equal(grid.maxCount, 12)
  assert.equal(grid.total, 19)
  const cells = cellsOf(grid)
  assert.equal(cells.get('2026-12-07').level, 4) // max
  assert.equal(cells.get('2026-11-30').level, 2) // 6/12 = 50%
  assert.equal(cells.get('2026-11-16').level, 1) // 1/12 ≈ 8%
  assert.equal(cells.get('2026-12-01').level, 0) // 无活动
  assert.equal(cells.get('2026-12-07').isToday, true)
  assert.equal(cells.get('2026-12-01').isToday, false)
})

test('空数据优雅降级：不抛错、全 0 级、月份标签仍存在', () => {
  for (const days of [[], null, undefined, 'oops', [{}], [null, { date: 'bad' }], [{ date: '2026-12-07' }]]) {
    const grid = buildHeatmapGrid(days, 26, TODAY)
    assert.equal(grid.weeks.length, 26)
    for (const col of grid.weeks) assert.equal(col.length, 7)
    assert.equal(grid.total, 0)
    assert.equal(grid.maxCount, 0)
    for (const col of grid.weeks) {
      for (const cell of col) {
        if (!cell) continue
        assert.equal(cell.count, 0)
        assert.equal(cell.level, 0)
      }
    }
    assert.ok(Array.isArray(grid.monthLabels))
  }
  // today 缺省时用「今天」，不抛错
  const auto = buildHeatmapGrid([], 26)
  assert.equal(auto.weeks.length, 26)
})

test('日期越界：窗口前后 + 坏日期都不计入总数', () => {
  const days = [
    { date: '2026-06-14', count: 5 }, // 窗口前一天
    { date: '2026-06-15', count: 2 }, // 窗口第一天
    { date: '2026-12-07', count: 12 }, // 今天
    { date: '2026-12-14', count: 7 }, // 今天之后
    { date: 'garbage', count: 99 },
    { count: 4 },
    null,
  ]
  const grid = buildHeatmapGrid(days, 26, TODAY)
  assert.equal(grid.total, 14, '只统计窗口内 2 + 12')
  assert.equal(grid.maxCount, 12)
  const cells = cellsOf(grid)
  assert.equal(cells.has('2026-06-14'), false)
  assert.equal(cells.has('2026-12-14'), false)
  assert.equal(cells.get(TODAY_KEY).count, 12)
})

test('tooltip：日期 + 次数 + 按种类构成（gate→export 顺序固定）', () => {
  const kinds = { gate: 3, drc: 2, place: 1, route: 1, review: 2, export: 3 }
  const text = tooltipText({ date: '2026-12-07', count: 12, kinds })
  assert.match(text, /^2026-12-07 · 12 次活动/)
  const parts = ['gate 3', 'drc 2', 'place 1', 'route 1', 'review 2', 'export 3']
  for (const part of parts) assert.ok(text.includes(part), `tooltip 缺 ${part}`)
  const idx = parts.map((p) => text.indexOf(p))
  assert.deepEqual(idx, idx.slice().sort((a, b) => a - b), '种类顺序不稳定')
  // 无 kinds 只输出首行
  assert.equal(tooltipText({ date: '2026-12-07', count: 0 }), '2026-12-07 · 0 次活动')
  // 0 计数不列；未知种类按补充列在已知种类之后
  assert.equal(tooltipText({ date: '2026-12-07', count: 2, kinds: { gate: 0, extra: 2 } }), '2026-12-07 · 2 次活动\nextra 2')
  // 坏输入
  assert.equal(tooltipText(null), '无活动数据')
  assert.equal(tooltipText('2026-12-07'), '无活动数据')
  assert.equal(tooltipText({ count: 1 }), '日期未知 · 1 次活动')
})

test('dateKey：字符串 / Date / 时间戳 / 坏值', () => {
  assert.equal(dateKey('2026-12-07'), '2026-12-07')
  assert.equal(dateKey('2026-12-07T23:59:00Z'), '2026-12-07')
  assert.equal(dateKey(new Date(2026, 11, 7, 15, 30)), '2026-12-07')
  assert.equal(dateKey(new Date(2026, 11, 7).getTime()), '2026-12-07')
  assert.equal(dateKey(''), '')
  assert.equal(dateKey('2026-13-01'), '')
  assert.equal(dateKey('not-a-date'), '')
  assert.equal(dateKey(null), '')
  assert.equal(dateKey(undefined), '')
  assert.equal(dateKey(NaN), '')
  assert.equal(dateKey({}), '')
})

test('月份标签：升序、在周列范围内、以「月」结尾', () => {
  const grid = buildHeatmapGrid([], 26, TODAY)
  assert.ok(grid.monthLabels.length >= 2)
  let prev = -1
  for (const m of grid.monthLabels) {
    assert.ok(m.index > prev, '月份标签必须递增')
    assert.ok(m.index >= 0 && m.index < grid.weeks.length, '月份标签越界')
    assert.match(m.label, /^\d{1,2}月$/)
    prev = m.index
  }
  const labels = grid.monthLabels.map((m) => m.label)
  for (const need of ['7月', '8月', '9月', '10月', '11月', '12月']) {
    assert.ok(labels.includes(need), `缺 ${need}（${labels.join(',')}）`)
  }
})

test('固定 level_scale [0,1,3,6,10] 分档（不按 max 分位数）', () => {
  const days = [
    { date: '2026-12-07', count: 14 },
    { date: '2026-12-06', count: 10 },
    { date: '2026-12-05', count: 6 },
    { date: '2026-12-04', count: 3 },
    { date: '2026-12-03', count: 1 },
    { date: '2026-12-02', count: 0 },
  ]
  const grid = buildHeatmapGrid(days, 3, TODAY_KEY, [0, 1, 3, 6, 10])
  const cells = cellsOf(grid)
  assert.equal(cells.get('2026-12-07').level, 4) // 14 ≥ 10
  assert.equal(cells.get('2026-12-06').level, 4) // 10
  assert.equal(cells.get('2026-12-05').level, 3) // 6
  assert.equal(cells.get('2026-12-04').level, 2) // 3
  assert.equal(cells.get('2026-12-03').level, 1) // 1
  assert.equal(cells.get('2026-12-02').level, 0) // 0
  // 不传 scale 时保持旧的「按 max 等比分档」，向后兼容
  assert.equal(cellsOf(buildHeatmapGrid(days, 3, TODAY_KEY)).get('2026-12-07').level, 4)
})

test('服务端窗口：range.end 在周一、26 周只有 176 天（末周仅 1 格）', () => {
  // 复刻 §3.7 的 range：2026-06-15（周一）→ 2026-12-07，共 176 天。
  const days = []
  for (let d = new Date(2026, 5, 15); dateKey(d) <= '2026-12-07'; d = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1)) {
    days.push({ date: dateKey(d), count: d.getDate() % 5 })
  }
  assert.equal(days.length, 176)
  const grid = buildHeatmapGrid(days, 26, '2026-12-07')
  assert.equal(grid.weeks.length, 26)
  assert.equal(grid.weeks[0][0].date, '2026-06-15')
  assert.equal(grid.weeks[25][0].date, '2026-12-07')
  for (let row = 1; row < 7; row++) assert.equal(grid.weeks[25][row], null)
  assert.equal(grid.total, days.reduce((n, x) => n + x.count, 0))
})

test('模块仍在 slots 上注册侧栏与主面板（加载结构不变）', () => {
  same(mod.inject, ['slots'])
  assert.equal(typeof mod.apply, 'function')
  const injected = []
  const registered = []
  const ctx = {
    slots: {
      inject: (name, fn) => {
        injected.push(name)
        fn()
      },
      register: (slot, comp) => {
        registered.push({ slot, comp })
        return () => {}
      },
    },
  }
  mod.apply(ctx)
  same(injected, ['sidebar.panellist', 'main'])
  assert.equal(registered.length, 2)
  assert.equal(registered[0].slot.id, 'pcb-forge')
  assert.equal(registered[1].slot.key, 'pcb-forge')
  for (const r of registered) assert.equal(typeof r.comp, 'function')
})
