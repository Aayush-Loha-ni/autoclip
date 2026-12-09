const { test } = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const { loadTs } = require('./load-ts.cjs')

const src = file => path.resolve(__dirname, '../src', file)
const data = new Map()
const fakeStorage = {
  getItem: key => data.get(key) ?? null,
  setItem: (key, value) => { data.set(key, String(value)) },
  removeItem: key => { data.delete(key) },
}
const KEY = 'autoclip.publish.lastPlatforms'
const fmt = v => JSON.stringify(v)
const { nextSelectedPlatforms } = loadTs(src('publish/connectorMeta.ts'), {
  '../i18n': { t: key => key },
  __globals: { localStorage: fakeStorage },
})

test('an unavailable autoSelectPlatform does not fan out to all combined overseas platforms', () => {
  data.clear()
  // No memory: fall through to the youtube-first default, not every overseas platform.
  assert.deepEqual([...nextSelectedPlatforms([], ['youtube', 'tiktok', 'instagram'], ['tiktok', 'instagram'], 'bluesky')], ['youtube'])
  // Remembered selection still applies on the fall-through path.
  data.set(KEY, fmt(['instagram']))
  assert.deepEqual([...nextSelectedPlatforms([], ['youtube', 'tiktok', 'instagram'], ['tiktok', 'instagram'], 'bluesky')], ['instagram'])
  // A still-valid current selection wins over memory/default.
  assert.deepEqual([...nextSelectedPlatforms(['tiktok'], ['youtube', 'tiktok', 'instagram'], ['tiktok', 'instagram'], 'bluesky')], ['tiktok'])
  // An available autoSelectPlatform keeps its existing precedence.
  assert.deepEqual([...nextSelectedPlatforms(['tiktok'], ['youtube', 'tiktok'], ['tiktok'], 'youtube')], ['tiktok', 'youtube'])
})

test('a remembered empty selection stays empty instead of falling back to defaults', () => {
  data.set(KEY, fmt([]))
  assert.deepEqual([...nextSelectedPlatforms([], ['youtube', 'tiktok'], ['tiktok'])], [])
  data.delete(KEY)
  assert.deepEqual([...nextSelectedPlatforms([], ['youtube', 'tiktok'], ['tiktok'])], ['youtube'])
})
