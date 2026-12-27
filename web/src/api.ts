import type { JSONContent } from '@tiptap/core'

declare global {
  interface Window {
    Telegram?: {
      WebApp: {
        initData: string
        ready(): void
        expand(): void
        openTelegramLink(url: string): void
        close(): void
        enableClosingConfirmation?(): void
        disableClosingConfirmation?(): void
      }
    }
  }
}

export const loginHint = 'Откройте приложение заново через Telegram.'

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message)
  }
}

async function request(path: string, method = 'GET', body?: unknown) {
  const data = window.Telegram?.WebApp.initData
  if (!data) throw new ApiError(401, loginHint)
  try {
    const response = await fetch('/api' + path, {
      method,
      headers: { Authorization: 'tma ' + data, 'Content-Type': 'application/json' },
      body: body instanceof File ? body : JSON.stringify(body),
      redirect: 'error',
      cache: 'no-store',
      signal: AbortSignal.timeout(60000),
    })
    if (!response.ok) {
      const error = await response.json().catch(() => null)
      const reason = typeof error?.detail === 'string' ? error.detail : 'Ошибка сервера.'
      throw new ApiError(response.status, response.status === 401 ? loginHint : reason)
    }
    return response
  } catch (error) {
    if (error instanceof ApiError) throw error
    throw new ApiError(0, 'Нет ответа от сервера. Проверьте подключение и повторите попытку.')
  }
}

export async function api<T>(path: string, method = 'GET', body?: unknown): Promise<T> {
  const response = await request(path, method, body)
  return response.json().catch(() => { throw new ApiError(0, 'Нет ответа от сервера.') })
}

export async function image(id: number) {
  return (await request('/files/' + id)).blob()
}

export type Material = { id: number, name: string, image: boolean }

export type PostSummary = {
  id: number
  title: string
  topic: string
  scheduled_at: string | null
  timezone: string
  release_id: number | null
  dialog_url: string
  locked: boolean
  status: "draft" | "scheduled" | "published"
}

export type Post = PostSummary & {
  document: JSONContent
  version: number
  attachment_id: number | null
  files: Material[]
}

export function goToChat(url: string) {
  const app = window.Telegram?.WebApp
  if (app && url.startsWith('https://t.me/')) {
    app.openTelegramLink(url)
    app.close()
  }
}
