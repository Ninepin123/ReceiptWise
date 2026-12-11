// AI 自動分類建議：把表單整理成 POST /api/categorize 的請求項目並取得建議。
// buildCategorizeEntry 是純函式（可獨立單元測試）；
// suggestCategory 需要後端，任何失敗都安靜回 null，不丟錯給呼叫端。

import { api } from '../api/client.js'

// 品名最多送這麼多項（後端單次最多 200 筆請求，這裡一張發票的上限）
const MAX_ITEMS = 30

/**
 * 從掃描／補登表單建立自動分類的請求項目（純函式）：
 * seller 去空白；items 取品名（去空白後非空者），最多 30 項。
 * seller 和品名都空時回 null（沒有可分類的資訊，不必打 API）。
 */
export function buildCategorizeEntry(form) {
  const seller = String(form?.seller ?? '').trim()
  const items = Array.isArray(form?.items)
    ? form.items
        .map((item) => String(item?.name ?? '').trim())
        .filter(Boolean)
        .slice(0, MAX_ITEMS)
    : []
  if (!seller && items.length === 0) return null
  return { seller, items }
}

/**
 * 呼叫 POST /api/categorize 取得單一項目的建議分類。
 * 成功回 { category, confidence, method }；entry 無效、網路或伺服器錯誤、
 * 回應格式不對，一律回 null（建議只是加分功能，不能影響主流程）。
 */
export async function suggestCategory(entry) {
  if (!entry || typeof entry !== 'object') return null
  try {
    const res = await api.post('/categorize', { entries: [entry] })
    const result = Array.isArray(res?.results) ? res.results[0] : null
    if (!result || typeof result.category !== 'string' || !result.category) return null
    return {
      category: result.category,
      confidence: Number(result.confidence) || 0,
      method: result.method || 'model'
    }
  } catch {
    return null
  }
}
