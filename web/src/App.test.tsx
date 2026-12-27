// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { App } from './App'
import { loginHint } from './api'

const server = vi.fn()

beforeEach(() => {
  vi.stubGlobal('Telegram', { WebApp: { initData: 'test-auth', openTelegramLink: vi.fn(), close: vi.fn(), onEvent: vi.fn(), offEvent: vi.fn() } })
  vi.stubGlobal('fetch', server.mockReset())
  history.replaceState(null, '', '/')
})

afterEach(() => {
  cleanup()
  localStorage.clear()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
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

async function typeText(text: string) {
  const box = await screen.findByRole('textbox')
  box.textContent = text
  fireEvent.input(box)
  const save = screen.getByText('Сохранить').closest('button')!
  await waitFor(() => expect(save.disabled).toBe(false))
  return save
}

const example = {
  id: 8, files: [], dialog_url: 'https://t.me/demo_bot/9', version: 3, title: 'Индексы', topic: 'Заметки', status: 'draft', attachment_id: null,
  document: { type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'Введение' }] }] },
}

it('сохраняет тот же идентификатор при повторной попытке после потери ответа', async () => {
  server.mockResolvedValueOnce(Response.json([])).mockRejectedValueOnce(new TypeError())
    .mockResolvedValueOnce(Response.json(example))
  render(<App />)
  await screen.findByText('Черновиков пока нет')
  fireEvent.click(screen.getByText('Создать пост'))
  const save = await typeText('Введение')
  fireEvent.click(save)
  await screen.findByText(/Сохранение не подтверждено/)
  expect(server).toHaveBeenCalledTimes(2)
  fireEvent.click(save)
  await screen.findByText('Пост сохранён')
  expect(screen.getByText(/тему «Заметки»/)).toBeTruthy()
  fireEvent.click(screen.getByText('Открыть диалог'))
  expect(window.Telegram?.WebApp.openTelegramLink).toHaveBeenCalledWith(example.dialog_url)
  expect(server.mock.calls[1][1].body).toEqual(server.mock.calls[2][1].body)
  expect(JSON.parse(server.mock.calls[2][1].body)).toMatchObject({
    request_id: expect.any(String), document: example.document,
  })
})

it('оставляет ручные правки при конфликте версий и предупреждает при выходе', async () => {
  history.replaceState(null, '', '/?post=8')
  server.mockResolvedValueOnce(Response.json(example))
    .mockResolvedValueOnce(Response.json({ detail: 'Пост изменился.' }, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ ...example, version: 4 }))
  vi.stubGlobal('confirm', vi.fn(() => false))
  render(<App />)
  await screen.findByText('Введение')
  fireEvent.click(await typeText('Мой вывод'))
  await screen.findByText(/Скопируйте/)
  expect(JSON.parse(server.mock.calls[1][1].body).version).toBe(3)
  fireEvent.click(screen.getByText('Мои посты'))
  expect(window.confirm).toHaveBeenCalledOnce()
  expect(screen.getByRole('textbox').textContent).toBe('Мой вывод')
})

it('после потери ответа PUT сверяет версию, текст и вложения с сервером', async () => {
  history.replaceState(null, '', '/?post=8')
  const document = { content: [{ content: [{ text: 'Правка', type: 'text' }], type: 'paragraph' }], type: 'doc' }
  server.mockResolvedValueOnce(Response.json(example))
    .mockRejectedValueOnce(new TypeError())
    .mockResolvedValueOnce(Response.json({}, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ ...example, document, version: 4 }))
  render(<App />)
  const save = await typeText('Правка')
  fireEvent.click(save)
  await screen.findByText(/Сохранение не подтверждено/)
  fireEvent.click(save)
  await screen.findByText('Пост сохранён')
  expect(server.mock.calls.map(([, options]) => options.method)).toEqual(['GET', 'PUT', 'PUT', 'GET'])
  expect(save.disabled).toBe(true)
})

