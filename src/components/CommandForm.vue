<template>
  <div v-if="store.config">
    <!-- SVN 模式: 订单信息 -->
    <div
      v-if="store.mode === 'svn'"
      class="card p-5 space-y-4"
    >
      <!-- Section Header with Actions -->
      <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3 pb-3 border-b border-border/60">
        <div class="flex items-center gap-2 text-text-1 font-bold text-sm">
          <svg
            width="16"
            height="16"
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
            class="text-primary shrink-0"
          >
            <path
              stroke-linecap="round"
              stroke-linejoin="round"
              stroke-width="2"
              d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 01-2-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z"
            />
          </svg>
          <span>订单与提测单信息</span>
        </div>

        <!-- Checkbox & Manual Trigger Button -->
        <div class="flex flex-wrap items-center gap-2">
          <template v-if="store.config?.orderDirPath">
            <label class="inline-flex items-center gap-1.5 cursor-pointer text-xs font-medium text-text-2 select-none hover:text-primary transition-colors">
              <input
                v-model="store.config.form.createOrderDir"
                type="checkbox"
                class="w-4 h-4 accent-primary rounded cursor-pointer shrink-0"
                @change="onToggleCreateOrderDir"
              >
              <span>创建提测单</span>
              <span
                class="text-[10px] text-text-3 font-normal max-w-[140px] truncate"
                :title="store.config.orderDirPath"
              >({{ store.config.orderDirPath }})</span>
            </label>

            <label
              class="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-md border text-xs font-medium select-none cursor-pointer transition-colors"
              :class="store.config.form.uploadToPdm
                ? 'bg-indigo-50 border-indigo-300 text-indigo-700'
                : 'bg-white border-border text-text-2 hover:border-indigo-300 hover:text-indigo-600'"
              :title="store.config.pdm?.username ? '开启后，打包成功或点击「手动生成提测目录」时会同步上传提测单到 PDM（多次打包时可关闭以免重复上传）' : '开启后将上传提测单到 PDM，请先在「系统设置 → 发布与上传」配置 PDM 账号密码'"
            >
              <input
                v-model="store.config.form.uploadToPdm"
                type="checkbox"
                class="w-3.5 h-3.5 accent-indigo-600 rounded cursor-pointer shrink-0"
                @change="onToggleUploadToPdm"
              >
              <span>上传到 PDM</span>
            </label>

            <!-- 更改目录按钮 -->
            <button
              type="button"
              class="p-1 text-text-3 hover:text-primary hover:bg-slate-100 rounded transition-colors"
              title="更改提测目录并自动保存"
              @click="onChangeOrderDir"
            >
              <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M11 5H6a2 2 0 00-2 2v11a2 2 0 002 2h11a2 2 0 002-2v-5m-1.414-9.414a2 2 0 112.828 2.828L11.828 15H9v-2.828l8.586-8.586z" />
              </svg>
            </button>

            <!-- 在文件夹中打开 -->
            <button
              type="button"
              class="p-1 text-text-3 hover:text-primary hover:bg-slate-100 rounded transition-colors"
              title="在系统资源管理器中打开提测目录"
              @click="onOpenOrderDir"
            >
              <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 19a2 2 0 01-2-2V7a2 2 0 012-2h4l2 2h4a2 2 0 012 2v1M5 19h14a2 2 0 002-2v-5a2 2 0 00-2-2H9a2 2 0 00-2 2v5a2 2 0 01-2 2z" />
              </svg>
            </button>

            <button
              type="button"
              class="px-2 py-1 text-xs border border-border rounded bg-white text-text-2 hover:bg-slate-50 transition-colors shrink-0 cursor-pointer shadow-2xs"
              :disabled="creatingOrderDir"
              title="手动创建提测目录并生成 Excel 提测单"
              @click="onGenerateOrderDirManually"
            >
              {{ creatingOrderDir ? '创建中...' : '手动生成提测目录' }}
            </button>
          </template>

          <template v-else>
            <button
              type="button"
              class="inline-flex items-center gap-1.5 px-2.5 py-1 text-xs text-primary bg-primary/5 hover:bg-primary/10 border border-primary/20 rounded-md transition-colors cursor-pointer"
              title="点击设置提测根目录"
              @click="onChangeOrderDir"
            >
              <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 4v16m8-8H4" />
              </svg>
              <span>设置提测目录</span>
            </button>
          </template>
        </div>
      </div>

      <!-- 提测单生成成功后的显式下载操作区 (100% 免疫浏览器静默拦截) -->
      <div
        v-if="latestOrderDownloads"
        class="bg-blue-50/80 border border-blue-200/90 rounded-xl p-3.5 flex flex-col gap-2.5 animate-in fade-in duration-200"
      >
        <div class="flex items-start justify-between gap-2 min-w-0">
          <div class="flex items-center gap-2.5 min-w-0">
            <div class="w-8 h-8 rounded-lg bg-blue-600 text-white flex items-center justify-center shrink-0 shadow-xs">
              <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" />
              </svg>
            </div>
            <div class="min-w-0">
              <div class="text-xs font-semibold text-slate-800 truncate">
                提测单已生成：{{ latestOrderDownloads.folderName || '提测目录' }}
              </div>
              <div class="text-[11px] text-slate-500">
                请点击下方按钮直接下载到客户端本地电脑或预检提交 PDM：
              </div>
            </div>
          </div>

          <button
            type="button"
            class="p-1 text-slate-400 hover:text-slate-600 rounded-lg hover:bg-slate-200/60 transition-colors shrink-0 cursor-pointer"
            title="关闭提示"
            @click="latestOrderDownloads = null"
          >
            <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12" />
            </svg>
          </button>
        </div>

        <div class="flex items-center gap-2 flex-wrap">
          <a
            v-if="latestOrderDownloads.excelUrl"
            :href="latestOrderDownloads.excelUrl"
            target="_blank"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold bg-blue-600 hover:bg-blue-700 text-white rounded-lg transition-colors shadow-2xs cursor-pointer"
            title="下载 Excel 提测单"
          >
            <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4" />
            </svg>
            <span>下载 Excel 提测单</span>
          </a>

          <a
            v-if="latestOrderDownloads.docxUrl"
            :href="latestOrderDownloads.docxUrl"
            target="_blank"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium border border-blue-200 bg-white hover:bg-blue-50 text-blue-700 rounded-lg transition-colors shadow-2xs cursor-pointer"
            title="下载 Word 升级说明"
          >
            <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 10v6m0 0l-3-3m3 3l3-3m2 8H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" />
            </svg>
            <span>下载升级说明</span>
          </a>

          <a
            v-if="latestOrderDownloads.zipUrl"
            :href="latestOrderDownloads.zipUrl"
            target="_blank"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium border border-slate-200 bg-white hover:bg-slate-50 text-slate-700 rounded-lg transition-colors shadow-2xs cursor-pointer"
            title="打包下载整个提测目录 (ZIP)"
          >
            <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 8h14M5 8a2 2 0 110-4h14a2 2 0 110 4M5 8v10a2 2 0 002 2h10a2 2 0 002-2V8m-9 4h4" />
            </svg>
            <span>下载整包 (ZIP)</span>
          </a>

          <button
            v-if="latestOrderDownloads.excelPath"
            type="button"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold bg-indigo-600 hover:bg-indigo-700 text-white rounded-lg transition-colors shadow-2xs cursor-pointer disabled:opacity-60"
            :disabled="preflightingPdm || submittingToPdm"
            title="先执行只读预检，核对目录、文档名与属性确认无误后再提交到 PDM"
            @click="onStartPdmPreflight"
          >
            <span>{{ preflightingPdm ? '预检中...' : (submittingToPdm ? '提交 PDM 中...' : (latestOrderDownloads.pdmFolderUrl ? '预检并再次提交 PDM' : '预检并提交到 PDM')) }}</span>
          </button>

          <a
            v-if="latestOrderDownloads.pdmFolderUrl"
            :href="latestOrderDownloads.pdmFolderUrl"
            target="_blank"
            rel="noopener noreferrer"
            class="inline-flex items-center gap-1 px-2.5 py-1.5 text-xs font-medium border border-emerald-200 bg-emerald-50 hover:bg-emerald-100 text-emerald-700 rounded-lg transition-colors cursor-pointer"
            title="在浏览器中打开 PDM 订单文件夹"
          >
            <span>打开 PDM 目录</span>
          </a>
        </div>
      </div>

      <!-- 极客摸鱼/打包段子驿站 (自动记录且每次打包不重样) -->
      <DevJokeBar />

      <!-- Row 1: Hospital Name & Order No -->
      <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <!-- 医院名称 -->
        <div class="flex flex-col gap-1.5 min-w-0">
          <label class="text-xs font-semibold text-text-2">医院名称</label>
          <div class="flex gap-1.5">
            <input
              v-model="store.config.form.hospitalName"
              type="text"
              class="form-input flex-1 min-w-0"
              placeholder="输入或选择医院名称"
              @input="scheduleAutoSave"
            >
            <button
              class="px-3 rounded-lg border border-border bg-white text-text-3 hover:text-primary hover:border-primary/40 transition-colors flex items-center shrink-0 cursor-pointer shadow-2xs"
              title="从 SVN 浏览选择医院"
              :disabled="svnLoading"
              @click="pickHospital"
            >
              <svg
                class="w-4 h-4"
                fill="none"
                stroke="currentColor"
                viewBox="0 0 24 24"
              >
                <path
                  stroke-linecap="round"
                  stroke-linejoin="round"
                  stroke-width="2"
                  d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z"
                />
              </svg>
            </button>
          </div>
        </div>

        <!-- 订单号 -->
        <div class="flex flex-col gap-1.5 min-w-0">
          <label class="text-xs font-semibold text-text-2">订单号</label>
          <div class="flex gap-1.5">
            <input
              v-model="store.config.form.orderNo"
              type="text"
              class="form-input flex-1 min-w-0"
              placeholder="输入或选择订单号"
              @input="scheduleAutoSave"
            >
            <button
              class="px-3 rounded-lg border border-border bg-white text-text-3 hover:text-primary hover:border-primary/40 transition-colors flex items-center shrink-0 cursor-pointer shadow-2xs"
              title="从 SVN 浏览选择订单号"
              :disabled="svnLoading || !store.config.form.hospitalName"
              @click="pickOrder"
            >
              <svg
                class="w-4 h-4"
                fill="none"
                stroke="currentColor"
                viewBox="0 0 24 24"
              >
                <path
                  stroke-linecap="round"
                  stroke-linejoin="round"
                  stroke-width="2"
                  d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z"
                />
              </svg>
            </button>
          </div>
        </div>
      </div>

      <!-- Row 2: Multi-line Change Notes Textarea (仅在勾选自动创建提测目录时展示) -->
      <div
        v-if="store.config.form.createOrderDir"
        class="flex flex-col gap-1.5 pt-1"
      >
        <div class="flex items-center justify-between text-xs">
          <label class="font-semibold text-text-2">本次更改内容（自动写入提测单 B12）</label>
          <span class="text-[11px] text-text-3 font-normal">支持按 Enter 换行多行输入（留空则默认按选中的项目及分支自动填充）</span>
        </div>
        <textarea
          v-model="store.config.form.orderNotes"
          rows="3"
          class="form-input w-full font-sans text-xs resize-y leading-relaxed p-2.5"
          placeholder="例如:&#10;1、增加新首页&#10;2、修复已知问题"
          @input="scheduleAutoSave"
        />
      </div>

      <PickerDialog
        ref="pickerRef"
        :title="pickerTitle"
        :items="pickerItems"
        :current-value="pickerCurrentValue"
        @choose="onPickerChoose"
      />

      <!-- PDM 只读预检与二次确认弹窗（防不可逆误传） -->
      <div
        v-if="pdmPreflightModal"
        class="fixed inset-0 z-50 flex items-center justify-center p-4"
      >
        <div
          class="absolute inset-0 bg-slate-900/50 backdrop-blur-xs"
          @click="!submittingToPdm && (pdmPreflightModal = null)"
        />
        <div class="relative z-10 w-full max-w-xl rounded-2xl bg-white shadow-2xl border border-slate-200 overflow-hidden flex flex-col max-h-[85vh]">
          <div class="px-5 py-4 border-b border-slate-200 flex items-center justify-between gap-3">
            <div>
              <h3 class="text-sm font-bold text-slate-900">PDM 上传前只读预检确认</h3>
              <p class="text-[11px] text-slate-500 mt-0.5">当前仅为只读检查，尚未向 PDM 创建任何文件夹或上传文件</p>
            </div>
            <button
              type="button"
              class="p-1.5 rounded-lg text-slate-400 hover:text-slate-600 hover:bg-slate-100"
              :disabled="submittingToPdm"
              @click="pdmPreflightModal = null"
            >
              <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12" />
              </svg>
            </button>
          </div>

          <div class="p-5 overflow-y-auto space-y-3.5 text-xs">
            <div class="rounded-xl bg-amber-50 border border-amber-300/80 p-3 text-amber-900 leading-relaxed">
              <strong class="font-bold">重要提醒：</strong>Windchill PDM 中的文件夹与提测单文档<strong>上传后无法自行删除</strong>，请逐项核对以下目标位置、文档名称及属性后再确认提交。
            </div>

            <div
              v-if="pdmPreflightModal.warnings && pdmPreflightModal.warnings.length"
              class="rounded-xl bg-rose-50 border border-rose-200 p-3 text-rose-800 space-y-1"
            >
              <div class="font-bold">预检风险提醒：</div>
              <div
                v-for="(w, idx) in pdmPreflightModal.warnings"
                :key="idx"
              >
                • {{ w }}
              </div>
            </div>

            <div class="grid grid-cols-1 gap-2.5 rounded-xl bg-slate-50 border border-slate-200/80 p-3.5">
              <div class="flex items-center justify-between gap-2">
                <span class="text-slate-500 shrink-0">目标父目录</span>
                <span class="font-semibold text-slate-800 truncate">{{ pdmPreflightModal.parentFolderTitle || '2026年提测单' }}</span>
              </div>

              <div class="flex items-center justify-between gap-2">
                <span class="text-slate-500 shrink-0">订单目录动作</span>
                <span
                  class="px-2 py-0.5 rounded-md font-semibold"
                  :class="pdmSelectedFolderOid ? 'bg-emerald-100 text-emerald-700' : 'bg-indigo-100 text-indigo-700'"
                >
                  {{ pdmSelectedFolderOid ? '复用已有文件夹' : '将新建子文件夹' }}
                </span>
              </div>

              <div
                v-if="pdmPreflightModal.candidateFolders && pdmPreflightModal.candidateFolders.length > 0"
                class="flex flex-col gap-1 pt-1"
              >
                <label class="text-slate-600 font-semibold">检测到同订单号已有文件夹（可切换复用目标）</label>
                <select
                  v-model="pdmSelectedFolderOid"
                  class="form-input text-xs bg-white"
                  @change="onPdmCandidateFolderChange"
                >
                  <option
                    v-for="cand in pdmPreflightModal.candidateFolders"
                    :key="cand.oid"
                    :value="cand.oid"
                  >
                    复用已有：{{ cand.name }}
                  </option>
                  <option value="">不复用，新建：{{ pdmPreflightModal.folderName }}</option>
                </select>
              </div>

              <div class="flex flex-col gap-1">
                <label class="text-slate-600 font-semibold">目标订单文件夹名</label>
                <input
                  v-model="pdmConfirmFolderName"
                  type="text"
                  class="form-input text-xs bg-white"
                  :disabled="Boolean(pdmSelectedFolderOid)"
                >
              </div>

              <div class="flex flex-col gap-1">
                <label class="text-slate-600 font-semibold">文档名称（可按需核对修改）</label>
                <input
                  v-model="pdmConfirmDocName"
                  type="text"
                  class="form-input text-xs bg-white"
                >
              </div>

              <div class="flex items-center justify-between gap-2 pt-1">
                <span class="text-slate-500 shrink-0">待上传文件</span>
                <span class="font-mono text-[11px] text-slate-800 truncate" :title="pdmPreflightModal.fileName">
                  {{ pdmPreflightModal.fileName }} ({{ Math.max(1, Math.round((pdmPreflightModal.fileSizeBytes || 0) / 1024)) }} KB)
                </span>
              </div>

              <div class="flex items-center justify-between gap-2">
                <span class="text-slate-500 shrink-0">业务属性（已通过 Windchill 校验）</span>
                <span class="text-slate-800 font-medium text-right">
                  {{ pdmPreflightModal.attributes?.testStage }} / {{ pdmPreflightModal.attributes?.productCategory }} / {{ pdmPreflightModal.attributes?.changeType }}
                </span>
              </div>
            </div>

            <div
              v-if="pdmPreflightModal.existingDocs && pdmPreflightModal.existingDocs.length > 0"
              class="rounded-xl border border-slate-200 p-3 space-y-1.5"
            >
              <div class="font-semibold text-slate-700">
                目标文件夹内已有文档（{{ pdmPreflightModal.existingDocs.length }} 个）：
              </div>
              <div
                v-for="doc in pdmPreflightModal.existingDocs"
                :key="doc.oid"
                class="flex items-center justify-between gap-2 text-[11px] py-1 border-t border-slate-100 first:border-t-0"
              >
                <span class="text-slate-700 truncate">{{ doc.name }}</span>
                <span class="text-slate-400 shrink-0">{{ doc.state || doc.typeText || doc.number }}</span>
              </div>
            </div>

            <label
              v-if="pdmPreflightModal.duplicateDocFound"
              class="flex items-start gap-2 rounded-lg bg-rose-50 border border-rose-200 p-2.5 text-rose-800 cursor-pointer"
            >
              <input
                v-model="pdmAllowDuplicateConfirm"
                type="checkbox"
                class="mt-0.5 accent-rose-600"
              >
              <span>我已知晓目标文件夹已存在同名提测单且无法删除，仍确认继续上传新文档</span>
            </label>
          </div>

          <div class="px-5 py-3.5 border-t border-slate-200 bg-slate-50 flex items-center justify-between gap-2">
            <a
              v-if="pdmPreflightModal.folderUrl"
              :href="pdmPreflightModal.folderUrl"
              target="_blank"
              rel="noopener noreferrer"
              class="text-xs font-medium text-indigo-600 hover:underline"
            >
              先在浏览器打开 PDM 目录查看 ↗
            </a>
            <div class="flex items-center gap-2 ml-auto">
              <button
                type="button"
                class="px-3.5 py-1.5 text-xs font-medium rounded-lg border border-slate-300 bg-white text-slate-700 hover:bg-slate-100 cursor-pointer"
                :disabled="submittingToPdm"
                @click="pdmPreflightModal = null"
              >
                取消（不上传）
              </button>
              <button
                type="button"
                class="px-4 py-1.5 text-xs font-semibold rounded-lg bg-indigo-600 hover:bg-indigo-700 text-white cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
                :disabled="submittingToPdm || (pdmPreflightModal.duplicateDocFound && !pdmAllowDuplicateConfirm) || !pdmConfirmDocName.trim() || !pdmConfirmFolderName.trim()"
                @click="onConfirmSubmitOrderToPdm"
              >
                {{ submittingToPdm ? '正在上传到 PDM...' : '确认上传到 PDM' }}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 服务器模式: 服务器配置 -->
    <div
      v-if="store.mode === 'server'"
      class="card p-4 bg-white border border-slate-200/90 shadow-2xs"
    >
      <div class="flex items-center gap-1.5 mb-2.5 text-slate-800 font-bold text-xs tracking-tight">
        <svg
          width="15"
          height="15"
          fill="none"
          stroke="currentColor"
          viewBox="0 0 24 24"
          class="text-blue-600 shrink-0"
        >
          <path
            stroke-linecap="round"
            stroke-linejoin="round"
            stroke-width="2"
            d="M5 12h14M5 12a2 2 0 012-2h10a2 2 0 012 2m-14 0a2 2 0 002 2h10a2 2 0 002-2M7 8l5-5 5 5"
          />
        </svg>
        <span>服务器连接配置</span>
      </div>
      <div class="flex items-end gap-3 flex-nowrap">
        <!-- 服务器地址 -->
        <div class="flex flex-col gap-1 w-48 shrink-0">
          <label class="text-xs text-slate-700 font-semibold">服务器地址</label>
          <input
            v-model="store.config.form.serverAddress"
            type="text"
            class="form-input w-full font-mono text-xs text-slate-800"
            placeholder="例如 192.168.78.63"
            @input="scheduleAutoSave"
          >
        </div>

        <!-- 服务器用户名 -->
        <div class="flex flex-col gap-1 w-36 shrink-0">
          <label class="text-xs text-slate-700 font-semibold">服务器用户名</label>
          <input
            v-model="store.config.form.serverUsername"
            type="text"
            class="form-input w-full text-xs text-slate-800"
            placeholder="用户名"
            @input="scheduleAutoSave"
          >
        </div>

        <!-- 服务器密码 -->
        <div class="flex flex-col gap-1 w-36 shrink-0">
          <label class="text-xs text-slate-700 font-semibold">服务器密码</label>
          <input
            v-model="store.config.form.serverPassword"
            type="password"
            class="form-input w-full text-xs text-slate-800"
            placeholder="密码"
            @input="scheduleAutoSave"
          >
        </div>

        <!-- 测试连接 按钮 + 结果消息 (紧凑同行组合) -->
        <div class="flex items-center gap-2 shrink-0 h-[36px]">
          <button
            class="px-3.5 text-xs font-bold rounded-lg transition-all whitespace-nowrap shadow-2xs cursor-pointer flex items-center justify-center shrink-0 h-[36px]"
            :class="testResult === 'success' ? 'bg-emerald-50 text-emerald-700 border border-emerald-300 hover:bg-emerald-100' : testResult === 'error' ? 'bg-rose-50 text-rose-700 border border-rose-300 hover:bg-rose-100' : 'bg-blue-600 text-white hover:bg-blue-700 active:scale-98'"
            :disabled="testing"
            @click="onTestServer"
          >
            <span
              v-if="testing"
              class="flex items-center gap-1.5"
            >
              <svg
                class="w-3.5 h-3.5 animate-spin"
                fill="none"
                viewBox="0 0 24 24"
              >
                <circle
                  class="opacity-25"
                  cx="12"
                  cy="12"
                  r="10"
                  stroke="currentColor"
                  stroke-width="4"
                />
                <path
                  class="opacity-75"
                  fill="currentColor"
                  d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"
                />
              </svg>
              测试中...
            </span>
            <span v-else>测试连接</span>
          </button>

          <!-- 测试结果提示消息 (紧跟在 测试连接 按钮右侧) -->
          <transition
            enter-active-class="transition ease-out duration-200"
            enter-from-class="opacity-0 translate-x-1"
            enter-to-class="opacity-100 translate-x-0"
            leave-active-class="transition ease-in duration-150"
            leave-from-class="opacity-100 translate-x-0"
            leave-to-class="opacity-0 translate-x-1"
          >
            <div
              v-if="testMessage"
              class="inline-flex items-center gap-1.5 px-3 rounded-lg text-xs font-semibold border h-[36px] shrink-0 whitespace-nowrap shadow-2xs"
              :class="testResult === 'success' ? 'bg-emerald-50 text-emerald-800 border-emerald-300' : 'bg-rose-50 text-rose-800 border-rose-300'"
            >
              <svg
                v-if="testResult === 'success'"
                class="w-3.5 h-3.5 shrink-0 text-emerald-600"
                fill="none"
                stroke="currentColor"
                viewBox="0 0 24 24"
              >
                <path
                  stroke-linecap="round"
                  stroke-linejoin="round"
                  stroke-width="2.5"
                  d="M5 13l4 4L19 7"
                />
              </svg>
              <svg
                v-else
                class="w-3.5 h-3.5 shrink-0 text-rose-600"
                fill="none"
                stroke="currentColor"
                viewBox="0 0 24 24"
              >
                <path
                  stroke-linecap="round"
                  stroke-linejoin="round"
                  stroke-width="2"
                  d="M12 8v4m0 4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"
                />
              </svg>
              <span>{{ testMessage }}</span>
            </div>
          </transition>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onBeforeUnmount } from 'vue'
