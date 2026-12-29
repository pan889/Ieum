import { useId, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'

/** 이보다 앞이면 연도를 치다 만 것이다(`2026` 의 첫 글자는 0002년이다). */
const EARLIEST = '1900-01-01'

/**
 * 고르면 곧바로 저장되는 날짜 칸.
 *
 * **치는 중에는 저장하지 않는다.** `type="date"` 는 세 토막이 다 차는 순간부터
 * 글자마다 `change` 를 낸다. 연도 첫 글자에서 0002년이 저장되고, 되돌아온 값이
 * 치던 칸을 다시 그려 결국 날짜가 지워졌다. 키로 친 것은 칸을 떠나거나 Enter 를
 * 누를 때 저장한다. 달력에서 고른 것은 한 번에 끝난 값이라 바로 저장한다.
 */
export function DateField({
  label,
  value,
  onCommit,
}: {
  label: string
  value: string | null
  onCommit: (next: string | null) => void
}) {
  const { t } = useTranslation(['common'])
  const id = useId()
  const typing = useRef(false)
  const [draft, setDraft] = useState<string | null>(null)
  const [unfinished, setUnfinished] = useState(false)
  const stored = value ?? ''

  const commit = (input: HTMLInputElement) => {
    typing.current = false
    // 몇 토막만 찬 칸도 값은 빈 문자열이다. "지워라" 로 읽으면 안 된다.
    if (input.validity.badInput || input.validity.rangeUnderflow) {
      setUnfinished(true)
      return
    }
    setUnfinished(false)
    setDraft(null)
    if (input.value !== stored) onCommit(input.value || null)
  }

  return (
    <>
      <input
        type="date"
        aria-label={label}
        aria-invalid={unfinished ? true : undefined}
        aria-describedby={unfinished ? `${id}-error` : undefined}
        min={EARLIEST}
        className="w-full rounded-md border border-border bg-surface px-2 py-1 text-xs text-fg"
        value={draft ?? stored}
        onKeyDown={(event) => {
          if (event.key === 'Enter') commit(event.currentTarget)
          else if (event.key !== 'Tab') typing.current = true
        }}
        onChange={(event) => {
          setDraft(event.target.value)
          if (!typing.current) commit(event.target)
        }}
        onBlur={(event) => {
          if (typing.current) commit(event.target)
        }}
      />
      {unfinished ? (
        <p id={`${id}-error`} role="alert" className="mt-1 text-xs text-danger">
          {t('common:date.unfinished')}
        </p>
      ) : null}
    </>
  )
}
