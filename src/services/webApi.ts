import type {
  AppConfig,
  ToolPaths,
  ToolDetectionResult,
  ProjectInfo,
  LocalChangeSummary,
  AffectedProjectsResult,
  TaskTemplate,
  ExecutionRecord,
  RunEvent,
  TaskDetail,
  TaskEvent,
  TaskSummary,
  UpdateStatus,
} from '@/types'

const DEFAULT_TIMEOUT_MS = 30_000
const GIT_OP_TIMEOUT_MS = 60_000
const SVN_OP_TIMEOUT_MS = 90_000
const LONG_OP_TIMEOUT_MS = 180_000

const ACTIVE_TASK_STORAGE_KEY = 'zbuild_active_task_id'
const TERMINAL_TASK_STATUSES = new Set(['success', 'failed', 'cancelled', 'interrupted'])

const WS_HEARTBEAT_INTERVAL_MS = 15_000
const WS_STALE_TIMEOUT_MS = 35_000
const WS_HANDSHAKE_TIMEOUT_MS = 10_000
const LIVENESS_POLL_INTERVAL_MS = 5_000
const MAX_RECONNECT_DELAY_MS = 30_000
const MAX_CONFIG_CONFLICT_RETRIES = 3

interface RequestOptions extends RequestInit {
  timeoutMs?: number
  retries?: number
}

export class ApiError extends Error {
  status?: number
  code?: string
  isTimeout: boolean
  details?: Record<string, unknown>

  constructor(
    message: string,
    options: { status?: number; code?: string; isTimeout?: boolean; details?: Record<string, unknown> } = {},
  ) {
    super(message)
    this.name = 'ApiError'
    this.status = options.status
    this.code = options.code
    this.isTimeout = Boolean(options.isTimeout)
    this.details = options.details
  }
}

function getApiBaseUrl(): string {
  if (typeof window === 'undefined') return 'http://127.0.0.1:8000'
  return window.location.origin
}

function getWsUrl(): string {
  const base = getApiBaseUrl()
  const url = new URL(base)
  const proto = url.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${proto}//${url.host}/api/ws/tasks`
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

function isTransientStatus(status?: number): boolean {
  return typeof status === 'number' && status >= 500 && status < 600
}

function parseResponsePayload<T>(resp: Response, text: string): T {
  if (resp.status === 204 || resp.status === 205 || !text || !text.trim()) {
    return undefined as unknown as T
  }
  const contentType = resp.headers.get('content-type') || ''
  if (contentType.includes('application/json')) {
    return JSON.parse(text) as T
  }
  try {
    return JSON.parse(text) as T
  } catch {
    return text as unknown as T
  }
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const {
    timeoutMs = DEFAULT_TIMEOUT_MS,
    retries,
    signal: externalSignal,
    ...fetchOptions
  } = options

  const method = (fetchOptions.method || 'GET').toUpperCase()
  const isIdempotentGet = method === 'GET' || method === 'HEAD'
  const maxRetries = isIdempotentGet ? (retries ?? 2) : 0
  const url = `${getApiBaseUrl()}${path}`
  const headers: Record<string, string> = {
    ...(fetchOptions.body !== undefined ? { 'Content-Type': 'application/json' } : {}),
    ...((fetchOptions.headers as Record<string, string>) || {}),
  }

  let lastError: unknown

  for (let attempt = 0; attempt <= maxRetries; attempt++) {
    const controller = new AbortController()
    let timedOut = false
    const onExternalAbort = () => controller.abort()

    if (externalSignal) {
      if (externalSignal.aborted) {
        throw new ApiError('请求已取消')
      }
      externalSignal.addEventListener('abort', onExternalAbort, { once: true })
    }

    const timeoutId =
      timeoutMs > 0
        ? setTimeout(() => {
            timedOut = true
            controller.abort()
          }, timeoutMs)
        : null

    try {
      const resp = await fetch(url, {
        ...fetchOptions,
        method,
        headers,
        signal: controller.signal,
      })

      if (!resp.ok) {
        const errorText = await resp.text().catch(() => '')
        let message = errorText ? `HTTP ${resp.status}: ${errorText}` : `HTTP ${resp.status}`
        let code: string | undefined
        try {
          const errJson = JSON.parse(errorText)
          const apiError = errJson?.error
          if (apiError && typeof apiError === 'object') {
            message = apiError.message || message
            code = apiError.code
          } else if (errJson?.message) {
            message = errJson.message
          }
        } catch {
          // keep text fallback
        }

        const apiErr = new ApiError(message, { status: resp.status, code })
        if (isIdempotentGet && isTransientStatus(resp.status) && attempt < maxRetries) {
          lastError = apiErr
          await sleep(300 * 2 ** attempt + Math.floor(Math.random() * 150))
          continue
        }
        throw apiErr
      }

      if (resp.status === 204 || resp.status === 205 || resp.headers.get('content-length') === '0') {
        return undefined as unknown as T
      }
      const text = await resp.text()
      return parseResponsePayload<T>(resp, text)
    } catch (err: unknown) {
      if (err instanceof ApiError) {
        throw err
      }
      const isAbort = err instanceof DOMException && err.name === 'AbortError'
      if (isAbort && externalSignal?.aborted && !timedOut) {
        throw new ApiError('请求已取消')
      }
      const wrapped = timedOut
        ? new ApiError(`请求超时 (${Math.round(timeoutMs / 1000)}s): ${path}`, { isTimeout: true })
        : err instanceof Error
          ? err
          : new Error(String(err))

      if (isIdempotentGet && attempt < maxRetries) {
        lastError = wrapped
        await sleep(300 * 2 ** attempt + Math.floor(Math.random() * 150))
        continue
      }
      throw wrapped
    } finally {
      if (timeoutId !== null) clearTimeout(timeoutId)
      if (externalSignal) externalSignal.removeEventListener('abort', onExternalAbort)
    }
  }

  throw lastError instanceof Error ? lastError : new Error('请求失败')
}

// ---------------------------------------------------------------------------
// WebSocket connection & task streaming state machine
// ---------------------------------------------------------------------------
let activeWs: WebSocket | null = null
let wsConnectingPromise: Promise<WebSocket> | null = null
let currentTaskId = ''
let lastTaskSeq = 0
let reconnectAttempts = 0
let reconnectTimer: number | null = null
let heartbeatTimer: number | null = null
let livenessPollTimer: number | null = null
let lastWsActivityAt = 0
let livenessCheckInFlight = false
const runEventListeners = new Set<(event: RunEvent) => void>()
const runExitListeners = new Set<(event: { code: number }) => void>()

function persistActiveTaskId(taskId: string): void {
  try {
    if (typeof sessionStorage === 'undefined') return
    if (taskId) {
      sessionStorage.setItem(ACTIVE_TASK_STORAGE_KEY, taskId)
    } else {
      sessionStorage.removeItem(ACTIVE_TASK_STORAGE_KEY)
    }
  } catch {
    // ignore storage errors
  }
}

function readPersistedActiveTaskId(): string {
  try {
    if (typeof sessionStorage === 'undefined') return ''
    return sessionStorage.getItem(ACTIVE_TASK_STORAGE_KEY) || ''
  } catch {
    return ''
  }
}

function stopHeartbeat(): void {
  if (heartbeatTimer !== null) {
    window.clearInterval(heartbeatTimer)
    heartbeatTimer = null
  }
}

function stopLivenessPolling(): void {
  if (livenessPollTimer !== null) {
    window.clearInterval(livenessPollTimer)
    livenessPollTimer = null
  }
}

function stopReconnectTimer(): void {
  if (reconnectTimer !== null) {
    window.clearTimeout(reconnectTimer)
    reconnectTimer = null
  }
}

function closeActiveSocket(): void {
  stopHeartbeat()
  const ws = activeWs
  activeWs = null
  wsConnectingPromise = null
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    try {
      ws.close()
    } catch {
      // ignore close errors
    }
  }
}

