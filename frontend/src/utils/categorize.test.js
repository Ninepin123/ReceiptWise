// categorize 測試：buildCategorizeEntry 純函式與 suggestCategory（mock api）。
import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../api/client', async () => {
  const actual = await vi.importActual('../api/client')
  return {
    ...actual,
    api: {
      post: vi.fn(),
      get: vi.fn(),
      put: vi.fn(),
      del: vi.fn(),
      upload: vi.fn()
    }
  }
})

import { api } from '../api/client'
import { buildCategorizeEntry, suggestCategory } from './categorize.js'

beforeEach(() => {
  vi.resetAllMocks()
})

describe('buildCategorizeEntry', () => {
  it('seller 去空白、items 取品名', () => {
    expect(
      buildCategorizeEntry({
        seller: '  全家便利商店 ',
        items: [
          { name: '鮮奶茶大杯', qty: 1, price: 45 },
          { name: '御飯糰', qty: 2, price: 35 }
        ]
      })
    ).toEqual({ seller: '全家便利商店', items: ['鮮奶茶大杯', '御飯糰'] })
  })

  it('品名只留非空白字串（空白品名略過）', () => {
    expect(buildCategorizeEntry({ seller: '', items: [{ name: '  ' }, { name: '咖啡' }, { qty: 1 }] })).toEqual({
      seller: '',
      items: ['咖啡']
    })
  })

  it('品名最多 30 項', () => {
    const items = Array.from({ length: 35 }, (_, i) => ({ name: `品項${i}` }))
    const entry = buildCategorizeEntry({ seller: '商店', items })
    expect(entry.items).toHaveLength(30)
    expect(entry.items[0]).toBe('品項0')
    expect(entry.items[29]).toBe('品項29')
  })

  it('seller 和品名都空時回 null（沒有可分類的資訊）', () => {
    expect(buildCategorizeEntry({ seller: '   ', items: [] })).toBeNull()
    expect(buildCategorizeEntry({})).toBeNull()
    expect(buildCategorizeEntry(null)).toBeNull()
  })

  it('只有 seller 也可以（一維條碼補登，還沒填品名）', () => {
    expect(buildCategorizeEntry({ seller: '好食光便當', items: [] })).toEqual({
      seller: '好食光便當',
      items: []
    })
  })
})

describe('suggestCategory', () => {
  it('成功時回 { category, confidence, method }', async () => {
    api.post.mockResolvedValue({ results: [{ category: '餐飲', confidence: 0.85, method: 'history' }] })
    await expect(suggestCategory({ seller: '全家便利商店', items: ['御飯糰'] })).resolves.toEqual({
      category: '餐飲',
      confidence: 0.85,
      method: 'history'
    })
    expect(api.post).toHaveBeenCalledWith('/categorize', {
      entries: [{ seller: '全家便利商店', items: ['御飯糰'] }]
    })
  })

  it('entry 是 null 時直接回 null、不打 API', async () => {
    await expect(suggestCategory(null)).resolves.toBeNull()
    expect(api.post).not.toHaveBeenCalled()
  })

  it('網路／伺服器錯誤回 null，不丟例外', async () => {
    api.post.mockRejectedValue(new Error('boom'))
    await expect(suggestCategory({ seller: '商店', items: [] })).resolves.toBeNull()
  })

  it('回應格式不對（沒有 results 或 category）回 null', async () => {
    api.post.mockResolvedValue({ error: 'validation_error' })
    await expect(suggestCategory({ seller: '商店', items: [] })).resolves.toBeNull()
    api.post.mockResolvedValue({ results: [{ confidence: 0.5, method: 'keyword' }] })
    await expect(suggestCategory({ seller: '商店', items: [] })).resolves.toBeNull()
    api.post.mockResolvedValue({ results: [] })
    await expect(suggestCategory({ seller: '商店', items: [] })).resolves.toBeNull()
  })
})