import { useAppStore } from '@/stores/appStore'
import { ipc } from '@/services/ipc'
import { saveConfig } from '@/composables/useConfig'
import {
  isFileSystemAccessSupported,
  pickAndStoreLocalDirectory,
} from '@/services/localFileSystem'
import PickerDialog from '@/components/PickerDialog.vue'
import DevJokeBar from '@/components/DevJokeBar.vue'

const store = useAppStore()
const svnLoading = ref(false)
const pickerRef = ref<InstanceType<typeof PickerDialog> | null>(null)
const pickerItems = ref<string[]>([])
const pickerCurrentValue = ref('')
const pickerTitle = ref('')
const pickerKind = ref<'hospital' | 'order'>('hospital')

const testing = ref(false)
const testResult = ref<'success' | 'error' | ''>('')
const testMessage = ref('')

let autoSaveTimer: ReturnType<typeof setTimeout> | null = null
let autoSaveInFlight = false

// Only actual user input schedules a save. Watching the whole reactive config
// caused a loop because saveConfig replaces store.config with the API response.
function scheduleAutoSave() {
  if (autoSaveTimer) clearTimeout(autoSaveTimer)
  autoSaveTimer = setTimeout(async () => {
    if (!store.config || autoSaveInFlight) return
    autoSaveInFlight = true
    try {
      await saveConfig(store.config)
    } catch (e: unknown) {
      console.warn('Auto-save config failed:', e)
      const msg = e instanceof Error ? e.message : String(e)
      if (msg.includes('冲突')) {
        store.showToast(msg, 'warning')
      }
    } finally {
      autoSaveInFlight = false
    }
  }, 1200)
}

