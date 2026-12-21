<template>
  <teleport to="body">
    <div
      v-if="visible"
      class="fixed inset-0 z-50 flex items-center justify-center p-4 bg-slate-900/60 backdrop-blur-xs"
    >
      <div
        class="relative bg-white rounded-2xl shadow-2xl w-full max-w-4xl z-10 flex flex-col overflow-hidden border border-slate-200 text-slate-800"
        style="height: 85vh; max-height: 760px;"
      >
        <!-- Header -->
        <div class="flex items-center justify-between px-5 py-3.5 border-b border-slate-100 bg-slate-50/80 shrink-0">
          <div class="flex items-center gap-2.5 min-w-0">
            <div class="w-8 h-8 rounded-xl bg-blue-50 text-blue-600 flex items-center justify-center text-base font-bold shrink-0">
              📄
            </div>
            <div class="min-w-0">
              <div class="flex items-center gap-2">
                <h3 class="text-sm font-bold text-slate-900 truncate" :title="fileName">
                  {{ fileName }}
                </h3>
                <span class="px-2 py-0.5 text-[10px] rounded-full bg-slate-200 text-slate-700 font-mono font-semibold shrink-0">
                  {{ fileFormatTag }}
                </span>
                <span v-if="fileSizeFormatted" class="text-[11px] text-slate-400 font-mono shrink-0">
                  {{ fileSizeFormatted }}
                </span>
              </div>
              <p class="text-[11px] text-slate-400 font-mono truncate" :title="filePath">
                {{ filePath }}
              </p>
            </div>
          </div>

          <!-- Actions -->
          <div class="flex items-center gap-2 shrink-0">
            <!-- Copy button -->
            <button
              type="button"
              class="px-3 py-1.5 text-xs font-semibold bg-white border border-slate-200 text-slate-700 hover:bg-slate-50 rounded-lg transition-colors cursor-pointer flex items-center gap-1.5 shadow-2xs"
              @click="copyContent"
            >
              <svg class="w-3.5 h-3.5 text-slate-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z" />
              </svg>
              <span>{{ copyStatusText }}</span>
            </button>

            <!-- Download button -->
            <button
              v-if="content"
              type="button"
              class="px-3 py-1.5 text-xs font-semibold bg-white border border-slate-200 text-slate-700 hover:bg-slate-50 rounded-lg transition-colors cursor-pointer flex items-center gap-1.5 shadow-2xs"
              title="下载文件到本地"
              @click="downloadFile"
            >
              <svg class="w-3.5 h-3.5 text-slate-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4" />
              </svg>
              <span>下载</span>
            </button>

            <!-- Close -->
            <button
              class="text-slate-400 hover:text-slate-600 p-1.5 rounded-lg hover:bg-slate-100 cursor-pointer ml-1"
              @click="visible = false"
            >
              <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12" />
              </svg>
            </button>
          </div>
        </div>

        <!-- Code Viewer Body -->
        <div class="flex-1 min-h-0 flex flex-col bg-[#1e1e2e] text-[#cdd6f4] font-mono text-xs overflow-hidden">
          <!-- Quick search toolbar inside editor -->
          <div class="flex items-center justify-between px-4 py-1.5 bg-[#181825] border-b border-[#313244] text-[11px]">
            <div class="flex items-center gap-3 text-slate-400">
              <span>共 {{ lineCount }} 行</span>
              <span>•</span>
              <span>编码: UTF-8</span>
            </div>
            <div class="flex items-center gap-2">
              <input
                v-model="searchKeyword"
                type="text"
                placeholder="搜索关键词 (Ctrl+F)..."
                class="px-2 py-0.5 rounded bg-[#313244] text-[#cdd6f4] placeholder-slate-500 border border-[#45475a] outline-none text-[11px] focus:border-blue-500 w-44"
              >
              <span v-if="lowerSearchKeyword" class="text-[10px] text-slate-400">
                匹配: {{ matchCount }} 处
              </span>
            </div>
          </div>

          <!-- Virtualized Code Lines Container with line numbers -->
          <div
            ref="scrollContainerRef"
            class="flex-1 min-h-0 overflow-auto p-3 select-text code-scrollbar"
            @scroll="onScroll"
          >
            <div
              v-if="topSpacerPx > 0"
              :style="{ height: topSpacerPx + 'px' }"
              aria-hidden="true"
            />
            <div
              v-for="item in visibleLines"
              :key="item.idx"
              class="flex items-center hover:bg-[#313244]/40 min-w-max"
              :style="{ height: LINE_HEIGHT + 'px', lineHeight: LINE_HEIGHT + 'px' }"
              :class="{ 'bg-yellow-500/20': item.matched }"
            >
              <!-- Line number -->
              <span class="select-none text-right pr-4 text-[#6c7086] text-[11px] w-14 shrink-0 font-mono">
                {{ item.idx + 1 }}
              </span>
              <!-- Line content -->
              <span class="whitespace-pre font-mono text-[12px] text-[#cdd6f4]">
                {{ item.text }}
              </span>
            </div>
            <div
              v-if="bottomSpacerPx > 0"
              :style="{ height: bottomSpacerPx + 'px' }"
              aria-hidden="true"
            />
          </div>
        </div>

        <!-- Footer -->
        <div class="px-5 py-2.5 bg-slate-50 border-t border-slate-100 flex items-center justify-between text-xs text-slate-500 shrink-0">
          <div class="flex items-center gap-2 text-[11px]">
            <span class="text-emerald-600 font-bold">●</span>
            <span>已成功从 SVN 导出并载入预览</span>
          </div>
          <button
            type="button"
            class="px-4 py-1 text-xs border border-slate-200 rounded-lg hover:bg-slate-100 text-slate-700 cursor-pointer"
            @click="visible = false"
          >
            关闭
          </button>
        </div>
      </div>
    </div>
  </teleport>