function finishCurrentTask(status: string): void {
  if (!currentTaskId) return
  currentTaskId = ''
  persistActiveTaskId('')
  reconnectAttempts = 0
  stopReconnectTimer()
  stopLivenessPolling()
  closeActiveSocket()
  const exitCode = status === 'success' ? 0 : 1
  runExitListeners.forEach((listener) => listener({ code: exitCode }))
}

function startHeartbeat(ws: WebSocket): void {
  stopHeartbeat()
  lastWsActivityAt = Date.now()
  heartbeatTimer = window.setInterval(() => {
    if (activeWs !== ws || ws.readyState !== WebSocket.OPEN) {
      stopHeartbeat()
      return
    }
    if (Date.now() - lastWsActivityAt > WS_STALE_TIMEOUT_MS) {
      try {
        ws.close()
      } catch {
        // ignore
      }
      return
    }
    try {
      ws.send(JSON.stringify({ action: 'ping' }))
    } catch {
      try {
        ws.close()
      } catch {
        // ignore
      }
    }
  }, WS_HEARTBEAT_INTERVAL_MS)
}

async function checkTaskStatusFallback(): Promise<void> {
  if (!currentTaskId || livenessCheckInFlight) return
  livenessCheckInFlight = true
  const taskId = currentTaskId
  try {
    await replayEvents().catch(() => {})
    if (!currentTaskId || currentTaskId !== taskId) return
    const detail = await request<TaskDetail>(`/api/tasks/${taskId}`, { timeoutMs: 10_000, retries: 0 })
    if (currentTaskId !== taskId) return
    if (TERMINAL_TASK_STATUSES.has(detail.status)) {
      finishCurrentTask(detail.status)
    }
  } catch (err: unknown) {
    if (err instanceof ApiError && err.status === 404 && currentTaskId === taskId) {
      finishCurrentTask('interrupted')
    }
  } finally {
    livenessCheckInFlight = false
  }
}

function startLivenessPolling(): void {
  if (typeof window === 'undefined' || livenessPollTimer !== null || !currentTaskId) return
  livenessPollTimer = window.setInterval(() => {
    if (!currentTaskId) {
      stopLivenessPolling()
      return
    }
    if (activeWs && activeWs.readyState === WebSocket.OPEN) {
      stopLivenessPolling()
      return
    }
    checkTaskStatusFallback().catch(() => {})
  }, LIVENESS_POLL_INTERVAL_MS)
}

function scheduleReconnect(): void {
  if (typeof window === 'undefined' || !currentTaskId) return
  startLivenessPolling()
  if (reconnectTimer !== null) return
  const baseDelay = Math.min(1000 * 2 ** Math.min(reconnectAttempts, 5), MAX_RECONNECT_DELAY_MS)
  const jitter = Math.floor(Math.random() * 500)
  reconnectAttempts = Math.min(reconnectAttempts + 1, 10)
  reconnectTimer = window.setTimeout(() => {
    reconnectTimer = null
    attemptReconnect().catch(() => {
      if (currentTaskId) {
        scheduleReconnect()
      }
    })
  }, baseDelay + jitter)
}

async function attemptReconnect(): Promise<void> {
  if (!currentTaskId) return
  try {
    await replayEvents()
    if (!currentTaskId) return
    await getWebSocket()
  } catch {
    await checkTaskStatusFallback()
    if (currentTaskId) {
      scheduleReconnect()
    }
  }
}

function dispatchTaskEvent(event: TaskEvent): void {
  if (!currentTaskId || event.taskId !== currentTaskId || event.seq <= lastTaskSeq) return
  lastTaskSeq = event.seq
  if (event.type === 'status') {
    const status = String(event.payload.status || '')
    if (TERMINAL_TASK_STATUSES.has(status)) {
      finishCurrentTask(status)
    }
    return
  }
  const payload = event.payload as unknown as RunEvent
  runEventListeners.forEach((listener) => listener(payload))
}

