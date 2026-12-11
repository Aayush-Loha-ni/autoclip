import { useEffect, useRef, useState } from 'react'
import { acToast } from '../../ui/toast'
import { settingsApi } from '../../services/api'
import { t } from '../../i18n'
import { Row, Segmented } from '../../ui'

type NarrationDefaults = {
  enabled: boolean
  engine: string
  voice_id: string
  tone: string
  duck_db: number
  qwen_base_url: string
}

const FALLBACK: NarrationDefaults = {
  enabled: false, engine: 'kokoro', voice_id: 'af_heart', tone: 'explainer',
  duck_db: -12, qwen_base_url: 'http://127.0.0.1:5003',
}
const KOKORO_VOICES = ['af_heart', 'af_bella', 'af_sarah', 'am_onyx', 'am_adam', 'bm_george']
const EDGE_VOICES = [
  'en-US-AriaNeural', 'en-US-JennyNeural', 'en-US-GuyNeural', 'en-US-ChristopherNeural',
  'en-GB-SoniaNeural', 'en-GB-RyanNeural', 'en-AU-NatashaNeural', 'es-ES-ElviraNeural',
  'es-MX-DaliaNeural', 'de-DE-KatjaNeural', 'fr-FR-DeniseNeural', 'ja-JP-NanamiNeural',
  'zh-CN-XiaoxiaoNeural', 'zh-CN-YunxiNeural', 'ko-KR-SunHiNeural',
]

/** Default AI narration for exports (output-narration.json). When enabled, the
 * local AI decides per clip whether narration fits; a per-clip Publish toggle
 * can still force it on or off. Used by Settings and under the editing-style picker. */
export default function OutputNarrationSetting() {
  const [s, setS] = useState<NarrationDefaults>(FALLBACK)
  const [loaded, setLoaded] = useState(false)
  const mounted = useRef(false)

  useEffect(() => {
    mounted.current = true
    settingsApi.getOutputNarration()
      .then(v => { if (mounted.current) { setS({ ...FALLBACK, ...v }); setLoaded(true) } })
      .catch(() => {})
    return () => { mounted.current = false }
  }, [])

  if (!loaded) return null

  const save = (patch: Partial<NarrationDefaults>) => {
    const next = { ...s, ...patch }
    setS(next)
    settingsApi.setOutputNarration(next).catch(() => acToast.error(t('保存失败，请稍后重试')))
  }

  const setEngine = (engine: string) => {
    // Voice ids are engine-specific: reset when switching engines.
    const voice_id = engine === 'edge' && !s.voice_id.endsWith('Neural') ? 'en-US-AriaNeural'
      : engine === 'kokoro' && !KOKORO_VOICES.includes(s.voice_id) ? 'af_heart'
      : s.voice_id
    save({ engine, voice_id })
  }

  return <>
    <Row label={t("解说配音")} hint={t("开启后由本地 AI 按条判断是否需要解说：对白稠密、笑点靠时机的片段自动跳过。单条成片仍可在发布页强制开关。")}>
      <Segmented size="sm" ariaLabel={t("解说配音")} value={s.enabled ? 'on' : 'off'}
        onChange={v => save({ enabled: v === 'on' })}
        options={[{ value: 'on', label: t("开启") }, { value: 'off', label: t("关闭") }]} />
    </Row>
    {s.enabled && <>
      <Row label={t("配音引擎")}>
        <Segmented size="sm" ariaLabel={t("配音引擎")} value={s.engine} onChange={setEngine}
          options={[{ value: 'kokoro', label: t("Kokoro（默认）") }, { value: 'edge', label: t("Edge TTS（免费多语言）") }, { value: 'qwen_clone', label: t("我的声音克隆（本机）") }]} />
      </Row>
      {s.engine === 'qwen_clone' ? (
        <Row label={t("配音")} hint={t("使用本机克隆声音服务器（127.0.0.1:5003）")}>
          <span style={{ color: 'var(--ac-sub)', fontSize: 13 }}>{t("使用本机克隆声音服务器（127.0.0.1:5003）")}</span>
        </Row>
      ) : (
        <Row label={t("配音")} hint={s.engine === 'edge' ? t("Edge TTS 需联网；微软免费语音，支持中英日韩西德法等多语言") : t("Kokoro 模型将在首次导出时下载（约 190MB）")}>
          <select className="ac-input" aria-label={t("配音")} value={s.voice_id} onChange={e => save({ voice_id: e.target.value })}>
            {(s.engine === 'edge' ? EDGE_VOICES : KOKORO_VOICES).map(v => (
              <option key={v} value={v}>{v}</option>
            ))}
          </select>
        </Row>
      )}
      <Row label={t("解说语气")}>
        <Segmented size="sm" ariaLabel={t("解说语气")} value={s.tone} onChange={v => save({ tone: v })}
          options={[
            { value: 'explainer', label: t("讲解") },
            { value: 'recap', label: t("回顾") },
            { value: 'hype', label: t("热血") },
            { value: 'calm', label: t("平静") },
          ]} />
      </Row>
    </>}
  </>
}
