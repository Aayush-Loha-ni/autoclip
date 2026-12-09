import { workflow } from '../analytics/observer'
import { observeStudioOperation } from '../analytics/studio'
import api from '../services/api'
import type { PlatformResult } from './uploadPostApi'

export interface YoutubeConfigView {
  configured_client: boolean
  connected: boolean
  channel_title: string
  channel_handle: string
  channel_id: string
  categories?: [string, string][]
}

export interface YoutubeJobView {
  job_id: string
  status: 'queued' | 'running' | 'submitted' | 'failed' | string
  stage?: string
  progress?: number
  error?: string
  reconnect?: boolean
  result?: {
    video_id?: string
    url?: string
    shorts_url?: string
    privacy?: string
    publish_at?: string
    kept_private?: boolean
    channel_title?: string
    export_warnings?: string[]
    contains_synthetic_media?: boolean
    synthetic_media_verified?: boolean
  }
  results?: PlatformResult[]
}

export interface YoutubePublishBody {
  title?: string
  description?: string
  subtitles: boolean
  title_card: boolean
  preset?: string
  scheduled_date?: string
  timezone?: string
  visibility: 'private' | 'public' | 'unlisted'
  category?: string
  output_variant_id?: string
  narration?: boolean
  contains_synthetic_media?: boolean
  narration_engine?: string
  narration_voice?: string
  narration_tone?: string
  extra?: Record<string, string>
}

export interface YoutubeLinkEntry {
  video_id: string
  url: string
  shorts_url?: string
  title?: string
  published_at?: string
  status?: string
  privacy?: string
  source?: string
  views?: number
  likes?: number
  comments?: number
}

export interface YoutubeLinksView {
  count: number
  links: YoutubeLinkEntry[]
  text: string
  warning?: string
  truncated?: boolean
}

export const youtubeApi = {
  getConfig: (): Promise<YoutubeConfigView> => api.get('/publish/youtube/config'),
  saveClient: (clientJson: string): Promise<YoutubeConfigView> =>
    api.put('/publish/youtube/config', { client_json: clientJson }),
  clearAccount: (): Promise<YoutubeConfigView> => api.delete('/publish/youtube/config'),
  connectUrl: (): Promise<{ auth_url: string }> => api.get('/publish/youtube/connect'),
  start: (projectId: string, clipId: string, body: YoutubePublishBody): Promise<{ ok: boolean; job_id: string; status: string }> =>
    observeStudioOperation('social_publish', () => api.post(`/publish/youtube/${encodeURIComponent(projectId)}/clips/${encodeURIComponent(clipId)}`, body), undefined, { ...workflow.context(projectId), source_type: /^studio-[a-f0-9]{32}$/.test(clipId) ? 'studio' : 'legacy', gateway: 'youtube', scheduled: !!body.scheduled_date }),
  job: (jobId: string): Promise<YoutubeJobView> => api.get(`/publish/youtube/jobs/${encodeURIComponent(jobId)}`),
  links: (includeChannel = false, includeStats = false): Promise<YoutubeLinksView> =>
    api.get('/publish/youtube/links', { params: { include_channel: includeChannel, include_stats: includeStats } }),
}