</template>

<script setup lang="ts">
import { ref, computed, nextTick, watch, onBeforeUnmount } from 'vue'
import { useAppStore } from '@/stores/appStore'
import { copyText } from '@/utils/clipboard'

const LINE_HEIGHT = 22
const OVERSCAN = 30

const store = useAppStore()
const visible = ref(false)
const fileName = ref('')
const filePath = ref('')
const content = ref('')
const fileSize = ref(0)
const searchKeyword = ref('')
const copyStatusText = ref('复制内容')

const scrollContainerRef = ref<HTMLElement | null>(null)
const scrollTop = ref(0)
const viewportHeight = ref(560)
let resizeObserver: ResizeObserver | null = null
let copyResetTimer: ReturnType<typeof setTimeout> | null = null

const lines = computed(() => {
  if (!content.value) return ['']
  return content.value.split('\n')
})

const lowerLines = computed(() => lines.value.map((l) => l.toLowerCase()))

const lineCount = computed(() => lines.value.length)

const lowerSearchKeyword = computed(() => searchKeyword.value.trim().toLowerCase())

const matchCount = computed(() => {
  const kw = lowerSearchKeyword.value
  if (!kw) return 0
  let count = 0
  const list = lowerLines.value
  for (let i = 0; i < list.length; i++) {
    if (list[i].includes(kw)) count++
  }
  return count
})

const windowRange = computed(() => {
  const total = lines.value.length
  const visibleCount = Math.ceil(viewportHeight.value / LINE_HEIGHT) + OVERSCAN * 2
  const start = Math.max(0, Math.floor(scrollTop.value / LINE_HEIGHT) - OVERSCAN)
  const end = Math.min(total, start + visibleCount)
  return { start, end }
})

const visibleLines = computed(() => {
  const rawList = lines.value
  const lowerList = lowerLines.value
  const kw = lowerSearchKeyword.value
  const { start, end } = windowRange.value
  const out: Array<{ idx: number; text: string; matched: boolean }> = []
  for (let i = start; i < end; i++) {
    out.push({
      idx: i,
      text: rawList[i],
      matched: Boolean(kw && lowerList[i].includes(kw)),
    })
  }
  return out
})

