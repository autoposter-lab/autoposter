import { useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Button, Spinner } from '@telegram-apps/telegram-ui'
import { ArrowLeft, ChevronLeft, ChevronRight } from 'lucide-react'
import { api, goToChat } from './api'

type CalendarInfo = { channel: string, title: string, timezone: string, now: string, selected: string | null }

// Дата и время уже в часовом поясе бота. Поля UTC исключают повторный сдвиг на телефоне.
function dateTime(iso: string, minutes = 0) {
  return new Date(Date.parse(iso + 'Z') + minutes * 60000).toISOString().slice(0, 16)
}

function format(iso: string, options: Intl.DateTimeFormatOptions) {
  return new Date(iso + 'Z').toLocaleString('ru', { ...options, timeZone: 'UTC' })
}

function values(count: number) {
  return Array.from({ length: count }, (_, n) => n.toString().padStart(2, '0'))
}

export function Calendar({ token }: { token: string }) {
  const path = '/calendar/' + encodeURIComponent(token)
  const { data, error } = useQuery({
    queryKey: ['calendar', token], queryFn: () => api<CalendarInfo>(path), refetchInterval: 30000,
  })
  const next = useMutation({
    mutationFn: (time: string) => api<{dialog_url: string}>(path, 'POST', { time }),
    onSuccess: result => goToChat(result.dialog_url),
  })
  const [chosen, setChosen] = useState('')
  const [view, setView] = useState('')
  const back = <button onClick={() => window.Telegram?.WebApp.close()}><ArrowLeft />Назад</button>
  if (error) return <>{back}<p role="alert">{error.message}</p></>
  if (!data) return <Spinner size="m" />
  const { now, selected } = data
  const earliest = dateTime(now, 1)
  const time = chosen || (selected && selected > now ? selected : dateTime(now, 60))
  const day = time.slice(0, 10)
  const hours = time.slice(11, 13)
  const month = view || day.slice(0, 7)
  const first = new Date(month + '-01T00:00Z')
  const offset = (first.getUTCDay() + 6) % 7
  const last = new Date(Date.UTC(first.getUTCFullYear(), first.getUTCMonth() + 1, 0))

  function changeMonth(delta: number) {
    first.setUTCMonth(first.getUTCMonth() + delta)
    setView(first.toISOString().slice(0, 7))
  }
  function choose(value: string) {
    setView('')
    setChosen(value < earliest ? earliest : value)
  }
  function chooseDay(date: string) {
    choose(date.slice(0, 10) + time.slice(10))
  }

  return <>
    {back}
    <h1>Дата и время</h1>
    <h2>{data.channel}</h2>
    <p>{data.title}</p>
    <section>
      <header>
        <button aria-label="Предыдущий месяц" disabled={month <= earliest.slice(0, 7)} onClick={() => changeMonth(-1)}><ChevronLeft /></button>
        <h2>{format(first.toISOString().slice(0, 16), { month: 'long', year: 'numeric' })}</h2>
        <button aria-label="Следующий месяц" onClick={() => changeMonth(1)}><ChevronRight /></button>
      </header>
      <div className="calendar">
        {'Пн Вт Ср Чт Пт Сб Вс'.split(' ').map(label => <span key={label}>{label}</span>)}
        {Array.from({ length: last.getUTCDate() }, (_, i) => {
          const date = month + '-' + String(i + 1).padStart(2, '0')
          return <button key={date} style={i ? undefined : { gridColumn: offset + 1 }}
            aria-label={date} aria-pressed={day === date} disabled={date < earliest.slice(0, 10)}
            onClick={() => chooseDay(date)}>{i + 1}</button>
        })}
      </div>
      <div className="quick">
        <button disabled={now.slice(0, 10) !== earliest.slice(0, 10)} onClick={() => chooseDay(now)}>Сегодня</button>
        <button onClick={() => chooseDay(dateTime(now, 1440))}>Завтра</button>
        <button onClick={() => choose(dateTime(now, 60))}>Через час</button>
      </div>
      <div className="time">
        <select aria-label="Часы" value={hours} onChange={event => choose(day + 'T' + event.target.value + time.slice(13))}>
          {values(24).map(h => <option key={h} disabled={day + 'T' + h + ':59' <= now}>{h}</option>)}
        </select>
        :
        <select aria-label="Минуты" value={time.slice(14)} onChange={event => choose(time.slice(0, 14) + event.target.value)}>
          {values(60).map(m => <option key={m} disabled={time.slice(0, 14) + m <= now}>{m}</option>)}
        </select>
        {data.timezone}
      </div>
    </section>
    <p>Подтвердите время в чате с ботом.</p>
    {next.error && <p role="alert">{next.error.message}</p>}
    <Button stretched disabled={time <= now || next.isPending} onClick={() => next.mutate(time)}>
      Далее · {format(time, { day: 'numeric', month: 'long' })} в {time.slice(11)}
    </Button>
  </>
}
