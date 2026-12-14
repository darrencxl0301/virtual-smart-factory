// DOM side of the HMI: buttons -> commands, snapshot -> readouts. No simulation logic lives here.
const $ = (id) => document.getElementById(id)
const OK = { A: 'A', B: 'B', REJ: 'DEFECT' }       // the only kind each bin may hold

export class HMI {
  constructor(link) {
    this.link = link
    this.connected = false
    this.prevState = null
    this.seenSeq = null
    this.estopEngaged = false
    this.tagRows = null
    $('btn-start').onclick = () => link.send({ cmd: 'press', button: 'start' })
    $('btn-stop').onclick = () => link.send({ cmd: 'press', button: 'stop' })
    $('btn-reset').onclick = () => link.send({ cmd: 'press', button: 'reset' })
    $('btn-estop').onclick = () => link.send({ cmd: 'estop', engaged: !this.estopEngaged })
    $('btn-infeed').onclick = () => link.send({ cmd: 'infeed', on: !this.infeedOn })
    $('chk-endless').onchange = (e) => link.send({ cmd: 'endless', on: e.target.checked })
    $('btn-reload').onclick = () => link.send({ cmd: 'reload', n: +$('in-n').value || 30, seed: +$('in-seed').value || 42 })
  }

  setConnected(on) {
    const wasOn = this.connected
    this.connected = on
    const b = $('b-ws')
    b.textContent = on ? 'server connected' : 'server offline'
    b.className = 'badge ' + (on ? 'ok' : 'off')
    for (const id of ['btn-start', 'btn-stop', 'btn-reset', 'btn-estop', 'btn-infeed', 'btn-reload']) $(id).disabled = !on
    if (!on && wasOn) this.log('connection to the server lost, retrying')
  }

  buildTags(cfg) {
    const host = $('tags')
    host.innerHTML = ''
    this.tagRows = {}
    for (const [title, dir] of [['plant -> PLC (inputs)', 'plant_to_plc'], ['PLC -> plant (outputs)', 'plc_to_plant']]) {
      const h = document.createElement('div')
      h.className = 'grp'; h.textContent = title
      host.appendChild(h)
      for (const t of cfg.tags.filter((x) => x.dir === dir)) {
        const n = document.createElement('div'); n.textContent = t.name
        const a = document.createElement('div'); a.className = 'addr'; a.textContent = t.iec
        const v = document.createElement('div'); v.className = 'val lo'; v.textContent = '0'
        host.append(n, a, v)
        this.tagRows[t.name] = { v, bit: t.area === 'di' || t.area === 'co' }
      }
    }
  }

  log(msg) {
    const li = document.createElement('li')
    const t = new Date().toLocaleTimeString([], { hour12: false })
    li.innerHTML = `<time>${t}</time>${msg}`
    const ul = $('log')
    ul.prepend(li)
    while (ul.children.length > 80) ul.lastChild.remove()
  }

  hint(s) {
    const p = s.plc
    if (p.phase === 'error') return `PLC start-up failed: ${p.detail}`
    if (['building', 'starting-runtime', 'compiling', 'starting-plc'].includes(p.phase)) return `Preparing the PLC: ${p.phase.replace('-', ' ')}... ${p.detail}`
    if (!p.master_connected) return 'Waiting for the PLC (OpenPLC Modbus master) to connect to the plant on port 5021.'
    switch (p.state) {
      case 'ESTOP': return s.panel.estop_nc ? 'ESTOP is latched in the PLC. Press RESET to clear it (the PLC boots in this state on purpose).' : 'E-STOP is pressed. Release it (click again), then press RESET.'
      case 'IDLE': return 'Ready. Press START to run the belt, and switch the infeed on.'
      case 'RUN': return 'Running. The PLC tracks each item by belt travel and fires the diverters.'
      case 'FAULT': return 'Fault latched (photo-eye blocked too long). Clear the cause, then press RESET.'
      default: return ''
    }
  }

