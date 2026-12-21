import { defineStore } from 'pinia'
import { ref, shallowRef, triggerRef, computed } from 'vue'
import type {
  AppConfig,
  ProjectInfo,
  ProjectRunState,
  LogEntry,
  TaskTemplate,
  StepState,
  StepStatusType,
  UploadMode,
  ToastInfo,
} from '@/types'
import { resolveEffectiveBuildCommand } from '@/utils/buildCommand'

export interface LogCounts {
  all: number
  info: number
  success: number
  warning: number
  error: number
}

const MAX_LOGS = 10_000
const LOG_TRIM_SLACK = 2_000
const MAX_TOASTS = 5

export const useAppStore = defineStore('app', () => {
  const config = ref<AppConfig | null>(null)
  const projects = ref<ProjectInfo[]>([])
  const selectedProjects = ref<Set<string>>(new Set())
  const projectBranches = ref<Record<string, string>>({})
  const projectSvnLeaves = ref<Record<string, string>>({})
  const projectSvnRoots = ref<Record<string, string>>({})
  const projectServerPaths = ref<Record<string, string>>({})
  const projectBuildCommands = ref<Record<string, string>>({})
  const running = ref(false)
  const projectStates = ref<Record<string, ProjectRunState>>({})
  const logs = shallowRef<LogEntry[]>([])
  const logVersion = ref(0)
  const logCounts = ref<LogCounts>({ all: 0, info: 0, success: 0, warning: 0, error: 0 })
  const logProjects = ref<string[]>([])
  const _logProjectCounts = new Map<string, number>()

  const templates = ref<TaskTemplate[]>([])
  const activeTemplateId = ref<string>('')
  const toasts = ref<ToastInfo[]>([])
  const _toastTimers = new Map<string, ReturnType<typeof setTimeout>>()

  const hasErrorLogs = computed(() => logCounts.value.error > 0)

  const mode = computed<UploadMode>(() => {
    if (!config.value) return 'svn'
    if (config.value.uploadToServer) return 'server'
    if (config.value.uploadAfterBuild) return 'svn'
    return 'local'
  })

  const selectedCount = computed(() => selectedProjects.value.size)

  const successCount = computed(() => {
    return Object.values(projectStates.value).filter((p) => p.status === 'done').length
  })

  const failureCount = computed(() => {
    return Object.values(projectStates.value).filter((p) => p.status === 'failed').length
  })

  function dismissToast(id: string) {
    const timer = _toastTimers.get(id)
    if (timer !== undefined) {
      clearTimeout(timer)
      _toastTimers.delete(id)
    }
    toasts.value = toasts.value.filter((t) => t.id !== id)
  }

  function scheduleToastDismiss(id: string, duration: number) {
    const prev = _toastTimers.get(id)
    if (prev !== undefined) clearTimeout(prev)
    const timer = setTimeout(() => {
      _toastTimers.delete(id)
      toasts.value = toasts.value.filter((t) => t.id !== id)
    }, duration)
    _toastTimers.set(id, timer)
  }

  function showToast(message: string, type: 'info' | 'success' | 'error' | 'warning' = 'info', duration = 3000) {
    // Collapse identical consecutive toast messages by refreshing its timer
    const last = toasts.value[toasts.value.length - 1]
    if (last && last.message === message && last.type === type) {
      scheduleToastDismiss(last.id, duration)
      return
    }

    // Cap visible toasts to prevent stacking overflow
    while (toasts.value.length >= MAX_TOASTS) {
      const oldest = toasts.value[0]
      if (oldest) {
        dismissToast(oldest.id)
      } else {
        break
      }
    }

    const id = Math.random().toString(36).substring(2, 9)
    toasts.value.push({ id, message, type, duration })
    scheduleToastDismiss(id, duration)
  }

  function _applyLogDelta(entry: LogEntry, delta: 1 | -1): boolean {
    const counts = logCounts.value
    counts.all += delta
    if (entry.level === 'error') counts.error += delta
    else if (entry.level === 'warning') counts.warning += delta
    else if (entry.level === 'success') counts.success += delta
    else counts.info += delta

    if (!entry.project) return false
    const prev = _logProjectCounts.get(entry.project) || 0
    const next = prev + delta
    if (delta === 1 && prev === 0) {
      _logProjectCounts.set(entry.project, 1)
      return true
    }
    if (delta === -1 && next <= 0) {
      _logProjectCounts.delete(entry.project)
      return true
    }
    _logProjectCounts.set(entry.project, next)
    return false
  }

  function _syncLogProjects() {
    logProjects.value = Array.from(_logProjectCounts.keys()).sort()
  }

  function _trimLogsIfNeeded(): boolean {
    const arr = logs.value
    if (arr.length <= MAX_LOGS + LOG_TRIM_SLACK) return false
    const removeCount = arr.length - MAX_LOGS
    let projectsChanged = false
    for (let i = 0; i < removeCount; i++) {
      if (_applyLogDelta(arr[i], -1)) {
        projectsChanged = true
      }
    }
    logs.value = arr.slice(removeCount)
    if (projectsChanged) _syncLogProjects()
    return true
  }

  function addLog(entry: LogEntry) {
    const arr = logs.value
    arr.push(entry)
    const projectsChanged = _applyLogDelta(entry, 1)
    if (projectsChanged) _syncLogProjects()
    if (!_trimLogsIfNeeded()) {
      triggerRef(logs)
    }
    logVersion.value++
  }

  function addLogs(entries: LogEntry[]) {
    if (!entries.length) return
    const arr = logs.value
    let projectsChanged = false
    for (let i = 0; i < entries.length; i++) {
      const entry = entries[i]
      arr.push(entry)
      if (_applyLogDelta(entry, 1)) {
        projectsChanged = true
      }
    }
    if (projectsChanged) _syncLogProjects()
    if (!_trimLogsIfNeeded()) {
      triggerRef(logs)
    }
    logVersion.value++
  }

  function clearLogs() {
    logs.value = []
    logCounts.value = { all: 0, info: 0, success: 0, warning: 0, error: 0 }
    _logProjectCounts.clear()
    logProjects.value = []
    logVersion.value++
  }

  function resetRunState() {
    running.value = false
    projectStates.value = {}
    clearLogs()
  }

  function toggleProject(projectName: string) {
    const newSet = new Set(selectedProjects.value)
    if (newSet.has(projectName)) {
      newSet.delete(projectName)
    } else {
      newSet.add(projectName)
    }
    selectedProjects.value = newSet
  }

  function selectAll() {
    selectedProjects.value = new Set(projects.value.map((p) => p.projectName))
  }

  function deselectAll() {
    selectedProjects.value = new Set()
  }

  function setProjectState(projectName: string, state: Partial<ProjectRunState>) {
    const current = projectStates.value[projectName] || {
      projectName,
      status: 'pending' as StepStatusType,
      statusClass: 'text-gray-500',
      currentStep: '',
      steps: [],
    }
    projectStates.value[projectName] = { ...current, ...state }
  }

  function setStepState(projectName: string, step: string, status: StepStatusType, message?: string) {
    const state = projectStates.value[projectName]
    if (!state) return

    const stepIndex = state.steps.findIndex((s) => s.step === step)
    const stepState: StepState = { step, status, message }

    if (stepIndex >= 0) {
      state.steps[stepIndex] = stepState
    } else {
      state.steps.push(stepState)
    }

    state.currentStep = step
    if (status === 'failed') {
      state.status = 'failed'
      state.statusClass = 'text-red-600'
    } else if (status === 'running') {
      state.status = 'running'
      state.statusClass = 'text-blue-600'
    }
  }

  function getEffectiveBuildCommand(projectName: string, branch?: string): string {
    const targetBranch = branch || projectBranches.value[projectName] || ''
    return resolveEffectiveBuildCommand(projectName, targetBranch, {
      branchCommands: config.value?.branchBuildCommands?.[projectName],
      projectCommand: config.value?.buildCommands?.[projectName] || projectBuildCommands.value[projectName],
      globalCommand: config.value?.buildCommand,
    })
  }

  return {
    config,
    projects,
    selectedProjects,
    projectBranches,
    projectSvnLeaves,
    projectSvnRoots,
    projectServerPaths,
    projectBuildCommands,
    running,
    projectStates,
    logs,
    logVersion,
    logCounts,
    logProjects,
    hasErrorLogs,
    templates,
    activeTemplateId,
    mode,
    selectedCount,
    successCount,
    failureCount,
    toasts,
    showToast,
    addLog,
    addLogs,
    clearLogs,
    resetRunState,
    toggleProject,
    selectAll,
    deselectAll,
    setProjectState,
    setStepState,
    getEffectiveBuildCommand,
  }
})
