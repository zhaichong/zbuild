import { toRaw } from 'vue'
import { useAppStore } from '@/stores/appStore'
import { ipc } from '@/services/ipc'
import type { ProjectInfo, LocalChangeSummary } from '@/types'

const STORAGE_KEY_SELECTED_BRANCHES = 'zbuild_selected_branches'
const STORAGE_KEY_CACHED_BRANCHES = 'zbuild_cached_branches'
const BRANCH_REFRESH_CONCURRENCY = 4
const BRANCH_CACHE_TTL_MS = 60_000
const STORAGE_DEBOUNCE_MS = 200

// In-memory write-behind caches to eliminate concurrent localStorage read-modify-write races
let cachedBranchesMemory: Record<string, string[]> | null = null
let cachedBranchesFlushTimer: ReturnType<typeof setTimeout> | null = null

let selectedBranchesMemory: Record<string, string> | null = null
let selectedBranchesFlushTimer: ReturnType<typeof setTimeout> | null = null

// In-flight deduplication and short TTL cache per project
const inFlightBranchRefreshes = new Map<string, Promise<ProjectInfo>>()
const branchRefreshTimestamps = new Map<string, number>()

export async function runWithConcurrency<T, R>(
  items: readonly T[],
  limit: number,
  worker: (item: T, index: number) => Promise<R>,
): Promise<PromiseSettledResult<R>[]> {
  if (items.length === 0) return []
  const concurrency = Math.max(1, Math.min(limit, items.length))
  const results = new Array<PromiseSettledResult<R>>(items.length)
  let nextIndex = 0

  async function runWorker() {
    while (nextIndex < items.length) {
      const idx = nextIndex++
      try {
        const value = await worker(items[idx], idx)
        results[idx] = { status: 'fulfilled', value }
      } catch (reason) {
        results[idx] = { status: 'rejected', reason }
      }
    }
  }

  await Promise.all(Array.from({ length: concurrency }, () => runWorker()))
  return results
}

function loadStoredSelectedBranches(): Record<string, string> {
  if (selectedBranchesMemory !== null) return selectedBranchesMemory
  try {
    const raw = localStorage.getItem(STORAGE_KEY_SELECTED_BRANCHES)
    const parsed = raw ? JSON.parse(raw) : {}
    selectedBranchesMemory = parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {}
  } catch {
    selectedBranchesMemory = {}
  }
  return selectedBranchesMemory!
}

function scheduleFlushSelectedBranches() {
  if (selectedBranchesFlushTimer !== null) return
  selectedBranchesFlushTimer = setTimeout(() => {
    selectedBranchesFlushTimer = null
    if (!selectedBranchesMemory) return
    try {
      localStorage.setItem(STORAGE_KEY_SELECTED_BRANCHES, JSON.stringify(selectedBranchesMemory))
    } catch {
      // ignore storage quota errors
    }
  }, STORAGE_DEBOUNCE_MS)
}

export function persistSelectedBranch(projectName: string, branch: string) {
  if (!projectName || !branch) return
  const map = loadStoredSelectedBranches()
  map[projectName] = branch
  scheduleFlushSelectedBranches()
}

function saveStoredSelectedBranches(branches: Record<string, string>) {
  const map = loadStoredSelectedBranches()
  Object.assign(map, branches)
  scheduleFlushSelectedBranches()
}

function loadStoredCachedBranches(): Record<string, string[]> {
  if (cachedBranchesMemory !== null) return cachedBranchesMemory
  try {
    const raw = localStorage.getItem(STORAGE_KEY_CACHED_BRANCHES)
    const parsed = raw ? JSON.parse(raw) : {}
    cachedBranchesMemory = parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {}
  } catch {
    cachedBranchesMemory = {}
  }
  return cachedBranchesMemory!
}

function saveStoredCachedBranches(projectName: string, branches: string[]) {
  const cached = loadStoredCachedBranches()
  cached[projectName] = branches
  if (cachedBranchesFlushTimer !== null) return
  cachedBranchesFlushTimer = setTimeout(() => {
    cachedBranchesFlushTimer = null
    if (!cachedBranchesMemory) return
    try {
      localStorage.setItem(STORAGE_KEY_CACHED_BRANCHES, JSON.stringify(cachedBranchesMemory))
    } catch {
      // ignore storage quota errors
    }
  }, STORAGE_DEBOUNCE_MS)
}

