/**
 * dsh-pcb-forge 客户端面板（左侧导航「PCB Forge」整页）
 *
 * v1.6.0：首屏改为 GitHub 贡献热力图形（深色主题）。
 *  - 活动数据只读 /api/pcb-forge/state 的 activity 字段（契约 docs/INTEGRATION-1.6.0.md
 *    §3.7）：days[{date,count,level,kinds}] / total / streak / recent / level_scale；
 *    缺字段或空数据一律降级为空态提示，不抛错、不白屏；
 *  - 7 行（周一…周日）× 26 周列方格、5 级 GitHub 深色色阶、月份/星期标签、
 *    悬浮 tooltip、点击某天筛选「最近事件」、底部图例 + 总数/连续天数；
 *  - 保留 v1.4.0 的全部能力：门控图 / 网络拓扑 / 器件-网络关系矩阵 / DRC 热力 /
 *    策略雷达 / 优先级条形图（Host 侧 Python 自绘 SVG，离线，不引图表库）；
 *  - 布线策略：方法勾选 + 六轴滑条 + 拖拽排序；POST 保存到 board.json.route.policy，
 *    下一次 pcb_route 生效；
 *  - 布线进度：读 checks/route-progress.json，显示 done/total、当前网络、ETA，可取消；
 *  - 三视图渲染、JLC 工作流按钮（schematic/pcb/both）、停止/刷新；
 *  - 没有 renders 时显示「先跑 pcb_render」空态，不把 404 当图片渲染成破图。
 *
 * 数据全部走 Host 插件注册的同源路由；不联网、不引 CSS、不引第三方库，
 * 全部 inline style；React 来自宿主模块表。纯函数挂在 window.__pcbForgePanel 供
 * tests/panel.test.mjs 读取。
 */
