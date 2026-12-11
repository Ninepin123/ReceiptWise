<script setup>
// 載具匯入頁：手機條碼綁定與雲端發票同步、CSV 匯入，以及匯入結果摘要。
// 載具功能都要連伺服器（財政部 API／後端），離線時停用並提示。
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import {
  ArrowRight,
  CircleCheckBig,
  FileUp,
  RefreshCw,
  Smartphone,
  Unlink,
  WifiOff
} from 'lucide-vue-next'
import { useCarrierStore } from '../stores/carrier'
import { addMonths } from '../utils/stats'
import { todayInTaipei } from '../utils/period'
import { money } from '../utils/format'
import { categoryColor } from '../constants'

const store = useCarrierStore()

// ---- 連線狀態：載具同步／匯入需要網路 ----
const online = ref(typeof navigator === 'undefined' ? true : navigator.onLine)
function updateOnline() {
  online.value = navigator.onLine
}

// ---- 錯誤分區顯示：bind / sync / csv / fetch ----
const errorArea = ref('fetch')
const errorMessage = computed(() => store.error?.message || '')

// ---- 綁定表單 ----
const CARD_NO_RE = /^\/[0-9A-Z.+\-]{7}$/
const cardNo = ref('')
const verifyCode = ref('')
const localCardError = ref('')
const verifiedNotice = ref(false) // 綁定成功但財政部平台暫時無法驗證

const cardNoError = computed(() => store.error?.fields?.cardNo || localCardError.value)
const verifyCodeError = computed(() => store.error?.fields?.verifyCode)

// 自動轉大寫、去空白
function onCardNoInput(e) {
  localCardError.value = ''
  cardNo.value = e.target.value.toUpperCase().replace(/\s+/g, '')
}

async function submitBind() {
  localCardError.value = ''
  if (!CARD_NO_RE.test(cardNo.value)) {
    localCardError.value = '手機條碼格式不正確，例：/ABC1234（/ 開頭，共 8 碼）'
    return
  }
  const res = await store.bind(cardNo.value, verifyCode.value)
  if (!res) {
    errorArea.value = 'bind'
    return
  }
  verifiedNotice.value = res.verified === false
  verifyCode.value = ''
}

// ---- 已綁定：同步範圍與上次結果 ----
const SYNC_RANGE_OPTIONS = [
  { key: 'default', label: '上個月到今天' },
  { key: 'recent3', label: '最近 3 個月' },
  { key: 'all', label: '可查詢的全部（約 8–9 個月）' },
  { key: 'custom', label: '自訂起訖日期' }
]
const syncRange = ref('default')
const customStart = ref('')
const customEnd = ref('')
const customError = ref('')

const carrier = computed(() => store.carrier)
const bound = computed(() => !!carrier.value)

const lastSyncedText = computed(() =>
  carrier.value?.lastSyncedAt ? new Date(carrier.value.lastSyncedAt).toLocaleString('zh-TW') : '尚未同步'
)

// lastSyncSummary 可能是字串（後端組好的）或物件（自己組一段常見欄位）
const lastSyncSummaryText = computed(() => {
  const s = carrier.value?.lastSyncSummary
  if (!s) return ''
  if (typeof s === 'string') return s
  if (typeof s === 'object') {
    const parts = []
    if (Number.isFinite(s.imported)) parts.push(`新增 ${s.imported} 張發票`)
    if (Number.isFinite(s.transactionsCreated)) parts.push(`建立 ${s.transactionsCreated} 筆支出`)
    if (Number.isFinite(s.skippedExisting)) parts.push(`略過已存在 ${s.skippedExisting} 張`)
    if (parts.length) return parts.join('、')
  }
  return ''
})

// 依選擇的範圍算出 startDate / endDate（預設省略，由後端用上個月 1 號到今天）
function syncBody() {
  const today = todayInTaipei()
  const month = today.slice(0, 7)
  if (syncRange.value === 'recent3') {
    return { startDate: `${addMonths(month, -2)}-01`, endDate: today }
  }
  if (syncRange.value === 'all') {
    // 本月奇數月可查近 9 個月（最早 8 個月前的 1 號）、偶數月近 8 個月（最早 7 個月前的 1 號）
    const back = Number(month.slice(5, 7)) % 2 === 1 ? 8 : 7
    return { startDate: `${addMonths(month, -back)}-01`, endDate: today }
  }
  if (syncRange.value === 'custom') {
    return { startDate: customStart.value, endDate: customEnd.value }
  }
  return {}
}

async function startSync() {
  customError.value = ''
  if (syncRange.value === 'custom') {
    if (!customStart.value || !customEnd.value) {
      customError.value = '請選擇起訖日期'
      return
    }
    if (customStart.value > customEnd.value) {
      customError.value = '開始日期不能晚於結束日期'
      return
    }
  }
  const res = await store.sync(syncBody())
  if (!res) errorArea.value = 'sync'
}

