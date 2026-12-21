import { computed, ref } from 'vue'
import { useAppStore } from '@/stores/appStore'
import type { LogEntry } from '@/types'

const searchIndexCache = new WeakMap<LogEntry, string>()

function getLowerSearchText(log: LogEntry): string {
  let cached = searchIndexCache.get(log)
  if (cached === undefined) {
    cached = `${log.message}\0${log.project || ''}`.toLowerCase()
    searchIndexCache.set(log, cached)
  }
  return cached
}

export function useLog() {
  const store = useAppStore()
  const projectFilter = ref<string>('')
  const levelFilter = ref<string>('')
  const searchKeyword = ref<string>('')

  const counts = computed(() => {
    const proj = projectFilter.value
    if (!proj) {
      return store.logCounts
    }
    let all = 0
    let info = 0
    let success = 0
    let warning = 0
    let error = 0
    const list = store.logs
    for (let i = 0; i < list.length; i++) {
      const log = list[i]
      if (log.project !== proj) continue
      all++
      if (log.level === 'error') error++
      else if (log.level === 'warning') warning++
      else if (log.level === 'success') success++
      else info++
    }
    return { all, info, success, warning, error }
  })

  const filteredLogs = computed(() => {
    const proj = projectFilter.value
    const lvl = levelFilter.value
    const q = searchKeyword.value.trim().toLowerCase()

    // Fast path: no active filters — avoid cloning up to 10,000 entries every frame
    if (!proj && !lvl && !q) {
      return store.logs
    }

    const list = store.logs
    const result: LogEntry[] = []
    for (let i = 0; i < list.length; i++) {
      const log = list[i]
      if (proj && log.project !== proj) continue
      if (lvl && log.level !== lvl) continue
      if (q && !getLowerSearchText(log).includes(q)) continue
      result.push(log)
    }
    return result
  })

  return {
    filteredLogs,
    projectFilter,
    levelFilter,
    searchKeyword,
    counts,
  }
}