async function replayEvents(): Promise<void> {
  if (!currentTaskId) return
  const taskId = currentTaskId
  const events = await request<TaskEvent[]>(`/api/tasks/${taskId}/events?after=${lastTaskSeq}`, {
    timeoutMs: 15_000,
    retries: 1,
  })
  if (Array.isArray(events)) {
    events.forEach(dispatchTaskEvent)
  }
}

function getWebSocket(): Promise<WebSocket> {
  if (activeWs && activeWs.readyState === WebSocket.OPEN) {
    return Promise.resolve(activeWs)
  }
  if (wsConnectingPromise) {
    return wsConnectingPromise
  }

  wsConnectingPromise = new Promise<WebSocket>((resolve, reject) => {
    let settled = false
    let handshakeTimer: number | null = null

    const clearHandshakeTimer = () => {
      if (handshakeTimer !== null) {
        window.clearTimeout(handshakeTimer)
        handshakeTimer = null
      }
    }

    const settleResolve = (ws: WebSocket) => {
      if (settled) return
      settled = true
      clearHandshakeTimer()
      wsConnectingPromise = null
      resolve(ws)
    }
    const settleReject = (err: unknown) => {
      if (settled) return
      settled = true
      clearHandshakeTimer()
      wsConnectingPromise = null
      reject(err)
    }

    try {
      const ws = new WebSocket(getWsUrl())
      activeWs = ws

      if (typeof window !== 'undefined') {
        handshakeTimer = window.setTimeout(() => {
          if (settled || activeWs !== ws) return
          activeWs = null
          settleReject(new Error('WebSocket handshake timeout'))
          try {
            ws.close()
          } catch {
            // ignore
          }
          if (currentTaskId) {
            scheduleReconnect()
          }
        }, WS_HANDSHAKE_TIMEOUT_MS)
      }

      ws.onopen = () => {
        if (activeWs !== ws) {
          try {
            ws.close()
          } catch {
            // ignore
          }
          settleReject(new Error('WebSocket superseded'))
          return
        }
        reconnectAttempts = 0
        stopReconnectTimer()
        stopLivenessPolling()
        lastWsActivityAt = Date.now()
        try {
          ws.send(JSON.stringify({ action: 'subscribe', taskId: currentTaskId, after: lastTaskSeq }))
        } catch (sendErr) {
          settleReject(sendErr)
          try {
            ws.close()
          } catch {
            // ignore
          }
          return
        }
        startHeartbeat(ws)
        settleResolve(ws)
      }

      ws.onmessage = (e) => {
        if (activeWs !== ws) return
        lastWsActivityAt = Date.now()
        try {
          const msg = JSON.parse(e.data)
          if (msg.type === 'pong') return
          if (msg.type === 'task_event' && msg.payload) dispatchTaskEvent(msg.payload)
        } catch {
          // ignore non-json
        }
      }

      ws.onerror = (err) => {
        if (activeWs === ws && !settled) {
          settleReject(err)
        }
      }

      ws.onclose = () => {
        if (activeWs !== ws) return
        activeWs = null
        stopHeartbeat()
        if (!settled) {
          settleReject(new Error('WebSocket closed before open'))
        }
        if (currentTaskId) {
          scheduleReconnect()
        }
      }
    } catch (err) {
      activeWs = null
      settleReject(err)
      if (currentTaskId) {
        scheduleReconnect()
      }
    }
  })

  return wsConnectingPromise
}

// ---------------------------------------------------------------------------
// Config revision, baseline tracking & single-flight 3-way-merge save queue
// ---------------------------------------------------------------------------
let configRevision = '0'
let lastKnownConfig: AppConfig | null = null
let latestEnqueuedTarget: AppConfig | null = null
let lastQueuedSaveSucceeded = true
let pendingSaveCount = 0
let saveConfigChain: Promise<unknown> = Promise.resolve()

const IGNORED_DIFF_KEYS = new Set(['systemConfigEditable'])

function cloneJson<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function canonicalEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true
  if (Array.isArray(a) && Array.isArray(b)) {
    if (a.length !== b.length) return false
    for (let i = 0; i < a.length; i++) {
      if (!canonicalEqual(a[i], b[i])) return false
    }
    return true
  }
  if (isPlainObject(a) && isPlainObject(b)) {
    const keysA = Object.keys(a)
    const keysB = Object.keys(b)
    if (keysA.length !== keysB.length) return false
    for (let i = 0; i < keysA.length; i++) {
      const k = keysA[i]
      if (!Object.prototype.hasOwnProperty.call(b, k)) return false
      if (!canonicalEqual(a[k], b[k])) return false
    }
    return true
  }
  return false
}

interface ConfigDiffOp {
  path: string[]
  type: 'set' | 'delete'
  baseValue: unknown
  localValue?: unknown
}

function collectDiffOps(
  base: Record<string, unknown>,
  local: Record<string, unknown>,
  prefix: string[],
  out: ConfigDiffOp[],
): void {
  const keys = new Set([...Object.keys(base), ...Object.keys(local)])
  for (const key of keys) {
    if (prefix.length === 0 && IGNORED_DIFF_KEYS.has(key)) continue
    const hasBase = Object.prototype.hasOwnProperty.call(base, key)
    const hasLocal = Object.prototype.hasOwnProperty.call(local, key)
    const baseVal = base[key]
    const localVal = local[key]

    if (!hasLocal) {
      if (hasBase && baseVal !== undefined) {
        out.push({ path: [...prefix, key], type: 'delete', baseValue: baseVal })
      }
      continue
    }

    if (!hasBase) {
      if (localVal !== undefined) {
        out.push({ path: [...prefix, key], type: 'set', baseValue: undefined, localValue: localVal })
      }
      continue
    }

    if (canonicalEqual(baseVal, localVal)) continue

    if (isPlainObject(baseVal) && isPlainObject(localVal)) {
      collectDiffOps(baseVal, localVal, [...prefix, key], out)
    } else {
      out.push({ path: [...prefix, key], type: 'set', baseValue: baseVal, localValue: localVal })
    }
  }
}