window.__ModuleLoader__.load({
  id: 'dsh-pcb-forge',
  factory(require) {
    const React = require('react')
    const h = React.createElement
    const { useCallback, useEffect, useState } = React

    // GitHub 深色调色板：全页统一，卡片/边框/文字/主色都从这里取。
    const GH = {
      bg: '#0d1117',
      card: '#161b22',
      line: '#30363d',
      lineSoft: '#21262d',
      text: '#c9d1d9',
      dim: '#8b949e',
      title: '#f0f6fc',
      accent: '#58a6ff',
      green: '#3fb950',
      red: '#f85149',
      orange: '#d29922',
      purple: '#bc8cff',
      teal: '#39c5cf',
    }
    const C = {
      pass: GH.green,
      fail: GH.red,
      blocked: GH.orange,
      stale: '#bb8009',
      pending: '#6e7681',
      run: GH.accent,
      ink: GH.text,
      dim: GH.dim,
    }
    const S = {
      root: { display: 'flex', flexDirection: 'column', gap: 12, padding: 14, height: '100%', overflow: 'auto', fontSize: 12, color: GH.text, background: GH.bg, colorScheme: 'dark' },
      hdr: { display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap' },
      title: { fontWeight: 700, fontSize: 16, letterSpacing: 0.2, color: GH.title },
      sub: { color: GH.dim, fontSize: 11, marginTop: 2 },
      btn: { border: `1px solid ${GH.line}`, background: GH.lineSoft, color: GH.text, borderRadius: 6, padding: '4px 10px', cursor: 'pointer', fontSize: 11, lineHeight: 1.5 },
      btnPri: { border: '1px solid #1f6feb', background: '#1f6feb', color: '#ffffff', borderRadius: 6, padding: '4px 10px', cursor: 'pointer', fontSize: 11, fontWeight: 600, lineHeight: 1.5 },
      btnDanger: { border: '1px solid #da3633', background: 'rgba(218,54,51,0.12)', color: '#ff7b72', borderRadius: 6, padding: '4px 10px', cursor: 'pointer', fontSize: 11, lineHeight: 1.5 },
      row: { display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' },
      tab: { border: `1px solid ${GH.line}`, background: GH.bg, color: GH.text, borderRadius: 999, padding: '3px 11px', cursor: 'pointer', fontSize: 11 },
      tabOn: { border: '1px solid #1f6feb', background: 'rgba(31,111,235,0.18)', color: GH.title, borderRadius: 999, padding: '3px 11px', cursor: 'pointer', fontSize: 11, fontWeight: 600 },
      sec: { border: `1px solid ${GH.line}`, borderRadius: 10, padding: 12, display: 'flex', flexDirection: 'column', gap: 10, background: GH.card },
      secT: { fontWeight: 700, fontSize: 12.5, display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, color: GH.title, flexWrap: 'wrap' },
      muted: { color: GH.dim },
      mono: { fontFamily: 'ui-monospace, SFMono-Regular, Consolas, monospace', fontSize: 10.5, color: GH.dim },
      img: { width: '100%', borderRadius: 8, border: `1px solid ${GH.line}`, background: '#010409', display: 'block' },
      empty: { border: `1px dashed ${GH.line}`, borderRadius: 10, padding: '22px 14px', textAlign: 'center', color: GH.dim, display: 'flex', flexDirection: 'column', gap: 8, alignItems: 'center', background: GH.card },
      card: { display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(82px,1fr))', gap: 8 },
      metric: { border: `1px solid ${GH.line}`, borderRadius: 8, padding: '7px 9px', background: GH.bg },
      metT: { fontSize: 10, color: GH.dim },
      metV: { fontSize: 17, fontWeight: 700, marginTop: 1 },
      grid10: { display: 'grid', gridTemplateColumns: 'repeat(10,1fr)', gap: 4, minWidth: 420 },
      gate: { borderRadius: 6, padding: '5px 4px', textAlign: 'center', border: '1px solid', fontSize: 10, cursor: 'help' },
      svgBox: { background: '#ffffff', borderRadius: 8, overflow: 'hidden', minHeight: 40 },
      item: { borderLeft: `3px solid ${GH.line}`, paddingLeft: 8, marginBottom: 6, lineHeight: 1.45 },
      err: { color: '#ff7b72', whiteSpace: 'pre-wrap' },
      chip: { display: 'inline-flex', alignItems: 'center', gap: 5, border: `1px solid ${GH.line}`, borderRadius: 999, padding: '2px 8px', fontSize: 10.5, background: GH.bg },
      slider: { width: '100%', accentColor: GH.accent },
      dragRow: { display: 'flex', alignItems: 'center', gap: 6, border: `1px solid ${GH.line}`, background: GH.bg, borderRadius: 6, padding: '4px 7px', marginBottom: 4, cursor: 'grab', fontSize: 11 },
      lane: { border: `1px solid ${GH.line}`, borderRadius: 8, padding: 8, background: GH.bg },
      bar: { height: 8, background: GH.lineSoft, borderRadius: 999, overflow: 'hidden' },
      barFill: { height: '100%', background: `linear-gradient(90deg,${GH.accent},${GH.green})` },
      table: { width: '100%', borderCollapse: 'collapse', fontSize: 10.5 },
      th: { textAlign: 'left', color: GH.dim, fontWeight: 500, padding: '3px 5px', borderBottom: `1px solid ${GH.line}` },
      td: { padding: '3px 5px', borderBottom: `1px solid ${GH.lineSoft}`, color: GH.text },
      // ---- 贡献热力图 ----
      heat: { display: 'flex', gap: 12, flexWrap: 'wrap', alignItems: 'flex-start' },
      heatMain: { flex: '1 1 520px', minWidth: 300, display: 'flex', flexDirection: 'column', gap: 6 },
      heatScroll: { overflowX: 'auto', paddingBottom: 2 },
      heatBody: { display: 'flex', gap: 3, alignItems: 'flex-start', minWidth: 'max-content' },
      weekCol: { display: 'flex', flexDirection: 'column', gap: 3 },
      monthRow: { display: 'flex', gap: 3, alignItems: 'flex-end', height: 14, paddingLeft: 25, minWidth: 'max-content' },
      monthCell: { fontSize: 9.5, color: GH.dim, whiteSpace: 'nowrap' },
      weekdayLabel: { width: 22, height: 12, lineHeight: '12px', fontSize: 9, color: GH.dim, textAlign: 'left' },
      legend: { display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', fontSize: 10.5, color: GH.dim },
      heatCell: { boxSizing: 'border-box', borderRadius: 2 },
      recent: { flex: '1 1 280px', minWidth: 240, maxHeight: 268, overflow: 'auto', display: 'flex', flexDirection: 'column', gap: 4 },
      recentRow: { border: `1px solid ${GH.line}`, borderRadius: 6, padding: '5px 7px', background: GH.bg, display: 'flex', flexDirection: 'column', gap: 2 },
      tip: { position: 'fixed', zIndex: 99, maxWidth: 300, padding: '6px 8px', background: GH.card, border: `1px solid ${GH.line}`, borderRadius: 6, boxShadow: '0 8px 24px rgba(1,4,9,0.65)', fontSize: 10.5, color: GH.text, whiteSpace: 'pre-line', pointerEvents: 'none' },
    }

    const DEFAULT_POLICY = {
      methods: ['astar', 'ripup', 'neckdown', 'via_min'],
      weights: { via: 4, length: 3, layer: 2, congestion: 2, cross_talk: 1, thermal: 1 },
      order: {
        place: ['power', 'high_speed', 'analog', 'digital', 'io'],
        nets: ['diffpair', 'clock', 'power', 'high_current', 'analog', 'gpio'],
      },
    }
    const METHODS = [
      ['astar', 'A* 波前', '核心寻路；关闭后只用直线/L 折线'],
      ['ripup', '拆线重布', '失败时拆挡路异网再试'],
      ['neckdown', '细间距降宽', '失败后降线宽重试（间距仍按网络类）'],
      ['diffpair', '差分对', '成对网络相邻排队，减少被隔开'],
      ['length_first', '长度优先', '同车道长线提前，长度项加权'],
      ['via_min', '少过孔', '提高换层代价，优先单层走通'],
    ]
    const WEIGHTS = [
      ['via', '过孔'], ['length', '长度'], ['layer', '换层'],
      ['congestion', '拥挤'], ['cross_talk', '串扰'], ['thermal', '热'],
    ]
    const CAT_LABEL = {
      diffpair: '差分对', clock: '时钟/高速', power: '电源', high_current: '大电流',
      analog: '模拟', gpio: 'GPIO', high_speed: '高速', digital: '数字', io: 'IO',
    }
    const PLACE_LABEL = { power: '电源/功率', high_speed: '高速', analog: '模拟', digital: '数字', io: 'IO/连接器' }

    // ==================================================================
    // 纯函数：热力图 / 色阶 / tooltip / 日期。提到 factory 顶层便于测试，
    // factory 末尾再挂到 window.__pcbForgePanel（见文件尾部），node 侧可读。
    // 约定与 docs/INTEGRATION-1.6.0.md §3.7 一致：
    //   activity = { days:[{date,count,level,kinds}], total, streak:{current,longest}, recent }
    // ==================================================================
    const LEVEL_COLORS = ['#161b22', '#0e4429', '#006d32', '#26a641', '#39d353']
    // 预生成「5 级 × 3 态」格子样式（182 格共享 15 个对象，不给每格新建 style）。
    const HEAT_CELL_BASE = { boxSizing: 'border-box', borderRadius: 2, width: 12, height: 12, cursor: 'pointer' }
    const HEAT_CELL_STYLES = LEVEL_COLORS.map((background) => ({
      normal: { ...HEAT_CELL_BASE, background: background, border: `1px solid ${GH.lineSoft}` },
      today: { ...HEAT_CELL_BASE, background: background, border: `1px solid ${GH.dim}` },
      selected: { ...HEAT_CELL_BASE, background: background, border: `1px solid ${GH.title}` },
    }))
    const HEAT_EMPTY_CELL = { width: 12, height: 12 }
    const KIND_ORDER = ['gate', 'drc', 'place', 'route', 'review', 'export']
    const KIND_LABELS = { gate: '门控', drc: 'DRC', place: '布局', route: '布线', review: '评审', export: '导出' }
    const KIND_COLORS = { gate: '#58a6ff', drc: '#f85149', place: '#3fb950', route: '#bc8cff', review: '#d29922', export: '#39c5cf' }
    const WEEKDAY_ROWS = ['一', '二', '三', '四', '五', '六', '日']
    const DEFAULT_WEEKS = 26
    const MAX_WEEKS = 53

    function pad2(n) {
      return String(n).padStart(2, '0')
    }

    // 任意输入（'2026-12-07' / Date / 毫秒时间戳）→ 'YYYY-MM-DD'；坏输入返回 ''。
    function dateKey(d) {
      if (d == null) return ''
      if (typeof d === 'string') {
        const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(d.trim())
        if (!m) return ''
        const mo = Number(m[2])
        const da = Number(m[3])
        if (mo < 1 || mo > 12 || da < 1 || da > 31) return ''
        return `${m[1]}-${m[2]}-${m[3]}`
      }
      let dt = null
      if (typeof d === 'number') {
        if (!Number.isFinite(d)) return ''
        dt = new Date(d)
      } else if (typeof d === 'object' && typeof d.getTime === 'function') {
        const t = d.getTime()
        if (typeof t !== 'number' || !Number.isFinite(t)) return ''
        dt = new Date(t)
      } else {
        return ''
      }
      if (Number.isNaN(dt.getTime())) return ''
      return `${dt.getFullYear()}-${pad2(dt.getMonth() + 1)}-${pad2(dt.getDate())}`
    }

    // 宽松转换为「本地当天零点」的 Date；失败返回 null。
    function toDate(v) {
      if (v == null) return null
      if (typeof v === 'string') {
        const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(v.trim())
        if (!m) return null
        const dt = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]))
        return Number.isNaN(dt.getTime()) ? null : dt
      }
      let dt = null
      if (typeof v === 'number') {
        if (!Number.isFinite(v)) return null
        dt = new Date(v)
      } else if (typeof v === 'object' && typeof v.getTime === 'function') {
        const t = v.getTime()
        if (typeof t !== 'number' || !Number.isFinite(t)) return null
        dt = new Date(t)
      } else {
        return null
      }
      if (Number.isNaN(dt.getTime())) return null
      return new Date(dt.getFullYear(), dt.getMonth(), dt.getDate())
    }

    function addDays(base, n) {
      const d = new Date(base.getFullYear(), base.getMonth(), base.getDate())
      d.setDate(d.getDate() + n)
      return d
    }

    // 0 = 无活动；1..4 = GitHub 五级色阶（按当周窗口内最大活动数等比分档）。
    function levelFor(count, max) {
      const n = Number(count)
      const m = Number(max)
      if (!Number.isFinite(n) || n <= 0) return 0
      if (!Number.isFinite(m) || m <= 0) return 1
      const ratio = n / m
      if (ratio <= 0.25) return 1
      if (ratio <= 0.5) return 2
      if (ratio <= 0.75) return 3
      return 4
    }

    // 悬浮 tooltip 文案：首行「日期 · N 次活动」，次行按种类列计数（gate/drc/...）。
    function tooltipText(day) {
      if (!day || typeof day !== 'object') return '无活动数据'
      const key = dateKey(day.date)
      const count = Math.max(0, Math.floor(Number(day.count) || 0))
      const head = `${key || '日期未知'} · ${count} 次活动`
      const kinds = day.kinds && typeof day.kinds === 'object' ? day.kinds : null
      if (!kinds) return head
      const parts = []
      const seen = new Set()
      const pushKind = (k) => {
        seen.add(k)
        const v = Math.max(0, Math.floor(Number(kinds[k]) || 0))
        if (v > 0) parts.push(`${k} ${v}`)
      }
      for (const k of KIND_ORDER) {
        if (Object.prototype.hasOwnProperty.call(kinds, k)) pushKind(k)
      }
      for (const k of Object.keys(kinds)) {
        if (!seen.has(k)) pushKind(k)
      }
      if (!parts.length) return head
      return `${head}\n${parts.join(' · ')}`
    }

    // 事件时间（秒或毫秒时间戳）→ 当天日期键，用于「点击某天筛选最近事件」。
    function eventDateKey(ev) {
      if (!ev || typeof ev !== 'object') return ''
      const direct = dateKey(ev.date)
      if (direct) return direct
      const n = Number(ev.ts)
      if (!Number.isFinite(n) || n <= 0) return ''
      return dateKey(n > 1e12 ? n : n * 1000)
    }

    function fmtClock(ts) {
      const n = Number(ts)
      if (!Number.isFinite(n) || n <= 0) return '--:--'
      const d = new Date(n > 1e12 ? n : n * 1000)
      if (Number.isNaN(d.getTime())) return '--:--'
      return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`
    }

    // 固定刻度色阶（activity.level_scale，如 [0,1,3,6,10]）：0 保持空档，
    // 其余阈值是「达到即进一档」的下界，最多 4 档。不同工程的图因此可比。
    function levelFromScale(count, scale) {
      const n = Math.floor(Number(count) || 0)
      if (n <= 0) return 0
      const thresholds = Array.isArray(scale)
        ? scale.map((x) => Number(x)).filter((x) => Number.isFinite(x) && x > 0).sort((a, b) => a - b)
        : []
      if (!thresholds.length) return 1
      let level = 0
      for (const t of thresholds) {
        if (n >= t) level += 1
      }
      return Math.max(1, Math.min(4, level))
    }

    // 生成 GitHub 风格贡献网格。
    //   days  : activity.days（坏数据/缺字段会被跳过，不抛错）
    //   weeks : 列数（默认 26，上限 53）
    //   today : 网格最后一天所在周的基准日（'YYYY-MM-DD' / Date / 时间戳）
    //   scale : 可选，activity.level_scale 固定色阶；缺省按 max 等比分档
    // 返回 { weeks:[[cell|null × 7]], monthLabels:[{index,label}], maxCount, total }
    //   cell = { date, count, level, kinds, isToday, inRange }
    //   未来日（今天之后）为 null，渲染成空白格。
    function buildHeatmapGrid(days, weeks, today, scale) {
      const want = Math.floor(Number(weeks))
      const nWeeks = Number.isFinite(want) && want > 0 ? Math.min(MAX_WEEKS, want) : DEFAULT_WEEKS
      const list = Array.isArray(days) ? days : []
      const byKey = new Map()
      for (const d of list) {
        if (!d || typeof d !== 'object') continue
        const k = dateKey(d.date)
        if (!k) continue
        const count = Math.max(0, Math.floor(Number(d.count) || 0))
        const kinds = d.kinds && typeof d.kinds === 'object' ? d.kinds : {}
        const prev = byKey.get(k)
        if (prev) {
          prev.count += count
          for (const kk of Object.keys(kinds)) {
            prev.kinds[kk] = Math.max(0, Math.floor(Number(prev.kinds[kk]) || 0)) + Math.max(0, Math.floor(Number(kinds[kk]) || 0))
          }
        } else {
          const clean = {}
          for (const kk of Object.keys(kinds)) clean[kk] = Math.max(0, Math.floor(Number(kinds[kk]) || 0))
          byKey.set(k, { date: k, count, kinds: clean })
        }
      }
      const base = toDate(today) || new Date()
      const end = new Date(base.getFullYear(), base.getMonth(), base.getDate())
      const todayKey = dateKey(end)
      const dow = (end.getDay() + 6) % 7 // 周一 = 0 … 周日 = 6
      const endOfWeek = addDays(end, 6 - dow) // 网格最后一列结束于本周周日
      const start = addDays(endOfWeek, -(nWeeks * 7 - 1))
      const grid = []
      let maxCount = 0
      for (let w = 0; w < nWeeks; w++) {
        const col = []
        for (let r = 0; r < 7; r++) {
          const dt = addDays(start, w * 7 + r)
          if (dt.getTime() > end.getTime()) {
            col.push(null)
            continue
          }
          const k = dateKey(dt)
          const hit = byKey.get(k)
          const count = hit ? hit.count : 0
          if (count > maxCount) maxCount = count
          col.push({
            date: k,
            count,
            level: 0,
            kinds: hit ? hit.kinds : {},
            isToday: k === todayKey,
            inRange: true,
          })
        }
        grid.push(col)
      }
      const scaleArr = Array.isArray(scale)
        ? scale.map((x) => Number(x)).filter((x) => Number.isFinite(x) && x > 0).sort((a, b) => a - b)
        : []
      let total = 0
      for (const col of grid) {
        for (const cell of col) {
          if (!cell) continue
          total += cell.count
          cell.level = cell.count > 0 && scaleArr.length
            ? levelFromScale(cell.count, scaleArr)
            : levelFor(cell.count, maxCount)
        }
      }
      // 月份标签：月份变化时在对应周列打标；离上一个标签太近（<3 周）就不重复打。
      const monthLabels = []
      let lastMonth = -1
      let lastIndex = -100
      for (let w = 0; w < nWeeks; w++) {
        const first = addDays(start, w * 7)
        const m = first.getMonth()
        if (m !== lastMonth) {
          lastMonth = m
          if (w - lastIndex >= 3) {
            monthLabels.push({ index: w, label: `${m + 1}月` })
            lastIndex = w
          }
        }
      }
      return { weeks: grid, monthLabels, maxCount, total }
    }

    async function getJson(url, opts) {
      const r = await fetch(url, { credentials: 'include', headers: { accept: 'application/json' }, ...(opts || {}) })
      const text = await r.text()
      let data
      try {
        data = JSON.parse(text)
      } catch {
        throw new Error(`${url} 返回非 JSON（HTTP ${r.status}）`)
      }
      if (!r.ok || data.ok === false) {
        const msg = data?.error?.message || data?.error || `HTTP ${r.status}`
        const err = new Error(typeof msg === 'string' ? msg : JSON.stringify(msg))
        err.data = data
        throw err
      }
      return data
    }

    function usePanel() {
      const [state, setState] = useState(null)
      const [err, setErr] = useState(null)
      const [busy, setBusy] = useState('')
      const [last, setLast] = useState(null)
      const [tick, setTick] = useState(0)
      const [view, setView] = useState('composite')
      const load = useCallback(async () => {
        try {
          const next = await getJson('/api/pcb-forge/state')
          setState(next)
          setErr(null)
        } catch (e) {
          setErr(String(e && e.message ? e.message : e))
        }
      }, [])
      useEffect(() => {
        void load()
        const t = setInterval(() => void load(), 6000)
        return () => clearInterval(t)
      }, [load])
      const run = useCallback(async (task, extra) => {
        setBusy(task)
        setLast({ task, ok: null, msg: `正在执行 ${task}…` })
        try {
          const data = await getJson('/api/pcb-forge/run', {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ task, project: state?.root, ...(extra || {}) }),
          })
          setTick((n) => n + 1)
          const brief = data && (data.error || data.hint || data.summary || data.message)
            || (data && data.ok === false ? '失败' : '完成')
          setLast({ task, ok: data ? data.ok !== false : true, msg: `${task}：${String(brief).slice(0, 300)}` })
          setErr(null)
          void load()
          return data
        } catch (e) {
          const msg = String(e && e.message ? e.message : e)
          setErr(msg)
          setLast({ task, ok: false, msg: `${task} 失败：${msg}` })
          return null
        } finally {
          setBusy('')
          void load()
        }
      }, [load, state?.root])
      const cancel = useCallback(async () => {
        try {
          await getJson('/api/pcb-forge/cancel', {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ project: state?.root }),
          })
        } catch (e) {
          setErr(String(e && e.message ? e.message : e))
        }
      }, [state?.root])
      return { state, err, busy, last, view, setView, load, run, cancel, tick }
    }

    function Svg({ html, height }) {
      if (!html) return null
      return h('div', { style: { ...S.svgBox, height: height || undefined }, dangerouslySetInnerHTML: { __html: html } })
    }

    function Empty({ title, hint, action, actionLabel }) {
      return h('div', { style: S.empty },
        h('div', { style: { fontWeight: 600, color: GH.title } }, title),
        hint ? h('div', { style: { fontSize: 11 } }, hint) : null,
        action ? h('button', { style: S.btnPri, onClick: action }, actionLabel || '运行') : null)
    }

    // 首屏：GitHub 贡献样式活动热力图（7 行 × 26 周 + 悬浮 tooltip + 点击筛选最近事件）。
    // 数据只来自 state.activity（契约 §3.7）；缺字段 / 空数据降级为空态，不抛错。
    function HeatmapCard({ activity }) {
      const act = activity && typeof activity === 'object' ? activity : {}
      const days = Array.isArray(act.days) ? act.days : []
      const recent = Array.isArray(act.recent) ? act.recent : []
      const range = act.range && typeof act.range === 'object' ? act.range : {}
      // 服务端窗口：range.end 是窗口最后一天（今天），range.weeks 通常 26；
      // 末列固定在 end 所在周，今天之后的格子留空 —— 不假设 days.length == 7×weeks。
      const weeksCount = Number.isFinite(Number(range.weeks)) && Number(range.weeks) > 0
        ? Math.floor(Number(range.weeks))
        : DEFAULT_WEEKS
      const grid = buildHeatmapGrid(days, weeksCount, range.end || new Date(), act.level_scale)
      const [selected, setSelected] = useState('')
      const [hover, setHover] = useState(null)
      const total = Number.isFinite(Number(act.total)) ? Number(act.total) : grid.total
      const max = Number.isFinite(Number(act.max_count)) && Number(act.max_count) > 0
        ? Math.max(Number(act.max_count), grid.maxCount)
        : grid.maxCount
      const streak = act.streak && typeof act.streak === 'object' ? act.streak : {}
      const currentStreak = Math.max(0, Math.floor(Number(streak.current) || 0))
      const longestStreak = Math.max(0, Math.floor(Number(streak.longest) || 0))
      const activeDays = Math.max(0, Math.floor(Number(act.active_days) || 0))
      const dayMap = new Map()
      for (const d of days) {
        const k = dateKey(d && d.date)
        if (k) dayMap.set(k, d)
      }
      const sel = selected ? dayMap.get(selected) : null
      const selCount = sel ? Math.max(0, Math.floor(Number(sel.count) || 0)) : 0
      const filtered = selected ? recent.filter((ev) => eventDateKey(ev) === selected) : recent
      // 冷启动：新工程 journal 为空时 days=[]、total=0 —— 网格照画，但必须给空态文案。
      const hasData = grid.total > 0 || recent.length > 0
      const errorText = typeof act.error === 'string' && act.error.trim() ? act.error.trim() : ''
      const labelAt = new Map(grid.monthLabels.map((m) => [m.index, m.label]))
      const styleFor = (cell) => {
        const lv = Math.max(0, Math.min(4, Math.floor(Number(cell.level) || 0)))
        const state = selected === cell.date ? 'selected' : (cell.isToday ? 'today' : 'normal')
        return HEAT_CELL_STYLES[lv][state]
      }
      return h('div', { style: S.sec },
        h('div', { style: S.secT },
          h('span', null, '活动热力图'),
          h('span', { style: S.mono }, `近 ${weeksCount} 周 · 总 ${total} 次活动 · 当前连续 ${currentStreak} 天 · 最长连续 ${longestStreak} 天`)),
        errorText ? h('div', { style: { ...S.muted, fontSize: 11, color: GH.orange } }, `活动数据不可用：${errorText}`) : null,
        hasData ? null : h('div', { style: { ...S.muted, fontSize: 11 } }, '还没有活动记录，画完第一块板就会长草。跑一次 pcb_* 工具后，这里会自动出现方格。'),
        h('div', { style: S.heat },
          h('div', { style: S.heatMain },
            h('div', { style: S.heatScroll },
              h('div', { style: S.monthRow }, grid.weeks.map((col, wi) => h('div', {
                key: wi, style: { width: 12, flex: '0 0 12px' },
              }, labelAt.has(wi) ? h('span', { style: S.monthCell }, labelAt.get(wi)) : null))),
              h('div', { style: S.heatBody },
                h('div', { style: { display: 'flex', flexDirection: 'column', gap: 3 } },
                  WEEKDAY_ROWS.map((label, ri) => h('div', { key: ri, style: S.weekdayLabel }, ri % 2 === 0 ? label : ''))),
                grid.weeks.map((col, wi) => h('div', { key: wi, style: S.weekCol }, col.map((cell, ri) => {
                  if (!cell) return h('div', { key: ri, style: HEAT_EMPTY_CELL })
                  const isSel = selected === cell.date
                  return h('div', {
                    key: ri,
                    title: tooltipText(cell),
                    onClick: () => setSelected(isSel ? '' : cell.date),
                    onMouseEnter: (e) => setHover({ cell: cell, x: e.clientX, y: e.clientY }),
                    onMouseLeave: () => setHover(null),
                    style: styleFor(cell),
                  })
                }))))),
            h('div', { style: { ...S.legend, marginTop: 2 } },
              h('span', null, '少'),
              LEVEL_COLORS.map((c, i) => h('span', {
                key: i,
                style: { display: 'inline-block', width: 12, height: 12, borderRadius: 2, background: c, border: `1px solid ${i === 0 ? GH.line : 'transparent'}` },
              })),
              h('span', null, '多'),
              h('span', { style: S.mono }, `总活动 ${total}`),
              activeDays > 0 ? h('span', { style: S.mono }, `活跃 ${activeDays} 天`) : null,
              h('span', { style: S.mono }, `当前连续 ${currentStreak} 天`),
              h('span', { style: S.mono }, `最长连续 ${longestStreak} 天`),
              max > 0 ? h('span', { style: S.mono }, `单日峰值 ${max}`) : null)),
          h('div', { style: S.recent },
            h('div', { style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 } },
              h('b', { style: { fontSize: 11.5, color: GH.title } }, '最近事件'),
              selected ? h('button', { style: { ...S.btn, padding: '1px 8px' }, onClick: () => setSelected('') }, '看全部') : null),
            selected
              ? h('div', { style: { ...S.mono, color: GH.text } }, `${selected} · ${selCount} 次活动`)
              : h('div', { style: S.muted }, '点热力图里的某一天，可筛选当天事件'),
            filtered.length === 0
              ? h('div', { style: S.muted }, selected
                ? (selCount > 0 ? `当天 ${selCount} 次活动；事件明细只保留最近记录` : '这一天没有事件记录')
                : '还没有事件记录（跑一次 pcb_* 工具后出现）')
              : filtered.slice(0, 40).map((ev, i) => {
                const kind = ev && ev.kind ? ev.kind : 'event'
                const color = KIND_COLORS[kind] || GH.dim
                return h('div', { key: i, style: S.recentRow },
                  h('div', { style: { display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' } },
                    h('span', { style: S.mono }, fmtClock(ev && ev.ts)),
                    h('span', { style: { ...S.chip, color: color, borderColor: color } }, KIND_LABELS[kind] || kind),
                    h('span', { style: { flex: '1 1 120px', minWidth: 0, color: GH.text } }, String((ev && (ev.label || ev.title)) || '未命名事件'))),
                  ev && ev.ref ? h('div', { style: S.mono }, String(ev.ref)) : null)
              }))),
        hover ? h('div', { style: { ...S.tip, left: `${Math.round(hover.x) + 14}px`, top: `${Math.round(hover.y) + 14}px` } }, tooltipText(hover.cell)) : null)
    }

    function LayoutAudit({ audit, p }) {
      if (!audit) return null
      const c = audit.counts || {}
      const chips = [
        ['板内', c.outside ? `${c.outside} 个板外` : '全部在板内', c.outside ? C.fail : C.pass],
        ['接口贴边', c.connectors ? `${c.connectors} 个连接器` : '无', C.run],
        ['重叠', c.overlaps ? `${c.overlaps} 对` : '0', c.overlaps ? C.fail : C.pass],
        ['密度', `${Math.round((audit.density || 0) * 100)}%`, (audit.density || 0) > 0.7 ? C.blocked : C.pass],
      ]
      const issues = (audit.issues || []).slice(0, 4)
      return h('div', { style: S.sec },
        h('div', { style: S.secT },
          h('span', null, '布局审计'),
          h('span', { style: { ...S.chip, color: audit.ok ? C.pass : C.fail } }, audit.ok ? '通过' : '有问题')),
        h('div', { style: S.row }, chips.map(([k, v, color]) =>
          h('span', { key: k, style: { ...S.chip, borderColor: color, color } }, `${k}：${v}`))),
        issues.length ? h('div', null, issues.map((x, i) =>
          h('div', { key: i, style: { ...S.item, borderLeftColor: x.severity === 'error' ? C.fail : C.blocked } },
            h('div', null, h('b', null, x.kind || 'issue'), x.ref ? ` · ${x.ref}` : ''),
            x.reason ? h('div', { style: S.muted }, x.reason) : null))) : null,
        h('div', { style: S.row },
          h('button', { style: S.btn, onClick: () => { if (window.confirm('让嘉立创自动布局/45° 布线？')) void p.run('eda-jlc-auto', { yes: true }) } }, 'JLC 自动布局/45°布线'),
          h('span', { style: S.muted }, (audit.recommendations || []).slice(0, 1).join(''))))
    }

    function Metrics({ stats, drc, route }) {
      const s = stats || {}
      const c = (drc && drc.counts) || {}
      const cells = [
        ['器件', s.footprints, GH.accent],
        ['网络', s.nets, GH.accent],
        ['走线', s.tracks, GH.green],
        ['过孔', s.vias, GH.green],
        ['DRC err', c.error ?? '—', (c.error ?? 0) > 0 ? C.fail : GH.green],
        ['DRC warn', c.warn ?? '—', (c.warn ?? 0) > 0 ? C.blocked : GH.green],
      ]
      if (route && route.nets_total) cells.push(['布通率', `${route.nets_routed ?? 0}/${route.nets_total}`, GH.purple])
      return h('div', { style: S.card }, cells.map(([k, v, color]) =>
        h('div', { key: k, style: { ...S.metric, borderTop: `2px solid ${color}` } },
          h('div', { style: S.metT }, k),
          h('div', { style: { ...S.metV, color } }, String(v ?? '—')))))
    }

    function Gates({ gates }) {
      const ids = ['P0', 'P1', 'P2', 'P3', 'P4', 'P5', 'P6', 'P7', 'P8', 'P9']
      return h('div', { style: S.grid10 }, ids.map((id) => {
        const st = (gates || {})[id] || 'pending'
        const color = C[st] || C.pending
        return h('div', { key: id, style: { ...S.gate, borderColor: color, background: `${color}18` }, title: st },
          h('div', { style: { fontWeight: 700, color } }, id),
          h('div', { style: { opacity: 0.75, marginTop: 1 } }, st))
      }))
    }

    function BoardView({ state, p }) {
      const [failed, setFailed] = useState(false)
      const renders = state.renders || {}
      const has = !!renders[p.view]
      useEffect(() => { setFailed(false) }, [p.view, p.tick, has])
      if (!has) {
        return h(Empty, {
          title: '尚无板图渲染',
          hint: '项目还没有 renders/net-*.png。先跑一次 pcb_render，面板会自动显示顶面/底面/合成图。',
          action: () => void p.run('render'),
          actionLabel: '跑 pcb_render',
        })
      }
      if (failed) {
        return h(Empty, {
          title: '板图读取失败',
          hint: 'renders 里有文件但图片请求失败。重跑 pcb_render 后刷新。',
          action: () => void p.run('render'),
          actionLabel: '重新渲染',
        })
      }
      return h('img', {
        src: `/api/pcb-forge/render?view=${p.view}&t=${p.tick}-${renders[p.view] || ''}`,
        style: S.img,
        alt: 'board',
        onError: () => setFailed(true),
      })
    }

    function Progress({ state, p }) {
      const pr = state.route_progress || {}
      const running = !!pr.running
      const has = pr.total > 0
      if (!running && !has && !pr.partial) return null
      const pct = Math.max(0, Math.min(100, Number(pr.percent ?? 0)))
      const eta = Number(pr.eta_s || 0)
      return h('div', { style: S.sec },
        h('div', { style: S.secT },
          h('span', null, '布线进度'),
          h('span', { style: { ...S.chip, color: running ? C.run : (pr.partial ? C.blocked : C.pass) } },
            running ? '运行中' : (pr.partial ? '已暂停/可续跑' : '完成'))),
        h('div', { style: S.row },
          h('b', null, `${pr.done ?? 0}/${pr.total ?? '?'}`),
          h('span', { style: S.muted }, `当前：${pr.net || '—'}`),
          h('span', { style: S.muted }, `已用 ${Math.round(pr.elapsed_s || 0)}s`),
          eta > 0 ? h('span', { style: S.muted }, `预计剩 ${Math.round(eta)}s`) : null,
          pr.stop_reason ? h('span', { style: { color: C.blocked } }, `停止原因：${pr.stop_reason}`) : null),
        h('div', { style: S.bar }, h('div', { style: { ...S.barFill, width: `${pct}%` } })),
        h('div', { style: S.row },
          running ? h('button', { style: S.btnDanger, onClick: () => void p.cancel() }, '取消布线') : null,
          pr.partial && !running ? h('button', {
            style: S.btnPri,
            onClick: () => void p.run('route', { resume: true }),
          }, '继续布线（resume）') : null,
          (state.route_last?.nets_deferred_to_pour || []).length
            ? h('span', { style: { ...S.chip, color: C.blocked } }, `GND 交铺铜：${(state.route_last.nets_deferred_to_pour || []).join(',')}`)
            : null,
          h('span', { style: S.mono }, `checkpoint ${pr.updated || ''}`)))
    }

    function Findings({ drc, p }) {
      const list = (drc && drc.findings) || []
      if (!drc?.ran) {
        return h(Empty, { title: '尚未运行 DRC', hint: 'checks/drc.json 还不存在，先跑一次 pcb_drc。', action: () => void p.run('drc'), actionLabel: '跑 DRC' })
      }
      if (!list.length) return h('div', { style: S.sec }, h('div', { style: S.secT }, 'DRC 问题'), h('div', { style: { color: C.pass } }, '0 条问题'))
      return h('div', { style: S.sec },
        h('div', { style: S.secT }, `DRC 问题（${list.length}）`),
        h('table', { style: S.table },
          h('thead', null, h('tr', null,
            h('th', { style: S.th }, '级别'), h('th', { style: S.th }, '规则'), h('th', { style: S.th }, '说明'), h('th', { style: S.th }, '章'))),
          h('tbody', null, list.slice(0, 12).map((f, i) => h('tr', { key: i },
            h('td', { style: { ...S.td, color: f.severity === 'error' ? C.fail : C.blocked } }, f.severity || '?'),
            h('td', { style: { ...S.td, ...S.mono } }, f.rule || ''),
            h('td', { style: S.td }, f.message || ''),
            h('td', { style: { ...S.td, ...S.mono } }, f.chapter || ''))))),
        list.length > 12 ? h('div', { style: S.muted }, `还有 ${list.length - 12} 条，见 reports/last.md`) : null)
    }

    function Actions({ actions }) {
      const [open, setOpen] = useState({})
      const all = (actions || []).slice().reverse()
      const running = all.find((a) => a.phase === 'start')
      const list = all.filter((a) => a.phase !== 'start')
      const row = (a, i) => {
        const key = `${a.ts}-${i}`
        const isOpen = !!open[key]
        const ok = a.ok !== false
        return h('div', { key, style: { ...S.item, borderLeftColor: ok ? C.pass : C.fail } },
          h('div', {
            style: { ...S.row, cursor: 'pointer' },
            onClick: () => setOpen((o) => ({ ...o, [key]: !o[key] })),
          },
            h('span', { style: S.mono }, `${isOpen ? '▾' : '▸'} ${new Date(a.ts).toLocaleTimeString()} · ${a.tool}`),
            h('span', { style: S.mono }, `${a.ms == null ? '—' : a.ms + ' ms'}`),
            h('span', { style: { ...S.chip, color: ok ? C.pass : C.fail } }, ok ? 'ok' : '失败')),
          h('div', { style: S.muted },
            ok ? prettyArgs(a.args) : `失败：${a.error || '（旧记录没有错误原因）'}`),
          isOpen ? h('div', { style: { ...S.mono, marginTop: 4, whiteSpace: 'pre-wrap' } },
            `args: ${JSON.stringify(a.args || {}, null, 1)}\n`
            + (a.error ? `error: ${a.error}\n` : '')
            + (a.hint ? `hint: ${a.hint}` : '')) : null)
      }
      return h('div', { style: S.sec },
        h('div', { style: S.secT },
          h('span', null, `AI 动作 ${list.length}`),
          h('span', { style: S.muted }, '点一行展开参数/错误')),
        running ? h('div', { style: { ...S.item, borderLeftColor: C.run } },
          h('div', { style: S.mono }, `进行中 · ${running.tool}`),
          h('div', { style: S.muted }, prettyArgs(running.args))) : null,
        list.length === 0 && !running
          ? h('div', { style: S.muted }, '还没有动作记录（跑一次 pcb_* 工具后出现）')
          : list.map(row))
    }

    function prettyArgs(args) {
      if (!args || typeof args !== 'object') return ''
      const skip = new Set(['project'])
      return Object.keys(args).filter((k) => !skip.has(k))
        .map((k) => `${k}=${typeof args[k] === 'object' ? JSON.stringify(args[k]) : String(args[k])}`)
        .join(' · ').slice(0, 220)
    }

    function ReorderList({ items, labels, onChange, accent }) {
      const [drag, setDrag] = useState(null)
      const move = (from, to) => {
        if (to < 0 || to >= items.length || from === to) return
        const next = items.slice()
        const [x] = next.splice(from, 1)
        next.splice(to, 0, x)
        onChange(next)
      }
      return h('div', null, items.map((id, i) => h('div', {
        key: id,
        draggable: true,
        onDragStart: () => setDrag(i),
        onDragOver: (e) => e.preventDefault(),
        onDrop: (e) => { e.preventDefault(); if (drag !== null) move(drag, i); setDrag(null) },
        onDragEnd: () => setDrag(null),
        style: { ...S.dragRow, borderColor: drag === i ? accent : GH.line },
      },
        h('span', { style: { ...S.mono, width: 16, opacity: 0.5 } }, `${i + 1}`),
        h('span', { style: { flex: 1 } }, labels[id] || id),
        h('span', { style: { ...S.mono, opacity: 0.45 } }, id),
        h('button', { style: { ...S.btn, padding: '1px 5px' }, onClick: () => move(i, i - 1), title: '上移' }, '↑'),
        h('button', { style: { ...S.btn, padding: '1px 5px' }, onClick: () => move(i, i + 1), title: '下移' }, '↓'))))
    }

    function Radar({ weights }) {
      const w = 300
      const hgt = 250
      const cx = w / 2
      const cy = hgt / 2 + 8
      const r = 88
      const axes = WEIGHTS.map(([k]) => k)
      const n = axes.length
      const pt = (i, v) => {
        const ang = -Math.PI / 2 + 2 * Math.PI * i / n
        const rr = r * Math.max(0.03, Math.min(10, v) / 10)
        return [cx + rr * Math.cos(ang), cy + rr * Math.sin(ang)]
      }
      const polygon = axes.map((k, i) => pt(i, Number(weights?.[k] ?? 0)).join(',')).join(' ')
      return h('svg', { width: '100%', viewBox: `0 0 ${w} ${hgt}`, style: { background: GH.bg, borderRadius: 8 } },
        h('rect', { width: w, height: hgt, fill: GH.bg }),
        h('text', { x: 12, y: 18, fontSize: 12, fontWeight: 700, fill: GH.title }, '策略雷达（拖动滑条即时变化）'),
        [0.25, 0.5, 0.75, 1].map((ring) => h('polygon', {
          key: ring,
          points: axes.map((_, i) => pt(i, ring * 10).join(',')).join(' '),
          fill: 'none', stroke: GH.line, strokeWidth: 1,
        })),
        axes.map((k, i) => {
          const [x, y] = pt(i, 10)
          const [lx, ly] = pt(i, 12.2)
          return h('g', { key: k },
            h('line', { x1: cx, y1: cy, x2: x, y2: y, stroke: GH.lineSoft }),
            h('text', { x: lx, y: ly + 3, fontSize: 10, fill: GH.text, textAnchor: lx > cx + 8 ? 'start' : (lx < cx - 8 ? 'end' : 'middle') },
              `${axes[i]} ${Number(weights?.[k] ?? 0).toFixed(1)}`))
        }),
        h('polygon', { points: polygon, fill: GH.accent, fillOpacity: 0.2, stroke: GH.accent, strokeWidth: 1.8 }))
    }

    function Slider({ label, value, onChange, hint }) {
      return h('div', { style: { display: 'grid', gridTemplateColumns: '76px 1fr 34px', gap: 8, alignItems: 'center' }, title: hint },
        h('span', { style: { fontSize: 11 } }, label),
        h('input', {
          type: 'range', min: 0, max: 10, step: 0.5, value,
          style: S.slider, onChange: (e) => onChange(Number(e.target.value)),
        }),
        h('span', { style: { ...S.mono, textAlign: 'right' } }, value.toFixed(1)))
    }

    function PolicyEditor({ state, p }) {
      const server = state.policy || DEFAULT_POLICY
      const [draft, setDraft] = useState(server)
      const [dirty, setDirty] = useState(false)
      const [saving, setSaving] = useState(false)
      const [msg, setMsg] = useState('')
      useEffect(() => {
        if (!dirty) setDraft(server)
      }, [server, dirty])
      const patch = (fn) => {
        setDraft((d) => {
          const next = JSON.parse(JSON.stringify(d))
          fn(next)
          return next
        })
        setDirty(true)
        setMsg('')
      }
      const toggle = (m) => patch((d) => {
        const set = new Set(d.methods || [])
        if (set.has(m)) set.delete(m); else set.add(m)
        d.methods = METHODS.map(([k]) => k).filter((k) => set.has(k))
      })
      const save = async () => {
        setSaving(true)
        try {
          await getJson('/api/pcb-forge/policy', {
            method: 'POST', headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ project: state.root, policy: draft }),
          })
          setDirty(false)
          setMsg('已保存到 board.json.route.policy，下一次布线生效')
          void p.load()
        } catch (e) {
          setMsg(`保存失败：${e.message}`)
        } finally {
          setSaving(false)
        }
      }
      const methods = new Set(draft.methods || [])
      return h('div', { style: { display: 'flex', flexDirection: 'column', gap: 10 } },
        h('div', { style: { display: 'grid', gridTemplateColumns: 'minmax(0,1fr) 280px', gap: 10, alignItems: 'start' } },
          h('div', { style: S.sec },
            h('div', { style: S.secT }, '布线方法（可多选组合）'),
            h('div', { style: { display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 6 } },
              METHODS.map(([k, name, hint]) => h('label', {
                key: k,
                style: { ...S.lane, display: 'flex', gap: 8, alignItems: 'flex-start', cursor: 'pointer', borderColor: methods.has(k) ? GH.green : GH.line },
                title: hint,
              },
                h('input', { type: 'checkbox', checked: methods.has(k), onChange: () => toggle(k), style: { marginTop: 2 } }),
                h('span', null,
                  h('div', { style: { fontWeight: 600, fontSize: 11 } }, name),
                  h('div', { style: { ...S.muted, fontSize: 10 } }, hint)))))),
          h('div', { style: S.sec },
            h('div', { style: S.secT }, '策略雷达'),
            h(Radar, { weights: draft.weights }))),
        h('div', { style: { display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 10 } },
          h('div', { style: S.sec },
            h('div', { style: S.secT }, '六轴权重（0–10）'),
            WEIGHTS.map(([k, label]) => h(Slider, {
              key: k, label, value: Number(draft.weights?.[k] ?? 0),
              hint: '影响网络排队分数；via/length 还会进入布线代价',
              onChange: (v) => patch((d) => { d.weights = { ...(d.weights || {}), [k]: v } }),
            }))),
          h('div', { style: S.sec },
            h('div', { style: S.secT }, '网络布线顺序（拖拽/↑↓）'),
            h('div', { style: S.muted }, '类别车道：越靠前越先布；同车道内按 priority 分数'),
            h(ReorderList, {
              items: draft.order?.nets || DEFAULT_POLICY.order.nets,
              labels: CAT_LABEL, accent: GH.accent,
              onChange: (next) => patch((d) => { d.order = { ...(d.order || {}), nets: next } }),
            }))),
        h('div', { style: S.sec },
          h('div', { style: S.secT }, '器件摆放顺序（拖拽/↑↓）'),
          h('div', { style: S.muted }, 'place 时先放靠前类别；连接器由贴边步骤单独处理'),
          h('div', { style: { maxWidth: 520 } }, h(ReorderList, {
            items: draft.order?.place || DEFAULT_POLICY.order.place,
            labels: PLACE_LABEL, accent: GH.green,
            onChange: (next) => patch((d) => { d.order = { ...(d.order || {}), place: next } }),
          }))),
        h('div', { style: S.row },
          h('button', { style: S.btnPri, onClick: () => void save(), disabled: saving }, saving ? '保存中…' : '保存策略'),
          h('button', { style: S.btn, onClick: () => { setDraft(JSON.parse(JSON.stringify(DEFAULT_POLICY))); setDirty(true); setMsg('') } }, '恢复默认'),
          h('button', { style: S.btn, onClick: () => { setDraft(server); setDirty(false); setMsg('') } }, '撤销修改'),
          h('span', { style: { ...S.muted, marginLeft: 6 } }, dirty ? '有未保存修改' : (msg || '与 board.json 同步'))),
        msg && dirty ? h('div', { style: { ...S.muted, color: C.blocked } }, msg) : null,
        h('div', { style: S.sec },
          h('div', { style: S.secT }, '当前排队前 14 条（分数越小越先布）'),
          h(Svg, { html: state.graphs?.priority?.svg })))
    }

    function StatusDot({ status }) {
      const color = C[status] || C.pending
      return h('span', { style: { width: 8, height: 8, borderRadius: 999, background: color, display: 'inline-block', flex: '0 0 auto' } })
    }

    function TaskNode({ node, depth = 0 }) {
      if (!node) return null
      const kids = node.children || []
      const color = C[node.status] || C.pending
      return h('div', { style: { marginLeft: Math.min(depth, 6) * 12, borderLeft: depth ? '1px solid #2d2d2d' : 'none', paddingLeft: depth ? 8 : 0 } },
        h('div', { style: { display: 'flex', gap: 6, alignItems: 'flex-start', padding: '3px 0' } },
          h(StatusDot, { status: node.status }),
          h('div', { style: { minWidth: 0, flex: 1 } },
            h('div', { style: { display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' } },
              h('b', { style: { fontSize: 11.5 } }, node.title || node.id),
              h('span', { style: { ...S.mono, color } }, node.status || 'pending'),
              node.kind ? h('span', { style: { ...S.chip, padding: '0 6px', opacity: 0.8 } }, node.kind) : null),
            node.detail ? h('div', { style: { ...S.muted, fontSize: 10.5, marginTop: 1 } }, String(node.detail).slice(0, 180)) : null)),
        kids.length ? h('div', { style: { marginTop: 1 } }, kids.map((k) => h(TaskNode, { key: k.id || k.title, node: k, depth: depth + 1 }))) : null)
    }

    function JlcCard({ jlc, p }) {
      const st = jlc?.status || {}
      const ext = jlc?.extensions || {}
      const bridge = st.bridge || {}
      const project = st.project || {}
      const known = ext.known || []
      const installed = ext.installed_extensions || []
      const callable = known.filter((x) => x.callable)
      const pages = project.pages || project.schematic_pages || []
      return h('div', { style: S.sec },
        h('div', { style: S.secT },
          h('span', null, '嘉立创 EDA 联调'),
          h('span', { style: { ...S.chip, color: st.ready ? C.pass : C.blocked } },
            st.ready ? '已连接' : '未检测/未连接')),
        h('div', { style: S.row },
          h('span', { style: S.mono }, `backend=${st.backend || st.eda_backend || 'auto'}`),
          h('span', { style: S.mono }, `port=${bridge.port || '—'}`),
          h('span', { style: S.mono }, `EDA=${bridge.edaConnected ? 'yes' : 'no'} / ${bridge.edaWindowCount ?? 0} 窗口`),
          h('span', { style: S.mono }, `更新=${st._at || '—'}`)),
        project.friendlyName || project.name
          ? h('div', { style: S.row },
              h('span', { style: { ...S.chip, color: C.run } }, `工程：${project.friendlyName || project.name}`),
              pages.length ? h('span', { style: S.muted }, `${pages.length} 个图页`) : null)
          : h('div', { style: S.muted }, '还没有缓存 EDA 工程状态；点“检测 JLC”。'),
        h('div', { style: S.row },
          h('span', { style: { ...S.chip, color: installed.length ? C.pass : C.pending } }, `扩展已装 ${installed.length}`),
          h('span', { style: { ...S.chip, color: callable.length ? C.pass : C.blocked } }, `可直接调用 ${callable.length}`),
          h('span', { style: S.muted }, 'EDA Agent / 橡皮筋 / 原理图助手 / 电子工具箱 / API Gateway')),
        h('div', { style: S.row },
          h('span', { style: S.muted }, '默认 EDA：'),
          h('button', { style: (st.backend === 'jlc') ? S.btnPri : S.btn, onClick: () => void p.run('eda-config', { backend: 'jlc' }), disabled: !!p.busy }, '嘉立创'),
          h('button', { style: (st.backend === 'kicad') ? S.btnPri : S.btn, onClick: () => void p.run('eda-config', { backend: 'kicad' }), disabled: !!p.busy }, '本地 KiCad'),
          h('button', { style: (st.backend === 'none') ? S.btnPri : S.btn, onClick: () => void p.run('eda-config', { backend: 'none' }), disabled: !!p.busy }, '禁用联调'),
          h('button', { style: S.btn, onClick: () => void p.run('eda-config', { auto_close: true }), disabled: !!p.busy }, '用完回收'),
          h('button', { style: S.btn, onClick: () => void p.run('eda-config', { auto_close: false }), disabled: !!p.busy }, '不回收'),
          h('button', { style: S.btn, onClick: () => void p.run('eda-close'), disabled: !!p.busy }, '关 EDA 标签页')),
        h('div', { style: S.row },
          h('button', { style: S.btnPri, onClick: () => void p.run('eda-status'), disabled: !!p.busy }, '检测 JLC'),
          h('button', { style: S.btn, onClick: () => void p.run('eda-extensions'), disabled: !!p.busy }, '扩展能力'),
          h('button', { style: S.btn, onClick: () => void p.run('eda-shot'), disabled: !!p.busy }, '截 JLC 画布')),
        h('div', { style: S.row },
          h('span', { style: S.muted }, 'JLC 组合：'),
          h('button', { style: S.btnPri, onClick: () => { if (window.confirm('只在嘉立创画原理图？')) void p.run('eda-workflow', { mode: 'schematic', yes: true }) }, disabled: !!p.busy }, '只原理图'),
          h('button', { style: S.btnPri, onClick: () => { if (window.confirm('只在嘉立创画 PCB？（当前工程需已有原理图）')) void p.run('eda-workflow', { mode: 'pcb', yes: true }) }, disabled: !!p.busy }, '只 PCB'),
          h('button', { style: S.btnPri, onClick: () => { if (window.confirm('在嘉立创画原理图+PCB，并跑原生 45° 自动布线？')) void p.run('eda-workflow', { mode: 'both', yes: true }) }, disabled: !!p.busy }, '原理图+PCB')),
        h('div', { style: S.row },
          h('button', { style: S.btn, onClick: () => void p.run('eda-draw-pcb'), disabled: !!p.busy }, '直接画 PCB（预览）'),
          h('button', { style: S.btnPri, onClick: () => { if (window.confirm('在嘉立创里原生直画这块板？（新建 PCB，摆库器件+挂网络+画板框/走线/过孔，不导入 KiCad）')) void p.run('eda-draw-pcb', { yes: true }) }, disabled: !!p.busy }, p.busy === 'eda-draw-pcb' ? '直画中…' : '直接画到 JLC'),
          h('button', { style: S.btn, onClick: () => void p.run('eda-schematic'), disabled: !!p.busy }, '原理图计划'),
          h('button', { style: S.btn, onClick: () => { if (window.confirm('让嘉立创自己自动布局 + 45° 自动布线？')) void p.run('eda-jlc-auto', { yes: true }) }, disabled: !!p.busy }, 'JLC 自动布局/45°布线'),
          st.error ? h('span', { style: { ...S.muted, color: C.blocked } }, st.error) : null))
    }

    function DesignAudit({ audit }) {
      if (!audit) return h('div', { style: S.sec }, h('div', { style: S.secT }, '工程规范'), h('div', { style: S.muted }, '还没跑 pcb_drc / pcb_place；先跑一次生成 checks/design.json。'))
      const rows = audit.checks || []
      return h('div', { style: S.sec },
        h('div', { style: S.secT },
          h('span', null, '工程规范审计'),
          h('span', { style: { ...S.chip, color: audit.counts?.error ? C.fail : (audit.counts?.warn ? C.blocked : C.pass) } },
            `${audit.counts?.error || 0} error / ${audit.counts?.warn || 0} warn`)),
        rows.map((c) => h('div', { key: c.id, style: { ...S.item, borderLeftColor: c.ok ? C.pass : (c.severity === 'error' ? C.fail : C.blocked) } },
          h('div', { style: { display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' } },
            h('b', { style: { fontSize: 11 } }, c.id),
            h('span', { style: { ...S.mono, color: c.ok ? C.pass : (c.severity === 'error' ? C.fail : C.blocked) } }, c.severity),
            h('span', { style: { ...S.muted, fontSize: 10.5 } }, c.msg)),
          c.evidence ? h('div', { style: S.mono }, c.evidence) : null)))
    }

    function ExtensionsCard({ jlc }) {
      const ext = jlc?.extensions || {}
      const installed = ext.installed_extensions || []
      const known = ext.known || []
      if (!installed.length && !known.length) {
        return h('div', { style: S.sec }, h('div', { style: S.secT }, '嘉立创扩展'),
          h('div', { style: S.muted }, '还没有扩展缓存；点上面“扩展能力”。'))
      }
      return h('div', { style: S.sec },
        h('div', { style: S.secT }, '已安装扩展 / external API'),
        h('table', { style: S.table },
          h('thead', null, h('tr', null, ['扩展', '版本', '启用', '可调用', '菜单'].map((x) => h('th', { key: x, style: S.th }, x)))),
          h('tbody', null, installed.map((it) => {
            const k = known.find((x) => (x.installed || []).some((y) => y.uuid === it.uuid))
            const menus = (it.menus || []).map((m) => `${m.title}→${(m.items || []).map((i) => i.title).join('/')}`).slice(0, 2).join('；')
            return h('tr', { key: it.uuid },
              h('td', { style: S.td }, it.displayName || it.name),
              h('td', { style: { ...S.td, ...S.mono } }, it.version || ''),
              h('td', { style: S.td }, it.enabled === false ? '否' : '是'),
              h('td', { style: { ...S.td, color: k?.callable ? C.pass : C.blocked } }, k?.callable ? 'yes' : 'UI-only'),
              h('td', { style: { ...S.td, ...S.mono } }, menus || '—'))
          }))),
        h('div', { style: S.muted }, 'external 为空时只能按菜单手动操作；插件不伪造调用。'))
    }

    function FallbackTree({ tasks }) {
      if (!tasks || tasks.length === 0) {
        return h('div', { style: S.muted },
          '还没有任务树；先在对话里跑 pcb_team action=plan（规划审查 4 角色）或 action=review（三评审）。')
      }
      const groups = {}
      for (const t of tasks) {
        const kind = t.kind || 'task'
        groups[kind] = groups[kind] || []
        groups[kind].push(t)
      }
      return h('div', null, Object.keys(groups).map((kind) => h('div', { key: kind, style: { marginBottom: 8 } },
        h('div', { style: { ...S.secT, fontSize: 11 } }, `${kind === 'plan' ? '规划审查' : kind === 'review' ? '独立评审' : kind} · ${groups[kind].length}`),
        groups[kind].map((t) => h('div', { key: (t.name || '') + (t.role || ''), style: { ...S.item, marginLeft: 10 } },
          h('div', { style: S.row },
            h(StatusDot, { status: t.status || (t.ok === false ? 'fail' : 'pass') }),
            h('b', null, t.title || t.name || t.role || '任务'),
            h('span', { style: S.mono }, t.role || ''),
            t.ms != null ? h('span', { style: S.mono }, `${t.ms} ms`) : null),
          h('div', { style: S.muted }, String(t.output || t.summary || '').slice(0, 400)))))))
    }

    function TeamPanel({ state, p }) {
      const team = state.team || {}
      const tree = team.tree
      const tasks = team.tasks || []
      return h('div', { style: { display: 'flex', flexDirection: 'column', gap: 10 } },
        h('div', { style: S.sec },
          h('div', { style: S.secT },
            h('span', null, 'AI 任务树'),
            h('div', { style: S.row },
              h('span', { style: { ...S.chip, color: team.merged?.ok ? C.pass : C.blocked } },
                `评审 ${team.merged?.ok ? 'pass' : '未通过/未合并'}`),
              h('button', { style: S.btn, onClick: () => void p.run('team-status'), disabled: !!p.busy }, '刷新任务树'))),
          tree ? h(TaskNode, { node: tree }) : h(FallbackTree, { tasks })),
        h('div', { style: S.sec },
          h('div', { style: S.secT }, `子任务 ${tasks.length}`),
          h('div', { style: S.muted }, '规划审查：requirements / layout / routing / datasheet；独立评审：pcb / manufacturing / project。'),
          tasks.slice(0, 20).map((t) => h('div', { key: t.name, style: S.item },
            h('div', { style: S.row }, h('b', null, t.title || t.name), h('span', { style: S.mono }, t.kind), h('span', { style: S.mono }, t.role)),
            h('div', { style: S.mono }, t.output || '')))))
    }

    function PartsTable({ rows }) {
      const [q, setQ] = useState('')
      const all = rows || []
      const hit = all.filter((f) => !q || `${f.ref} ${f.value || ''} ${f.footprint || ''} ${f.mpn || ''}`.toLowerCase().includes(q.toLowerCase()))
      return h('div', { style: S.sec },
        h('div', { style: S.secT },
          h('span', null, `器件明细 ${hit.length}/${all.length}`),
          h('input', { value: q, onChange: (e) => setQ(e.target.value), placeholder: '搜索位号/值/封装/MPN',
            style: { background: GH.bg, color: 'inherit', border: `1px solid ${GH.line}`, borderRadius: 6, padding: '3px 7px', fontSize: 11, width: 190 } })),
        h('div', { style: { maxHeight: 430, overflow: 'auto' } },
          h('table', { style: S.table },
            h('thead', null, h('tr', null, ['位号', '值', '封装', 'MPN', 'X', 'Y', '角度', '锁'].map((x) => h('th', { key: x, style: S.th }, x)))),
            h('tbody', null, hit.slice(0, 220).map((f) => h('tr', { key: f.ref },
              h('td', { style: { ...S.td, ...S.mono } }, f.ref),
              h('td', { style: S.td }, f.value || ''),
              h('td', { style: { ...S.td, ...S.mono } }, f.footprint || ''),
              h('td', { style: { ...S.td, ...S.mono } }, f.mpn || ''),
              h('td', { style: { ...S.td, ...S.mono } }, f.x ?? ''),
              h('td', { style: { ...S.td, ...S.mono } }, f.y ?? ''),
              h('td', { style: { ...S.td, ...S.mono } }, f.angle ?? ''),
              h('td', { style: { ...S.td, color: f.locked ? C.blocked : GH.dim } }, f.locked ? '锁' : '')))))))
    }

    function RoutePanel({ state, p }) {
      const r = state.route_last || {}
      const pr = state.route_progress || {}
      const failed = r.failed_nets || r.failed || []
      return h('div', { style: { display: 'flex', flexDirection: 'column', gap: 10 } },
        h(Progress, { state, p }),
        h('div', { style: S.sec },
          h('div', { style: S.secT }, '布线结果'),
          h('div', { style: S.row },
            h('span', { style: S.chip }, `网络 ${r.nets_routed ?? 0}/${r.nets_total ?? '?'}`),
            h('span', { style: S.chip }, `过孔 ${r.vias ?? 0}`),
            h('span', { style: S.chip }, `线长 ${Math.round(r.total_length_mm ?? 0)} mm`),
            h('span', { style: S.chip }, `phase=${r.phase || pr.phase || '—'}`),
            h('span', { style: S.chip }, `ok=${String(r.ok)}`)),
          failed.length ? h('div', { style: { color: C.fail } }, `失败/未布网络：${failed.slice(0, 30).join('、')}${failed.length > 30 ? '…' : ''}`)
            : h('div', { style: { color: C.pass } }, '没有失败网络记录')),
        h('div', { style: S.sec },
          h('div', { style: S.secT }, '重跑'),
          h('div', { style: S.row },
            h('button', { style: S.btnPri, onClick: () => void p.run('route'), disabled: !!p.busy }, '从头布线'),
            h('button', { style: S.btn, onClick: () => void p.run('route', { resume: true }), disabled: !!p.busy }, '续跑'),
            h('button', { style: S.btn, onClick: () => void p.run('pour'), disabled: !!p.busy }, 'GND 铺铜'),
            h('span', { style: S.muted }, '失败网络不留孤儿铜；旧铜已由后端清理'))))
    }

    function Tabs({ tab, setTab, counts }) {
      const items = [
        ['overview', `总览`], ['jlc', '嘉立创'], ['team', '任务树'], ['parts', '器件'],
        ['network', `网络拓扑`], ['relations', `关系`], ['route', '布线'],
        ['drc', `DRC 热力${counts.drc ? ` ${counts.drc}` : ''}`],
        ['policy', '布线策略'], ['actions', 'AI 动作'],
      ]
      return h('div', { style: S.row }, items.map(([k, label]) =>
        h('button', { key: k, style: tab === k ? S.tabOn : S.tab, onClick: () => setTab(k) }, label)))
    }

    function Panel() {
      const p = usePanel()
      const s = p.state
      const [tab, setTab] = useState('overview')
      if (p.err && !s) {
        return h('div', { style: S.root },
          h('div', { style: S.title }, 'PCB Forge'),
          h('div', { style: S.err }, p.err),
          h('div', { style: S.muted }, '先在对话里跑一次 pcb_status 或 pcb_demo，面板会自动跟随最近操作的工程。'))
      }
      if (!s) return h('div', { style: S.root }, h('div', { style: S.muted }, '读取中…'))
      const size = Array.isArray(s.size) ? `${s.size[0]} × ${s.size[1]} mm` : '—'
      const sizeNote = s.size_source && s.size_source !== 'outline' ? `（按 ${s.size_source === 'footprints' ? '器件范围' : s.size_source} 估算）` : ''
      const views = [['front', '顶面'], ['back', '底面'], ['composite', '合成']]
      const drcCount = s.drc?.counts?.error ?? s.drc?.counts?.warn ?? 0
      const counts = { drc: drcCount || '' }
      // 契约 §3.7：活动数据在 state.activity；同时兼容 Lead 可能追加的 state.heatmap 字段。
      const activity = s.activity && typeof s.activity === 'object'
        ? s.activity
        : (s.heatmap && typeof s.heatmap === 'object' ? s.heatmap : null)
      const routeRunning = !!(s.route_progress && s.route_progress.running)
      return h('div', { style: S.root },
        (p.busy || p.last || p.err)
          ? h('div', { style: { ...S.sec, borderColor: (p.err || (p.last && p.last.ok === false)) ? '#7d2f2f' : (p.busy ? '#4a6a8a' : '#2f5d3a') } },
              h('div', { style: { display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' } },
                h('span', { style: { fontWeight: 700 } },
                  p.busy ? `执行中：${p.busy}` : (p.err || (p.last && p.last.ok === false) ? '动作失败' : '已完成')),
                p.last && !p.busy ? h('span', { style: S.muted }, String(p.last.msg || '')) : null),
              p.err ? h('div', { style: S.err }, String(p.err)) : null)
          : null,
        h('div', { style: S.hdr },
          h('div', { style: { minWidth: 0 } },
            h('div', { style: S.title }, 'PCB Forge'),
            h('div', { style: S.sub }, `${s.project || 'PCB'} · 阶段 ${s.phase || '?'} · ${size}${sizeNote} · ${(s.footprints || []).length} 器件`),
            h('div', { style: { ...S.mono, wordBreak: 'break-all' } }, s.root || '')),
          h('div', { style: S.row },
            h('button', { style: S.btn, onClick: () => void p.load(), disabled: !!p.busy }, '刷新'),
            h('button', { style: S.btn, onClick: () => void p.run('render'), disabled: !!p.busy }, p.busy === 'render' ? '渲染中…' : '跑渲染'),
            h('button', { style: S.btn, onClick: () => void p.run('drc'), disabled: !!p.busy }, p.busy === 'drc' ? 'DRC 中…' : '跑 DRC'),
            h('button', {
              style: S.btnDanger,
              disabled: !(routeRunning || p.busy),
              title: '写取消哨兵，引擎在 A* 检查点/网络边界停下',
              onClick: () => void p.cancel(),
            }, '停止'),
            h('button', { style: S.btnPri, onClick: () => { if (window.confirm('让嘉立创自动布局并 45° 自动布线？')) void p.run('eda-jlc-auto', { yes: true }) }, disabled: !!p.busy }, p.busy === 'eda-jlc-auto' ? 'JLC 布线中…' : 'JLC 45°布线'))),
        h(Progress, { state: s, p }),
        h(HeatmapCard, { activity }),
        h(Tabs, { tab, setTab, counts }),
        tab === 'overview' ? h('div', { style: { display: 'flex', flexDirection: 'column', gap: 12 } },
          h(Metrics, { stats: s.stats, drc: s.drc, route: s.route_last }),
          h('div', { style: S.sec },
            h('div', { style: S.secT },
              h('span', null, 'P0–P9 门控'),
              h('span', { style: S.mono }, (s.failing_gates || []).length ? `卡点 ${(s.failing_gates || []).join('、')}` : '全部通过 / 未开始')),
            h(Gates, { gates: s.gates })),
          h('div', { style: S.sec },
            h('div', { style: S.secT },
              h('span', null, '板图渲染（三视图）'),
              h('div', { style: S.row }, views.map(([v, label]) =>
                h('button', { key: v, style: p.view === v ? S.tabOn : S.tab, onClick: () => p.setView(v) }, label)))),
            h(BoardView, { state: s, p })),
          h(JlcCard, { jlc: s.jlc, p }),
          h(DesignAudit, { audit: s.design_audit }),
          h(LayoutAudit, { audit: s.layout_audit, p }),
          h('div', { style: S.sec }, h('div', { style: S.secT }, '阶段规划图'), h(Svg, { html: s.graphs?.gates?.svg }))) : null,
        tab === 'jlc' ? h('div', { style: { display: 'flex', flexDirection: 'column', gap: 10 } },
          h(JlcCard, { jlc: s.jlc, p }),
          h(ExtensionsCard, { jlc: s.jlc }),
          h('div', { style: S.sec },
            h('div', { style: S.secT }, 'EDA 能力 / 下一跳'),
            h('pre', { style: { ...S.mono, whiteSpace: 'pre-wrap', margin: 0 } },
              JSON.stringify({ capabilities: s.jlc?.status?.capabilities, next: s.jlc?.status?.next,
                unsupported: s.jlc?.status?.unsupported }, null, 2).slice(0, 4000)))) : null,
        tab === 'team' ? h(TeamPanel, { state: s, p }) : null,
        tab === 'parts' ? h(PartsTable, { rows: s.footprints }) : null,
        tab === 'route' ? h(RoutePanel, { state: s, p }) : null,
        tab === 'network' ? h('div', { style: { display: 'flex', flexDirection: 'column', gap: 10 } },
          h('div', { style: S.sec }, h('div', { style: S.secT }, '网络拓扑 · 板级空间视图'), h(Svg, { html: s.graphs?.topology?.svg })),
          h('div', { style: S.sec }, h('div', { style: S.secT }, '网络优先级'), h(Svg, { html: s.graphs?.priority?.svg })),
          h('div', { style: S.sec },
            h('div', { style: S.secT }, '优先队列前 14 条'),
            h('table', { style: S.table },
              h('thead', null, h('tr', null, ['#', '网络', '类别', '分数', '预估长度', '过孔'].map((x) => h('th', { key: x, style: S.th }, x)))),
              h('tbody', null, (s.policy_queue || []).slice(0, 14).map((r) => h('tr', { key: r.net },
                h('td', { style: { ...S.td, ...S.mono } }, r.rank),
                h('td', { style: S.td }, r.net),
                h('td', { style: { ...S.td, color: GH.purple } }, CAT_LABEL[r.category] || r.category),
                h('td', { style: { ...S.td, ...S.mono } }, Number(r.priority).toFixed(2)),
                h('td', { style: { ...S.td, ...S.mono } }, `${r.features?.est_length_mm ?? '?'} mm`),
                h('td', { style: { ...S.td, ...S.mono } }, r.features?.via ?? '?'))))))) : null,
        tab === 'relations' ? h('div', { style: { display: 'flex', flexDirection: 'column', gap: 10 } },
          h('div', { style: S.sec }, h('div', { style: S.secT }, '器件 · 网络关系矩阵'), h(Svg, { html: s.graphs?.relations?.svg })),
          h('div', { style: S.sec },
            h('div', { style: S.secT }, '摆放顺序（策略生效后）'),
            h('div', { style: { display: 'flex', gap: 8, flexWrap: 'wrap' } },
              (s.policy?.order?.place || []).map((cat) => h('span', { key: cat, style: { ...S.chip, borderColor: GH.accent } },
                `${PLACE_LABEL[cat] || cat}`))))) : null,
        tab === 'drc' ? h('div', { style: { display: 'flex', flexDirection: 'column', gap: 10 } },
          h('div', { style: S.sec }, h('div', { style: S.secT }, 'DRC 热力分布'), h(Svg, { html: s.graphs?.heatmap?.svg })),
          h(Findings, { drc: s.drc, p })) : null,
        tab === 'policy' ? h(PolicyEditor, { state: s, p }) : null,
        tab === 'actions' ? h(Actions, { actions: s.actions }) : null)
    }

    // 纯函数出口：tests/panel.test.mjs 用 node:vm 执行 factory 后从这里取函数。
    // 浏览器里同样可用（调试/手动验证），挂载失败不影响面板本身。
    if (typeof window !== 'undefined') {
      window.__pcbForgePanel = { buildHeatmapGrid, levelFor, tooltipText, dateKey }
    }

    function PcbIcon() {
      return h('svg', { width: 16, height: 16, viewBox: '0 0 16 16', fill: 'currentColor', 'aria-hidden': true },
        h('path', { d: 'M2 2h5v2H4v3H2V2zm12 0v5h-2V4H9V2h5zM2 14v-5h2v3h3v2H2zm12 0H9v-2h3V9h2v5zm-8-6h4v1.6H6V8z' }))
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        try {
          ctx.slots.inject('sidebar.panellist', () => ctx.slots.register({
            name: 'sidebar.panellist', id: 'pcb-forge', order: 56,
            label: () => 'PCB Forge',
          }, PcbIcon))
        } catch { /* ignore */ }
        try {
          ctx.slots.inject('main', () => ctx.slots.register({ name: 'main', key: 'pcb-forge' }, Panel))
        } catch { /* ignore */ }
      },
    }
  },
})
