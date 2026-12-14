import { t } from '../../i18n'
import type { BilibiliJobView } from '../../publish/bilibiliApi'
import type { BlueskyPublishJobView, ZernioPublishJobView } from '../../publish/connectorsApi'
import type { AuthDialogTarget } from '../../publish/PlatformConnectors'
import type { PlatformResult, PublishJobView } from '../../publish/uploadPostApi'
import type { YoutubeJobView } from '../../publish/youtubeApi'
import { localizePublishWarning, scalarWarningText } from '../../publish/uploadPost'

export const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))

export type Track = { kind: 'upload-post' | 'bilibili' | 'zernio' | 'bluesky' | 'youtube'; jobId: string; later: boolean }

export type PublishPhase = 'idle' | 'running' | 'waiting' | 'done' | 'partial' | 'failed' | 'scheduled'

export type SettledOutcome = {
  failed: boolean
  scheduled: boolean
  accepted: boolean
  results: PlatformResult[]
  error?: string
}

export const PUBLISHABLE_CATALOG: readonly AuthDialogTarget[] = [
  'bilibili',
  'youtube',
  'tiktok',
  'instagram',
  'x',
  'linkedin',
  'threads',
  'bluesky',
]

export function isNotFound(error: unknown, detail: string): boolean {
  const response = (error as { response?: { status: number; data?: { detail?: string } } })?.response
  return response?.status === 404 && response.data?.detail === detail
}

export function translatedCoverHint(warning?: string | null, detail?: string | null): string | null {
  if (!warning) return null
  const head = t(String(warning))
  if (!detail) return head
  return `${head}：${t(String(detail))}`
}

export function coverPlatform(platforms: string[]): 'bilibili' | 'douyin' {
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

export function defaultWhen(): string {
  const date = new Date()
  date.setDate(date.getDate() + 1)
  date.setHours(9, 0, 0, 0)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}
