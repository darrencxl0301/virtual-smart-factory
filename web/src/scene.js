// Three.js view of the sorting line. Pure presentation: every position comes from the server's plant snapshot.
import * as THREE from 'three'
import { OrbitControls } from 'three/addons/controls/OrbitControls.js'

const BELT_Y = 0.45            // belt top surface height, m
const BELT_W = 0.32
const ITEM = { x: 0.1, y: 0.07, z: 0.1 }
const KIND_COLOR = { A: 0x3b82f6, B: 0x22c55e, DEFECT: 0xef4444 }
const BIN_COLOR = { A: 0x3b82f6, B: 0x22c55e, REJ: 0xef4444 }
const SLOT = 0.1, COLS = 3, ROWS = 3, MAX_VISIBLE = COLS * ROWS * 5
const EXIT_S = 0.55

function labelSprite(text, { w = 256, h = 64, size = 30, color = '#d7dee9', scale = 0.34 } = {}) {
  const c = document.createElement('canvas')
  c.width = w; c.height = h
  const tex = new THREE.CanvasTexture(c)
  tex.colorSpace = THREE.SRGBColorSpace
  const spr = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex, transparent: true, depthWrite: false }))
  spr.scale.set(scale, scale * h / w, 1)
  spr.userData.draw = (t) => {
    const g = c.getContext('2d')
    g.clearRect(0, 0, w, h)
    g.font = `600 ${size}px system-ui, sans-serif`
    g.textAlign = 'center'; g.textBaseline = 'middle'
    g.fillStyle = color
    g.fillText(t, w / 2, h / 2)
    tex.needsUpdate = true
  }
  spr.userData.draw(text)
  return spr
}

function box(w, h, d, color, opts = {}) {
  const m = new THREE.Mesh(new THREE.BoxGeometry(w, h, d),
    new THREE.MeshStandardMaterial({ color, roughness: opts.rough ?? 0.7, metalness: opts.metal ?? 0.1, emissive: opts.emissive ?? 0x000000 }))
  m.castShadow = opts.cast ?? true
  m.receiveShadow = true
  return m
}