export async function refreshProjects(): Promise<ProjectInfo[]> {
  const store = useAppStore()
  if (!store.config || !store.config.rootPath) return []

  const projects = await ipc.discoverProjects(
    store.config.rootPath,
    JSON.parse(JSON.stringify(toRaw(store.config.tools))),
  )

  // Restore cached branch lists from localStorage for instant display
  const cachedBranchesMap = loadStoredCachedBranches()
  const storedSelectedBranches = loadStoredSelectedBranches()

  for (const project of projects) {
    if (cachedBranchesMap[project.projectName] && cachedBranchesMap[project.projectName].length > 0) {
      project.branches = cachedBranchesMap[project.projectName]
    }
  }

  store.projects = projects

  for (const project of projects) {
    const savedBranch = storedSelectedBranches[project.projectName]
    store.projectBranches[project.projectName] = savedBranch || project.currentBranch

    if (project.defaultSvnLeaf) {
      store.projectSvnLeaves[project.projectName] = project.defaultSvnLeaf
    }
    const serverPath =
      store.config.serverUploadPaths?.[project.projectName] ||
      project.serverUploadPath ||
      ''
    if (serverPath) {
      store.projectServerPaths[project.projectName] = serverPath
    }
    const buildCmd =
      store.config.buildCommands?.[project.projectName] ||
      project.buildCommand ||
      store.config.buildCommand ||
      'deploy.sh'
    store.projectBuildCommands[project.projectName] = buildCmd
  }

  // Automatically pre-fetch remote branches in background with bounded concurrency
  runWithConcurrency(projects, BRANCH_REFRESH_CONCURRENCY, (p) =>
    refreshBranches(p.projectName, { silent: true, force: false }),
  ).catch(() => {})

  return projects
}

export interface RefreshBranchesOptions {
  silent?: boolean
  force?: boolean
}

export async function refreshBranches(
  projectName: string,
  optionsOrSilent: boolean | RefreshBranchesOptions = false,
): Promise<ProjectInfo> {
  const store = useAppStore()
  if (!store.config) throw new Error('Config not loaded')

  const opts: RefreshBranchesOptions =
    typeof optionsOrSilent === 'boolean'
      ? { silent: optionsOrSilent, force: !optionsOrSilent }
      : optionsOrSilent
  const force = opts.force ?? !opts.silent

  const project = store.projects.find((p) => p.projectName === projectName)
  if (!project) throw new Error(`Project ${projectName} not found`)

  // Short TTL cache (bypassed on explicit force refresh)
  if (!force) {
    const lastFetchedAt = branchRefreshTimestamps.get(projectName)
    if (
      lastFetchedAt !== undefined &&
      Date.now() - lastFetchedAt < BRANCH_CACHE_TTL_MS &&
      project.branches &&
      project.branches.length > 0
    ) {
      return project
    }
  }

  // In-flight deduplication
  const existingPromise = inFlightBranchRefreshes.get(projectName)
  if (existingPromise) {
    return existingPromise
  }

  const task = (async () => {
    const updated = await ipc.refreshProjectBranches(
      project.repoPath,
      JSON.parse(JSON.stringify(toRaw(store.config!.tools))),
      JSON.parse(JSON.stringify(toRaw(store.config!.serverUploadPaths || {}))),
    )

    branchRefreshTimestamps.set(projectName, Date.now())

    const index = store.projects.findIndex((p) => p.projectName === projectName)
    if (index >= 0) {
      const existing = store.projects[index]
      const newBranches = updated.branches.length > 0 ? updated.branches : existing.branches
      store.projects[index] = {
        ...existing,
        branches: newBranches,
        currentBranch: updated.currentBranch || existing.currentBranch,
      }

      if (newBranches && newBranches.length > 0) {
        saveStoredCachedBranches(projectName, newBranches)
      }

      const currentTarget = store.projectBranches[projectName]
      if (!currentTarget) {
        store.projectBranches[projectName] = store.projects[index].currentBranch
      }
      saveStoredSelectedBranches(store.projectBranches)
    }

    return updated
  })().finally(() => {
    inFlightBranchRefreshes.delete(projectName)
  })

  inFlightBranchRefreshes.set(projectName, task)
  return task
}

export async function refreshAllBranches(concurrency = BRANCH_REFRESH_CONCURRENCY): Promise<void> {
  const store = useAppStore()
  const names = store.projects.map((p) => p.projectName)
  const results = await runWithConcurrency(names, concurrency, (name) =>
    refreshBranches(name, { silent: false, force: true }),
  )
  for (let i = 0; i < results.length; i++) {
    const res = results[i]
    if (res.status === 'rejected') {
      console.error('Failed to refresh ' + names[i] + ':', res.reason)
    }
  }
}

export async function checkLocalChanges(
  projects: Array<{ project: string; branch: string }>,
): Promise<LocalChangeSummary[]> {
  const store = useAppStore()
  if (!store.config) return []

  return await ipc.checkLocalChanges(
    store.config.rootPath,
    JSON.parse(JSON.stringify(toRaw(store.config.tools))),
    projects,
  )
}