it('не считает пост сохранённым, если при том же тексте у него другой документ', async () => {
  history.replaceState(null, '', '/?post=8')
  const files = [{ id: 33, image: false, name: 'Отчёт.pdf' }]
  server.mockResolvedValueOnce(Response.json({ ...example, files }))
    .mockResolvedValueOnce(Response.json({}, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ ...example, version: 4, files }))
  render(<App />)
  fireEvent.click(await screen.findByText('Прикрепить документ'))
  fireEvent.click(screen.getByText('Отчёт.pdf'))
  fireEvent.click(screen.getByText('Сохранить'))
  await screen.findByText(/Скопируйте/)
  expect(screen.getByText('Отчёт.pdf')).toBeTruthy()
  expect(screen.queryByText('Пост сохранён')).toBeNull()
})

const account = { headers: { 'X-Editor-Account': '42:100' } }

it('при 401 по просьбе автора сохраняет копию и восстанавливает вложение после входа', async () => {
  history.replaceState(null, '', '/?post=8')
  const files = [{ id: 33, image: false, name: 'Отчёт.pdf' }]
  const post = { ...example, files }
  server.mockResolvedValueOnce(Response.json(post, account))
    .mockResolvedValueOnce(Response.json({}, { status: 401 }))
    .mockResolvedValueOnce(Response.json(post, { headers: { 'X-Editor-Account': '42:200' } }))
    .mockResolvedValueOnce(Response.json({ ...post, version: 4 }, account))
    .mockResolvedValueOnce(Response.json(post, account))
    .mockResolvedValueOnce(Response.json({ ...post, version: 4, attachment_id: 33 }))
  render(<App />)
  await typeText('Новый вывод')
  fireEvent.click(screen.getByText('Прикрепить документ'))
  fireEvent.click(screen.getByText('Отчёт.pdf'))
  fireEvent.click(screen.getByText('Сохранить'))
  await screen.findByText(loginHint)
  expect(localStorage.length).toBe(0)
  fireEvent.click(screen.getByText('Сохранить копию на устройстве'))
  await screen.findByText(/Копия сохранена/)
  cleanup()
  render(<App />)
  await screen.findByText('Введение')
  expect(screen.queryByText('Восстановить правки')).toBeNull()
  cleanup()
  render(<App />)
  expect((await screen.findByLabelText('Текст старой копии') as HTMLTextAreaElement).value).toBe('Новый вывод')
  expect(screen.queryByText('Восстановить правки')).toBeNull()
  cleanup()
  render(<App />)
  fireEvent.click(await screen.findByText('Восстановить правки'))
  expect(screen.getByRole('textbox').textContent).toBe('Новый вывод')
  expect(screen.getByText('Отчёт.pdf')).toBeTruthy()
  fireEvent.click(screen.getByText('Сохранить'))
  await screen.findByText('Пост сохранён')
  expect(localStorage.length).toBe(0)
  expect(JSON.parse(server.mock.calls[5][1].body)).toMatchObject({ version: 3, attachment_id: 33 })
})

it('сохраняет идентификатор нового поста при восстановлении после 401', async () => {
  server.mockResolvedValueOnce(Response.json([], account))
    .mockResolvedValueOnce(Response.json({}, { status: 401 }))
    .mockResolvedValueOnce(Response.json([], account))
    .mockResolvedValueOnce(Response.json(example))
  render(<App />)
  await screen.findByText('Черновиков пока нет')
  fireEvent.click(screen.getByText('Создать пост'))
  fireEvent.click(await typeText('Введение'))
  fireEvent.click(await screen.findByText('Сохранить копию на устройстве'))
  cleanup()
  render(<App />)
  await screen.findByText('Черновиков пока нет')
  fireEvent.click(screen.getByText('Создать пост'))
  fireEvent.click(await screen.findByText('Восстановить правки'))
  fireEvent.click(screen.getByText('Сохранить'))
  await screen.findByText('Пост сохранён')
  expect(server.mock.calls[3][1].body).toEqual(server.mock.calls[1][1].body)
  expect(localStorage.length).toBe(0)
})