onBeforeUnmount(() => {
  if (autoSaveTimer) clearTimeout(autoSaveTimer)
})

async function onTestServer() {
  if (!store.config) return
  const { serverAddress, serverUsername, serverPassword } = store.config.form
  if (!serverAddress || !serverUsername) {
    testResult.value = 'error'
    testMessage.value = '请先填写服务器地址和用户名'
    return
  }

  // 点击测试连接时立即保存配置
  try {
    await saveConfig(store.config)
  } catch (e) {
    console.warn('Save config before test failed:', e)
  }

  testing.value = true
  testResult.value = ''
  testMessage.value = ''
  try {
    const res = await ipc.testServer(serverAddress, serverUsername, serverPassword)
    if (res.success) {
      testResult.value = 'success'
      testMessage.value = res.message || '连接成功'
    } else {
      testResult.value = 'error'
      testMessage.value = res.error || '连接失败'
    }
  } catch (e: unknown) {
    testResult.value = 'error'
    testMessage.value = e instanceof Error ? e.message : '连接异常'
  } finally {
    testing.value = false
  }
}

async function pickHospital() {
  const cfg = store.config
  if (!cfg?.svnRootUrl || !cfg.form) {
    store.showToast('请先在设置中配置 SVN 根 URL', 'warning')
    return
  }
  const svnUser = cfg.form.svnUsername || ''
  const svnPass = cfg.form.svnPassword || ''
  if (!svnUser || !svnPass) {
    store.showToast('请先在设置中填写 SVN 用户名和密码', 'warning')
    return
  }

  svnLoading.value = true
  try {
    const items = await ipc.svnList(cfg.tools?.svn || 'svn', cfg.svnRootUrl, svnUser, svnPass)
    pickerKind.value = 'hospital'
    pickerTitle.value = '选择医院'
    pickerItems.value = items
    pickerCurrentValue.value = cfg.form.hospitalName || ''
    if (pickerRef.value) {
      pickerRef.value.show(cfg.form.hospitalName || '')
    }
  } catch (e: unknown) {
    const msg = e instanceof Error ? e.message : String(e)
    store.showToast('SVN 列表获取失败: ' + msg, 'error')
  } finally {
    svnLoading.value = false
  }
}

