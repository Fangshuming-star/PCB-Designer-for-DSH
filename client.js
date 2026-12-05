/**
 * dsh-pcb-forge 客户端面板（右侧栏 tab「PCB」）
 *
 * 只做 PCB 相关的事：
 *  - 看板子（顶面/底面/合成渲染图）
 *  - 看指标（器件/网络/走线/过孔/DRC）
 *  - 看门控（P0–P9 色块）与规划图（Host 生成的 SVG）
 *  - 看 AI 最近动作（.pcbforge/actions.jsonl）
 *  - 一键重跑 DRC
 *
 * 数据全部走 Host 插件注册的同源路由；不联网、不引第三方库。
 */
window.__ModuleLoader__.load({
  id: 'dsh-pcb-forge',
  factory(require) {
    const React = require('react')
    const h = React.createElement
    const { useCallback, useEffect, useState } = React

    const C = {
      pass: '#1f7a4d',
      fail: '#a4262c',
      blocked: '#8a5a00',
      stale: '#6b5b00',
      pending: '#8a8a8a',
    }
    const S = {
      root: { display: 'flex', flexDirection: 'column', gap: 10, padding: 10, height: '100%', overflow: 'auto', fontSize: 12 },
      hdr: { display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 8 },
      title: { fontWeight: 600, fontSize: 14 },
      sub: { opacity: 0.65, fontSize: 11, marginTop: 2 },
      btn: { border: '1px solid #3a3a3a', background: 'transparent', color: 'inherit', borderRadius: 6, padding: '3px 8px', cursor: 'pointer', fontSize: 11 },
      btnPri: { border: '1px solid #1f7a4d', background: '#1f7a4d22', color: 'inherit', borderRadius: 6, padding: '3px 8px', cursor: 'pointer', fontSize: 11 },
      row: { display: 'flex', gap: 6, flexWrap: 'wrap' },
      tab: { border: '1px solid #3a3a3a', background: 'transparent', color: 'inherit', borderRadius: 999, padding: '2px 10px', cursor: 'pointer', fontSize: 11 },
      tabOn: { border: '1px solid #4a8', background: '#4a8a3a22', color: 'inherit', borderRadius: 999, padding: '2px 10px', cursor: 'pointer', fontSize: 11 },
      img: { width: '100%', borderRadius: 8, border: '1px solid #333', background: '#0b1a14' },
      sec: { border: '1px solid #333', borderRadius: 8, padding: 8, display: 'flex', flexDirection: 'column', gap: 6 },
      secT: { fontWeight: 600, fontSize: 12, opacity: 0.9 },
      chip: { display: 'inline-flex', alignItems: 'center', gap: 4, border: '1px solid #3a3a3a', borderRadius: 999, padding: '2px 8px', fontSize: 11 },
      card: { display: 'flex', gap: 8, flexWrap: 'wrap' },
      metric: { border: '1px solid #333', borderRadius: 8, padding: '6px 10px', minWidth: 64 },
      metT: { fontSize: 10, opacity: 0.6 },
      metV: { fontSize: 16, fontWeight: 600 },
      item: { borderLeft: '3px solid #444', paddingLeft: 8, marginBottom: 6, lineHeight: 1.45 },
      muted: { opacity: 0.6 },
      err: { color: '#d88', whiteSpace: 'pre-wrap' },
      svgWrap: { overflow: 'auto' },
      mono: { fontFamily: 'ui-monospace, Consolas, monospace', fontSize: 10.5, opacity: 0.75 },
    }

    async function getJson(url) {
      const r = await fetch(url, { credentials: 'include', headers: { accept: 'application/json' } })
      const text = await r.text()
      let data
      try {
        data = JSON.parse(text)
      } catch {
        throw new Error(`${url} 返回非 JSON（HTTP ${r.status}）`)
      }
      if (!r.ok || data.ok === false) throw new Error(data?.error?.message || data?.error || `HTTP ${r.status}`)
      return data
    }

    function usePanel() {
      const [state, setState] = useState(null)
      const [err, setErr] = useState(null)
      const [busy, setBusy] = useState(false)
      const [view, setView] = useState('composite')
      const [tick, setTick] = useState(0)
      const load = useCallback(async () => {
        try {
          setState(await getJson('/api/pcb-forge/state'))
          setErr(null)
        } catch (e) {
          setErr(String(e && e.message ? e.message : e))
        }
      }, [])
      useEffect(() => {
        void load()
        const t = setInterval(() => void load(), 8000)
        return () => clearInterval(t)
      }, [load])
      const run = useCallback(async (task, project) => {
        setBusy(true)
        try {
          await fetch('/api/pcb-forge/run', {
            method: 'POST',
            credentials: 'include',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ task, project }),
          })
        } finally {
          setBusy(false)
          setTick((n) => n + 1)
          void load()
        }
      }, [load])
      return { state, err, busy, view, setView, load, run, tick }
    }

    function Metrics({ stats, drc }) {
      const s = stats || {}
      const c = (drc && drc.counts) || {}
      const cells = [
        ['器件', s.footprints],
        ['网络', s.nets],
        ['走线', s.tracks],
        ['过孔', s.vias],
        ['DRC err', c.error ?? '—'],
        ['DRC warn', c.warn ?? '—'],
      ]
      return h('div', { style: S.card }, cells.map(([k, v]) =>
        h('div', { key: k, style: S.metric },
          h('div', { style: S.metT }, k),
          h('div', { style: { ...S.metV, color: k.startsWith('DRC err') && v > 0 ? C.fail : undefined } }, String(v ?? '—')))))
    }

    function Gates({ gates }) {
      const ids = ['P0', 'P1', 'P2', 'P3', 'P4', 'P5', 'P6', 'P7', 'P8', 'P9']
      return h('div', { style: S.row }, ids.map((id) => {
        const st = (gates || {})[id] || 'pending'
        const color = C[st] || C.pending
        return h('span', { key: id, style: { ...S.chip, borderColor: color, color }, title: st },
          h('span', { style: { width: 6, height: 6, borderRadius: 3, background: color, display: 'inline-block' } }),
          `${id} ${st}`)
      }))
    }

    function Findings({ drc }) {
      const list = (drc && drc.findings) || []
      if (!list.length) return h('div', { style: S.sec }, h('div', { style: S.secT }, 'DRC 问题'), h('div', { style: S.muted }, '没有记录到问题'))
      const top = list.slice(0, 8)
      return h('div', { style: S.sec },
        h('div', { style: S.secT }, `DRC 问题（显示 ${top.length}/${list.length}）`),
        top.map((f, i) => h('div', { key: i, style: { ...S.item, borderLeftColor: C[f.severity] || C.pending, borderLeftWidth: f.severity === 'error' ? 4 : 3 } },
          h('div', null, h('b', null, f.severity || '?'), ' · ', f.rule || '', f.chapter ? `（第 ${f.chapter} 章）` : ''),
          h('div', null, f.message || ''),
          f.fix ? h('div', { style: S.muted }, '修法：', f.fix) : null)),
        list.length > top.length ? h('div', { style: S.muted }, `还有 ${list.length - top.length} 条，见 reports/last.md`) : null)
    }

    function Actions({ actions }) {
      const all = actions || []
      const last = all.length ? all[all.length - 1] : null
      const running = last && last.phase === 'start' ? last : null
      const list = all.filter((a) => a.phase !== 'start').slice(-10).reverse()
      const elapsed = running ? Math.max(0, Math.round((Date.now() - new Date(running.ts).getTime()) / 1000)) : 0
      return h('div', { style: S.sec },
        h('div', { style: S.secT }, 'AI 动作'),
        running ? h('div', { style: { ...S.item, borderLeftColor: '#1b5e9e' } },
          h('div', { style: S.mono }, '进行中 · ', running.tool, ' · ', `${elapsed}s`),
          h('div', { style: S.muted }, JSON.stringify(running.args || {}))) : null,
        list.length === 0 && !running ? h('div', { style: S.muted }, '还没有动作记录（跑一次 pcb_* 工具后出现）') :
          list.map((a, i) => h('div', { key: i, style: { ...S.item, borderLeftColor: a.ok ? C.pass : C.fail } },
            h('div', { style: S.mono }, new Date(a.ts).toLocaleTimeString(), ' · ', a.tool, ' · ', `${a.ms} ms`),
            h('div', { style: S.muted }, a.ok ? 'ok' : `失败：${a.error || ''}`))))
    }

    function Graph({ svg }) {
      if (!svg) return h('div', { style: S.muted }, '尚未规划（先跑 pcb_plan）')
      return h('div', { style: S.svgWrap, dangerouslySetInnerHTML: { __html: svg } })
    }

    function Panel() {
      const p = usePanel()
      const s = p.state
      if (p.err && !s) {
        return h('div', { style: S.root }, h('div', { style: S.secT }, 'PCB Forge'), h('div', { style: S.err }, p.err),
          h('div', { style: S.muted }, '先在对话里跑一次 pcb_status 或 pcb_demo，面板会自动跟随最近操作的工程。'))
      }
      if (!s) return h('div', { style: S.root }, h('div', { style: S.muted }, '读取中…'))
      const size = Array.isArray(s.size) ? `${s.size[0]} × ${s.size[1]} mm` : '—'
      const views = [['front', '顶面'], ['back', '底面'], ['composite', '合成']]
      return h('div', { style: S.root },
        h('div', { style: S.hdr },
          h('div', null,
            h('div', { style: S.title }, s.project || 'PCB'),
            h('div', { style: S.sub }, `阶段 ${s.phase || '?'} · ${size} · ${(s.footprints || []).length} 器件`),
            h('div', { style: S.mono }, s.root || '')),
          h('div', { style: { display: 'flex', gap: 6 } },
            h('button', { style: S.btn, onClick: () => void p.load(), disabled: p.busy }, '刷新'),
            h('button', { style: S.btnPri, onClick: () => void p.run('drc', s.root), disabled: p.busy }, p.busy ? '运行中…' : '跑 DRC'))),
        h('div', { style: S.row }, views.map(([v, label]) =>
          h('button', { key: v, style: p.view === v ? S.tabOn : S.tab, onClick: () => p.setView(v) }, label))),
        h('img', {
          src: `/api/pcb-forge/render?view=${p.view}&t=${p.tick}`,
          style: S.img,
          alt: 'board',
        }),
        h(Metrics, { stats: s.stats, drc: s.drc }),
        h(Gates, { gates: s.gates }),
        h(Findings, { drc: s.drc }),
        h('div', { style: S.sec }, h('div', { style: S.secT }, '阶段规划'), h(Graph, { svg: s.graph && s.graph.svg })),
        h(Actions, { actions: s.actions }))
    }

    function Title() {
      return h('span', { style: { fontSize: 12, fontWeight: 600 } }, 'PCB Forge')
    }

    function Overlay({ onClose }) {
      return h('div', {
        style: {
          position: 'fixed', inset: 0, zIndex: 9999, background: 'rgba(0,0,0,.55)',
          display: 'flex', justifyContent: 'flex-end',
        },
      },
        h('div', {
          style: {
            width: 'min(560px, 94vw)', background: '#141414', color: '#eee',
            borderLeft: '1px solid #3a3a3a', display: 'flex', flexDirection: 'column',
          },
        },
          h('div', {
            style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between',
                     padding: '8px 10px', borderBottom: '1px solid #333' },
          },
            h('b', { style: { fontSize: 13 } }, 'PCB Forge'),
            h('button', { style: S.btn, onClick: onClose }, '关闭')),
          h('div', { style: { flex: 1, overflow: 'auto' } }, h(Panel))))
    }

    function DockButton() {
      const [open, setOpen] = useState(false)
      return h('div', { style: { display: 'inline-flex', gap: 6, alignItems: 'center' } },
        h('button', {
          style: { ...S.btn, borderColor: '#1f7a4d', fontWeight: 600 },
          title: '打开 PCB Forge 面板',
          onClick: () => setOpen(true),
        }, 'PCB Forge'),
        open ? h(Overlay, { onClose: () => setOpen(false) }) : null)
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        const reg = (slot, comp, key) => {
          try {
            ctx.slots.inject(slot, () => ctx.slots.register({ name: slot, key: key || 'pcb-forge' }, comp))
          } catch {
            /* 该插槽不存在时忽略，其它入口仍可用 */
          }
        }
        // 三处入口：右侧栏 tab（有则用）、标题、输入框 dock 按钮（兜底，必然可见）
        reg('sidebar.right.pane.tab', Panel)
        reg('sidebar.right.pane.tab.title', Title)
        reg('conversation.composer.dock', DockButton, 'pcb-forge-dock')
      },
    }
  },
})