it('открывает предпросмотр сохранённого черновика без карточки Telegram', async () => {
  history.replaceState(null, '', '/?post=8')
  server.mockResolvedValueOnce(Response.json(example))
    .mockResolvedValueOnce(Response.json({ dialog_url: example.dialog_url }))
  render(<App />)
  fireEvent.click(await screen.findByText('Предпросмотр в чате'))
  await waitFor(() => expect(window.Telegram?.WebApp.openTelegramLink).toHaveBeenCalledWith(example.dialog_url))
  expect(server.mock.calls[1][0]).toBe('/api/posts/8/preview?version=3')
})

it('не создаёт тему повторно без нажатия после ошибки Telegram', async () => {
  const detail = 'Не удалось создать тему для поста. Текст остался в редакторе'
  server.mockResolvedValueOnce(Response.json([])).mockResolvedValueOnce(Response.json({ detail }, { status: 502 }))
  render(<App />)
  await screen.findByText('Черновиков пока нет')
  fireEvent.click(screen.getByText('Создать пост'))
  fireEvent.click(await typeText('Мой черновик'))
  await screen.findByText(detail)
  expect(screen.getByRole('textbox').textContent).toBe('Мой черновик')
  expect(server).toHaveBeenCalledTimes(2)
})

it.each([
  [null, false, 'Канал не выбран'],
  ['Базы данных', true, 'Публикация подключена'],
])('показывает состояние канала %s', async (name, connected, expected) => {
  server.mockResolvedValueOnce(Response.json([]))
    .mockResolvedValueOnce(Response.json({ name, connected, can_publish: connected }))
  render(<App />)
  fireEvent.click(screen.getByText('Мой канал'))
  await screen.findByText(expected)
  expect(screen.getByText(connected ? /правки бот сохраняет/ : /Одной загрузки файла недостаточно/)).toBeTruthy()
})

it('даёт отменить публикацию по номеру выпуска', async () => {
  const scheduled = { ...example, scheduled_at: '2027-01-03T18:00', timezone: 'UTC', release_id: 12 }
  server.mockResolvedValueOnce(Response.json([]))
    .mockResolvedValueOnce(Response.json([scheduled])).mockResolvedValueOnce(Response.json({}))
    .mockResolvedValueOnce(Response.json([]))
  vi.stubGlobal('confirm', vi.fn(() => true))
  render(<App />)
  await screen.findByText('Черновиков пока нет')
  fireEvent.click(screen.getByText('Запланированные'))
  await screen.findByText(/18:00/)
  fireEvent.click(screen.getByText('Отменить публикацию'))
  await screen.findByText('Нет запланированных публикаций')
  expect(server.mock.calls[2][0]).toBe('/api/releases/12/cancel')
})

it('для повторной публикации запрашивает предпросмотр в чате', async () => {
  server.mockResolvedValueOnce(Response.json([])).mockResolvedValueOnce(Response.json([example]))
    .mockResolvedValueOnce(Response.json({ dialog_url: example.dialog_url }))
  render(<App />)
  fireEvent.click(screen.getByText('Опубликованные'))
  fireEvent.click(await screen.findByText('Опубликовать снова'))
  await waitFor(() => expect(window.Telegram?.WebApp.openTelegramLink).toHaveBeenCalledWith(example.dialog_url))
  expect(server.mock.calls[2][0]).toBe('/api/posts/8/preview')
})

