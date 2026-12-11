// 載具 store：手機條碼綁定狀態、雲端發票同步與 CSV 匯入。
// 錯誤一律存進 error（{ message, fields }），不往外丟例外，頁面直接顯示 message；
// fields 是後端 validation_error 的欄位錯誤（cardNo / verifyCode / file）。
import { defineStore } from 'pinia'
import { ref } from 'vue'
import { api, NetworkError } from '../api/client'
import { useLedgerStore } from './ledger'

// CSV 上傳上限（後端也是 2MB，先擋可以少跑一趟來回）
const MAX_CSV_BYTES = 2 * 1024 * 1024

export const useCarrierStore = defineStore('carrier', () => {
  const carrier = ref(null) // { cardNo, createdAt, updatedAt, lastSyncedAt, lastSyncSummary } | null
  const apiAvailable = ref(true) // false = 伺服器沒設財政部 API，只能 CSV 匯入
  const loading = ref(false)
  const lastResult = ref(null) // ImportResult = { summary, invoices, transactions }
  const error = ref(null) // { message, fields } | null

  function fail(err) {
    error.value =
      err instanceof NetworkError
        ? { message: '目前連不到伺服器', fields: null }
        : { message: err?.message || '發生錯誤，請稍後再試', fields: err?.fields || null }
  }

  async function fetch() {
    loading.value = true
    error.value = null
    try {
      const res = await api.get('/carrier')
      carrier.value = res?.carrier ?? null
      apiAvailable.value = res?.apiAvailable !== false
      return true
    } catch (err) {
      fail(err)
      return false
    } finally {
      loading.value = false
    }
  }

  // 綁定手機條碼；成功回 { verified: true|false|null }，失敗回 null（error 已設好）
  async function bind(cardNo, verifyCode) {
    loading.value = true
    error.value = null
    try {
      const res = await api.put('/carrier', { cardNo, verifyCode })
      carrier.value = res?.carrier ?? carrier.value
      return { verified: res?.verified ?? null }
    } catch (err) {
      fail(err)
      return null
    } finally {
      loading.value = false
    }
  }

  async function unbind() {
    loading.value = true
    error.value = null
    try {
      await api.del('/carrier')
      carrier.value = null
      return true
    } catch (err) {
      fail(err)
      return null
    } finally {
      loading.value = false
    }
  }

  // 同步成功後順便更新綁定資訊（lastSyncedAt / lastSyncSummary）；
  // 只是顯示用的補充資料，失敗也不影響同步結果
  async function refreshCarrierQuietly() {
    try {
      const res = await api.get('/carrier')
      if (res?.carrier) carrier.value = res.carrier
    } catch {
      // 安靜略過
    }
  }

  // 同步／匯入成功後重抓帳本，讓收支、發票與儀表板立刻更新
  async function sync({ startDate, endDate } = {}) {
    loading.value = true
    error.value = null
    try {
      const body = {}
      if (startDate) body.startDate = startDate
      if (endDate) body.endDate = endDate
      const res = await api.post('/carrier/sync', body)
      lastResult.value = res ?? null
      await Promise.allSettled([useLedgerStore().refresh(), refreshCarrierQuietly()])
      return res ?? null
    } catch (err) {
      fail(err)
      return null
    } finally {
      loading.value = false
    }
  }

  async function importFile(file) {
    if (!file) return null
    if (file.size > MAX_CSV_BYTES) {
      error.value = { message: '檔案超過 2MB，請重新匯出，或縮小查詢的日期範圍', fields: null }
      return null
    }
    loading.value = true
    error.value = null
    try {
      const formData = new FormData()
      formData.append('file', file, file.name || 'carrier.csv')
      const res = await api.upload('/carrier/import', formData)
      lastResult.value = res ?? null
      await useLedgerStore().refresh()
      return res ?? null
    } catch (err) {
      fail(err)
      return null
    } finally {
      loading.value = false
    }
  }

  return {
    carrier,
    apiAvailable,
    loading,
    lastResult,
    error,
    fetch,
    bind,
    unbind,
    sync,
    importFile
  }
})
