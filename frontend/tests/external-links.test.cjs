const { test } = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const { loadTs } = require('./load-ts.cjs')

function loadLinks(opened) {
  return loadTs(path.resolve(__dirname, '../src/utils/externalLinks.tsx'), {
    '../i18n': { t: (value) => value },
    __globals: { window: { open: (url) => opened.push(url) } },
  })
}

test('openExternalLink allows only http/https and refuses other schemes', async () => {
  const opened = []
  const links = loadLinks(opened)
  assert.equal(links.isAllowedExternalUrl('https://example.com/x'), true)
  assert.equal(links.isAllowedExternalUrl('http://example.com'), true)
  for (const bad of ['javascript:alert(1)', 'file:///etc/passwd', 'data:text/html;base64,PGI+', 'ms-settings:privacy', '/relative/path', 'not a url', '']) {
    assert.equal(links.isAllowedExternalUrl(bad), false, bad)
    await links.openExternalLink(bad)
  }
  assert.deepEqual(opened, [])
  await links.openExternalLink('https://example.com/ok')
  assert.deepEqual(opened, ['https://example.com/ok'])
})

test('the unused ExternalLink component is gone', () => {
  const fs = require('node:fs')
  const src = fs.readFileSync(path.resolve(__dirname, '../src/utils/externalLinks.tsx'), 'utf8')
  assert.equal(src.includes('ExternalLink:'), false)
  assert.equal(src.includes('export const ExternalLink'), false)
})
