import { useState, type ComponentProps } from 'react'

import { Field } from './primitives'

/**
 * 숫자 입력 파싱. 빈 칸은 '비움'이다.
 *
 * `0` 을 null 로 접으면 안 된다 — 0 은 값이다. 그래서 빈 문자열만 null 로
 * 본다. `<input type="number">` 는 파싱 불가한 입력도 빈 문자열로 준다.
 */
export function parseNumber(raw: string): number | null {
  const trimmed = raw.trim()
  if (trimmed === '') return null
  const parsed = Number(trimmed)
  return Number.isFinite(parsed) ? parsed : null
}

/**
 * 숫자를 받는 칸. 밖으로는 숫자를 주고, 안에서는 **친 글자를 그대로** 든다.
 *
 * 글자마다 숫자로 바꿨다가 되돌려 그리면 `1.0` 이 `1` 이 되어, `1.05` 를 친
 * 사람에게 `15` 가 남는다.
 *
 * `step="any"` 는 기본값이 `1` 이라서다. 그대로 두면 폼을 낼 때 브라우저가
 * 소수를 "올바르지 않은 값" 이라며 막는다. 서버는 소수를 받는다.
 */
export function NumberField({
  value,
  onChange,
  ...rest
}: Omit<ComponentProps<typeof Field>, 'type' | 'value' | 'onChange' | 'ref'> & {
  value: number | null
  onChange: (value: number | null) => void
}) {
  const [typed, setTyped] = useState('')
  // 밖에서 값을 바꿨으면(저장·되돌리기) 친 글자는 낡은 것이다.
  const shown = parseNumber(typed) === value ? typed : value === null ? '' : String(value)

  return (
    <Field
      step="any"
      {...rest}
      type="number"
      value={shown}
      onChange={(event) => {
        setTyped(event.target.value)
        onChange(parseNumber(event.target.value))
      }}
    />
  )
}
