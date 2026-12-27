import type { JSONContent } from '@tiptap/core'
import { hashKey } from '@tanstack/react-query'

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

// Идентификатор приходит только после проверки данных запуска Telegram на сервере.
export let editorAccount: string | null = null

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
    if (method === 'GET' && path.startsWith('/posts')) {
      editorAccount = response.headers.get('X-Editor-Account')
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

export function sameContent(post: Post, document: JSONContent, attachment: number | null) {
  // JSONB может менять порядок ключей объекта. Порядок абзацев и иллюстраций важен.
  return hashKey([post.document, post.attachment_id]) === hashKey([document, attachment])
}

export async function saveEdit(post: Post, document: JSONContent, attachment_id: number | null) {
  const path = '/posts/' + post.id
  try {
    return await api<Post>(path, 'PUT', { version: post.version, document, attachment_id })
  } catch (error) {
    if (!(error instanceof ApiError) || error.status !== 409) throw error
    // Первый PUT мог пройти, хотя редактор не получил ответ.
    const current = await api<Post>(path)
    if (current.version > post.version && sameContent(current, document, attachment_id)) return current
    throw error
  }
}

export function goToChat(url: string) {
  const app = window.Telegram?.WebApp
  if (app && url.startsWith('https://t.me/')) {
    app.openTelegramLink(url)
    app.close()
  }
}