async function pickOrder() {
  const cfg = store.config
  if (!cfg?.svnRootUrl || !cfg.form || !cfg.form.hospitalName) return

  const svnUser = cfg.form.svnUsername || ''
  const svnPass = cfg.form.svnPassword || ''

  svnLoading.value = true
  try {
    const svnRoot = cfg.svnRootUrl.replace(/\/$/, '')
    const hospitalUrl = svnRoot + '/' + encodeURIComponent(cfg.form.hospitalName)
    const items = await ipc.svnList(cfg.tools?.svn || 'svn', hospitalUrl, svnUser, svnPass)
    pickerKind.value = 'order'
    pickerTitle.value = '选择订单号'
    pickerItems.value = items
    pickerCurrentValue.value = cfg.form.orderNo || ''
    if (pickerRef.value) {
      pickerRef.value.show(cfg.form.orderNo || '')
    }
  } catch (e: unknown) {
    const msg = e instanceof Error ? e.message : String(e)
    store.showToast('SVN 列表获取失败: ' + msg, 'error')
  } finally {
    svnLoading.value = false
  }
}

function onPickerChoose(value: string) {
  if (!store.config || !store.config.form) return
  const cleanVal = (value || '').trim()
  if (pickerKind.value === 'hospital') {
    store.config.form.hospitalName = cleanVal
    // Clear order number since it depends on hospital
    store.config.form.orderNo = ''
    store.showToast(`已选择医院: ${cleanVal}`, 'success')
  } else {
    store.config.form.orderNo = cleanVal
    store.showToast(`已选择订单号: ${cleanVal}`, 'success')
  }
  saveConfig(store.config).catch((e: unknown) => {
    console.warn('Auto save failed:', e)
    const msg = e instanceof Error ? e.message : String(e)
    if (msg.includes('冲突')) {
      store.showToast(msg, 'warning')
    }
  })
}

