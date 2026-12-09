import { t } from '../i18n'

/**
 * 外部链接处理工具
 * 在Tauri环境中安全地打开外部链接
 */

// 检测是否在Tauri环境中
const isTauri = () => {
  return typeof window !== 'undefined' && Boolean((window as any).__TAURI__ || (window as any).__TAURI_INTERNALS__)
}

/** Only web URLs may leave the app; javascript:/file:/data: etc. are refused. */
export const isAllowedExternalUrl = (url: string): boolean => {
  try {
    const { protocol } = new URL(url)
    return protocol === 'http:' || protocol === 'https:'
  } catch {
    return false
  }
}

/**
 * 打开外部链接
 * @param url 要打开的URL
 */
export const openExternalLink = async (url: string) => {
  if (!isAllowedExternalUrl(url)) return
  try {
    if (isTauri()) {
      // 在Tauri环境中使用shell API
      const { open } = await import('@tauri-apps/plugin-shell')
      await open(url)
    } else {
      // 在Web环境中使用普通方式
      window.open(url, '_blank', 'noopener,noreferrer')
    }
  } catch (error) {
    console.error('打开外部链接失败:', error)
    // 降级处理:尝试使用window.open
    try {
      window.open(url, '_blank', 'noopener,noreferrer')
    } catch (fallbackError) {
      console.error('降级打开链接也失败:', fallbackError)
      // 最后的降级:复制链接到剪贴板
      try {
        await navigator.clipboard.writeText(url)
        alert(t("链接已复制到剪贴板:{{value1}}", { value1: url }))
      } catch (clipboardError) {
        console.error('复制到剪贴板失败:', clipboardError)
        alert(t("请手动访问:{{value1}}", { value1: url }))
      }
    }
  }
}