const topSpacerPx = computed(() => windowRange.value.start * LINE_HEIGHT)
const bottomSpacerPx = computed(() => {
  const remaining = lines.value.length - windowRange.value.end
  return remaining > 0 ? remaining * LINE_HEIGHT : 0
})

function onScroll() {
  if (scrollContainerRef.value) {
    scrollTop.value = scrollContainerRef.value.scrollTop
  }
}

function attachResizeObserver() {
  if (resizeObserver) {
    resizeObserver.disconnect()
    resizeObserver = null
  }
  const el = scrollContainerRef.value
  if (!el) return
  viewportHeight.value = el.clientHeight || 560
  if (typeof ResizeObserver !== 'undefined') {
    resizeObserver = new ResizeObserver(() => {
      if (scrollContainerRef.value) {
        viewportHeight.value = scrollContainerRef.value.clientHeight || 560
      }
    })
    resizeObserver.observe(el)
  }
}

watch(visible, (open) => {
  if (open) {
    scrollTop.value = 0
    nextTick(() => {
      if (scrollContainerRef.value) {
        scrollContainerRef.value.scrollTop = 0
      }
      attachResizeObserver()
    })
  } else if (resizeObserver) {
    resizeObserver.disconnect()
    resizeObserver = null
  }
})

onBeforeUnmount(() => {
  if (resizeObserver) resizeObserver.disconnect()
  if (copyResetTimer) clearTimeout(copyResetTimer)
})

const fileFormatTag = computed(() => {
  const name = fileName.value.toLowerCase()
  if (name.endsWith('.sql')) return 'SQL 脚本'
  if (name.endsWith('.json')) return 'JSON 数据'
  if (name.endsWith('.xml')) return 'XML'
  if (name.endsWith('.yaml') || name.endsWith('.yml')) return 'YAML'
  if (name.endsWith('.md')) return 'Markdown'
  if (name.endsWith('.txt') || name.endsWith('.log')) return '文本文件'
  if (name.endsWith('.sh') || name.endsWith('.bat')) return 'Shell / 批处理'
  return '代码/文本'
})

const fileSizeFormatted = computed(() => {
  const size = fileSize.value
  if (!size) return ''
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / (1024 * 1024)).toFixed(1)} MB`
})

function show(options: {
  fileName: string
  filePath: string
  content: string
  size?: number
}) {
  fileName.value = options.fileName || '文件预览'
  filePath.value = options.filePath || ''
  content.value = options.content || ''
  fileSize.value = options.size || 0
  searchKeyword.value = ''
  copyStatusText.value = '复制内容'
  scrollTop.value = 0
  visible.value = true
}

async function copyContent() {
  if (!content.value) return
  const ok = await copyText(content.value)
  if (ok) {
    copyStatusText.value = '✓ 已复制'
    store.showToast('已复制文件内容到剪贴板', 'success')
    if (copyResetTimer) clearTimeout(copyResetTimer)
    copyResetTimer = setTimeout(() => {
      copyStatusText.value = '复制内容'
    }, 2000)
  } else {
    store.showToast('复制失败，请手动选择复制', 'error')
  }
}

async function downloadFile() {
  if (!content.value) return
  try {
    const blob = new Blob([content.value], { type: 'text/plain;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = fileName.value || 'download.txt'
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    URL.revokeObjectURL(url)
    store.showToast('已开始下载文件', 'success')
  } catch (err: unknown) {
    store.showToast('下载失败: ' + String(err), 'error')
  }
}

defineExpose({
  show,
  visible,
})
</script>

<style scoped>
.code-scrollbar::-webkit-scrollbar {
  width: 8px;
  height: 8px;
}
.code-scrollbar::-webkit-scrollbar-track {
  background: #181825;
}
.code-scrollbar::-webkit-scrollbar-thumb {
  background: #45475a;
  border-radius: 4px;
}
.code-scrollbar::-webkit-scrollbar-thumb:hover {
  background: #585b70;
}
</style>
