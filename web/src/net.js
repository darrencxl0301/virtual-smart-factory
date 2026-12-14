// WebSocket client: one socket, auto-reconnect, JSON in / JSON out.
export class Link {
  constructor({ onConfig, onState, onStatus, onError }) {
    this.h = { onConfig, onState, onStatus, onError }
    this.ws = null
    this.open = false
    this.connect()
  }

  connect() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws'
    const ws = new WebSocket(`${proto}://${location.host}/ws`)
    this.ws = ws
    ws.onopen = () => { this.open = true; this.h.onStatus(true) }
    ws.onclose = () => {
      this.open = false
      this.h.onStatus(false)
      setTimeout(() => this.connect(), 1000)
    }
    ws.onmessage = (ev) => {
      let m
      try { m = JSON.parse(ev.data) } catch { return }
      if (m.type === 'config') this.h.onConfig(m)
      else if (m.type === 'state') this.h.onState(m)
      else if (m.type === 'error') this.h.onError(m.message)
    }
  }

  send(obj) {
    if (this.open) this.ws.send(JSON.stringify(obj))
  }
}
