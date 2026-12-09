const { test } = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const { loadTs } = require('./load-ts.cjs')

test('#487 bindRestartRefresh pulls the list as soon as the shell signals ready', async () => {
  const { bindRestartRefresh } = loadTs(path.resolve(__dirname, '../src/hooks/useProjectPolling.ts'), {
    '../services/api': { projectApi: { getProjects: async () => [] } },
    '../store/useProjectStore': { useProjectStore: { getState: () => ({ isDragging: false }) } },
  })
  const listeners = new Set()
  const subscribe = (fn) => { listeners.add(fn); return () => listeners.delete(fn) }
  let calls = 0
  const stop = bindRestartRefresh(subscribe, async () => { calls += 1 })
  assert.equal(calls, 0)
  for (const fn of [...listeners]) fn()
  await Promise.resolve()
  assert.equal(calls, 1)
  stop()
  for (const fn of [...listeners]) fn()
  await Promise.resolve()
  assert.equal(calls, 1)
})

test('stale poll result is dropped after refreshNow supersedes it', async () => {
  const React = require('react')
  const { act } = React
  const Window = (await import('happy-dom')).Window
  const window = new Window({ url: 'http://localhost/' })
  const saved = []
  for (const [key, value] of Object.entries({ window, document: window.document, navigator: window.navigator, HTMLElement: window.HTMLElement, IS_REACT_ACT_ENVIRONMENT: true })) {
    saved.push([key, Object.getOwnPropertyDescriptor(globalThis, key)])
    Object.defineProperty(globalThis, key, { value, writable: true, configurable: true, enumerable: true })
  }
  const deferreds = []
  let refreshNow
  const updates = []
  try {
    const { useProjectPolling } = loadTs(path.resolve(__dirname, '../src/hooks/useProjectPolling.ts'), {
      '../services/api': { projectApi: { getProjects: () => { let resolve; const promise = new Promise(r => { resolve = r }); deferreds.push(resolve); return promise } } },
      '../store/useProjectStore': { useProjectStore: { getState: () => ({ isDragging: false }) } },
      __globals: { window, setInterval, clearInterval },
    })
    function Probe() { refreshNow = useProjectPolling({ enabled: true, interval: 60000, onProjectsUpdate: p => updates.push(p) }).refreshNow; return null }
    const { createRoot } = require('react-dom/client')
    const host = window.document.createElement('div')
    window.document.body.appendChild(host)
    const root = createRoot(host)
    await act(async () => { root.render(React.createElement(Probe)) })
    assert.equal(deferreds.length, 1) // immediate poll in flight
    const refreshing = refreshNow() // supersedes it (generation 2)
    assert.equal(deferreds.length, 2)
    await act(async () => { deferreds[1]([{ id: 'new', status: 'completed' }]) })
    await refreshing
    assert.deepEqual(updates, [[{ id: 'new', status: 'completed' }]])
    await act(async () => { deferreds[0]([{ id: 'stale', status: 'processing' }]) })
    assert.deepEqual(updates, [[{ id: 'new', status: 'completed' }]]) // stale dropped, not published
    await act(async () => { root.unmount() })
    host.remove()
  } finally {
    window.happyDOM.abort?.(); window.close()
    for (const [key, descriptor] of saved) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor)
      else delete globalThis[key]
    }
  }
})

test('HomePage wires apiConfigManager isReady into project polling restart', () => {
  const fs = require('node:fs')
  const src = fs.readFileSync(path.resolve(__dirname, '../src/pages/HomePage.tsx'), 'utf8')
  assert.match(src, /function\s+subscribeBackendRestart\s*\(\s*onRestart/)
  assert.match(src, /subscribeRestart:\s*subscribeBackendRestart/)
  assert.match(src, /apiConfigManager\.addListener/)
  assert.match(src, /if\s*\(\s*config\.isReady\s*\)\s*onRestart\(\)/)
})
