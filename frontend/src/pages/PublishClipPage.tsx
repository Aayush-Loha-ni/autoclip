import { socialPublishErrorCode, socialPublishObserved, socialPublishOutcome } from '../analytics/studio'
import { workflow } from '../analytics/observer'
import i18n, { t } from '../i18n'
import { useTranslation } from 'react-i18next'
import { useCallback, useEffect, useRef, useState } from 'react'
import { useLocation, useNavigate, useParams } from 'react-router-dom'
import type { PostCopy } from '../features/studio/types'
import './publish-clip.css'
import { studioApi } from '../features/studio/api'
import { outputVariantPublishTarget, studioPublishPreviewPath } from '../features/studio/outputVariantPublish'
import { mediaUrl, projectApi, settingsApi } from '../services/api'
import { Btn, Icon, ProgressLine, Row, Segmented, StatusDot } from '../ui'
import { openExternalLink } from '../utils/externalLinks'
import { publishGuideHref } from '../publish/guide'
import {
  bilibiliApi, DEFAULT_BILIBILI_PARTITIONS, type BilibiliJobView, type BilibiliPartition,
} from '../publish/bilibiliApi'
import { youtubeApi, type YoutubeJobView } from '../publish/youtubeApi'
import {
  connectorsApi,
  onConnectorsChanged,
  type BlueskyPublishJobView,
  type ConnectorsOverview,
  type ZernioPublishJobView,
} from '../publish/connectorsApi'
import {
  PlatformAuthDialog,
  PlatformConnectorsDialog,
} from '../publish/PlatformConnectors'
import { nextSelectedPlatforms, resolveOverviewChannels, type AuthDialogTarget } from '../publish/connectorMeta'
import { coverApi, type CoverView } from '../publish/coverApi'
import {
  buildSchedule, localizePublishWarning, pickDefaultPlatforms, platformLabel, privateExtra, publishDestinations, readApiDetail, rememberedSelection, renderPreset, saveLastPlatforms, scalarWarningText,
  type PublishVisibility,
} from '../publish/uploadPost'
import { uploadPostApi, type PlatformResult, type PublishJobView, type UploadPostProfile } from '../publish/uploadPostApi'

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))

const EDGE_VOICE_RE = /^[A-Za-z]{2,3}(-[A-Za-z]{4})?-[A-Za-z]{2}-[A-Za-z0-9]+Neural$/
const KOKORO_EN = ['af_heart', 'af_bella', 'af_sarah', 'am_onyx', 'am_adam', 'bf_emma', 'bm_george']

type Track = { kind: 'upload-post' | 'bilibili' | 'zernio' | 'bluesky' | 'youtube'; jobId: string; later: boolean }
type SettledOutcome = {
  failed: boolean
  scheduled: boolean
  accepted: boolean
  results: PlatformResult[]
  error?: string
}

const PUBLISHABLE_CATALOG: readonly AuthDialogTarget[] = [
  'youtube',
  'bilibili',
  'tiktok',
  'instagram',
  'x',
  'linkedin',
  'threads',
  'bluesky',
]

function isNotFound(error: unknown, detail: string): boolean {
  const response = (error as { response?: { status: number; data?: { detail?: string } } })?.response
  return response?.status === 404 && response.data?.detail === detail
}

function translatedCoverHint(warning?: string | null, detail?: string | null): string | null {
  if (!warning) return null
  const head = t(String(warning))
  if (!detail) return head
  return `${head}：${t(String(detail))}`
}

function coverPlatform(platforms: string[]): 'bilibili' | 'douyin' {
  if (platforms.includes('bilibili') && platforms.every((p) => p === 'bilibili')) return 'bilibili'
  if (platforms.some((p) => ['tiktok', 'instagram', 'youtube', 'facebook', 'threads', 'pinterest'].includes(p))) {
    return 'douyin'
  }
  return 'bilibili'
}

export function settleJob(
  job: PublishJobView | BilibiliJobView | ZernioPublishJobView | BlueskyPublishJobView | YoutubeJobView,
  later: boolean,
): {
  pending: boolean
  failed: boolean
  scheduled: boolean
  accepted: boolean
  results: PlatformResult[]
  error?: string
} {
  // Surface job warnings (gateway disclosure alerts, direct-YouTube export
  // warnings) through the same error line the download flow uses below.
  const loose = job as {
    warning?: string
    warnings?: string[]
    export_warnings?: string[]
    result?: { warning?: string; warnings?: string[]; export_warnings?: string[] }
  }
  const warningParts: string[] = []
  const addWarnings = (values?: unknown) => {
    for (const value of Array.isArray(values) ? values : values != null ? [values] : []) {
      const text = scalarWarningText(value)
      if (!text) continue
      const localized = localizePublishWarning(text)
      if (!warningParts.includes(localized)) warningParts.push(localized)
    }
  }
  addWarnings(loose.result?.export_warnings)
  addWarnings(loose.result?.warnings)
  addWarnings(loose.result?.warning)
  addWarnings(loose.export_warnings)
  addWarnings(loose.warnings)
  addWarnings(loose.warning)
  const warning = warningParts.length
    ? [...warningParts.slice(0, 3), ...(warningParts.length > 3 ? [`+${warningParts.length - 3} more`] : [])].join('；')
    : undefined
  if (job.status === 'failed') {
    const accepted = Boolean('accepted_post_id' in job && job.accepted_post_id)
    const reconnectHint = 'reconnect' in job && job.reconnect ? ` ${t("请到设置页重新连接 YouTube。")}` : ''
    const failedError = job.error ? job.error + reconnectHint : reconnectHint.trim() || undefined
    return { pending: false, failed: true, scheduled: false, accepted, results: [], error: warning ? (failedError ? `${failedError}；${warning}` : warning) : failedError }
  }
  if (job.status === 'queued' || job.status === 'running') {
    return { pending: true, failed: false, scheduled: false, accepted: false, results: [] }
  }
  const ytResult = ('result' in job ? job.result : undefined) as YoutubeJobView['result']
  if (ytResult?.video_id) {
    return {
      pending: false, failed: false,
      scheduled: !ytResult.kept_private && (later || !!ytResult.publish_at),
      accepted: true,
      results: [{
        platform: 'youtube', success: true,
        url: ytResult.shorts_url || ytResult.url,
        message: ytResult.kept_private ? t("YouTube 把它留成了仅自己可见，请到 Studio 检查。") : undefined,
      }],
      error: warning,
    }
  }
  const direct = 'results' in job && job.results ? job.results : []
  if (job.status === 'scheduled') {
    return { pending: false, failed: false, scheduled: true, accepted: true, results: direct, error: warning }
  }
  if (job.status === 'completed') {
    return {
      pending: false,
      failed: direct.some((item) => !item.success && !item.skipped),
      scheduled: later,
      accepted: direct.some((item) => item.success || item.fallback_to_inbox),
      results: direct,
      error: warning,
    }
  }
  if (job.status === 'submitted') {
    const remote = 'remote' in job ? job.remote : undefined
    const results = remote?.results?.length ? remote.results : direct
    if (later) return { pending: false, failed: false, scheduled: true, accepted: true, results, error: warning }
    if (!remote?.final) return { pending: true, failed: false, scheduled: false, accepted: true, results }
    const remoteStatus = 'status' in remote ? remote.status : undefined
    const remoteOk = 'ok' in remote ? remote.ok : undefined
    const remoteFailed = remoteStatus === 'failed'
      || remoteStatus === 'not_found'
      || remoteOk === false
      || results.some((item) => !item.success && !item.skipped)
    const accepted = results.some((item) => item.success || item.fallback_to_inbox)
      || remoteStatus === 'not_found'
    const remoteError = remoteFailed ? (remote.message || undefined) : undefined
    return {
      pending: false,
      failed: remoteFailed,
      scheduled: false,
      accepted,
      results,
      error: remoteError ? (warning && !remoteError.includes(warning) ? `${remoteError}；${warning}` : remoteError) : warning,
    }
  }
  return { pending: true, failed: false, scheduled: false, accepted: false, results: [] }
}

