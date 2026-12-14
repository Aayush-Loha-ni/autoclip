const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')

const { loadTs } = require('./load-ts.cjs')

const read = rel => fs.readFileSync(path.join(__dirname, '..', rel), 'utf8')

test('projectApi.getProjects fetches larger pages and follows has_next pagination', () => {
  const apiSrc = read('src/services/api.ts')
  assert.match(apiSrc, /api\.get\('\/projects\/',\s*\{\s*params:\s*\{\s*page:\s*1,\s*size:\s*100\s*\}\s*\}\)/)
  assert.match(apiSrc, /pagination\?\.has_next/)
})

function loadProjectApi(pages) {
  const fetched = []
  const fakeApi = {
    get: async (_url, cfg) => { fetched.push(cfg.params.page); return pages[cfg.params.page] },
    post: async () => ({}), put: async () => ({}), delete: async () => ({}),
    interceptors: { response: { use() {} }, request: { use() {} } },
  }
  const fakeAxios = {
    create: () => fakeApi,
    isCancel: () => false,
    CanceledError: class CanceledError extends Error {},
  }
  const { projectApi } = loadTs(path.join(__dirname, '../src/services/api.ts'), {
    axios: { default: fakeAxios, ...fakeAxios },
    '../analytics/events': { trackClipsExported() {}, trackProcessingFailed() {}, trackVideoImported() {} },
    '../analytics/observer': { workflow: { rememberProject() {}, flushContexts() {} } },
    '../analytics/operations': { observeDownload: (_n, _p, cb) => cb(), observeMediaResponse: (_n, _p, cb) => cb(), observeOperation: (_n, _p, cb) => cb() },
    '../analytics/posthog': { captureBusinessEvent: () => true },
    '../analytics/workflow': { projectProperties: () => ({}) },
    '../i18n': { t: s => s },
    '../utils/apiConfig': { apiConfigManager: { getBaseUrl: () => '/api/v1', addListener: () => () => {} } },
    '../utils/errorHandler': { errorHandler: { handleError() {} } },
  })
  return { projectApi, fetched }
}

const proj = id => ({ id })

test('getProjects truncated reflects last fetched page has_next when pagination.pages is absent', async () => {
  // pages absent, second page ends the list: merged items, not truncated.
  const ended = loadProjectApi({
    1: { items: [proj('a')], pagination: { has_next: true } },
    2: { items: [proj('b')], pagination: { has_next: false } },
  })
  const merged = await ended.projectApi.getProjects()
  assert.equal(merged.map(p => p.id).join(','), 'a,b') // sandbox arrays: no deepStrictEqual across realms
  assert.equal(merged.truncated, false)
  assert.equal(ended.fetched.join(','), '1,2')

  // pages absent, every page still has_next: capped fetch still reports truncated.
  const endless = {}
  for (let page = 1; page <= 5; page++) endless[page] = { items: [proj('p' + page)], pagination: { has_next: true } }
  const capped = loadProjectApi(endless)
  const all = await capped.projectApi.getProjects()
  assert.equal(capped.fetched.join(','), '1,2,3,4,5')
  assert.equal(all.length, 5)
  assert.equal(all.truncated, true)
})

test('StudioEditor reuses completed export when clean and renders fresh MP4 when dirty', () => {
  const editorSrc = read('src/features/studio/editor/useEditorExport.ts')
  assert.match(editorSrc, /if \(!dirty && currentJob\?\.status === 'completed' && !currentJob\.clean_source\)/)
  assert.match(editorSrc, /jobs\.filter\(j => !j\.clean_source\)/)
  assert.match(editorSrc, /triggerDownloadJob\(currentJob\.job_id\)/)
  assert.match(editorSrc, /studioApi\.export\(projectId, savedDraft\.id, savedDraft\.revision/)
})