async function unbind() {
  if (!confirm('確定要解除綁定嗎？之後可以用同一支條碼重新綁定。')) return
  const ok = await store.unbind()
  if (!ok) errorArea.value = 'bind'
}

// ---- CSV 匯入 ----
async function onCsvChange(e) {
  const file = e.target.files?.[0]
  e.target.value = '' // 允許重選同一個檔
  if (!file) return
  const res = await store.importFile(file)
  if (!res) errorArea.value = 'csv'
}

// ---- 結果摘要 ----
const summaryRows = computed(() => {
  const s = store.lastResult?.summary
  if (!s) return []
  return [
    { label: '新增發票', value: s.imported },
    { label: '建立支出', value: s.transactionsCreated },
    { label: '略過已存在', value: s.skippedExisting },
    { label: '作廢發票', value: s.skippedVoid },
    { label: '補齊資料', value: s.enriched },
    { label: '明細查詢失敗', value: s.detailsFailed }
  ].filter((row) => Number.isFinite(row.value))
})

const resultRangeText = computed(() => {
  const range = store.lastResult?.summary?.range
  if (!range?.startDate) return ''
  return `${range.startDate} ~ ${range.endDate ?? ''}`
})

// 新增支出依分類的小計（從回傳的 transactions 算）
const resultByCategory = computed(() => {
  const map = new Map()
  for (const t of store.lastResult?.transactions ?? []) {
    if (t.type !== 'expense') continue
    map.set(t.category, (map.get(t.category) ?? 0) + (Number(t.amount) || 0))
  }
  return [...map.entries()]
    .sort((a, b) => b[1] - a[1])
    .map(([category, amount]) => ({ category, amount }))
})

onMounted(() => {
  window.addEventListener('online', updateOnline)
  window.addEventListener('offline', updateOnline)
  store.fetch().then((ok) => {
    if (!ok) errorArea.value = 'fetch'
  })
})

