/**
 * 참·거짓 커스텀 필드의 접근성 이름.
 *
 * 설명이 이름에 섞이면 `getByLabel(/regression/i)` 이 못 찾는다 —
 * `e2e/customFields.spec.ts` 가 그 셀렉터로 이 칸을 켠다. 여기 이름은
 * 관리자가 적은 값이라 화면 문구를 고정해 두는 것으로는 막을 수 없다.
 */

import { fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { describe, expect, it } from 'vitest'

import type { FieldDefinition } from '@ieum/api-client'

import { CustomField } from './CustomField'
import type { FieldValue } from './customFields'

const definition = {
  id: 'f1',
  key: 'regression',
  name: 'Regression',
  kind: 'bool',
  is_required: false,
  description: 'Set when the bug is a regression.',
  config: {},
} as unknown as FieldDefinition

describe('CustomField / bool', () => {
  it('설명은 이름이 아니라 설명으로 붙는다', () => {
    render(
      <CustomField definition={definition} value={true} onChange={() => {}} projectId={null} />,
    )

    const box = screen.getByRole('checkbox', { name: 'Regression' })
    expect(box).toHaveAccessibleName('Regression')
    expect(box).toHaveAccessibleDescription('Set when the bug is a regression.')
    // Playwright 의 getByLabel(/regression/i) 과 같은 자리를 짚는다.
    expect(screen.getByLabelText(/regression/i)).toBe(box)
  })
})

describe('CustomField / 글자를 치는 동안', () => {
  function Typing({ kind, onValue }: { kind: string; onValue: (value: FieldValue) => void }) {
    const [value, setValue] = useState<FieldValue>(null)
    return (
      <CustomField
        definition={{ ...definition, kind, name: 'Box' }}
        value={value}
        onChange={(next) => { setValue(next); onValue(next) }}
        projectId={null}
      />
    )
  }

  /** 칸에 **지금 있는 글자** 뒤에 한 글자씩 잇는다. 사람이 치는 것과 같다. */
  function type(text: string) {
    const box = screen.getByLabelText<HTMLInputElement>('Box')
    for (const letter of text) fireEvent.change(box, { target: { value: box.value + letter } })
    return box
  }

  it('낱말 사이에 띄어쓰기를 칠 수 있다', () => {
    let latest: FieldValue = null
    render(<Typing kind="text" onValue={(value) => { latest = value }} />)
    type('login page')
    expect(latest).toBe('login page')
  })

  it('소수점 아래 0 을 지나서도 칠 수 있다', () => {
    let latest: FieldValue = null
    render(<Typing kind="number" onValue={(value) => { latest = value }} />)
    const box = type('1')
    fireEvent.change(box, { target: { value: '1.0' } })
    // 여기서 `1` 로 되돌아가면 다음 글자가 `15` 를 만든다.
    expect(box.value).toBe('1.0')
    type('5')
    expect(latest).toBe(1.05)
  })
})
