const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { loadTs } = require('./load-ts.cjs')

const src = file => path.resolve(__dirname, '../src', file)
const plain = v => JSON.parse(JSON.stringify(v))
const { selectAllProjectIds, toggleSelectedProject, deleteSelectedProjects } = loadTs(src('pages/projectBulkDelete.ts'))

test('select-all selects exactly the visible projects, as a copy', () => {
  const visible = ['a', 'b', 'c']
  const selected = selectAllProjectIds(visible)
  assert.deepEqual(plain(selected), ['a', 'b', 'c'])
  selected.push('x')
  assert.deepEqual(plain(visible), ['a', 'b', 'c'])
})

test('toggling a project adds then removes it without mutating the previous selection', () => {
  const start = ['a']
  assert.deepEqual(plain(toggleSelectedProject(start, 'b')), ['a', 'b'])
  assert.deepEqual(plain(toggleSelectedProject(start, 'a')), [])
  assert.deepEqual(plain(start), ['a'])
})

test('bulk delete calls the single-delete path once per selected project and continues past failures', async () => {
  const calls = []
  const result = await deleteSelectedProjects(['a', 'b', 'c'], async (id) => {
    calls.push(id)
    if (id === 'b') throw new Error('running')
  })
  assert.deepEqual(plain(calls), ['a', 'b', 'c'])
  assert.deepEqual(plain(result), { deleted: ['a', 'c'], failed: ['b'] })
})

test('HomePage wires select-all over filtered projects into the bulk-delete dialog and refresh', () => {
  const home = fs.readFileSync(src('pages/HomePage.tsx'), 'utf8')
  const handlerAt = home.indexOf('const handleBulkDelete')
  assert.ok(handlerAt >= 0, 'bulk delete handler exists')
  const handler = home.slice(handlerAt, home.indexOf('return (', handlerAt))
  assert.match(handler, /deleteSelectedProjects\(targets/)
  assert.match(handler, /projectApi\.deleteProject\(id\)/)
  assert.match(handler, /await refreshNow\(\)/)
  assert.match(handler, /acToast\.error\(/)
  assert.match(handler, /acToast\.success\(/)
  assert.doesNotMatch(home, /\bmessage\.(error|success|warning|info)\s*\(/)
  assert.match(home, /selectAllProjectIds\(visibleProjectIds\)/)
  assert.match(home, /toggleSelectedProject\(cur, id\)/)
})
