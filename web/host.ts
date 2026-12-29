/** 宿主在 window.Foxran 上给扩展用的东西。 */
type FoxranHost = {
  registerPlugin(plugin: unknown): void
  api: {
    get<T = any>(url: string, config?: unknown): Promise<{ data: T; status: number; headers: Record<string, string> }>
    post<T = any>(url: string, body?: unknown): Promise<{ data: T }>
    patch<T = any>(url: string, body?: unknown): Promise<{ data: T }>
    delete<T = any>(url: string): Promise<{ data: T }>
  }
  ui: { toast?: { success(message: string): void } }
}

export const host = (window as any).Foxran as FoxranHost

export function failureReason(err: any, fallback: string): string {
  const detail = err?.response?.data?.detail
  return typeof detail === 'string' ? detail : fallback
}

/** 用 http://局域网IP 打开网页时浏览器不给 navigator.clipboard，退回隐藏文本框。 */
export async function copyText(text: string): Promise<boolean> {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      // 没给权限时继续走旧办法
    }
  }
  const area = document.createElement('textarea')
  area.value = text
  area.style.position = 'fixed'
  area.style.opacity = '0'
  document.body.appendChild(area)
  area.select()
  try {
    return document.execCommand('copy')
  } catch {
    return false
  } finally {
    area.remove()
  }
}

export const { useRouter } = (window as any).VueRouter as { useRouter(): { push(path: string): Promise<unknown> } }