it('в календаре использует время бота, учитывает полночь и отклонение после /cancel', async () => {
  history.replaceState(null, '', '/?calendar=abc')
  server.mockResolvedValueOnce(Response.json({
    now: '2026-12-31T23:30', timezone: 'Europe/Moscow', selected: '2026-12-31T23:45',
    title: 'Индексы', channel: 'Базы данных',
  })).mockResolvedValueOnce(Response.json({ detail: 'Выбор времени отменён.' }, { status: 409 }))
  render(<App />)
  await screen.findByText(/Далее · 31 декабря в 23:45/)
  expect((screen.getByLabelText('2026-12-30') as HTMLButtonElement).disabled).toBe(true)
  expect((screen.getByLabelText('Минуты') as HTMLSelectElement).options[30].disabled).toBe(true)
  fireEvent.click(screen.getByLabelText('Следующий месяц'))
  fireEvent.click(screen.getByLabelText('2027-01-03'))
  fireEvent.change(screen.getByLabelText('Часы'), { target: { value: '01' } })
  fireEvent.change(screen.getByLabelText('Минуты'), { target: { value: '11' } })
  expect(screen.getByText(/3 января в 01:11/)).toBeTruthy()
  fireEvent.click(screen.getByText('Сегодня'))
  expect(screen.getByText(/31 декабря в 23:31/)).toBeTruthy()
  fireEvent.click(screen.getByText('Завтра'))
  expect(screen.getByText(/1 января в 23:31/)).toBeTruthy()
  fireEvent.click(screen.getByText('Через час'))
  fireEvent.click(screen.getByText(/1 января в 00:30/))
  await screen.findByText('Выбор времени отменён.')
  expect(JSON.parse(server.mock.calls[1][1].body)).toEqual({ time: '2027-01-01T00:30' })
  expect(window.Telegram?.WebApp.close).not.toHaveBeenCalled()
  fireEvent.click(screen.getByText('Назад'))
  expect(window.Telegram?.WebApp.close).toHaveBeenCalledOnce()
  expect(server).toHaveBeenCalledTimes(2)
})

it('показывает название канала и позволяет отменить импорт, при ошибке открывает инструкцию', async () => {
  server.mockResolvedValueOnce(Response.json([])).mockResolvedValueOnce(Response.json({ name: null }))
    .mockResolvedValueOnce(Response.json({ name: 'Мои публикации' }))
    .mockResolvedValueOnce(Response.json({ detail: 'В этом файле история всего аккаунта.' }, { status: 422 }))
  render(<App />)
  fireEvent.click(screen.getByText('Мой канал'))
  const file = new File(['{}'], 'result.json')
  const pick = async () => fireEvent.change(await screen.findByLabelText('Выберите result.json'), { target: { files: [file] } })
  await pick()
  await screen.findByText('Канал «Мои публикации»')
  expect(screen.getByText(/канал закрепится/)).toBeTruthy()
  fireEvent.click(screen.getByText('Отмена'))
  expect(server).toHaveBeenCalledTimes(3)
  await pick()
  await screen.findByText('В этом файле история всего аккаунта.')
  expect(screen.getByText('Где взять result.json?').closest('details')?.open).toBe(true)
  expect(server.mock.calls[2][1].body).toBe(file)
})

it('показывает итог импорта и удаляет архив после подтверждения', async () => {
  const channel = { name: 'Базы данных', count: 0, saved: null }
  server.mockResolvedValueOnce(Response.json([])).mockResolvedValueOnce(Response.json(channel))
    .mockResolvedValueOnce(Response.json(channel)).mockResolvedValueOnce(Response.json({}))
    .mockResolvedValueOnce(Response.json({ ...channel, count: 20, saved: 20, skipped: 3 }))
    .mockResolvedValueOnce(Response.json({})).mockResolvedValueOnce(Response.json(channel))
  vi.stubGlobal('confirm', vi.fn(() => true))
  render(<App />)
  fireEvent.click(screen.getByText('Мой канал'))
  const file = new File(['{}'], 'result.json')
  fireEvent.change(await screen.findByLabelText('Выберите result.json'), { target: { files: [file] } })
  fireEvent.click(await screen.findByText('Обновить архив'))
  await screen.findByText(/Сохранено постов · 20/)
  expect(server.mock.calls[3][1].body).toBe(file)
  fireEvent.click(screen.getByText('Удалить архив'))
  await screen.findByText('Постов в архиве · 0')
  expect(server.mock.calls[5][1].method).toBe('DELETE')
})