function getAtPath(obj: Record<string, unknown>, path: string[]): { exists: boolean; value: unknown } {
  let cursor: unknown = obj
  for (let i = 0; i < path.length; i++) {
    if (!isPlainObject(cursor) || !Object.prototype.hasOwnProperty.call(cursor, path[i])) {
      return { exists: false, value: undefined }
    }
    cursor = cursor[path[i]]
  }
  return { exists: true, value: cursor }
}

function setAtPath(obj: Record<string, unknown>, path: string[], value: unknown): void {
  let cursor: Record<string, unknown> = obj
  for (let i = 0; i < path.length - 1; i++) {
    const seg = path[i]
    if (!isPlainObject(cursor[seg])) {
      cursor[seg] = {}
    }
    cursor = cursor[seg] as Record<string, unknown>
  }
  cursor[path[path.length - 1]] = cloneJson(value)
}

function deleteAtPath(obj: Record<string, unknown>, path: string[]): void {
  let cursor: Record<string, unknown> = obj
  for (let i = 0; i < path.length - 1; i++) {
    const seg = path[i]
    if (!isPlainObject(cursor[seg])) return
    cursor = cursor[seg] as Record<string, unknown>
  }
  delete cursor[path[path.length - 1]]
}

function hasAncestorConflict(
  base: Record<string, unknown>,
  remote: Record<string, unknown>,
  path: string[],
): boolean {
  for (let depth = 1; depth < path.length; depth++) {
    const ancestorPath = path.slice(0, depth)
    const baseAnc = getAtPath(base, ancestorPath)
    const remoteAnc = getAtPath(remote, ancestorPath)

    if (baseAnc.exists && isPlainObject(baseAnc.value)) {
      if (!remoteAnc.exists || !isPlainObject(remoteAnc.value)) {
        return true
      }
    } else if (
      remoteAnc.exists &&
      !isPlainObject(remoteAnc.value) &&
      !canonicalEqual(remoteAnc.value, baseAnc.value)
    ) {
      return true
    }
  }
  return false
}

function applyThreeWayMerge(
  base: AppConfig,
  remote: AppConfig,
  diffOps: ConfigDiffOp[],
): { merged: AppConfig; conflicts: string[] } {
  const baseObj = base as unknown as Record<string, unknown>
  const remoteObj = remote as unknown as Record<string, unknown>
  const merged = cloneJson(remote) as unknown as Record<string, unknown>
  const conflicts: string[] = []

  for (let i = 0; i < diffOps.length; i++) {
    const op = diffOps[i]
    if (op.path.length > 1 && hasAncestorConflict(baseObj, remoteObj, op.path)) {
      conflicts.push(op.path.join('.'))
      continue
    }

    const remoteEntry = getAtPath(remoteObj, op.path)
    const remoteVal = remoteEntry.exists ? remoteEntry.value : undefined

    if (op.type === 'delete') {
      if (!remoteEntry.exists || remoteVal === undefined) {
        // Both sides deleted -> converged
        continue
      }
      if (canonicalEqual(remoteVal, op.baseValue)) {
        deleteAtPath(merged, op.path)
      } else {
        conflicts.push(op.path.join('.'))
      }
    } else {
      if (canonicalEqual(remoteVal, op.localValue)) {
        // Both sides converged to the same value
        continue
      }
      if (canonicalEqual(remoteVal, op.baseValue)) {
        setAtPath(merged, op.path, op.localValue)
      } else {
        conflicts.push(op.path.join('.'))
      }
    }
  }

  return { merged: merged as unknown as AppConfig, conflicts }
}

function applyLocalCachedPaths(config: AppConfig): void {
  try {
    const cachedLocalOutput = localStorage.getItem('zbuild_local_output_dir')
    if (cachedLocalOutput !== null) {
      config.localOutputDir = cachedLocalOutput
    }
    const cachedOrderDir = localStorage.getItem('zbuild_order_dir_path')
    if (cachedOrderDir !== null) {
      config.orderDirPath = cachedOrderDir
    }
  } catch (e) {
    console.warn('Failed to apply localStorage cached paths in webApi:', e)
  }
}

function saveLocalCachedPaths(config: AppConfig): void {
  try {
    if (config.localOutputDir !== undefined) {
      localStorage.setItem('zbuild_local_output_dir', config.localOutputDir || '')
    }
    if (config.orderDirPath !== undefined) {
      localStorage.setItem('zbuild_order_dir_path', config.orderDirPath || '')
    }
  } catch (e) {
    console.warn('Failed to save to localStorage in webApi:', e)
  }
}

interface ConfigApiResponse {
  config: AppConfig
  revision: string
  secretStatus: { svnPassword: boolean; serverPassword: boolean; pdmPassword?: boolean }
  systemConfigEditable: boolean
}

function isRevisionConflict(err: unknown): boolean {
  if (err instanceof ApiError) {
    return err.status === 409 || err.code === 'revision_conflict'
  }
  return false
}