function defaultWhen(): string {
  const date = new Date()
  date.setDate(date.getDate() + 1)
  date.setHours(9, 0, 0, 0)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export default function PublishClipPage() {
  const { id: projectId = '', clipId = '' } = useParams()
  const { search } = useLocation()
  const studioJobId = /^studio-([a-f0-9]{32})$/.exec(clipId)?.[1]
  if (studioJobId) return <StudioPublishLink key={`${projectId}/${clipId}${search}`} projectId={projectId} jobId={studioJobId} search={search} />
  return <PublishClip key={`${projectId}/${clipId}${search}`} projectId={projectId} clipId={clipId} search={search} />
}

/** Older history links identify the export without its draft. Resolve them to the same studio workspace. */
function StudioPublishLink({ projectId, jobId, search }: { projectId: string; jobId: string; search: string }) {
  const navigate = useNavigate()
  const [error, setError] = useState('')
  useEffect(() => {
    let active = true
    studioApi.get(projectId).then(workspace => {
      if (!active) return
      const job = workspace.jobs.find(item => item.job_id === jobId && item.status === 'completed')
      if (job) navigate(studioPublishPreviewPath(projectId, job.draft_id, jobId, outputVariantPublishTarget(search).uploadPost), { replace: true })
      else setError(t('成片尚未完成或不存在，请返回项目重新导出'))
    }).catch(err => { if (active) setError(readApiDetail(err, t('发布失败'))) })
    return () => { active = false }
  }, [projectId, jobId, search, navigate])
  return <div className="ac-page"><button className="ac-back" onClick={() => navigate(`/project/${projectId}`)}>{t('‹ 返回项目')}</button>
    <p role={error ? 'alert' : 'status'}>{error || t('还在处理中')}</p></div>
}

export function PublishClip({ projectId, clipId, search, preparedPost }: { projectId: string; clipId: string; search: string; preparedPost?: PostCopy }) {
  const embedded = !!preparedPost
  useTranslation()
  const studioJobId = /^studio-[a-f0-9]{32}$/.test(clipId) ? clipId.slice(7) : null
  const variantTarget = outputVariantPublishTarget(search)
  const navigate = useNavigate()
  const runId = useRef(0)

  const [clipTitle, setClipTitle] = useState('')
  const [target, setTarget] = useState<'checking' | 'confirmed' | 'unverified' | 'missing'>('checking')
  const [clipAttempt, setClipAttempt] = useState(0)
  const targetConfirmed = embedded || target === 'confirmed'
  const [loading, setLoading] = useState(true)
  const [overview, setOverview] = useState<ConnectorsOverview | null>(null)
  const [configured, setConfigured] = useState(false)
  const [biliConfigured, setBiliConfigured] = useState(false)
  const [bskyConfigured, setBskyConfigured] = useState(false)
  const [zernioConfigured, setZernioConfigured] = useState(false)
  const [ytConnected, setYtConnected] = useState(false)
  const [zernioPlatforms, setZernioPlatforms] = useState<string[]>([])
  const [zernioReconnect, setZernioReconnect] = useState<string[]>([])
  const [biliPartitions, setBiliPartitions] = useState<BilibiliPartition[]>(() => DEFAULT_BILIBILI_PARTITIONS || [])
  const [biliTid, setBiliTid] = useState<number>(21)
  const [profiles, setProfiles] = useState<UploadPostProfile[]>([])
  const [user, setUser] = useState('')
  const userRef = useRef('')
  userRef.current = user
  const [selected, setSelected] = useState<string[]>([])
  // True once the first overview/fallback resolution is applied; until then [] is "not loaded yet", not a cleared selection.
  const overviewLoadedRef = useRef(false)
  const [visibility, setVisibility] = useState<PublishVisibility>('private')
  const [when, setWhen] = useState<'now' | 'later'>('now')
  const [whenValue, setWhenValue] = useState(defaultWhen)
  const [inputTitle, setTitle] = useState('')
  const [inputDescription, setDescription] = useState('')
  const title = preparedPost?.title ?? inputTitle
  const description = preparedPost ? [preparedPost.description, preparedPost.tags.map(tag => `#${tag}`).join(' ')].filter(Boolean).join('\n\n') : inputDescription
  const [subtitles, setSubtitles] = useState(true)
  const [titleCard, setTitleCard] = useState(true)
  const [narrationOn, setNarrationOn] = useState(false)
  const [narrationEngine, setNarrationEngine] = useState<'kokoro' | 'qwen_clone' | 'edge'>('kokoro')
  const [narrationVoice, setNarrationVoice] = useState('af_heart')
  const [narrationTone, setNarrationTone] = useState('explainer')
  const [savingFile, setSavingFile] = useState(false)
  const [phase, setPhase] = useState<'idle' | 'running' | 'waiting' | 'done' | 'partial' | 'failed' | 'scheduled'>('idle')
  const [percent, setPercent] = useState(0)
  const [error, setError] = useState<string | null>(null)
  const [results, setResults] = useState<PlatformResult[]>([])
  const [cover, setCover] = useState<CoverView | null>(null)
  const [defaultCoverTitle, setDefaultCoverTitle] = useState('')
  const [editedCoverTitle, setEditedCoverTitle] = useState<string>()
  const coverTitle = editedCoverTitle ?? defaultCoverTitle
  const [coverSubtitle = '', setCoverSubtitle] = useState<string>()
  const [coverBadge = '', setCoverBadge] = useState<string>()
  const [coverBusy, setCoverBusy] = useState(false)
  const [coverHint, setCoverHint] = useState<string | null>(null)
  const [tiktokConsent, setTiktokConsent] = useState(false)
  const [authDialogTarget, setAuthDialogTarget] = useState<AuthDialogTarget | null>(null)
  const [connectorsOpen, setConnectorsOpen] = useState(false)
  const [pendingRecovery, setPendingRecovery] = useState(false)
  const activeTracksRef = useRef<Map<Track['kind'], Track>>(new Map())
  const settledOutcomesRef = useRef<Map<string, SettledOutcome>>(new Map())
  const startupFailuresRef = useRef<PlatformResult[]>([])
  const startupErrorsRef = useRef<string[]>([])
  const overviewReqRef = useRef(0)
  const coverJob = useRef(0)

  useEffect(() => {
    settingsApi.getOutputNarration().then((s) => {
      if (!s) return
      setNarrationOn(!!s.enabled && !studioJobId)
      const engine = s.engine === 'qwen_clone' || s.engine === 'edge' ? s.engine : 'kokoro'
      setNarrationEngine(engine)
      const voice = s.voice_id || ''
      if (engine === 'edge') setNarrationVoice(EDGE_VOICE_RE.test(voice) ? voice : 'en-US-AriaNeural')
      else if (engine === 'kokoro') setNarrationVoice(/^[ab][fm]_/.test(voice) ? voice : 'af_heart')
      else setNarrationVoice(voice || 'af_heart')
      setNarrationTone(s.tone || 'explainer')
    }).catch(() => {})
  }, [])

  useEffect(() => { if (overviewLoadedRef.current) saveLastPlatforms(selected) }, [selected])

  const applyOverview = useCallback((data: ConnectorsOverview, autoSelectPlatform?: string) => {
    overviewReqRef.current += 1
    setOverview(data)
    const resolved = resolveOverviewChannels(data, { currentUser: userRef.current, includeBluesky: true, includeYoutube: true })
    setConfigured(resolved.upConfigured)
    setBiliConfigured(resolved.biliConfigured)
    setBskyConfigured(resolved.bskyConfigured)
    setZernioConfigured(resolved.zernioConfigured)
    setZernioPlatforms(resolved.zernioPlatforms)
    setZernioReconnect(resolved.zernioReconnect)
    if (data?.channels?.bilibili?.partitions?.length) setBiliPartitions(data.channels.bilibili.partitions)
    setProfiles(resolved.profiles)
    setUser(resolved.nextUser)
    overviewLoadedRef.current = true
    setSelected((cur) => nextSelectedPlatforms(cur, resolved.available, resolved.combinedOverseas, autoSelectPlatform))
    setYtConnected(resolved.ytConnected)
  }, [])

  const refreshOverview = useCallback(async (autoSelectPlatform?: string) => {
    const reqId = ++overviewReqRef.current
    try {
      const fresh = await connectorsApi.getOverview(true)
      if (overviewReqRef.current !== reqId) return
      if (fresh && fresh.channels) {
        applyOverview(fresh, autoSelectPlatform)
      }
    } catch {
      // Ignore transient refresh failure so active draft/publish state stays intact.
    }
  }, [applyOverview])

  useEffect(() => {
    if (typeof onConnectorsChanged !== 'function') return
    return onConnectorsChanged(() => {
      void refreshOverview()
    })
  }, [refreshOverview])

  useEffect(() => {
    if (embedded) return
    let active = true
    const loadTarget = async () => {
      setTarget('checking')
      try {
        const project = await projectApi.getProject(projectId)
        if (!active) return
        let incomplete = !!project.clipsIncomplete
        const clips = project.clips?.length ? project.clips
          : await projectApi.getClips(projectId, () => { incomplete = true })
        if (!active) return
        const clip = clips.find(item => item.id === clipId)
        if (!clip && !incomplete) {
          setTarget('missing')
          return
        }

        let existing: CoverView | undefined
        try {
          existing = await coverApi.get(projectId, clipId, 'bilibili')
        } catch (err) {
          if (!active) return
          if (isNotFound(err, `项目 ${projectId} 没有切片 ${clipId}`)) {
            setTarget('missing')
            return
          }
        }
        if (!active) return
        const hasCover = existing?.ok === true && typeof existing.url === 'string' && !!existing.url
        const targetInMetadata = existing?.platform === 'bilibili' && (hasCover || (existing.ok === false && existing.url === null))
        if (!clip && !targetInMetadata) {
          setTarget('unverified')
          return
        }
        const nextTitle = clip?.generated_title || clip?.title || ''
        setClipTitle(nextTitle)
        setDefaultCoverTitle(existing?.title || nextTitle)
        if (existing && hasCover) {
          setCover(existing)
          const { subtitle, badge } = existing
          if (subtitle) setCoverSubtitle(current => current ?? subtitle)
          if (badge) setCoverBadge(current => current ?? badge)
        }
        setTarget('confirmed')
      } catch (err) {
        if (active) setTarget(isNotFound(err, 'Project not found') ? 'missing' : 'unverified')
      }
    }
    void loadTarget()
    return () => { active = false }
  }, [projectId, clipId, embedded, clipAttempt])

  useEffect(() => {
    const session = ++runId.current
    let cancelled = false
    activeTracksRef.current.clear()
    settledOutcomesRef.current.clear()
    startupFailuresRef.current = []
    startupErrorsRef.current = []
    setPendingRecovery(false)
    setPhase('idle')
    setResults([])
    setError(null)
    const load = async () => {
      setLoading(true)
      try {
        try {
          const reqId = ++overviewReqRef.current
          const data = await connectorsApi.getOverview(true)
          if (cancelled || runId.current !== session || overviewReqRef.current !== reqId) return
          if (data && data.channels) {
            applyOverview(data)
            return
          }
        } catch {
          // Fall back to legacy Upload-Post + Bilibili endpoints when /connectors is unavailable.
        }
        const fallbackReq = overviewReqRef.current
        const [cfg, bili, ytCfg] = await Promise.all([
          uploadPostApi.getConfig(),
          bilibiliApi.getConfig(),
          (async () => { try { return await youtubeApi.getConfig() } catch { return null } })(),
        ])
        if (cancelled || runId.current !== session || overviewReqRef.current !== fallbackReq) return
        setConfigured(cfg.configured)
        setBiliConfigured(bili.configured)
        setYtConnected(Boolean(ytCfg?.connected))
        if (bili.partitions?.length) setBiliPartitions(bili.partitions)
        let list: UploadPostProfile[] = []
        let next = ''
        if (cfg.configured) {
          const res = await uploadPostApi.profiles()
          if (cancelled || runId.current !== session || overviewReqRef.current !== fallbackReq) return
          list = res.profiles || []
          next = list.some((p) => p.username === cfg.user) ? cfg.user : (list[0]?.username || cfg.user || '')
        }
        if (overviewReqRef.current !== fallbackReq) return
        setProfiles(list)
        setUser(next)
        const connected = list.find((p) => p.username === next)?.connected_platforms || []
        const available = publishDestinations(connected, bili.configured)
        if (ytCfg?.connected && !available.includes('youtube')) available.push('youtube')
        const remembered = rememberedSelection(available)
        overviewLoadedRef.current = true
        setSelected(remembered !== null ? remembered : pickDefaultPlatforms(available))
      } catch (err) {
        if (!cancelled && runId.current === session) setError(readApiDetail(err, t("发布失败")))
      } finally {
        if (!cancelled && runId.current === session) setLoading(false)
      }
    }
    void load()
    return () => { cancelled = true; runId.current++; coverJob.current++ }
  }, [projectId, clipId, embedded, applyOverview])

  const profile = profiles.find((p) => p.username === user)
  const upConnected = profile?.connected_platforms || []
  const connectedOverseas = Array.from(new Set([...zernioPlatforms, ...upConnected]))
  const destinations = Array.from(new Set([
    ...publishDestinations(connectedOverseas, biliConfigured),
    ...(bskyConfigured ? ['bluesky'] : []),
    ...(ytConnected ? ['youtube'] : []),
  ]))
  const destinationSet = new Set(destinations)
  const allCatalogPlatforms = Array.from(new Set<string>([...destinations, ...PUBLISHABLE_CATALOG]))
    .sort((a, b) => (a === 'youtube' ? -1 : b === 'youtube' ? 1 : 0))

  const chooseUser = (next: string) => {
    setUser(next)
    const nextUpConnected = profiles.find((p) => p.username === next)?.connected_platforms || []
    const combined = Array.from(new Set([...zernioPlatforms, ...nextUpConnected]))
    const nextDest = Array.from(new Set([
      ...publishDestinations(combined, biliConfigured),
      ...(bskyConfigured ? ['bluesky'] : []),
      ...(ytConnected ? ['youtube'] : []),
    ]))
    const remembered = rememberedSelection(nextDest)
    setSelected(remembered !== null ? remembered : pickDefaultPlatforms(nextDest))
  }

  const toggle = (platform: string) => {
    if (!destinationSet.has(platform)) {
      setAuthDialogTarget(platform as AuthDialogTarget)
      return
    }
    setSelected((cur) => cur.includes(platform) ? cur.filter((p) => p !== platform) : [...cur, platform])
  }

  const ready = configured || biliConfigured || zernioConfigured || bskyConfigured || ytConnected

  const autoCover = useRef(false)
  useEffect(() => {
    if (!targetConfirmed || studioJobId || loading || !ready || error || cover || coverBusy || autoCover.current) return
    autoCover.current = true
    void generateCover(true)
  }, [targetConfirmed, studioJobId, loading, ready, error, cover, coverBusy])

  const generateCover = async (automatic = false) => {
    if (!targetConfirmed || !projectId || !clipId || coverBusy) return
    const session = ++coverJob.current
    setCoverBusy(true)
    setCoverHint(null)
    try {
      const started = await coverApi.start(projectId, clipId, {
        platform: coverPlatform(selected),
        title: automatic ? editedCoverTitle?.trim() : (coverTitle || title).trim() || undefined,
        subtitle: coverSubtitle.trim() || undefined,
        badge: coverBadge.trim() || undefined,
      })
      if (coverJob.current !== session) return
      if ('url' in started && started.url) {
        setCover(started as CoverView)
        if (started.warning) setCoverHint(translatedCoverHint(String(started.warning), started.warning_detail))
        return
      }
      const jobId = (started as { job_id: string }).job_id
      for (let i = 0; i < 90; i++) {
        await sleep(1000)
        if (coverJob.current !== session) return
        const job = await coverApi.job(jobId)
        if (job.status === 'completed' && job.result) {
          setCover(job.result)
          if (job.result.warning) setCoverHint(translatedCoverHint(job.result.warning, job.result.warning_detail))
          return
        }
        if (job.status === 'failed' || job.status === 'cancelled') {
          setCoverHint(t(job.error || "封面生成失败，发布时会用截帧"))
          return
        }
      }
      setCoverHint(t("封面还在生成，发布时会用截帧兜底"))
    } catch (err) {
      setCoverHint(readApiDetail(err, t("封面生成失败，发布时会用截帧")))
    } finally {
      if (coverJob.current === session) setCoverBusy(false)
    }
  }

  const reconnect = Array.from(new Set([...zernioReconnect, ...(profile?.reconnect_platforms || [])]))
    .filter((p) => !destinationSet.has(p))
    .map(platformLabel)
    .join(' · ')
  const busy = phase === 'running' || phase === 'waiting' || savingFile
  const preset = renderPreset(selected)
  const longYoutube = selected.includes('youtube') && title.trim().length > 100
  const needsTiktokConsent = selected.includes('tiktok') && zernioPlatforms.includes('tiktok')
  const hasPublicOnlySelected = selected.some((p) =>
    p === 'bluesky'
    || (zernioPlatforms.includes(p) && p !== 'youtube' && p !== 'tiktok'),
  )

  const pollTracks = async (session: number) => {
    const telemetryGeneration = workflow.generation()
    const telemetryEnabled = workflow.active(telemetryGeneration)
    const observed = new Set<string>(settledOutcomesRef.current.keys())
    const deadline = Date.now() + 30 * 60 * 1000
    let waitMs = 2000
    let sawPending = false
    let consecutivePollErrors = 0
    setPendingRecovery(false)
    while (Date.now() < deadline) {
      if (runId.current !== session) return
      await sleep(waitMs)
      if (runId.current !== session) return
      const unresolved = Array.from(activeTracksRef.current.values())
      let pollErr: string | null = null
      for (const track of unresolved) {
        let job: PublishJobView | BilibiliJobView | ZernioPublishJobView | BlueskyPublishJobView | YoutubeJobView
        try {
          job = track.kind === 'upload-post'
            ? await uploadPostApi.job(track.jobId)
            : track.kind === 'zernio'
              ? await connectorsApi.zernioJob(track.jobId)
              : track.kind === 'bluesky'
                ? await connectorsApi.blueskyJob(track.jobId)
                : track.kind === 'youtube'
                  ? await youtubeApi.job(track.jobId)
                  : await bilibiliApi.job(track.jobId)
        } catch (err) {
          if (runId.current !== session) return
          pollErr = readApiDetail(err, t("发布失败"))
          continue
        }
        if (runId.current !== session) return
        const settled = settleJob(job, track.later)
        if (!settled.pending) {
          activeTracksRef.current.delete(track.kind)
          settledOutcomesRef.current.set(track.jobId, {
            failed: settled.failed,
            scheduled: settled.scheduled,
            accepted: settled.accepted,
            results: settled.results,
            error: settled.error,
          })
          if (!observed.has(track.jobId)) {
            observed.add(track.jobId)
            const publishOutcome = socialPublishOutcome(job.status, settled.scheduled, settled.results)
            const publishErrorCode = (publishOutcome === 'error' || publishOutcome === 'partial')
              && typeof socialPublishErrorCode === 'function'
              ? socialPublishErrorCode(job, settled)
              : undefined
            if (telemetryEnabled) socialPublishObserved(telemetryGeneration, {
              ...workflow.context(projectId, studioJobId || undefined), source_type: studioJobId ? 'studio' : 'legacy', gateway: track.kind,
              outcome: publishOutcome,
              ...(publishErrorCode ? { error_code: publishErrorCode } : {}),
            })
          }
        }
      }
      const startupFailures = startupFailuresRef.current
      const startupErrors = startupErrorsRef.current
      let failed = startupFailures.length > 0
      let scheduled = false
      let anyAccepted = false
      const msgParts: string[] = []
      msgParts.push(...startupErrors)
      const merged: PlatformResult[] = [...startupFailures]
      for (const outcome of settledOutcomesRef.current.values()) {
        if (outcome.failed) failed = true
        if (outcome.scheduled) scheduled = true
        if (outcome.accepted || outcome.scheduled || outcome.results.some((r) => r.success || r.fallback_to_inbox)) {
          anyAccepted = true
        }
        if (outcome.error && !msgParts.includes(outcome.error)) msgParts.push(outcome.error)
        merged.push(...outcome.results)
      }
      const msg = msgParts.join('；')
      const stillPending = activeTracksRef.current.size > 0
      setResults(merged)
      if (pollErr && stillPending) {
        consecutivePollErrors += 1
        if (consecutivePollErrors >= 3) {
          setError(msg ? `${pollErr}；${msg}` : pollErr)
          setPendingRecovery(true)
          setPhase(anyAccepted ? 'partial' : 'failed')
          return
        }
        setError(pollErr)
        waitMs = Math.min(waitMs * 2, 10000)
        continue
      }
      consecutivePollErrors = 0
      setError(msg || null)
      if (stillPending) {
        sawPending = true
        setPhase(merged.length ? 'waiting' : 'running')
        setPercent(merged.length ? 72 : 36)
        waitMs = merged.length ? 10000 : 2000
        continue
      }
      setPercent(100)
      setPendingRecovery(false)
      if (failed && !anyAccepted) setPhase('failed')
      else if (failed) setPhase('partial')
      else if (scheduled) setPhase('scheduled')
      else setPhase('done')
      return
    }
    setError(sawPending ? t("已提交，正在等各平台结果") : t("正在渲成片并提交"))
    setPendingRecovery(activeTracksRef.current.size > 0)
    setPhase('partial')
  }

  const checkPendingStatus = async () => {
    if (activeTracksRef.current.size === 0 || busy) return
    const session = runId.current
    setError(null)
    setPhase('waiting')
    await pollTracks(session)
  }

  const publish = async () => {
    if (!targetConfirmed) return
    if (activeTracksRef.current.size > 0) {
      await checkPendingStatus()
      return
    }
    const sendBili = selected.includes('bilibili')
    const sendBskyDirect = selected.includes('bluesky') && bskyConfigured
    const sendYoutubeDirect = selected.includes('youtube') && ytConnected
    const remaining = selected.filter((item) => item !== 'bilibili' && !(item === 'bluesky' && sendBskyDirect) && !(item === 'youtube' && sendYoutubeDirect))
    const zernioSet = new Set(zernioPlatforms)
    const zernioTargets = remaining.filter((item) => zernioSet.has(item))
    const upTargets = remaining.filter((item) => !zernioSet.has(item))

    if (!sendBili && !sendBskyDirect && !sendYoutubeDirect && !zernioTargets.length && !upTargets.length) {
      setError(t("至少选一个平台"))
      return
    }
    if (visibility === 'private' && (sendBskyDirect || upTargets.includes('bluesky') || zernioTargets.some((p) => p !== 'youtube' && p !== 'tiktok'))) {
      setError(t('publish.connectors.public_only_hint'))
      return
    }
    if (zernioTargets.includes('tiktok') && !tiktokConsent) {
      setError(t('publish.connectors.tiktok_consent_required'))
      return
    }
    if (upTargets.length && !user) {
      setError(t("还没有 profile。到 Upload-Post 创建一个，并连接要发布的账号。"))
      return
    }
    const schedule = buildSchedule(when, whenValue, Intl.DateTimeFormat().resolvedOptions().timeZone, Date.now())
    if (!schedule.ok) {
      setError(schedule.reason === 'empty' ? t("选择发出的时间") : t("时间要晚于现在"))
      return
    }
    if (sendBskyDirect && when === 'later') {
      setError(t('publish.connectors.bsky_no_schedule'))
      return
    }

    const session = runId.current
    const later = when === 'later'
    settledOutcomesRef.current.clear()
    startupFailuresRef.current = []
    startupErrorsRef.current = []
    setPendingRecovery(false)
    setError(null)
    setResults([])
    setPhase('running')
    setPercent(12)
    const recordStartFailure = (failedPlatforms: string[], err: unknown) => {
      const detail = readApiDetail(err, t("发布失败"))
      startupErrorsRef.current.push(detail)
      for (const plat of failedPlatforms) {
        startupFailuresRef.current.push({ platform: plat, success: false, error: detail })
      }
    }
    if (zernioTargets.length && runId.current === session) {
      try {
        const started = await connectorsApi.startZernio(projectId, clipId, {
          platforms: zernioTargets,
          preset: renderPreset(zernioTargets),
          output_variant_id: variantTarget.uploadPost,
          title: title.trim() || undefined,
          description: description.trim() || undefined,
          subtitles,
          title_card: titleCard, narration: studioJobId ? false : narrationOn, narration_engine: narrationEngine, narration_voice: narrationVoice, narration_tone: narrationTone,
          scheduled_date: schedule.scheduled_date,
          timezone: schedule.timezone,
          visibility,
          tiktok_consent: zernioTargets.includes('tiktok') ? tiktokConsent : false,
        })
        if (runId.current !== session) return
        activeTracksRef.current.set('zernio', { kind: 'zernio', jobId: started.job_id, later })
      } catch (err) {
        if (runId.current !== session) return
        recordStartFailure(zernioTargets, err)
      }
    }
    if (upTargets.length && runId.current === session) {
      try {
        const started = await uploadPostApi.start(projectId, clipId, {
          platforms: upTargets,
          user,
          preset: renderPreset(upTargets),
          output_variant_id: variantTarget.uploadPost,
          title: title.trim() || undefined,
          description: description.trim() || undefined,
          subtitles,
          title_card: titleCard, narration: studioJobId ? false : narrationOn, narration_engine: narrationEngine, narration_voice: narrationVoice, narration_tone: narrationTone,
          scheduled_date: schedule.scheduled_date,
          timezone: schedule.timezone,
          extra: privateExtra(upTargets, visibility),
        })
        if (runId.current !== session) return
        activeTracksRef.current.set('upload-post', { kind: 'upload-post', jobId: started.job_id, later })
      } catch (err) {
        if (runId.current !== session) return
        recordStartFailure(upTargets, err)
      }
    }
    if (sendBskyDirect && runId.current === session) {
      try {
        const started = await connectorsApi.startBluesky(projectId, clipId, {
          preset: renderPreset(['bluesky']),
          output_variant_id: variantTarget.uploadPost,
          title: title.trim() || undefined,
          description: description.trim() || undefined,
          subtitles,
          title_card: titleCard, narration: studioJobId ? false : narrationOn, narration_engine: narrationEngine, narration_voice: narrationVoice, narration_tone: narrationTone,
          visibility,
        })
        if (runId.current !== session) return
        activeTracksRef.current.set('bluesky', { kind: 'bluesky', jobId: started.job_id, later: false })
      } catch (err) {
        if (runId.current !== session) return
        recordStartFailure(['bluesky'], err)
      }
    }
    if (sendYoutubeDirect && runId.current === session) {
      try {
        const started = await youtubeApi.start(projectId, clipId, {
          title: title.trim() || undefined,
          description: description.trim() || undefined,
          subtitles,
          title_card: titleCard, narration: studioJobId ? false : narrationOn, narration_engine: narrationEngine, narration_voice: narrationVoice, narration_tone: narrationTone,
          preset: renderPreset(['youtube']),
          scheduled_date: schedule.scheduled_date,
          timezone: schedule.timezone,
          visibility,
          output_variant_id: variantTarget.uploadPost,
        })
        if (runId.current !== session) return
        activeTracksRef.current.set('youtube', { kind: 'youtube', jobId: started.job_id, later })
      } catch (err) {
        if (runId.current !== session) return
        recordStartFailure(['youtube'], err)
      }
    }
    if (sendBili && runId.current === session) {
      try {
        const started = await bilibiliApi.start(projectId, clipId, {
          output_variant_id: variantTarget.bilibili,
          title: title.trim() || undefined,
          description: description.trim() || undefined,
          subtitles,
          title_card: titleCard, narration: studioJobId ? false : narrationOn, narration_engine: narrationEngine, narration_voice: narrationVoice, narration_tone: narrationTone,
          scheduled_date: schedule.scheduled_date,
          timezone: schedule.timezone,
          visibility,
          tid: biliTid,
        })
        if (runId.current !== session) return
        activeTracksRef.current.set('bilibili', { kind: 'bilibili', jobId: started.job_id, later })
      } catch (err) {
        if (runId.current !== session) return
        recordStartFailure(['bilibili'], err)
      }
    }
    if (runId.current !== session) return
    if (activeTracksRef.current.size === 0) {
      setResults([...startupFailuresRef.current])
      setError(startupErrorsRef.current.join('；') || t("发布失败"))
      setPhase('failed')
      return
    }
    if (startupErrorsRef.current.length) {
      setResults([...startupFailuresRef.current])
      setError(startupErrorsRef.current.join('；'))
    }
    await pollTracks(session)
  }

  const downloadFile = async () => {
    if (savingFile || phase === 'running' || phase === 'waiting') return
    const session = runId.current
    setSavingFile(true)
    setError(null)
    setPercent(8)
    try {
      const started = await projectApi.startClipExport(projectId, clipId, {
        preset,
        subtitles,
        title_card: titleCard, narration: studioJobId ? false : narrationOn, narration_engine: narrationEngine, narration_voice: narrationVoice, narration_tone: narrationTone,
      })
      for (let i = 0; i < 1800; i++) {
        await sleep(1000)
        if (runId.current !== session) return
        const job = await projectApi.getExportJob(projectId, started.job_id)
        if (runId.current !== session) return
        setPercent(job.percent ?? 20)
        if (job.status === 'completed') {
          await projectApi.downloadExport(projectId, started.job_id)
          if (runId.current !== session) return
          setPercent(100)
          const warns = job.result?.warnings
          if (warns?.length) setError([...warns.map(localizePublishWarning).slice(0, 3), ...(warns.length > 3 ? [`+${warns.length - 3} more`] : [])].join('；'))
          return
        }
        if (job.status === 'failed') {
          setError(job.error || t("导出失败"))
          return
        }
      }
      setError(t("导出超时，请稍后在输出目录查看"))
    } catch (err) {
      if (runId.current !== session) return
      setError(readApiDetail(err, t("导出失败")))
    } finally {
      setSavingFile(false)
    }
  }

  const summary = phase === 'done'
    ? t("各平台都已完成")
    : phase === 'partial'
      ? t("有的平台没有发出去")
      : phase === 'scheduled'
        ? t("已排期。到点会自动发出，可以关掉应用。")
        : phase === 'waiting'
          ? t("已提交，正在等各平台结果")
          : phase === 'running'
            ? t("正在渲成片并提交")
            : null

  const showMedia = !loading && targetConfirmed && !!clipId
  const handleAuthorized = (plat: string, next?: ConnectorsOverview) => {
    setError(null)
    if (next) {
      applyOverview(next, plat)
    } else {
      void refreshOverview(plat)
    }
  }

  const coverImage = cover?.url?.startsWith('/api/v1/') ? mediaUrl(cover.url.slice('/api/v1'.length)) : cover?.url
  const loadingState = (loading || (!embedded && target === 'checking')) && <div className="publish-loading" role="status"><StatusDot tone="accent" label={t("还在处理中")} /></div>
  const controls = !loading && <div className="publish-controls">
          <div className="publish-panel-head">
            <h2>{t(ready ? '发布设置' : '发布账号')}</h2>
            <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
              <Btn size="sm" variant="text" onClick={() => setConnectorsOpen(true)}>{t('publish.connectors.manage_accounts')}</Btn>
              <a href={publishGuideHref(i18n.language)} onClick={(e) => { e.preventDefault(); void openExternalLink(publishGuideHref(i18n.language)) }}>{t("操作教程")}<Icon.External size={12} /></a>
            </div>
          </div>
          {target === 'unverified' && <div role="status">
            <p>{t('切片列表未加载完整。')}</p>
            <Btn size="sm" onClick={() => setClipAttempt(n => n + 1)}>{t('重试')}</Btn>
          </div>}
          {target === 'missing' && <p role="status">{t('该项目中没有这个切片。')}</p>}
          {!ready && !error && <div className="publish-account-setup">
            <p>{t('连接账号后，即可将成片发布到平台。')}</p>
            <div className="ac-dest-pills" style={{ marginBottom: 12 }}>
              {PUBLISHABLE_CATALOG.map((p) => (
                <button
                  key={p}
                  type="button"
                  className="ac-dest-pill ac-dest-pill--unconnected"
                  onClick={() => setAuthDialogTarget(p)}
                >
                  + {platformLabel(p)}
                </button>
              ))}
            </div>
            <Btn size="sm" variant="cta" onClick={() => setConnectorsOpen(true)}>{t('配置发布账号')}</Btn>
          </div>}
          <div className="publish-fields">
            {ready && (
              <>
                {profiles.length > 0 && (
                  <Row label={t("默认账号")}>
                    {profiles.length === 1 ? <span>{user}</span> : <Segmented size="sm" ariaLabel={t("默认账号")} value={user} onChange={chooseUser}
                      options={profiles.map((p) => ({ value: p.username, label: p.username }))} />}
                  </Row>
                )}
                <Row label={t("选择要发布的平台")} hint={t('publish.connectors.click_to_connect_hint')} stack>
                  <div className="ac-dest-pills" role="group" aria-label={t("选择要发布的平台")}>
                    {allCatalogPlatforms.map((p) => {
                      const isConnected = destinationSet.has(p)
                      const isSelected = selected.includes(p)
                      return (
                        <button
                          key={p}
                          type="button"
                          className={`ac-dest-pill${isConnected ? '' : ' ac-dest-pill--unconnected'}`}
                          aria-pressed={isConnected ? isSelected : undefined}
                          onClick={() => toggle(p)}
                          disabled={busy}
                        >
                          {isConnected ? <i className="ac-dot ac-dot--ok" aria-hidden /> : <span aria-hidden>+</span>}
                          <span>{platformLabel(p)}</span>
                        </button>
                      )
                    })}
                  </div>
                </Row>
                {configured && profiles.length > 0 && !upConnected.length && !zernioPlatforms.length && !biliConfigured && !bskyConfigured && !reconnect && (
                  <p style={{ color: 'var(--ac-sub)', fontSize: 13 }}>{t("这个账号还没有连接平台。")}</p>
                )}
                {reconnect && (
                  <p style={{ color: 'var(--ac-sub)', fontSize: 13, margin: '8px 0 0' }}>{t("需要重新连接：{{platforms}}", { platforms: reconnect })}</p>
                )}
                <Row label={t("何时")}>
                  <Segmented size="sm" ariaLabel={t("何时")} value={when} onChange={setWhen}
                    options={[{ value: 'now', label: t("现在发") }, { value: 'later', label: t("定时") }]} />
                </Row>
                {when === 'later' && (
                  <Row label={t("选择发出的时间")} hint={selected.includes('bilibili') ? t("B 站定时要晚于现在两小时。") : undefined}>
                    <input className="ac-input" style={{ width: 220 }} type="datetime-local" aria-label={t("选择发出的时间")} value={whenValue} onChange={(e) => setWhenValue(e.target.value)} />
                  </Row>
                )}
                <Row
                  label={t("可见范围")}
                  hint={hasPublicOnlySelected ? t('publish.connectors.public_only_hint') : t("默认先发到自己看得到的地方。公开会直接出现在账号上。")}
                >
                  <Segmented size="sm" ariaLabel={t("可见范围")} value={visibility} onChange={setVisibility}
                    options={[{ value: 'private', label: t("仅自己") }, { value: 'public', label: t("公开") }]} />
                </Row>
                {needsTiktokConsent && (
                  <label className="studio-branding-option" style={{ marginTop: 8 }}>
                    <input
                      type="checkbox"
                      checked={tiktokConsent}
                      disabled={busy}
                      onChange={(e) => setTiktokConsent(e.target.checked)}
                    />
                    <span>{t('publish.connectors.tiktok_consent_label')}</span>
                  </label>
                )}
                {selected.includes('bilibili') && (
                  <Row label={t("视频分区")} hint={t("publish.bili.partition_hint")}>
                    <select
                      className="ac-input"
                      style={{ width: 220 }}
                      aria-label={t("视频分区")}
                      value={biliTid}
                      disabled={busy}
                      onChange={(e) => setBiliTid(Number(e.target.value) || 21)}
                    >
                      {biliPartitions.map((item) => (
                        <option key={item.tid} value={item.tid}>{item.name}</option>
                      ))}
                    </select>
                  </Row>
                )}
                {!embedded && <>
                <Row wide label={t("标题")} hint={longYoutube ? t("YouTube 标题超过 100 字时会自动缩短。") : t("不填就用切片标题。")}>
                  <input className="ac-input" aria-label={t("标题")} value={title} onChange={(e) => setTitle(e.target.value)} />
                </Row>
                <Row wide label={t("描述")} hint={t("YouTube、LinkedIn、Facebook、Pinterest 和 B 站会用到。")}>
                  <textarea className="ac-input ac-textarea" style={{ minHeight: 88 }} aria-label={t("描述")} value={description} onChange={(e) => setDescription(e.target.value)} />
                </Row>
                <Row stack label={t("封面")} hint={t("生图失败或未生成时，投稿会自动截帧，不会卡住发布。")}>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 12, width: '100%' }}>
                    <div style={{
                      width: '100%',
                      maxWidth: 360,
                      aspectRatio: coverPlatform(selected) === 'douyin' ? '9 / 16' : '16 / 9',
                      background: 'var(--ac-thumb)',
                      borderRadius: 12,
                      overflow: 'hidden',
                      border: '1px solid var(--ac-line)',
                    }}>
                      {cover?.url ? (
                        <img src={coverImage || undefined} alt={t("封面")} style={{ width: '100%', height: '100%', objectFit: 'cover', display: 'block' }} />
                      ) : (
                        <div style={{ height: '100%', display: 'grid', placeItems: 'center', color: 'var(--ac-muted)', fontSize: 13 }}>
                          {coverBusy ? t("正在生成封面") : t("还没有封面")}
                        </div>
                      )}
                    </div>
                    <input className="ac-input" aria-label={t("封面标题")} placeholder={t("封面标题")} value={coverTitle} onChange={(e) => setEditedCoverTitle(e.target.value)} />
                    <input className="ac-input" aria-label={t("封面副标题")} placeholder={t("封面副标题")} value={coverSubtitle} onChange={(e) => setCoverSubtitle(e.target.value)} />
                    <input className="ac-input" aria-label={t("封面角标")} placeholder={t("封面角标")} value={coverBadge} onChange={(e) => setCoverBadge(e.target.value)} />
                    <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                      <Btn size="sm" loading={coverBusy} disabled={!targetConfirmed || busy} onClick={() => void generateCover()}>
                        {cover?.url ? t("重新生成封面") : t("生成封面")}
                      </Btn>
                      <Btn size="sm" onClick={() => navigate('/settings?section=cover')}>{t("封面设置")}</Btn>
                    </div>
                    {coverHint && <p style={{ margin: 0, color: 'var(--ac-sub)', fontSize: 12.5 }}>{coverHint}</p>}
                    {cover?.method === 'frame' && !coverHint && (
                      <p style={{ margin: 0, color: 'var(--ac-sub)', fontSize: 12.5 }}>{t("当前是截帧封面")}</p>
                    )}
                  </div>
                </Row>
                </>}
              </>
            )}
            {!studioJobId && (
              <>
                <Row label={t("字幕")} hint={t("把这段的字幕压进画面")}>
                  <Segmented size="sm" ariaLabel={t("字幕")} value={subtitles ? 'on' : 'off'} onChange={(v) => setSubtitles(v === 'on')}
                    options={[{ value: 'on', label: t("显示") }, { value: 'off', label: t("不显示") }]} />
                </Row>
                <Row label={t("片头标题")} hint={t("片头约 4 秒显示标题文字")}>
                  <Segmented size="sm" ariaLabel={t("片头标题")} value={titleCard ? 'on' : 'off'} onChange={(v) => setTitleCard(v === 'on')}
                    options={[{ value: 'on', label: t("显示") }, { value: 'off', label: t("不显示") }]} />
                </Row>
                <Row label={t("解说配音")} hint={t("AI 生成解说词并配音，盖过原声讲解")}>
                  <Segmented size="sm" ariaLabel={t("解说配音")} value={narrationOn ? 'on' : 'off'} onChange={(v) => setNarrationOn(v === 'on')}
                    options={[{ value: 'on', label: t("开启") }, { value: 'off', label: t("关闭") }]} />
                </Row>
                {narrationOn && (
                  <>
                    <Row label={t("配音引擎")}>
                      <Segmented size="sm" ariaLabel={t("配音引擎")} value={narrationEngine} onChange={(v) => {
                        const engine = v as 'kokoro' | 'qwen_clone' | 'edge'
                        setNarrationEngine(engine)
                        // Voice ids are engine-specific: reset when switching engines.
                        if (engine === 'edge' && !EDGE_VOICE_RE.test(narrationVoice)) setNarrationVoice('en-US-AriaNeural')
                        if (engine === 'kokoro' && !KOKORO_EN.includes(narrationVoice)) setNarrationVoice('af_heart')
                      }}
                        options={[{ value: 'kokoro', label: t("Kokoro（默认）") }, { value: 'edge', label: t("Edge TTS（免费多语言）") }, { value: 'qwen_clone', label: t("我的声音克隆（本机）") }]} />
                    </Row>
                    {narrationEngine === 'kokoro' ? (
                      <Row label={t("配音")} hint={t("Kokoro 模型将在首次导出时下载（约 190MB）")}>
                        <select className="ac-input" aria-label={t("配音")} value={narrationVoice} onChange={(e) => setNarrationVoice(e.target.value)}>
                          {['af_heart', 'af_bella', 'af_sarah', 'am_onyx', 'am_adam', 'bm_george'].map((v) => (
                            <option key={v} value={v}>{v}</option>
                          ))}
                        </select>
                      </Row>
                    ) : narrationEngine === 'edge' ? (
                      <Row label={t("配音")} hint={t("Edge TTS 需联网；微软免费语音，支持中英日韩西德法等多语言")}>
                        <select className="ac-input" aria-label={t("配音")} value={narrationVoice} onChange={(e) => setNarrationVoice(e.target.value)}>
                          {['en-US-AriaNeural', 'en-US-JennyNeural', 'en-US-GuyNeural', 'en-US-ChristopherNeural', 'en-GB-SoniaNeural', 'en-GB-RyanNeural', 'en-AU-NatashaNeural', 'es-ES-ElviraNeural', 'es-MX-DaliaNeural', 'de-DE-KatjaNeural', 'fr-FR-DeniseNeural', 'ja-JP-NanamiNeural', 'zh-CN-XiaoxiaoNeural', 'zh-CN-YunxiNeural', 'ko-KR-SunHiNeural'].map((v) => (
                            <option key={v} value={v}>{v}</option>
                          ))}
                        </select>
                      </Row>
                    ) : (
                      <Row label={t("配音")} hint={t("使用本机克隆声音服务器（127.0.0.1:5003）")}>
                        <span style={{ color: 'var(--ac-sub)', fontSize: 13 }}>{t("使用本机克隆声音服务器（127.0.0.1:5003）")}</span>
                      </Row>
                    )}
                    <Row label={t("解说语气")}>
                      <Segmented size="sm" ariaLabel={t("解说语气")} value={narrationTone} onChange={setNarrationTone}
                        options={[
                          { value: 'explainer', label: t("讲解") },
                          { value: 'recap', label: t("回顾") },
                          { value: 'hype', label: t("热血") },
                          { value: 'calm', label: t("平静") },
                        ]} />
                    </Row>
                  </>
                )}
              </>
            )}
          </div>

          {!studioJobId && (
            <p className="ac-sub" style={{ marginTop: 16 }}>
              {t("成片跟着账号走：有竖屏账号就渲成 9:16，只发 B 站时按横屏，只有横屏海外账号时按原画。")}
            </p>
          )}
          {busy && <div style={{ marginTop: 16 }}><ProgressLine percent={percent} /></div>}
          {summary && <p style={{ marginTop: 12, color: 'var(--ac-sub)', fontSize: 13 }}>{summary}</p>}
          {results.length > 0 && (
            <div style={{ marginTop: 8 }}>
              {results.map((r) => {
                const tone = r.skipped ? 'muted' : r.success ? 'ok' : 'error'
                const note = r.skipped
                  ? t("该平台未连接，已跳过")
                  : r.fallback_to_inbox
                    ? t("进了 TikTok 收件箱，需要在 App 里再发一次")
                    : (r.error || r.message || '')
                return (
                  <div key={r.platform} style={{ display: 'flex', justifyContent: 'space-between', gap: 12, alignItems: 'center', padding: '10px 0', borderTop: '1px solid var(--ac-line)' }}>
                    <StatusDot tone={tone} label={<>{platformLabel(r.platform || '')}{note ? <span style={{ color: 'var(--ac-muted)' }}> · {note}</span> : null}</>} />
                    {r.url && (
                      <a href={r.url} onClick={(e) => { e.preventDefault(); void openExternalLink(r.url!) }} style={{ color: 'var(--ac-accent)', fontSize: 13 }}>{t("打开链接")}</a>
                    )}
                  </div>
                )
              })}
            </div>
          )}
          {error && <p role="alert" style={{ marginTop: 12, color: 'var(--ac-error)', fontSize: 13 }}>{error}</p>}

          {(ready || (pendingRecovery && activeTracksRef.current.size > 0) || phase === 'done' || phase === 'partial' || phase === 'scheduled') && (
            <div className="publish-submit">
              {pendingRecovery && activeTracksRef.current.size > 0 ? (
                <Btn variant="cta" loading={phase === 'running' || phase === 'waiting'} disabled={savingFile} onClick={() => void checkPendingStatus()}>
                  {t("重试")}
                </Btn>
              ) : ready && phase !== 'done' && phase !== 'partial' && phase !== 'scheduled' ? (
                <Btn variant="cta" loading={phase === 'running' || phase === 'waiting'} disabled={!targetConfirmed || !selected.length || savingFile} onClick={() => void publish()}>
                  {when === 'later' ? t("排期发布") : t("开始发布")}
                </Btn>
              ) : null}
              {(phase === 'done' || phase === 'partial' || phase === 'scheduled') && (
                <Btn onClick={() => navigate(`/project/${projectId}/publish`)}>{t("查看发布记录")}</Btn>
              )}
            </div>
          )}
          <PlatformAuthDialog
            open={authDialogTarget !== null}
            platform={authDialogTarget}
            overview={overview}
            onClose={() => setAuthDialogTarget(null)}
            onAuthorized={handleAuthorized}
          />
          <PlatformConnectorsDialog
            open={connectorsOpen}
            onClose={() => setConnectorsOpen(false)}
            onAuthorized={handleAuthorized}
          />
        </div>
  if (embedded) return <section className="studio-publish-destinations">{loadingState}{controls}</section>
  return (
    <div className="ac-page publish-clip-page">
      <header>
        <button className="ac-back" onClick={() => navigate(`/project/${projectId}`)}>
          <Icon.Back />{t("项目")}
        </button>
        <h1 className="ac-title">{t("发布")}</h1>
      </header>

      {loadingState}
      <div className="publish-layout">
        {showMedia && <section className="publish-media" aria-label={t('视频预览')}>
          <video key={clipId} controls playsInline preload="metadata" aria-label={clipTitle || t('视频预览')}
            src={projectApi.getClipVideoUrl(projectId, clipId)} poster={coverImage || undefined} />
          <div className="publish-media-info">
            <h2>{clipTitle || t("切片")}</h2>
            <Btn size="sm" loading={savingFile} disabled={busy} onClick={() => void downloadFile()}>{t("下载成片")}</Btn>
          </div>
        </section>}
        {controls}

      </div>
    </div>
  )
}
