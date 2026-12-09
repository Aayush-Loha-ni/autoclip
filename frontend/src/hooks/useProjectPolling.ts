import { useEffect, useRef, useState } from 'react'
import { projectApi } from '../services/api'
import { Project, useProjectStore } from '../store/useProjectStore'

/** Wire a backend-ready signal to an immediate project-list refresh (#487/#502). */
export function bindRestartRefresh(
  subscribeRestart: (onRestart: () => void) => () => void,
  refresh: () => void | Promise<void>,
): () => void {
  return subscribeRestart(() => {
    void Promise.resolve(refresh()).catch(() => undefined)
  })
}

interface UseProjectPollingOptions {
  interval?: number // 轮询间隔，默认10秒
  onProjectsUpdate?: (projects: Project[]) => void
  enabled?: boolean // 是否启用轮询
  /** Same shape as studio observeWorkspace: fire when the shell has a ready backend again. */
  subscribeRestart?: (onRestart: () => void) => () => void
}

export const useProjectPolling = ({
  interval = 30000, // 默认30秒，减少频繁请求
  onProjectsUpdate,
  enabled = true,
  subscribeRestart,
}: UseProjectPollingOptions = {}) => {
  const [isPolling, setIsPolling] = useState(false)
  const intervalRef = useRef<number | null>(null)
  const generationRef = useRef(0)
  const inFlightRef = useRef(0) // generation currently in flight; 0 = none
  const [lastUpdateTime, setLastUpdateTime] = useState<number>(Date.now())

  // Fixed interval on purpose: no adaptive slow-down — a processing project can
  // appear at any tick (backend auto-starts after a download), so backing off
  // would only delay seeing it. The generation counter drops stale results
  // when refreshNow supersedes an in-flight poll (mirrors ProjectDetailPage's
  // loadVersion); the in-flight guard mirrors useSimpleProgressStore.
  const fetchAndPublish = async (generation: number) => {
    const projects = await projectApi.getProjects()
    const safeProjects = Array.isArray(projects) ? projects : []
    if (generation !== generationRef.current) return safeProjects
    if (onProjectsUpdate) onProjectsUpdate(safeProjects)
    setLastUpdateTime(Date.now())
    return safeProjects
  }

  const poll = async () => {
    if (inFlightRef.current) return
    if (useProjectStore.getState().isDragging) {
      console.log('Skipping poll: dragging in progress')
      return
    }
    const generation = ++generationRef.current
    inFlightRef.current = generation
    try {
      await fetchAndPublish(generation)
    } catch (error) {
      console.error('Polling error:', error)
    } finally {
      if (inFlightRef.current === generation) inFlightRef.current = 0
    }
  }

  const startPolling = () => {
    if (!enabled || intervalRef.current) return
    setIsPolling(true)
    void poll()
    intervalRef.current = window.setInterval(poll, interval)
  }

  const stopPolling = () => {
    generationRef.current += 1 // invalidate any in-flight result
    inFlightRef.current = 0
    if (intervalRef.current) {
      clearInterval(intervalRef.current)
      intervalRef.current = null
    }
    setIsPolling(false)
  }

  const refreshNow = async () => {
    const generation = ++generationRef.current
    inFlightRef.current = generation
    try {
      return await fetchAndPublish(generation)
    } catch (error) {
      console.error('Manual refresh error:', error)
      throw error
    } finally {
      if (inFlightRef.current === generation) inFlightRef.current = 0
    }
  }

  useEffect(() => {
    if (enabled) {
      startPolling()
    } else {
      stopPolling()
    }

    return () => {
      stopPolling()
    }
  }, [enabled, interval])

  // #487/#502: after autoclip-backend respawns, do not wait for the 30s poll —
  // refresh so home cards pick up service_restarted / catalog copy immediately.
  useEffect(() => {
    if (!enabled || !subscribeRestart) return
    // refreshNow returns Promise<Project[]>; bindRestartRefresh only needs void/Promise<void>.
    return bindRestartRefresh(subscribeRestart, () => { void refreshNow() })
  }, [enabled, subscribeRestart])

  return {
    isPolling,
    lastUpdateTime,
    startPolling,
    stopPolling,
    refreshNow
  }
}

export default useProjectPolling