const creatingOrderDir = ref(false)
const preflightingPdm = ref(false)
const submittingToPdm = ref(false)
const pdmPreflightModal = ref<{
  parentFolderTitle?: string
  parentFolderUrl?: string
  folderAction?: 'reuse' | 'create'
  folderName?: string
  folderOid?: string
  folderUrl?: string
  candidateFolders?: Array<{ oid: string; name: string; url: string }>
  existingDocs?: Array<{ oid: string; name: string; typeText?: string; state?: string; number?: string }>
  duplicateDocFound?: boolean
  docName?: string
  fileName?: string
  fileSizeBytes?: number
  attributes?: { testStage?: string; productCategory?: string; changeType?: string }
  warnings?: string[]
  message?: string
} | null>(null)
const pdmSelectedFolderOid = ref('')
const pdmConfirmFolderName = ref('')
const pdmConfirmDocName = ref('')
const pdmAllowDuplicateConfirm = ref(false)
const latestOrderDownloads = ref<{
  excelUrl?: string
  docxUrl?: string
  zipUrl?: string
  excelPath?: string
  orderNo?: string
  hospitalName?: string
  folderName?: string
  pdmFolderUrl?: string
} | null>(null)

async function onChangeOrderDir() {
  if (!store.config) return
  if (isFileSystemAccessSupported()) {
    try {
      const picked = await pickAndStoreLocalDirectory()
      if (picked) {
        store.config.orderDirPath = picked.name
        await saveConfig(store.config)
        store.showToast(`提测目录已授权并自动保存: ${picked.name}`, 'success')
        return
      }
    } catch (e: unknown) {
      console.warn('File System Access API pick cancelled or failed:', e)
    }
  }

  const current = store.config.orderDirPath || ''
  const result = await ipc.chooseDirectory(current)
  if (result) {
    store.config.orderDirPath = result
    try {
      await saveConfig(store.config)
      store.showToast(`提测目录已更新: ${result}`, 'success')
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : String(e)
      store.showToast('自动保存提测目录失败: ' + msg, 'error')
    }
  }
}

