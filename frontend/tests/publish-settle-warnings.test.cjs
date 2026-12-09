const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { loadTs } = require('./load-ts.cjs')

const src = file => path.resolve(__dirname, '../src', file)
const enCatalog = JSON.parse(fs.readFileSync(src('i18n/locales/en.json'), 'utf8'))

const UNVERIFIED_ZH = '无法验证此次上传的 YouTube 已更改内容声明，如有需要请在 YouTube Studio 中检查并设置。'
const COPYRIGHT_ZH = 'YouTube Shorts 超过 60 秒且存在版权声明时会被全球屏蔽——含权属不明音乐的切片请保持在 60 秒以内，或改用已授权音频。'
const GATEWAY_ZH = '发布网关无法设置 YouTube 的「已更改内容」声明，请在 YouTube Studio 中手动设置。'

const UNVERIFIED_EN = 'YouTube\'s altered-content disclosure could not be verified for this upload — please check and set "Altered content" in YouTube Studio if needed.'
const COPYRIGHT_EN = 'Shorts longer than 60s are blocked worldwide while a copyright claim is active — keep clips with unclear music/rights at 60s or shorter, or use cleared audio.'
const GATEWAY_NARRATION_EN = "AI narration was applied but this gateway cannot set YouTube's Altered-content disclosure — set it manually in YouTube Studio"
const GATEWAY_SYNTHETIC_EN = "Synthetic-media disclosure was requested but this gateway cannot set YouTube's Altered-content disclosure — set it manually in YouTube Studio"

const { settleJob } = loadTs(src('pages/PublishClipPage.tsx'), {
  '../analytics/studio': {},
  '../analytics/observer': { workflow: { generation: () => 1, active: () => false, context: () => ({}) } },
  '../i18n': { default: { language: 'en' }, t: key => enCatalog[key] ?? key },
  'react-i18next': { useTranslation: () => ({}) },
  'react-router-dom': { useNavigate: () => () => {}, useLocation: () => ({ search: '' }), useParams: () => ({ id: 'p', clipId: 'c' }) },
  '../features/studio/api': { studioApi: {} },
  '../features/studio/outputVariantPublish': { outputVariantPublishTarget: () => ({ uploadPost: undefined, bilibili: undefined }), studioPublishPreviewPath: () => '#' },
  '../services/api': { mediaUrl: value => value, projectApi: {}, settingsApi: { getOutputNarration: async () => null } },
  '../ui': { Btn: () => null, Icon: {}, ProgressLine: () => null, Row: () => null, Segmented: () => null, StatusDot: () => null },
  '../utils/externalLinks': { openExternalLink: () => {} },
  '../publish/guide': { publishGuideHref: () => '#' },
  './publish-clip.css': {},
  '../publish/bilibiliApi': { bilibiliApi: {}, DEFAULT_BILIBILI_PARTITIONS: [] },
  '../publish/youtubeApi': { youtubeApi: {} },
  '../publish/connectorsApi': { connectorsApi: {}, onConnectorsChanged: () => () => {} },
  '../publish/PlatformConnectors': { PlatformAuthDialog: () => null, PlatformConnectorsDialog: () => null },
  '../publish/connectorMeta': { nextSelectedPlatforms: () => [], resolveOverviewChannels: () => ({}) },
  '../publish/coverApi': { coverApi: {} },
  '../publish/uploadPostApi': { uploadPostApi: {} },
})

test('settleJob surfaces export_warnings on a successful direct YouTube job, with the unverified-disclosure text localized via the en catalog', () => {
  assert.equal(typeof settleJob, 'function')
  assert.equal(enCatalog[UNVERIFIED_ZH], UNVERIFIED_EN)
  const settled = settleJob({
    job_id: 'yt1',
    status: 'completed',
    result: {
      video_id: 'vid1',
      url: 'https://youtu.be/vid1',
      export_warnings: [UNVERIFIED_EN],
    },
  }, false)
  assert.equal(settled.failed, false)
  assert.equal(settled.error, UNVERIFIED_EN)
  assert.equal(settled.results[0].platform, 'youtube')
  assert.equal(settled.results[0].success, true)
})

