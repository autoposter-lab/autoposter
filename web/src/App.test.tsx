// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { App } from './App'
import { loginHint } from './api'

const server = vi.fn()

beforeEach(() => {
  vi.stubGlobal('Telegram', { WebApp: { initData: 'test-auth', onEvent: vi.fn(), offEvent: vi.fn() } })
  vi.stubGlobal('fetch', server.mockReset())
  history.replaceState(null, '', '/')
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it('без Telegram не загружает посты', () => {
  vi.stubGlobal('Telegram', undefined)
  render(<App />)
  expect(screen.getByText(loginHint)).toBeTruthy()
  expect(server).not.toHaveBeenCalled()
})

it('открывает черновики из меню с данными запуска', async () => {
  server.mockResolvedValue(Response.json([{ id: 8, title: 'Как устроены индексы' }]))
  render(<App />)
  await screen.findByText('Как устроены индексы')
  expect(server).toHaveBeenCalledWith('/api/posts?status=draft', expect.objectContaining({
    headers: expect.objectContaining({ Authorization: 'tma test-auth' }),
  }))
})

it('из карточки запрашивает только этот пост и обрабатывает отказ во входе', async () => {
  history.replaceState(null, '', '/?post=8')
  server.mockResolvedValue(Response.json({}, { status: 401 }))
  render(<App />)
  await screen.findByText(loginHint)
  expect(server.mock.calls.map(([url]) => url)).toEqual(['/api/posts/8'])
})
