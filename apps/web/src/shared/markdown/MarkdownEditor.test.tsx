/** 목록이 떠 있을 때 한글 조합을 끝내는 Enter. */

import { fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { expect, it, vi } from 'vitest'

import { MarkdownEditor } from './MarkdownEditor'

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }))
vi.mock('./Wysiwyg', () => ({ Wysiwyg: () => null }))
vi.mock('./Markdown', () => ({ Markdown: () => null }))
vi.mock('@/features/issues/hooks', () => ({
  useUserSearch: (term: string) => ({
    data: term ? { items: [{ id: 'u1', display_name: '김철수' }] } : undefined,
  }),
}))

function Harness() {
  const [value, setValue] = useState('')
  return <MarkdownEditor label="body" value={value} onChange={setValue} />
}

it('조합 중의 Enter 는 고르지 않고, 조합이 끝난 뒤의 Enter 는 고른다', () => {
  render(<Harness />)
  fireEvent.click(screen.getByRole('tab', { name: 'common:editor.write' }))
  const box = screen.getByLabelText<HTMLTextAreaElement>('body')
  fireEvent.change(box, { target: { value: '@김', selectionStart: 2, selectionEnd: 2 } })
  expect(screen.getByRole('option', { name: /김철수/ })).toBeInTheDocument()

  fireEvent.keyDown(box, { key: 'Enter', isComposing: true })
  expect(box.value).toBe('@김')

  fireEvent.keyDown(box, { key: 'Enter' })
  expect(box.value).toContain('김철수')
})