it('вставляет график по ID, перемещает его и убирает из поста', async () => {
  history.replaceState(null, '', '/?post=8')
  const files = [{ id: 17, name: 'График', image: true }]
  server.mockResolvedValueOnce(Response.json({ ...example, files }))
    .mockImplementation(() => Promise.resolve(new Response('test')))
  vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock')
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
  render(<App />)
  fireEvent.click(await screen.findByText('Вставить изображение'))
  fireEvent.click(await screen.findByText('График'))
  const image = await screen.findByAltText('Иллюстрация')
  const editor = screen.getByRole('textbox')
  expect(editor.firstElementChild?.textContent).toBe('Введение')
  fireEvent.click(image)
  fireEvent.click(await screen.findByText('Выше'))
  await waitFor(() => expect(editor.lastElementChild?.textContent).toBe('Введение'))
  if (!screen.queryByText('Ниже')) fireEvent.click(await screen.findByAltText('Иллюстрация'))
  fireEvent.click(await screen.findByText('Ниже'))
  await waitFor(() => expect(editor.firstElementChild?.textContent).toBe('Введение'))
  if (!screen.queryByText('Убрать')) fireEvent.click(await screen.findByAltText('Иллюстрация'))
  fireEvent.click(await screen.findByText('Убрать'))
  await waitFor(() => expect(editor.childElementCount).toBe(1))
  expect(server.mock.calls[1][0]).toBe('/api/files/17')
})

it('восстанавливает из JSON два графика между абзацами, без адресов файлов в тексте', async () => {
  history.replaceState(null, '', '/?post=8')
  const paragraph = example.document.content[0]
  const image = (attachmentId: number) => ({ type: 'attachmentImage', attrs: { attachmentId } })
  const document = { type: 'doc', content: [paragraph, image(2), paragraph, image(9)] }
  server.mockResolvedValueOnce(Response.json({ ...example, document }))
    .mockImplementation(() => Promise.resolve(new Response('test')))
  vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock')
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
  render(<App />)
  await waitFor(() => expect(screen.getAllByAltText('Иллюстрация')).toHaveLength(2))
  expect(server.mock.calls.slice(1).map(call => call[0]).sort()).toEqual(['/api/files/2', '/api/files/9'])
  expect([...screen.getByRole('textbox').children].map(el => Boolean(el.querySelector('img'))))
    .toEqual([false, true, false, true])
})

it('заменяет один документ другим и отправляет только выбранный идентификатор', async () => {
  history.replaceState(null, '', '/?post=8')
  const files = [{ id: 33, image: false, name: 'Отчёт.pdf' }, { id: 64, image: false, name: 'Итоги.pdf' }]
  server.mockResolvedValueOnce(Response.json({ ...example, files }))
    .mockResolvedValueOnce(Response.json({ ...example, files, attachment_id: 64 }))
  render(<App />)
  fireEvent.click(await screen.findByText('Прикрепить документ'))
  fireEvent.click(screen.getByText('Отчёт.pdf'))
  fireEvent.click(screen.getByText('Заменить документ'))
  fireEvent.click(screen.getByText('Итоги.pdf'))
  fireEvent.click(screen.getByText('Сохранить'))
  await screen.findByText('Пост сохранён')
  expect(screen.getByText(/тему «Заметки»/)).toBeTruthy()
  expect(JSON.parse(server.mock.calls[1][1].body)).toEqual({ version: 3, document: example.document, attachment_id: 64 })
  fireEvent.click(screen.getByText('Убрать документ'))
  expect(screen.queryByText('Итоги.pdf')).toBeNull()
})