export class FactoryScene {
  constructor(canvas, cfg, { fpsCap = 0, reserved = { left: 312, right: 342 } } = {}) {
    this.cfg = cfg
    this.fpsCap = fpsCap
    this.reserved = reserved
    this.items = new Map()          // id -> { mesh, x, kind }
    this.exiting = []               // item meshes sliding / falling into a bin
    this.bins = {}                  // name -> { cfg, slots: [mesh], reserved: n, label, counts }
    this.state = null
    this.recvAt = 0
    this.lastSeq = null
    this.armDraw = { b: 0, rej: 0 }
    this.userMoved = false
    this._last = 0
    this._acc = 0

    const L = cfg.belt_length
    this.renderer = new THREE.WebGLRenderer({ canvas, antialias: true })
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2))
    this.renderer.shadowMap.enabled = true
    this.renderer.shadowMap.type = THREE.PCFSoftShadowMap
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping
    this.scene = new THREE.Scene()
    this.scene.background = new THREE.Color(0x0d1117)
    this.scene.fog = new THREE.Fog(0x0d1117, 7, 16)
    this.camera = new THREE.PerspectiveCamera(36, 1, 0.05, 50)
    this.controls = new OrbitControls(this.camera, canvas)
    this.controls.enableDamping = true
    this.controls.maxPolarAngle = Math.PI / 2 - 0.05
    this.controls.minDistance = 1.2
    this.controls.maxDistance = 8
    this.controls.addEventListener('start', () => { this.userMoved = true })

    this.scene.add(new THREE.HemisphereLight(0xbcd2ff, 0x1a1f29, 0.9))
    const sun = new THREE.DirectionalLight(0xffffff, 2.4)
    sun.position.set(L * 0.6, 4, 3)
    sun.castShadow = true
    sun.shadow.mapSize.set(1024, 1024)
    Object.assign(sun.shadow.camera, { left: -3, right: 4, top: 3, bottom: -3, near: 0.5, far: 12 })
    sun.target.position.set(L / 2, 0, 0)
    this.scene.add(sun, sun.target)

    const floor = new THREE.Mesh(new THREE.PlaneGeometry(14, 10), new THREE.MeshStandardMaterial({ color: 0x131a24, roughness: 0.95 }))
    floor.rotation.x = -Math.PI / 2
    floor.position.set(L / 2, 0, 0)
    floor.receiveShadow = true
    this.scene.add(floor)
    const grid = new THREE.GridHelper(14, 56, 0x1f2a3a, 0x182131)
    grid.position.set(L / 2, 0.002, 0)
    this.scene.add(grid)

    this._buildBelt(L)
    this._buildSensors()
    this._buildDiverters()
    this._buildBins()
    this._buildTower()
    this._buildLabels()

    this.fit()
    window.addEventListener('resize', () => this.fit())
  }

  // ---- static geometry -----------------------------------------------------------------------
  _buildBelt(L) {
    const c = document.createElement('canvas')
    c.width = 128; c.height = 32
    const g = c.getContext('2d')
    g.fillStyle = '#2a303a'; g.fillRect(0, 0, 128, 32)
    g.fillStyle = '#3a424f'; g.fillRect(0, 0, 8, 32)           // one lug per period so motion is visible
    g.fillStyle = '#222831'; g.fillRect(8, 0, 2, 32)
    this.beltTex = new THREE.CanvasTexture(c)
    this.beltTex.wrapS = THREE.RepeatWrapping
    this.beltTex.colorSpace = THREE.SRGBColorSpace
    this.beltTex.repeat.set(L / 0.1, 1)
    const belt = new THREE.Mesh(new THREE.BoxGeometry(L, 0.04, BELT_W),
      new THREE.MeshStandardMaterial({ map: this.beltTex, roughness: 0.85 }))
    belt.position.set(L / 2, BELT_Y - 0.02, 0)
    belt.receiveShadow = true
    this.scene.add(belt)
    for (const s of [-1, 1]) {
      const rail = box(L + 0.1, 0.07, 0.025, 0x5b6677, { metal: 0.5 })
      rail.position.set(L / 2, BELT_Y + 0.01, s * (BELT_W / 2 + 0.014))
      this.scene.add(rail)
    }
    for (const x of [0.08, L / 2, L - 0.08]) for (const s of [-1, 1]) {
      const leg = box(0.04, BELT_Y - 0.04, 0.04, 0x39414f, { metal: 0.4 })
      leg.position.set(x, (BELT_Y - 0.04) / 2, s * 0.2)
      this.scene.add(leg)
    }
    const hopper = box(0.22, 0.16, BELT_W + 0.06, 0x2c3645)
    hopper.position.set(-0.16, BELT_Y + 0.1, 0)
    hopper.rotation.z = -0.18
    this.scene.add(hopper)
  }

  _buildSensors() {
    const pe = this.cfg.pe_x
    this.beam = box(0.008, 0.008, BELT_W + 0.14, 0x22d3ee, { emissive: 0x0e7490, cast: false })
    this.beam.position.set(pe, BELT_Y + 0.045, 0)
    this.scene.add(this.beam)
    for (const s of [-1, 1]) {
      const post = box(0.035, 0.1, 0.035, 0x4b5565)
      post.position.set(pe, BELT_Y + 0.045, s * (BELT_W / 2 + 0.07))
      this.scene.add(post)
    }
  }

  _buildDiverters() {
    const mk = (x, side) => {      // side +1: housing on +z pushing toward -z
      const g = new THREE.Group()
      const housing = box(0.14, 0.1, 0.08, 0x4a5568, { metal: 0.5 })
      housing.position.set(x, BELT_Y + 0.03, side * 0.31)
      const rod = box(0.02, 0.02, 1, 0x9aa5b4, { metal: 0.8 })
      const plate = box(0.14, 0.07, 0.025, 0xf59e0b, { metal: 0.3 })
      g.add(housing, rod, plate)
      this.scene.add(g)
      return { g, rod, plate, x, side }
    }
    this.divB = mk(this.cfg.div_b_x, -1)       // pushes toward +z (front bin)
    this.divRej = mk(this.cfg.div_rej_x, +1)   // pushes toward -z (back bin)
    this._setArm(this.divB, 0)
    this._setArm(this.divRej, 0)
  }

  _setArm(d, e) {
    const zHome = d.side * 0.25, zOut = d.side * 0.02
    const z = zHome + (zOut - zHome) * e
    d.plate.position.set(d.x, BELT_Y + 0.045, z)
    const z0 = d.side * 0.27
    const len = Math.max(0.001, Math.abs(z - z0))
    d.rod.scale.set(1, 1, len)
    d.rod.position.set(d.x, BELT_Y + 0.045, (z + z0) / 2)
  }

  _makeBin(name, x, z, label) {
    const W = 0.36, D = 0.36, H = 0.22
    const g = new THREE.Group()
    g.position.set(x, 0, z)
    const wall = (w, h, d, px, py, pz) => { const m = box(w, h, d, 0x2a3444, { cast: false }); m.position.set(px, py, pz); g.add(m) }
    wall(W, 0.012, D, 0, 0.006, 0)
    wall(W, H, 0.012, 0, H / 2, D / 2); wall(W, H, 0.012, 0, H / 2, -D / 2)
    wall(0.012, H, D, W / 2, H / 2, 0); wall(0.012, H, D, -W / 2, H / 2, 0)
    for (const s of [-1, 1]) {
      const trim = box(W + 0.014, 0.012, 0.016, BIN_COLOR[name], { emissive: BIN_COLOR[name], cast: false })
      trim.material.emissiveIntensity = 0.45
      trim.position.set(0, H + 0.004, s * D / 2)
      g.add(trim)
    }
    const spr = labelSprite(label, { size: 28, scale: 0.36 })
    spr.position.set(0, H + 0.2, 0)
    g.add(spr)
    this.scene.add(g)
    return { name, g, x, z, W, D, H, slots: [], reserved: 0, label: spr, shown: label, labelBase: label }
  }

  _buildBins() {
    const c = this.cfg
    this.bins.A = this._makeBin('A', c.belt_length + 0.3, 0, 'BIN A')
    this.bins.B = this._makeBin('B', c.div_b_x, 0.52, 'BIN B')
    this.bins.REJ = this._makeBin('REJ', c.div_rej_x, -0.52, 'REJECT')
  }

  _slotPos(bin, i) {
    const col = i % COLS, row = Math.floor(i / COLS) % ROWS, layer = Math.floor(i / (COLS * ROWS))
    return new THREE.Vector3(bin.x + (col - 1) * SLOT, 0.012 + ITEM.y / 2 + layer * (ITEM.y + 0.004), bin.z + (row - 1) * SLOT)
  }

  _buildTower() {
    const g = new THREE.Group()
    g.position.set(0.75, 0, -0.36)
    const pole = box(0.03, 0.78, 0.03, 0x4b5565, { metal: 0.5 })
    pole.position.y = 0.39
    g.add(pole)
    this.lampMesh = {}
    const defs = [['run', 0x22c55e, 0.72], ['fault', 0xf59e0b, 0.82], ['estop', 0xef4444, 0.92]]
    for (const [k, col, y] of defs) {
      const m = new THREE.Mesh(new THREE.CylinderGeometry(0.045, 0.045, 0.085, 20),
        new THREE.MeshStandardMaterial({ color: col, emissive: col, emissiveIntensity: 0.05, roughness: 0.4 }))
      m.position.y = y
      g.add(m)
      this.lampMesh[k] = m
    }
    this.scene.add(g)
  }

  _buildLabels() {
    const c = this.cfg
    const put = (text, x, y, z) => { const s = labelSprite(text, { size: 28, color: '#a9b6c8', scale: 0.42 }); s.position.set(x, y, z); this.scene.add(s) }
    put('INFEED', 0.0, BELT_Y + 0.42, 0.0)
    put('PHOTO-EYE', c.pe_x + 0.02, BELT_Y + 0.26, 0.0)
    put('DIVERTER B', c.div_b_x, BELT_Y + 0.26, -0.3)
    put('REJECT DIVERTER', c.div_rej_x, BELT_Y + 0.26, 0.3)
  }

  // ---- camera ----------------------------------------------------------------------------------
  fit() {
    const W = window.innerWidth, H = window.innerHeight
    this.renderer.setSize(W, H, false)
    this.camera.aspect = W / H
    this.camera.updateProjectionMatrix()
    if (this.userMoved) return
    const L = this.cfg.belt_length
    const availW = Math.max(300, W - this.reserved.left - this.reserved.right)
    const needW = L + 0.95                                      // belt + hopper + end bin
    const tan = Math.tan(THREE.MathUtils.degToRad(this.camera.fov / 2))
    const dist = Math.max(2.6, (needW / availW) * H / (2 * tan) * 1.12)
    const target = new THREE.Vector3(L / 2 + 0.08, 0.2, 0.05)
    const dir = new THREE.Vector3(0.12, 0.62, 1).normalize()
    this.camera.position.copy(target).addScaledVector(dir, dist)
    this.controls.target.copy(target)
    const shift = (this.reserved.left - this.reserved.right) / 2   // centre the scene between the side panels
    this.camera.setViewOffset(W, H, -shift, 0, W, H)
    this.controls.update()
  }

  // ---- state ingestion -------------------------------------------------------------------------
  _newItemMesh(kind) {
    const m = box(ITEM.x, ITEM.y, ITEM.z, KIND_COLOR[kind] ?? 0x888888, { rough: 0.5 })
    this.scene.add(m)
    return m
  }

  _inflight(binName) { return this.exiting.filter((e) => e.bin === binName).length }

  update(s) {
    this.state = s
    this.recvAt = performance.now() / 1000

    // 1) events: items that left the belt keep their mesh and animate into the bin
    const maxSeq = s.events.reduce((m, e) => Math.max(m, e.seq), 0)
    if (this.lastSeq === null) this.lastSeq = maxSeq                  // late joiner: do not replay history
    for (const e of s.events) {
      if (e.seq <= this.lastSeq) continue
      const rec = this.items.get(e.id)
      if (!rec) continue
      this.items.delete(e.id)
      const bin = this.bins[e.bin]
      const slot = bin.reserved++
      this.exiting.push({ mesh: rec.mesh, bin: e.bin, t0: performance.now() / 1000, from: rec.mesh.position.clone(),
        to: this._slotPos(bin, slot), slot, kind: e.kind, side: e.bin === 'B' ? 1 : e.bin === 'REJ' ? -1 : 0 })
    }
    this.lastSeq = Math.max(this.lastSeq, maxSeq)

    // 2) belt items: add new, update x, drop those the server no longer reports (batch reload)
    const seen = new Set()
    for (const it of s.items) {
      seen.add(it.id)
      let rec = this.items.get(it.id)
      if (!rec) { rec = { mesh: this._newItemMesh(it.kind), x: it.x, kind: it.kind }; this.items.set(it.id, rec) }
      rec.x = it.x
    }
    for (const [id, rec] of [...this.items]) {
      if (!seen.has(id)) { this.scene.remove(rec.mesh); this.items.delete(id) }
    }

    // 3) bins: rebuild after a reload, back-fill for late joiners, keep labels in step with the plant
    for (const name of ['A', 'B', 'REJ']) this._syncBin(name, s.bins[name] || {})

    // 4) lamps and sensor beam
    for (const k of ['run', 'fault', 'estop']) this.lampMesh[k].material.emissiveIntensity = s.lamps[k] ? 1.6 : 0.05
    const blocked = !!s.io.pe_entry
    this.beam.material.color.set(blocked ? 0xff3b3b : 0x22d3ee)
    this.beam.material.emissive.set(blocked ? 0xb91c1c : 0x0e7490)
  }

  _syncBin(name, counts) {
    const bin = this.bins[name]
    const total = Object.values(counts).reduce((a, b) => a + b, 0)
    const inflight = this._inflight(name)
    const settledTarget = total - inflight
    if (bin.slots.length > total || bin.reserved > total) {           // counts went down: batch was reloaded
      for (const m of bin.slots) this.scene.remove(m)
      for (const e of this.exiting.filter((x) => x.bin === name)) this.scene.remove(e.mesh)
      this.exiting = this.exiting.filter((x) => x.bin !== name)
      bin.slots = []; bin.reserved = 0
    }
    if (inflight === 0 && bin.slots.length < Math.min(settledTarget, MAX_VISIBLE) && bin.reserved === bin.slots.length) {
      const kinds = Object.entries(counts).flatMap(([k, n]) => Array(n).fill(k))
      for (let i = bin.slots.length; i < Math.min(kinds.length, MAX_VISIBLE); i++) {
        const m = this._newItemMesh(kinds[i])
        m.position.copy(this._slotPos(bin, i))
        bin.slots.push(m)
      }
      bin.reserved = bin.slots.length
    }
    const txt = `${bin.labelBase}  ${total}`
    if (txt !== bin.shown) { bin.label.userData.draw(txt); bin.shown = txt }
  }

  // ---- per-frame -------------------------------------------------------------------------------
  frame(nowMs) {
    if (this.fpsCap > 0) {
      const min = 1000 / this.fpsCap
      if (nowMs - this._last < min) return
      this._last = nowMs
    }
    const now = nowMs / 1000
    const s = this.state
    if (s) {
      const dt = Math.min(Math.max(now - this.recvAt, 0), 0.12)
      const adv = s.belt.speed * dt                                   // dead-reckon between 30 Hz snapshots
      for (const rec of this.items.values()) rec.mesh.position.set(rec.x + adv, BELT_Y + ITEM.y / 2, 0)
      this.beltTex.offset.x = -((s.belt.travel_mm / 1000 + adv) / 0.1) % 1
      const k = 1 - Math.exp(-35 * 0.016)
      this.armDraw.b += (s.arms.b - this.armDraw.b) * k
      this.armDraw.rej += (s.arms.rej - this.armDraw.rej) * k
      this._setArm(this.divB, this.armDraw.b)
      this._setArm(this.divRej, this.armDraw.rej)
    }
    // exit animations: slide off the belt edge, then fall into the bin
    for (const e of [...this.exiting]) {
      const t = Math.min(1, (now - e.t0) / EXIT_S)
      const slide = Math.min(1, t / 0.45), fall = Math.max(0, (t - 0.45) / 0.55)
      const m = e.mesh
      if (e.side === 0) {                                             // bin A: continues along the belt, then drops
        m.position.x = e.from.x + (e.to.x - e.from.x) * Math.min(1, t / 0.6)
        m.position.z = e.from.z + (e.to.z - e.from.z) * Math.max(0, (t - 0.5) / 0.5)
        m.position.y = e.from.y + (e.to.y - e.from.y) * fall * fall
      } else {
        m.position.x = e.from.x + (e.to.x - e.from.x) * t
        m.position.z = e.from.z + (e.to.z - e.from.z) * (slide < 1 ? slide * 0.7 : 0.7 + 0.3 * fall)
        m.position.y = e.from.y + (e.to.y - e.from.y) * fall * fall
      }
      if (t >= 1) {
        m.position.copy(e.to)
        const bin = this.bins[e.bin]
        if (bin.slots.length < MAX_VISIBLE) bin.slots[e.slot] = m
        else this.scene.remove(m)
        this.exiting.splice(this.exiting.indexOf(e), 1)
      }
    }
    this.controls.update()
    this.renderer.render(this.scene, this.camera)
  }

  get debug() {
    return { belt: this.items.size, exiting: this.exiting.length,
      binSlots: Object.fromEntries(Object.entries(this.bins).map(([k, b]) => [k, b.slots.filter(Boolean).length])) }
  }
}