async function executeSaveConfigWithRetry(
  targetSnapshot: AppConfig,
  serverBaseAtEnqueue: AppConfig | null,
  prevEnqueuedSnapshot: AppConfig | null,
): Promise<AppConfig> {
  saveLocalCachedPaths(targetSnapshot)

  // Choose the exact baseline this queued save was authored against:
  // - If the previous queued save succeeded, diff against prevEnqueuedSnapshot so rapid sequential edits
  //   (including reverts like a: 0 -> 1 -> 0 after a 3-way merge of remote b) compose cleanly.
  // - If the previous queued save failed (e.g. 409 conflict), diff strictly against serverBaseAtEnqueue
  //   so we NEVER inherit a rejected target or silently overwrite concurrent remote fields.
  const canUsePrevEnqueued = Boolean(prevEnqueuedSnapshot) && lastQueuedSaveSucceeded

  const effectiveBase = canUsePrevEnqueued ? prevEnqueuedSnapshot : serverBaseAtEnqueue
  let diffOps: ConfigDiffOp[] | null = null
  if (effectiveBase) {
    diffOps = []
    collectDiffOps(
      effectiveBase as unknown as Record<string, unknown>,
      targetSnapshot as unknown as Record<string, unknown>,
      [],
      diffOps,
    )
  }

  // If lastKnownConfig has moved ahead of effectiveBase (e.g. prior queued save refreshed on 409 or merged remote),
  // merge our local diff onto lastKnownConfig BEFORE sending PUT — and throw 409 immediately on conflict.
  let payloadConfig: AppConfig = cloneJson(targetSnapshot)
  if (lastKnownConfig && (!effectiveBase || !canonicalEqual(lastKnownConfig, effectiveBase))) {
    if (!effectiveBase || !diffOps) {
      lastQueuedSaveSucceeded = false
      throw new ApiError('配置已被其他会话修改，且缺少本地变更基线，请刷新后重试', {
        status: 409,
        code: 'revision_conflict',
      })
    }
    if (diffOps.length === 0) {
      lastQueuedSaveSucceeded = true
      return cloneJson(lastKnownConfig)
    }
    const composed = applyThreeWayMerge(effectiveBase, lastKnownConfig, diffOps)
    if (composed.conflicts.length > 0) {
      lastQueuedSaveSucceeded = false
      throw new ApiError(
        `配置存在并发冲突（冲突字段: ${composed.conflicts.join(', ')}），请刷新页面后重试`,
        {
          status: 409,
          code: 'revision_conflict',
          details: { conflicts: composed.conflicts },
        },
      )
    }
    payloadConfig = composed.merged
  }

  for (let attempt = 0; attempt <= MAX_CONFIG_CONFLICT_RETRIES; attempt++) {
    try {
      const response = await request<ConfigApiResponse>('/api/config', {
        method: 'PUT',
        body: JSON.stringify({ config: payloadConfig, revision: configRevision }),
      })
      configRevision = response.revision
      response.config.systemConfigEditable = response.systemConfigEditable
      applyLocalCachedPaths(response.config)
      lastKnownConfig = cloneJson(response.config)
      lastQueuedSaveSucceeded = true
      return response.config
    } catch (err: unknown) {
      if (isRevisionConflict(err) && attempt < MAX_CONFIG_CONFLICT_RETRIES) {
        const latest = await request<ConfigApiResponse>('/api/config')
        configRevision = latest.revision
        latest.config.systemConfigEditable = latest.systemConfigEditable
        applyLocalCachedPaths(latest.config)
        lastKnownConfig = cloneJson(latest.config)

        if (!effectiveBase || !diffOps) {
          lastQueuedSaveSucceeded = false
          throw new ApiError('配置已被其他会话修改，且缺少本地变更基线，请刷新后重试', {
            status: 409,
            code: 'revision_conflict',
          })
        }

        if (diffOps.length === 0) {
          lastQueuedSaveSucceeded = true
          return latest.config
        }

        const { merged, conflicts } = applyThreeWayMerge(effectiveBase, latest.config, diffOps)
        if (conflicts.length > 0) {
          lastQueuedSaveSucceeded = false
          throw new ApiError(
            `配置存在并发冲突（冲突字段: ${conflicts.join(', ')}），请刷新页面后重试`,
            {
              status: 409,
              code: 'revision_conflict',
              details: { conflicts },
            },
          )
        }

        payloadConfig = merged
        await sleep(80 + Math.floor(Math.random() * 80))
        continue
      }
      lastQueuedSaveSucceeded = false
      throw err
    }
  }

  lastQueuedSaveSucceeded = false
  throw new ApiError('配置保存冲突，请刷新后重试', { status: 409, code: 'revision_conflict' })
}

function getSubmitter(payload?: Record<string, unknown>): string {
  const payloadConfig = (payload?.config as Record<string, unknown> | undefined)?.form as Record<string, unknown> | undefined
  const payloadSvnUser = payloadConfig?.svnUsername || payload?.svnUsername
  if (typeof payloadSvnUser === 'string' && payloadSvnUser.trim()) {
    return payloadSvnUser.trim()
  }

  const savedSvnUser = window.localStorage.getItem('zbuild_svn_username')?.trim()
  if (savedSvnUser) {
    return savedSvnUser
  }

  const savedSubmitter = window.localStorage.getItem('zbuild.submitter')?.trim()
  if (savedSubmitter) {
    return savedSubmitter
  }

  return '内网用户'
}