async function onOpenOrderDir() {
  const dirPath = store.config?.orderDirPath
  if (!dirPath) {
    store.showToast('尚未配置提测目录', 'warning')
    return
  }
  try {
    await ipc.openPath(dirPath)
  } catch (e: unknown) {
    const msg = e instanceof Error ? e.message : String(e)
    store.showToast('打开目录失败: ' + msg, 'error')
  }
}

async function onGenerateOrderDirManually() {
  if (!store.config || !store.config.form) return
  const { hospitalName, orderNo, orderNotes } = store.config.form
  const orderDirPath = store.config.orderDirPath
  if (!orderDirPath) {
    store.showToast('请先在设置中配置提测目录根路径', 'warning')
    return
  }
  if (!hospitalName || !orderNo) {
    store.showToast('请先填写医院名称和订单号', 'warning')
    return
  }

  creatingOrderDir.value = true
  try {
    const enabledProjs = (store.projects || [])
      .filter((p) => store.selectedProjects.has(p.projectName))
      .map((p) => ({
        projectName: p.projectName,
        branch: store.projectBranches[p.projectName] || p.currentBranch || '',
      }))

    const res = await ipc.createOrderDir({
      order_dir_base: orderDirPath,
      order_no: orderNo,
      hospital_name: hospitalName,
      order_notes: orderNotes || '',
      projects: enabledProjs,
    })

    if (res && res.success) {
      const folderName = `${orderNo}-${hospitalName}`
      const excelUrl = (res as any).excelDownloadUrl
      const docxUrl = (res as any).docxDownloadUrl
      const zipUrl = (res as any).zipDownloadUrl

      latestOrderDownloads.value = {
        excelUrl,
        docxUrl,
        zipUrl,
        excelPath: res.excel || '',
        orderNo,
        hospitalName,
        folderName,
        pdmFolderUrl: '',
      }

      store.showToast(res.message || '成功生成提测目录、Excel 提测单及 Word 升级说明', 'success')
      if (store.config.form.uploadToPdm && res.excel) {
        await onStartPdmPreflight()
      }
    } else {
      store.showToast('生成提测单失败: ' + (res?.message || '未知错误'), 'error')
    }
  } catch (e: unknown) {
    const msg = e instanceof Error ? e.message : String(e)
    store.showToast('生成提测单失败: ' + msg, 'error')
  } finally {
    creatingOrderDir.value = false
  }
}

