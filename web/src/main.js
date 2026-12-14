import './style.css'
import { Link } from './net.js'
import { HMI } from './hmi.js'
import { FactoryScene } from './scene.js'

const params = new URLSearchParams(location.search)
const fpsCap = Number(params.get('fps')) || 0           // ?fps=10 caps rendering (software-GL machines, CI)

let scene = null
let hmi = null
let pending = null

const link = new Link({
  onConfig: (cfg) => {
    if (!scene) scene = new FactoryScene(document.getElementById('view'), cfg, { fpsCap })
    hmi.buildTags(cfg)
    if (pending) { scene.update(pending); pending = null }
  },
  onState: (s) => {
    window.__vsf.state = s
    hmi.render(s)
    if (scene) scene.update(s); else pending = s
  },
  onStatus: (on) => hmi.setConnected(on),
  onError: (msg) => hmi.log(`<b class="bad">server: ${msg}</b>`),
})
hmi = new HMI(link)
hmi.setConnected(false)

window.__vsf = { state: null, get scene() { return scene?.debug }, link }   // read-only hooks for the verification script

function loop(t) {
  if (scene) scene.frame(t)
  requestAnimationFrame(loop)
}
requestAnimationFrame(loop)