onBeforeUnmount(() => {
  window.removeEventListener('online', updateOnline)
  window.removeEventListener('offline', updateOnline)
})
</script>
<template>
  <div class="page-heading">
    <div>
      <div class="eyebrow purple">CARRIER IMPORT</div>
      <h1>載具匯入</h1>
      <p>把手機條碼（載具）的雲端發票匯入記帳：自動建立發票與支出，已存在的會自動略過。</p>
    </div>
  </div>

  <p v-if="!online" class="inline-notice warn carrier-offline">
    <WifiOff :size="15" /> 目前離線中，載具同步與 CSV 匯入需要網路連線，恢復連線後再試。
  </p>
  <p v-else-if="errorMessage && errorArea === 'fetch'" class="inline-notice error carrier-offline">
    {{ errorMessage }}
  </p>

  <div class="carrier-layout">
    <!-- 手機條碼同步 -->
    <section class="panel carrier-panel">
      <div class="panel-heading">
        <div>
          <h3>手機條碼同步</h3>
          <p>向財政部電子發票平台查詢你有手機條碼的發票</p>
        </div>
        <span v-if="bound" class="status-chip">已綁定</span>
      </div>

      <!-- 伺服器沒設定財政部 API：只留說明，不顯示綁定表單 -->
      <template v-if="store.apiAvailable === false">
        <p class="carrier-note">
          伺服器尚未設定財政部電子發票 API（需向財政部申請 AppID），目前請用下方的 CSV 匯入。
        </p>
      </template>

      <!-- 未綁定：綁定表單 -->
      <form v-else-if="!bound" class="form-stack" @submit.prevent="submitBind">
        <div class="form-field" :class="{ invalid: cardNoError }">
          <label for="carrier-card">手機條碼</label>
          <input
            id="carrier-card"
            :value="cardNo"
            placeholder="/ABC1234"
            autocomplete="off"
            @input="onCardNoInput"
          />
          <p v-if="cardNoError" class="field-error">{{ cardNoError }}</p>
        </div>
        <div class="form-field" :class="{ invalid: verifyCodeError }">
          <label for="carrier-verify">驗證碼</label>
          <input
            id="carrier-verify"
            v-model="verifyCode"
            type="password"
            autocomplete="off"
            placeholder="財政部平台的驗證碼"
          />
          <p v-if="verifyCodeError" class="field-error">{{ verifyCodeError }}</p>
        </div>
        <p v-if="errorMessage && errorArea === 'bind'" class="inline-notice error">{{ errorMessage }}</p>
        <p class="carrier-note">驗證碼會加密保存在伺服器，只用來向財政部查詢你的發票，可隨時解除綁定。</p>
        <button class="btn-primary" type="submit" :disabled="store.loading || !online">
          <Smartphone :size="15" /> {{ store.loading ? '處理中…' : '綁定' }}
        </button>
      </form>

      <!-- 已綁定：同步設定 -->
      <template v-else>
        <div class="carrier-bound">
          <div class="carrier-bound-row">
            <span>手機條碼</span>
            <b>{{ carrier.cardNo }}</b>
          </div>
          <div class="carrier-bound-row">
            <span>上次同步</span>
            <b>{{ lastSyncedText }}</b>
          </div>
          <p v-if="lastSyncSummaryText" class="carrier-last-summary">上次結果：{{ lastSyncSummaryText }}</p>
        </div>

        <p v-if="verifiedNotice" class="inline-notice info">已儲存，但財政部平台暫時無法驗證，同步時會再確認。</p>

        <div class="form-field">
          <label for="carrier-range">同步範圍</label>
          <select id="carrier-range" v-model="syncRange">
            <option v-for="opt in SYNC_RANGE_OPTIONS" :key="opt.key" :value="opt.key">{{ opt.label }}</option>
          </select>
        </div>
        <div v-if="syncRange === 'custom'" class="carrier-custom-range">
          <div class="form-field">
            <label for="carrier-start">開始日期</label>
            <input id="carrier-start" v-model="customStart" type="date" />
          </div>
          <div class="form-field">
            <label for="carrier-end">結束日期</label>
            <input id="carrier-end" v-model="customEnd" type="date" />
          </div>
        </div>
        <p v-if="customError" class="field-error">{{ customError }}</p>

        <p v-if="errorMessage && errorArea === 'sync'" class="inline-notice error">{{ errorMessage }}</p>

        <div class="carrier-actions">
          <button class="btn-primary" type="button" :disabled="store.loading || !online" @click="startSync">
            <RefreshCw :size="15" :class="{ spin: store.loading }" />
            {{ store.loading ? '同步中…可能需要幾十秒' : '立即同步' }}
          </button>
          <button
            class="btn-secondary carrier-unlink"
            type="button"
            :disabled="store.loading || !online"
            @click="unbind"
          >
            <Unlink :size="15" /> 解除綁定
          </button>
        </div>
        <p class="carrier-note">同步會向財政部平台逐張查詢發票明細，可能需要幾十秒，完成前請不要關閉頁面。</p>
      </template>
    </section>

    <!-- CSV 匯入 -->
    <section class="panel carrier-panel">
      <div class="panel-heading">
        <div>
          <h3>CSV 匯入</h3>
          <p>沒有綁定或想補舊資料時使用</p>
        </div>
      </div>
      <p class="carrier-note">
        登入財政部電子發票整合服務平台（einvoice.nat.gov.tw），在手機條碼的發票查詢頁匯出消費明細
        CSV；或使用平台每月寄到信箱的「消費發票彙整」CSV。兩種格式都支援，可重複匯入，已存在的發票會自動略過。
      </p>
      <label class="carrier-csv-drop" :class="{ busy: store.loading }">
        <input
          type="file"
          accept=".csv,.txt,text/csv"
          hidden
          :disabled="!online || store.loading"
          @change="onCsvChange"
        />
        <FileUp :size="30" stroke-width="1.3" />
        <b>{{ store.loading ? '匯入中…' : '選擇 CSV 檔案' }}</b>
        <span>選了就會開始上傳（檔案 2MB 以內）</span>
      </label>
      <p v-if="errorMessage && errorArea === 'csv'" class="inline-notice error">{{ errorMessage }}</p>
    </section>

    <!-- 結果 -->
    <section v-if="store.lastResult" class="panel carrier-result">
      <div class="panel-heading">
        <div>
          <h3>匯入結果</h3>
          <p v-if="resultRangeText">{{ resultRangeText }}</p>
        </div>
        <CircleCheckBig :size="19" class="carrier-result-icon" />
      </div>
      <div class="carrier-summary-grid">
        <div v-for="row in summaryRows" :key="row.label" class="carrier-summary-cell">
          <small>{{ row.label }}</small>
          <b>{{ row.value }}</b>
        </div>
      </div>
      <div v-if="resultByCategory.length" class="legend-list carrier-category-list">
        <div v-for="row in resultByCategory" :key="row.category" class="legend-row">
          <span class="legend-dot" :style="{ background: categoryColor(row.category) }"></span>
          <span>{{ row.category }}</span>
          <b>{{ money(row.amount) }}</b>
        </div>
      </div>
      <div class="carrier-result-actions">
        <RouterLink class="btn-secondary" to="/"><ArrowRight :size="15" /> 看花費分析</RouterLink>
        <RouterLink class="btn-secondary" to="/invoices"><ArrowRight :size="15" /> 看發票</RouterLink>
      </div>
    </section>
  </div>
</template>