function onToggleCreateOrderDir() {
  if (!store.config?.form) return
  if (!store.config.form.createOrderDir) {
    store.config.form.uploadToPdm = false
  }
  scheduleAutoSave()
}

function onToggleUploadToPdm() {
  if (!store.config?.form) return
  if (store.config.form.uploadToPdm) {
    store.config.form.createOrderDir = true
  }
  scheduleAutoSave()
}

function onPdmCandidateFolderChange() {
  const modal = pdmPreflightModal.value
  if (!modal) return
  const matched = (modal.candidateFolders || []).find((c) => c.oid === pdmSelectedFolderOid.value)
  if (matched) {
    pdmConfirmFolderName.value = matched.name
  } else if (latestOrderDownloads.value?.orderNo && latestOrderDownloads.value?.hospitalName) {
    pdmConfirmFolderName.value = `${latestOrderDownloads.value.orderNo}${latestOrderDownloads.value.hospitalName}`
  }
}

async function onStartPdmPreflight() {
  const info = latestOrderDownloads.value
  if (!info || !info.excelPath || !info.orderNo || !info.hospitalName) {
    store.showToast('请先生成提测单 Excel 文件', 'warning')
    return
  }
  preflightingPdm.value = true
  try {
    const res = await ipc.preflightPdm({
      excelPath: info.excelPath,
      orderNo: info.orderNo,
      hospitalName: info.hospitalName,
    })
    if (res && res.success) {
      pdmPreflightModal.value = res
      pdmSelectedFolderOid.value = res.folderOid || ''
      pdmConfirmFolderName.value = res.folderName || `${info.orderNo}${info.hospitalName}`
      pdmConfirmDocName.value = res.docName || ''
      pdmAllowDuplicateConfirm.value = false
    } else {
      store.showToast('PDM 预检失败: ' + (res?.message || '未知错误'), 'error')
    }
  } catch (e: unknown) {
    const msg = e instanceof Error ? e.message : String(e)
    store.showToast('PDM 预检失败: ' + msg, 'error')
  } finally {
    preflightingPdm.value = false
  }
}

