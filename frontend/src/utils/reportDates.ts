export function localDate(date: Date) {
  return [date.getFullYear(), String(date.getMonth() + 1).padStart(2, '0'), String(date.getDate()).padStart(2, '0')].join('-')
}

export function defaultReviewDate() {
  const now = new Date()
  if (now.getDay() === 1) now.setDate(now.getDate() - 1)
  return localDate(now)
}

export function reviewWeekDates() {
  const monday = new Date(defaultReviewDate() + 'T12:00:00')
  monday.setDate(monday.getDate() - (monday.getDay() + 6) % 7)
  const sunday = new Date(monday)
  sunday.setDate(monday.getDate() + 6)
  return { date_from: localDate(monday), date_to: localDate(sunday) }
}
