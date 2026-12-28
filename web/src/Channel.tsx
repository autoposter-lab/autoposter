import { useQuery } from '@tanstack/react-query'
import { Spinner } from '@telegram-apps/telegram-ui'
import { Radio } from 'lucide-react'
import { api } from './api'
import { Archive, type ArchiveState } from './Archive'

type ChannelState = ArchiveState & {
  name: string | null
  can_publish: boolean
  connected: boolean
}

export function Channel() {
  const { data: channel, error, refetch } = useQuery<ChannelState>({
    queryKey: ['channel'],
    refetchInterval: query => query.state.data?.importing ? 2000 : false,
    queryFn: async ({ client, queryKey }) => {
      const current = client.getQueryData<ChannelState>(queryKey)
      if (!current?.importing) return api<ChannelState>('/channel')
      return { ...current, ...await api<ArchiveState>('/archive') }
    },
  })
  if (error) return <p role="alert">{error.message}</p>
  if (!channel) return <Spinner size="m" />
  return <>
    <h1>Мой канал</h1>
    <section>
      <h2><Radio size={18} /> {channel.name ?? 'Канал не выбран'}</h2>
      {channel.connected ? <>
        {channel.can_publish ? <p>Публикация подключена</p> :
          <p>Публикация недоступна. Восстановите право публиковать сообщения для себя и бота.</p>}
        <p>{channel.can_publish && 'Новые посты и правки бот сохраняет автоматически. '}
          Для старых и пропущенных постов загрузите файл.</p>
      </> : <>
        <p>Публикация недоступна. Дайте боту и себе право публиковать сообщения.
          Нажмите «Подключить канал» в чате с ботом.</p>
        <p>Чтобы архив обновлялся автоматически, подключите канал в чате. Одной загрузки файла недостаточно.</p>
      </>}
      <p>Чтобы найти пост в архиве, задайте вопрос в чате с ботом.</p>
      <p>Сменить канал можно только через /reset. Команда удалит все ваши данные из Autoposter.</p>
    </section>
    <Archive state={channel} bound={Boolean(channel.name)} refresh={refetch} />
  </>
}