  render(s) {
    // link badges
    const p = s.plc
    const pb = $('b-plc')
    if (p.phase === 'error') { pb.textContent = 'PLC error'; pb.className = 'badge off' }
    else if (!p.master_connected) { pb.textContent = ['external', 'no-plc'].includes(p.phase) ? 'waiting for PLC' : `PLC: ${p.phase}`; pb.className = 'badge warn' }
    else { pb.textContent = `OpenPLC connected - ${p.scan_rate.toFixed(0)} scans/s`; pb.className = 'badge ok' }
    $('b-lag').textContent = `plant lag ${s.diag.lag_ms} ms`

    // state banner
    const st = $('state')
    const live = p.master_connected
    st.textContent = live ? p.state : '-'
    st.className = 'state ' + (live ? 's-' + p.state.toLowerCase() : 's-none')
    $('hint').textContent = this.hint(s)
    this.estopEngaged = !s.panel.estop_nc
    $('btn-estop').setAttribute('aria-pressed', String(this.estopEngaged))
    $('estop-label').textContent = this.estopEngaged ? 'E-STOP PRESSED (click to release)' : 'E-STOP'
    for (const k of ['run', 'fault', 'estop']) $('l-' + k).classList.toggle('on', s.lamps[k])

    // infeed
    this.infeedOn = s.feed.on
    $('btn-infeed').textContent = s.feed.on ? 'Infeed ON' : 'Infeed OFF'
    $('btn-infeed').classList.toggle('on', s.feed.on)
    if (document.activeElement !== $('chk-endless')) $('chk-endless').checked = s.feed.endless

    // production
    const cnt = (b) => Object.values(s.bins[b] || {}).reduce((a, c) => a + c, 0)
    $('c-a').textContent = cnt('A'); $('c-b').textContent = cnt('B'); $('c-r').textContent = cnt('REJ')
    $('e-a').textContent = s.feed.spawned_by_kind.A; $('e-b').textContent = s.feed.spawned_by_kind.B; $('e-r').textContent = s.feed.spawned_by_kind.DEFECT
    let mis = 0
    for (const [bin, kinds] of Object.entries(s.bins)) for (const [k, n] of Object.entries(kinds)) if (k !== OK[bin]) mis += n
    const m = $('c-mis'); m.textContent = mis; m.className = mis ? 'bad' : ''
    $('c-belt').textContent = `${s.feed.on_belt} / ${s.feed.remaining}`
    $('p-in').textContent = p.total_in
    $('p-cmd').textContent = `${p.cmd_b} / ${p.cmd_rej}`
    $('p-scan').textContent = p.scan_count

    // tags
    if (this.tagRows) for (const [name, row] of Object.entries(this.tagRows)) {
      const v = s.io[name]
      row.v.textContent = row.bit ? (v ? '1' : '0') : String(v)
      row.v.className = 'val ' + (row.bit ? (v ? 'hi' : 'lo') : '')
    }

    // log: state changes and sorted items
    if (this.prevState !== null && this.prevState !== p.state && live) this.log(`PLC state <b>${this.prevState} -> ${p.state}</b>`)
    if (live || this.prevState === null) this.prevState = p.state
    const maxSeq = s.events.reduce((a, e) => Math.max(a, e.seq), 0)
    if (this.seenSeq === null) this.seenSeq = maxSeq
    for (const e of s.events) if (e.seq > this.seenSeq) {
      const good = OK[e.bin] === e.kind
      this.log(`item #${e.id} (${e.kind === 'DEFECT' ? 'defect' : 'type ' + e.kind}) -> ${e.bin === 'REJ' ? 'reject' : 'bin ' + e.bin}${good ? '' : ' <b class="bad">MIS-SORTED</b>'}`)
    }
    this.seenSeq = Math.max(this.seenSeq, maxSeq)
  }
}
