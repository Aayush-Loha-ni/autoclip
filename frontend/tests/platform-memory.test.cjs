const { test } = require('node:test')
const assert = require('node:assert/strict')
const path = require('path')
const { loadTs } = require('./load-ts.cjs')

function plain(value) {
  return JSON.parse(JSON.stringify(value))
}

function storage() {
  const data = new Map()
  return {
    getItem: key => data.get(key) ?? null,
    setItem: (key, value) => { data.set(key, value) },
    removeItem: key => { data.delete(key) },
  }
}

const memory = loadTs(path.join(__dirname, '../src/features/studio/platformMemory.ts'))

test('YouTube Shorts is the default platform at every locale before any remembered choice', () => {
  const box = storage()
  memory.bindPlatformStorage(box)
  assert.equal(memory.hasSuccessHistory(), false)
  assert.deepEqual(plain(memory.platformsForLocale('zh-CN', false)), ['youtube_shorts'])
  assert.deepEqual(plain(memory.platformsForLocale('en-US', false)), ['youtube_shorts'])
  assert.deepEqual(plain(memory.resolvePlatforms(true, 'zh-CN', null, false).platforms), ['youtube_shorts'])
  assert.deepEqual(plain(memory.resolvePlatforms(true, 'en', null, false).platforms), ['youtube_shorts'])
  assert.equal(memory.resolvePlatforms(true, 'zh-CN', null, false).source, 'locale')
})

test('YouTube Shorts stays the default after first success for every locale', () => {
  const box = storage()
  memory.bindPlatformStorage(box)
  assert.equal(memory.markFirstSuccess('2026-10-30T00:00:00.000Z'), true)
  assert.equal(memory.hasSuccessHistory(), true)
  assert.equal(memory.markFirstSuccess('2026-10-31T00:00:00.000Z'), false)
  assert.deepEqual(plain(memory.platformsForLocale('zh-CN', true)), ['youtube_shorts'])
  assert.deepEqual(plain(memory.platformsForLocale('en', true)), ['youtube_shorts'])
  assert.deepEqual(plain(memory.resolvePlatforms(true, 'zh-CN', null).platforms), ['youtube_shorts'])
})

test('T1: remembered and manual defaults stay unrestricted', () => {
  const box = storage()
  memory.bindPlatformStorage(box)
  memory.writeRememberedPlatforms(['bilibili', 'xiaohongshu', 'douyin'])
  // Explicit remembered list (manual multi-select) is never clipped by T1.
  assert.deepEqual(plain(memory.resolvePlatforms(true, 'zh-CN', ['bilibili', 'xiaohongshu', 'douyin'], false).platforms), ['bilibili', 'xiaohongshu', 'douyin'])
  assert.equal(memory.resolvePlatforms(true, 'zh-CN').source, 'remembered')
  assert.deepEqual(plain(memory.resolvePlatforms(false, 'zh-CN', null, false)), { platforms: ['youtube_shorts'], source: 'user' })
})

test('T1: reuse stash carries platforms and source meta once', () => {
  const box = storage()
  memory.bindPlatformStorage(box)
  memory.stashReuseImport({
    platforms: ['xiaohongshu', 'not-real'],
    sourceUrl: 'https://example.com/v',
    sourceMeta: { project_id: 'p1', source_url: 'https://example.com/v' },
  })
  const once = memory.takeReuseImport()
  assert.deepEqual(plain(once.platforms), ['xiaohongshu'])
  assert.equal(once.sourceUrl, 'https://example.com/v')
  assert.equal(once.sourceMeta.project_id, 'p1')
  assert.equal(memory.takeReuseImport(), null)
})

test('T1: suggest another platform prefers 小红书 / Shorts', () => {
  assert.equal(memory.suggestAnotherPlatform('zh-CN', ['douyin']), 'xiaohongshu')
  assert.equal(memory.suggestAnotherPlatform('en', ['tiktok']), 'youtube_shorts')
})
