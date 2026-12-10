const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { loadTs } = require('./load-ts.cjs')

const src = path.join(__dirname, '../src')
const read = rel => fs.readFileSync(path.join(src, rel), 'utf8')
const STYLES = ['editorial', 'street', 'news', 'cinema', 'classic']

test('every style poster and preview (webm + mp4) is a local bundled asset', () => {
  const media = read('features/studio/editingStyleMedia.ts')
  assert.equal(/https?:\/\//.test(media), false, 'no remote URLs')
  for (const id of STYLES) {
    for (const file of [`${id}.poster.webp`, `${id}.preview.webm`, `${id}.preview.mp4`]) {
      assert.ok(media.includes(`../../assets/editing-style/${file}`), file)
      assert.ok(fs.statSync(path.join(src, 'assets/editing-style', file)).size > 0, file)
    }
  }
})

test('picker keeps a static poster under the video and hides the video on load error', () => {
  const picker = read('features/studio/EditingStylePicker.tsx')
  assert.ok(picker.includes('posterForTemplate(id, item)'))
  assert.ok(picker.includes('<img src={poster}'))
  assert.ok(picker.includes('poster={poster}'))
  const onError = picker.slice(picker.indexOf('onError='), picker.indexOf('onPlaying='))
  assert.ok(onError.includes("classList.remove('is-playing')"))
  assert.ok(onError.includes('trackTemplatePreviewFailed'))
  const css = read('features/studio/styles/quick-output-style-picker.css')
  assert.match(css, /\.studio-style-thumb video \{\s*opacity: 0;/)
  assert.match(css, /\.studio-style-thumb video\.is-playing \{\s*opacity: 1;/)
})

test('remote catalog media routes through the backend proxy; local assets untouched', () => {
  const client = loadTs(path.join(src, 'features/studio/templateCatalogClient.ts'), {
    '../../i18n': { getLocale: () => 'en' },
    '../../utils/apiConfig': {
      buildApiUrl: p => `http://127.0.0.1:9/api/v1${p.startsWith('/') ? p : '/' + p}`,
      isApiReady: () => true,
      waitForApiReady: async () => true,
    },
  })
  const remote = 'https://cdn.example.com/posters/x.webp?a=1&b=2'
  assert.equal(
    client.resolveTemplateAssetUrl(remote),
    `http://127.0.0.1:9/api/v1/studio/templates/remote-media?url=${encodeURIComponent(remote)}`,
  )
  assert.equal(client.remoteTemplateMediaUrl(remote), client.resolveTemplateAssetUrl(remote))
  // Non-loopback http must never load raw (the backend proxy is https-only); loopback http passes through.
  assert.equal(client.resolveTemplateAssetUrl('http://192.168.1.5/x.jpg'), null)
  assert.equal(client.resolveTemplateAssetUrl('http://example.com/x.jpg'), null)
  assert.equal(client.resolveTemplateAssetUrl('http://127.0.0.1:8000/x.jpg'), 'http://127.0.0.1:8000/x.jpg')
  assert.equal(client.resolveTemplateAssetUrl('http://localhost:8000/x.jpg'), 'http://localhost:8000/x.jpg')
  assert.equal(client.resolveTemplateAssetUrl('http://localhost.:8000/x.jpg'), 'http://localhost.:8000/x.jpg')
  assert.equal(client.resolveTemplateAssetUrl('http://[::1]:8000/x.jpg'), 'http://[::1]:8000/x.jpg')
  assert.equal(client.resolveTemplateAssetUrl('http://127.5.0.9/x.jpg'), 'http://127.5.0.9/x.jpg')
  assert.equal(client.resolveTemplateAssetUrl('http://[::1'), null)
  // Installed/local asset_prefix paths keep resolving against the API base, never the proxy.
  const local = '/api/v1/studio/templates/x/assets/poster.webp'
  assert.equal(client.resolveTemplateAssetUrl(local), 'http://127.0.0.1:9/api/v1/studio/templates/x/assets/poster.webp')
  assert.equal(client.resolveTemplateAssetUrl(null), null)
  assert.equal(client.resolveTemplateAssetUrl(undefined), null)
  assert.equal(client.resolveTemplateAssetUrl(''), null)
  // Remote card must not hand raw catalog URLs to <video>/<img>.
  const card = read('features/studio/EditingStyleRemoteCard.tsx')
  assert.ok(card.includes('resolveTemplateAssetUrl(item.preview_mp4_url)'), 'remote preview via proxy resolver')
  assert.ok(card.includes('resolveTemplateAssetUrl(item.preview_webm_url)'), 'remote preview via proxy resolver')
})