function createRequestId(): string {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID()
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, (value) => value.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

async function createTask(
  type: 'run' | 'order-deploy-run',
  payload: Record<string, unknown>,
): Promise<TaskSummary> {
  const task = await request<TaskSummary>('/api/tasks', {
    method: 'POST',
    body: JSON.stringify({
      requestId: createRequestId(),
      type,
      submitter: getSubmitter(payload),
      payload,
    }),
  })
  currentTaskId = task.taskId
  lastTaskSeq = 0
  reconnectAttempts = 0
  persistActiveTaskId(task.taskId)
  stopReconnectTimer()
  stopLivenessPolling()
  closeActiveSocket()

  try {
    await replayEvents()
  } catch {
    // Non-fatal: WebSocket subscription and liveness fallback will catch up
  }

  if (currentTaskId) {
    try {
      await getWebSocket()
    } catch {
      // Task is already running on server; keep UI alive via reconnect + fallback polling
      scheduleReconnect()
    }
  }
  return task
}

export const webApi = {
  isWeb: true,

  recoverActiveTask: async (): Promise<boolean> => {
    if (currentTaskId) return true
    const storedTaskId = readPersistedActiveTaskId()
    if (!storedTaskId) return false
    try {
      const detail = await request<TaskDetail>(`/api/tasks/${storedTaskId}`, {
        timeoutMs: 10_000,
        retries: 1,
      })
      if (TERMINAL_TASK_STATUSES.has(detail.status)) {
        persistActiveTaskId('')
        return false
      }
      currentTaskId = storedTaskId
      lastTaskSeq = 0
      reconnectAttempts = 0
      await replayEvents().catch(() => {})
      if (currentTaskId) {
        getWebSocket().catch(() => scheduleReconnect())
      }
      return Boolean(currentTaskId)
    } catch {
      persistActiveTaskId('')
      return false
    }
  },

  getConfig: async (): Promise<AppConfig> => {
    const response = await request<ConfigApiResponse>('/api/config')
    configRevision = response.revision
    response.config.systemConfigEditable = response.systemConfigEditable
    applyLocalCachedPaths(response.config)
    lastKnownConfig = cloneJson(response.config)
    if (pendingSaveCount === 0) {
      latestEnqueuedTarget = null
      lastQueuedSaveSucceeded = true
    }
    return response.config
  },

  saveConfig: (config: AppConfig): Promise<AppConfig> => {
    const targetSnapshot = cloneJson(config)
    const serverBaseAtEnqueue = lastKnownConfig ? cloneJson(lastKnownConfig) : null
    const prevEnqueuedSnapshot =
      pendingSaveCount > 0 && latestEnqueuedTarget ? cloneJson(latestEnqueuedTarget) : null
    latestEnqueuedTarget = cloneJson(targetSnapshot)
    pendingSaveCount++

    const run = saveConfigChain
      .catch(() => undefined)
      .then(() =>
        executeSaveConfigWithRetry(targetSnapshot, serverBaseAtEnqueue, prevEnqueuedSnapshot),
      )
      .finally(() => {
        pendingSaveCount = Math.max(0, pendingSaveCount - 1)
        if (pendingSaveCount === 0) {
          latestEnqueuedTarget = null
          lastQueuedSaveSucceeded = true
        }
      })
    saveConfigChain = run
    return run
  },

  detectTools: (config: Partial<AppConfig>): Promise<ToolDetectionResult> =>
    request<ToolDetectionResult>('/api/tools/detect', {
      method: 'POST',
      body: JSON.stringify(config),
      timeoutMs: DEFAULT_TIMEOUT_MS,
    }),

  launchTool: (payload: { pathOrUrl: string; launchType?: string; isCmd?: boolean; cmdWorkDir?: string }): Promise<{ success: boolean; mode: string }> =>
    request<{ success: boolean; mode: string }>('/api/tools/launch', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  discoverProjects: (rootPath: string, tools: ToolPaths): Promise<ProjectInfo[]> =>
    request<ProjectInfo[]>('/api/projects/discover', {
      method: 'POST',
      body: JSON.stringify({ rootPath, tools }),
      timeoutMs: GIT_OP_TIMEOUT_MS,
    }),

  refreshProjectBranches: (
    repoPath: string,
    tools: ToolPaths,
    serverUploadPaths?: Record<string, string>,
  ): Promise<ProjectInfo> =>
    request<ProjectInfo>('/api/projects/refresh-branches', {
      method: 'POST',
      body: JSON.stringify({ repoPath, tools, serverUploadPaths }),
      timeoutMs: GIT_OP_TIMEOUT_MS,
    }),

  checkLocalChanges: (
    rootPath: string,
    tools: ToolPaths,
    projects: Array<{ project: string; branch: string }>,
  ): Promise<LocalChangeSummary[]> =>
    request<LocalChangeSummary[]>('/api/projects/check-local-changes', {
      method: 'POST',
      body: JSON.stringify({ rootPath, tools, projects }),
      timeoutMs: GIT_OP_TIMEOUT_MS,
    }),

  detectAffected: (
    repoPath: string,
    searchDirs: string[],
    baseRef?: string,
    headRef?: string,
  ): Promise<AffectedProjectsResult> =>
    request<AffectedProjectsResult>('/api/affected/detect', {
      method: 'POST',
      body: JSON.stringify({ repoPath, searchDirs, baseRef, headRef }),
      timeoutMs: GIT_OP_TIMEOUT_MS,
    }),

  detectAffectedStaged: (
    repoPath: string,
    searchDirs: string[],
  ): Promise<{ affectedProjects: string[] }> =>
    request<{ affectedProjects: string[] }>('/api/affected/detect-staged', {
      method: 'POST',
      body: JSON.stringify({ repoPath, searchDirs }),
      timeoutMs: GIT_OP_TIMEOUT_MS,
    }),

  svnList: async (
    svn: string,
    url: string,
    username: string,
    password: string,
    svnLocations?: unknown[],
  ): Promise<string[]> => {
    const res = await request<unknown>('/api/svn/list', {
      method: 'POST',
      body: JSON.stringify({ svn, url, username, password, svnLocations }),
      timeoutMs: SVN_OP_TIMEOUT_MS,
    })
    if (Array.isArray(res)) {
      return res.map((e) => (typeof e === 'object' && e ? (e as { name?: string }).name || '' : String(e))).filter(Boolean)
    }
    if (res && typeof res === 'object') {
      const obj = res as { entries?: unknown[]; items?: unknown[] }
      const list = obj.entries || obj.items || []
      return list.map((e) => (typeof e === 'object' && e ? (e as { name?: string }).name || '' : String(e))).filter(Boolean)
    }
    return []
  },

  testServer: (
    serverAddress: string,
    serverUsername: string,
    serverPassword: string,
  ): Promise<{ success: boolean; message?: string; error?: string }> =>
    request<{ success: boolean; message?: string; error?: string }>('/api/server/test', {
      method: 'POST',
      body: JSON.stringify({ serverAddress, serverUsername, serverPassword }),
      timeoutMs: DEFAULT_TIMEOUT_MS,
    }),

  orderDeployList: (payload: {
    svnUrl: string
    svn?: string
    svnUsername?: string
    svnPassword?: string
    serverUploadPaths?: Record<string, string>
    svnLocations?: unknown[]
  }): Promise<{ success: boolean; tree: unknown[]; flatList: unknown[]; totalFiles?: number; totalDirs?: number; error?: string }> =>
    request<{ success: boolean; tree: unknown[]; flatList: unknown[]; totalFiles?: number; totalDirs?: number; error?: string }>('/api/order-deploy/list', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: SVN_OP_TIMEOUT_MS,
    }),

  orderDeployOpenFile: (payload: {
    fileUrl: string
    svn?: string
    svnUsername?: string
    svnPassword?: string
    forceNative?: boolean
    svnLocations?: unknown[]
  }): Promise<{ success: boolean; filePath?: string; fileName?: string; isText?: boolean; content?: string; size?: number; error?: string }> =>
    request<{ success: boolean; filePath?: string; fileName?: string; isText?: boolean; content?: string; size?: number; error?: string }>('/api/order-deploy/open-file', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: SVN_OP_TIMEOUT_MS,
    }),

  openPath: (filePath: string): Promise<{ success: boolean; error?: string }> => {
    if (typeof window !== 'undefined' && filePath) {
      try {
        const downloadUrl = `/api/order-dir/download-file?path=${encodeURIComponent(filePath)}`
        const a = document.createElement('a')
        a.href = downloadUrl
        a.target = '_blank'
        document.body.appendChild(a)
        a.click()
        document.body.removeChild(a)
      } catch (e) {
        console.warn('Failed to trigger auto download:', e)
      }
    }
    return Promise.resolve({ success: true })
  },

  orderDeployStart: async (payload: {
    svnUrl: string
    orderNo?: string
    hospitalName?: string
    svn?: string
    svnUsername?: string
    svnPassword?: string
    serverAddress: string
    serverUsername: string
    serverPassword: string
    selectedFiles: Array<{
      name: string
      relativePath: string
      targetServerPath: string
      matchedProjectName?: string
    }>
  }): Promise<boolean> => {
    await createTask('order-deploy-run', payload)
    return true
  },

  chooseDirectory: (currentPath?: string): Promise<string> => {
    const defaultVal = currentPath || ''
    const chosen = window.prompt('请输入或修改服务端项目工作根目录路径：', defaultVal)
    return Promise.resolve(chosen !== null ? chosen.trim() : defaultVal)
  },

  chooseExecutable: (currentPath?: string): Promise<string> => {
    const defaultVal = currentPath || ''
    const chosen = window.prompt('请输入工具可执行文件路径（如 git / bash / svn）：', defaultVal)
    return Promise.resolve(chosen !== null ? chosen.trim() : defaultVal)
  },

  createOrderDir: (payload: Record<string, unknown>): Promise<{ success: boolean; message: string; dir?: string; excel?: string }> =>
    request<{ success: boolean; message: string; dir?: string; excel?: string }>('/api/order-dir/create', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: LONG_OP_TIMEOUT_MS,
    }),

  testPdm: (payload: {
    url?: string
    folderUrl?: string
    username?: string
    password?: string
  }): Promise<{ success: boolean; title?: string; folderOid?: string; containerOid?: string; message: string }> =>
    request('/api/pdm/test', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: DEFAULT_TIMEOUT_MS,
    }),

  preflightPdm: (payload: {
    excelPath?: string
    orderNo: string
    hospitalName: string
    folderName?: string
    docName?: string
    targetFolderOid?: string
    pdm?: Record<string, unknown>
  }): Promise<{
    success: boolean
    readOnly?: boolean
    canSubmit?: boolean
    parentFolderTitle?: string
    parentFolderUrl?: string
    folderAction?: 'reuse' | 'create'
    folderName?: string
    folderOid?: string
    folderUrl?: string
    locationDisplay?: string
    candidateFolders?: Array<{ oid: string; name: string; url: string }>
    existingDocs?: Array<{ oid: string; name: string; typeText?: string; state?: string; number?: string }>
    duplicateDocFound?: boolean
    docName?: string
    fileName?: string
    fileSizeBytes?: number
    docType?: string
    attributes?: { testStage?: string; productCategory?: string; changeType?: string }
    warnings?: string[]
    message: string
  }> =>
    request('/api/pdm/preflight', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: LONG_OP_TIMEOUT_MS,
    }),

  submitOrderToPdm: (payload: {
    excelPath: string
    orderNo: string
    hospitalName: string
    folderName?: string
    docName?: string
    targetFolderOid?: string
    allowDuplicateDoc?: boolean
    pdm?: Record<string, unknown>
  }): Promise<{
    success: boolean
    folderOid?: string
    folderName?: string
    folderExisted?: boolean
    folderUrl?: string
    docName?: string
    docOid?: string
    fileName?: string
    message: string
  }> =>
    request('/api/pdm/submit-order', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: LONG_OP_TIMEOUT_MS,
    }),

  recordToolUsage: (toolId: string): Promise<{ success: boolean }> =>
    request<{ success: boolean }>('/api/tool-usage', {
      method: 'POST',
      body: JSON.stringify({ toolId }),
    }),

  startRun: async (payload: Record<string, unknown>): Promise<boolean> => {
    await createTask('run', payload)
    return true
  },

  stopRun: async (): Promise<boolean> => {
    if (!currentTaskId) return false
    await request<TaskSummary>(`/api/tasks/${currentTaskId}/cancel`, {
      method: 'POST',
      body: JSON.stringify({ submitter: getSubmitter() }),
    })
    return true
  },

  onRunEvent: (handler: (event: RunEvent) => void): (() => void) => {
    runEventListeners.add(handler)
    return () => {
      runEventListeners.delete(handler)
    }
  },

  onRunExit: (handler: (event: { code: number }) => void): (() => void) => {
    runExitListeners.add(handler)
    return () => {
      runExitListeners.delete(handler)
    }
  },

  getZtoolsInfo: (): Promise<{ success: boolean; exists: boolean; name: string; version: string; fileName: string; filePath: string; dirPath: string; size: number; downloadUrl: string }> =>
    request('/api/ztools/info'),

  downloadZtools: (): void => {
    if (typeof window !== 'undefined') {
      const a = document.createElement('a')
      a.href = '/api/ztools/download'
      a.download = 'ztools.Setup.1.0.3.exe'
      document.body.appendChild(a)
      a.click()
      document.body.removeChild(a)
    }
  },

  listTasks: (): Promise<TaskSummary[]> => request<TaskSummary[]>('/api/tasks'),

  getTask: (taskId: string): Promise<TaskDetail> =>
    request<TaskDetail>(`/api/tasks/${taskId}`),

  cancelTask: (taskId: string): Promise<TaskSummary> =>
    request<TaskSummary>(`/api/tasks/${taskId}/cancel`, {
      method: 'POST',
      body: JSON.stringify({ submitter: getSubmitter() }),
    }),

  getArtifactUrl: (taskId: string, artifactId: string): string =>
    `${getApiBaseUrl()}/api/tasks/${taskId}/artifacts/${artifactId}`,

  listTemplates: (): Promise<TaskTemplate[]> => request<TaskTemplate[]>('/api/templates'),

  getTemplate: (id: string): Promise<TaskTemplate> => request<TaskTemplate>(`/api/templates/${id}`),

  saveTemplate: (template: Partial<TaskTemplate>): Promise<TaskTemplate> =>
    request<TaskTemplate>('/api/templates', {
      method: 'POST',
      body: JSON.stringify(template),
    }),

  deleteTemplate: (id: string): Promise<void> =>
    request<void>(`/api/templates/${id}`, {
      method: 'DELETE',
    }),

  listHistory: (): Promise<ExecutionRecord[]> => request<ExecutionRecord[]>('/api/history'),

  getHistory: (id: string): Promise<ExecutionRecord> => request<ExecutionRecord>(`/api/history/${id}`),

  mockQueryRequest: (url: string, method = 'GET', body?: unknown): Promise<unknown> =>
    request<unknown>('/api/mock-query/request', {
      method: 'POST',
      body: JSON.stringify({ url, method, body }),
      timeoutMs: SVN_OP_TIMEOUT_MS,
    }),

  testDbConnection: (payload: { host: string; port: string | number; user?: string; password?: string; database?: string }): Promise<{ success: boolean; message?: string; error?: string }> =>
    request<{ success: boolean; message?: string; error?: string }>('/api/db/test-connection', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: DEFAULT_TIMEOUT_MS,
    }),

  executeDbSql: (payload: { host?: string; port?: string | number; user?: string; password?: string; database?: string; sqlStatements: string[] }): Promise<{ success: boolean; successCount?: number; skippedCount?: number; errorCount?: number; logs?: string; error?: string }> =>
    request<{ success: boolean; successCount?: number; skippedCount?: number; errorCount?: number; logs?: string; error?: string }>('/api/db/execute-sql', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: LONG_OP_TIMEOUT_MS,
    }),

  checkForUpdates: (): Promise<UpdateStatus> => Promise.resolve({ state: 'not-available' }),

  downloadUpdate: (): Promise<UpdateStatus> => Promise.resolve({ state: 'not-available' }),

  installUpdate: (): Promise<boolean> => Promise.resolve(false),

  onUpdateStatus: (_handler: (status: UpdateStatus) => void): (() => void) => () => {},

  getAdbDevices: (): Promise<{ success: boolean; devices: any[] }> =>
    request<{ success: boolean; devices: any[] }>('/api/adb/devices'),

  connectAdb: (target: string): Promise<{ success: boolean; target: string; output: string }> =>
    request<{ success: boolean; target: string; output: string }>('/api/adb/connect', {
      method: 'POST',
      body: JSON.stringify({ target }),
      timeoutMs: GIT_OP_TIMEOUT_MS,
    }),

  disconnectAdb: (serial: string): Promise<{ success: boolean; serial: string; output: string }> =>
    request<{ success: boolean; serial: string; output: string }>('/api/adb/disconnect', {
      method: 'POST',
      body: JSON.stringify({ serial }),
    }),

  browseSvn: (payload: { url: string; subpath?: string; username?: string; password?: string }): Promise<{
    success: boolean
    error?: string
    currentPath: string
    fullUrl?: string
    directories: any[]
    apks: any[]
    otherFiles: any[]
    totalApks: number
  }> =>
    request<any>('/api/svn/browse', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: SVN_OP_TIMEOUT_MS,
    }),

  searchSvnApk: (payload: { url: string; subpath?: string; keyword?: string; username?: string; password?: string }): Promise<{
    success: boolean
    error?: string
    apks: any[]
    count: number
  }> =>
    request<any>('/api/svn/search-apk', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: SVN_OP_TIMEOUT_MS,
    }),

  installAdbApk: (payload: {
    url: string
    apkPath: string
    serial: string
    reinstall?: boolean
    autoReinstallOnIncompatible?: boolean
    launchAfterInstall?: boolean
    username?: string
    password?: string
  }): Promise<{ success: boolean; error?: string; logs: string[]; filename?: string }> =>
    request<any>('/api/adb/install', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeoutMs: LONG_OP_TIMEOUT_MS,
    }),
}