test('settleJob maps the >60s copyright warning to its localized key', () => {
  assert.equal(enCatalog[COPYRIGHT_ZH], COPYRIGHT_EN)
  const settled = settleJob({
    job_id: 'yt2',
    status: 'completed',
    result: { video_id: 'vid2', url: 'https://youtu.be/vid2', export_warnings: [COPYRIGHT_EN] },
  }, false)
  assert.equal(settled.error, COPYRIGHT_EN)
})

test('settleJob maps both gateway disclosure variants to one localized warning and dedups them', () => {
  assert.equal(enCatalog[GATEWAY_ZH], GATEWAY_NARRATION_EN)
  const settled = settleJob({
    job_id: 'gw1',
    status: 'completed',
    warnings: [GATEWAY_SYNTHETIC_EN, GATEWAY_NARRATION_EN],
    result: { export_warnings: [GATEWAY_NARRATION_EN] },
    results: [{ platform: 'youtube', success: true, url: 'https://youtu.be/x' }],
  }, false)
  assert.equal(settled.error, GATEWAY_NARRATION_EN)
})

test('settleJob dedups repeated warnings and passes unmapped warnings through raw', () => {
  const settled = settleJob({
    job_id: 'gw2',
    status: 'completed',
    warning: 'dup warn',
    warnings: ['dup warn', 'something else'],
    result: { export_warnings: ['dup warn', 'something else'] },
    results: [{ platform: 'tiktok', success: true }],
  }, false)
  assert.equal(settled.error, 'dup warn；something else')
})

test('backend warning strings behind localizePublishWarning match the en catalog verbatim', () => {
  const readBackend = file => fs.readFileSync(path.resolve(__dirname, '../../backend', file), 'utf8')
  const sources = [
    readBackend('services/youtube_publish_service.py'),
    readBackend('services/upload_post_publisher.py'),
    readBackend('services/zernio_publisher.py'),
  ]
  const combined = sources.join('\n')
  for (const substring of ['could not be verified', 'blocked worldwide', 'Altered-content disclosure']) {
    assert.ok(combined.includes(substring), substring)
  }
  // Backend warnings are implicit Python string concatenations split across
  // lines; join adjacent fragments (preserving escaped quotes) to rebuild them.
  const normalizePy = src => src.replace(/\\"/g, '\u0001').replace(/"\s*\n\s*"/g, '').replace(/"/g, '').replace(/\u0001/g, '"')
  const normalized = sources.map(normalizePy).join('\n')
  assert.ok(normalized.includes(UNVERIFIED_EN), 'unverified warning in backend source')
  assert.ok(normalized.includes(COPYRIGHT_EN), 'copyright warning in backend source')
  assert.ok(normalized.includes(GATEWAY_NARRATION_EN), 'gateway narration warning in backend source')
  assert.ok(normalized.includes(GATEWAY_SYNTHETIC_EN), 'gateway synthetic warning in backend source')
  assert.equal(enCatalog[UNVERIFIED_ZH], UNVERIFIED_EN)
  assert.equal(enCatalog[COPYRIGHT_ZH], COPYRIGHT_EN)
  assert.equal(enCatalog[GATEWAY_ZH], GATEWAY_NARRATION_EN)
})

test('settleJob drops container/null warnings instead of stringifying them, keeping scalars', () => {
  const settled = settleJob({
    job_id: 'gw3',
    status: 'completed',
    warnings: [{ detail: 'x' }, ['nested'], null, 7, true, 'keep'],
    results: [{ platform: 'tiktok', success: true }],
  }, false)
  assert.equal(settled.error, '7；true；keep')
})

test('settleJob failed branch includes the computed warning instead of discarding it', () => {
  const settled = settleJob({
    job_id: 'yt3',
    status: 'failed',
    error: 'boom',
    result: { export_warnings: [COPYRIGHT_EN] },
  }, false)
  assert.equal(settled.failed, true)
  assert.match(settled.error, /boom/)
  assert.ok(settled.error.includes(COPYRIGHT_EN), settled.error)
})