async function onConfirmSubmitOrderToPdm() {
  const info = latestOrderDownloads.value
  if (!info || !info.excelPath || !info.orderNo || !info.hospitalName) {
    store.showToast('请先生成提测单 Excel 文件', 'warning')
    return
  }
  submittingToPdm.value = true
  try {
    const res = await ipc.submitOrderToPdm({
      excelPath: info.excelPath,
      orderNo: info.orderNo,
      hospitalName: info.hospitalName,
      folderName: pdmConfirmFolderName.value.trim() || undefined,
      docName: pdmConfirmDocName.value.trim() || undefined,
      targetFolderOid: pdmSelectedFolderOid.value || undefined,
      allowDuplicateDoc: pdmAllowDuplicateConfirm.value || undefined,
    })
    if (res && res.success) {
      info.pdmFolderUrl = res.folderUrl || ''
      pdmPreflightModal.value = null
      store.showToast(res.message || '已成功提交提测单到 PDM', 'success')
    } else {
      store.showToast('提交到 PDM 失败: ' + (res?.message || '未知错误'), 'error')
    }
  } catch (e: unknown) {
    const msg = e instanceof Error ? e.message : String(e)
    store.showToast('提交到 PDM 失败: ' + msg, 'error')
  } finally {
    submittingToPdm.value = false
  }
}
</script>
