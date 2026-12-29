/**
 * 사람이 **한 글자씩 치는 동안** 칸이 글자를 지키는가.
 *
 * `fill()` 은 값을 한 번에 넣으므로 이 고장을 하나도 못 본다. 날짜 칸은 연도를
 * 치는 중간값(0002년)을 저장했다가 결국 비웠고, 목록 필터는 주소를 한 바퀴
 * 돌아온 값이 한글 조합을 끊었다. 둘 다 진짜 브라우저의 입력에서만 보인다.
 */

import { createIssue, createProject, expect, projectKey, signIn, test } from './fixtures'

test('기한을 키보드로 치면 그 날짜 하나만 저장된다', async ({ page, consoleErrors }) => {
  const key = projectKey()
  await signIn(page)
  await createProject(page, key)
  const issue = await createIssue(page, key, 'typed due date')
  await page.goto(`/issues/${issue}`)

  const saved: unknown[] = []
  page.on('request', (request) => {
    if (request.method() === 'PATCH') saved.push(request.postDataJSON())
  })

  // 영어 화면의 칸은 월·일·연도 순이다. 첫 토막을 눌러 거기서부터 친다.
  const due = page.getByLabel(/^due$/i)
  await due.click({ position: { x: 12, y: 10 } })
  await page.keyboard.type('12312026', { delay: 50 })
  await expect(due).toHaveValue('2026-12-31')
  expect(saved).toEqual([])

  await page.keyboard.press('Enter')
  await expect.poll(() => saved).toEqual([{ changes: { due_date: '2026-12-31' } }])
  await page.reload()
  await expect(due).toHaveValue('2026-12-31')

  expect(consoleErrors).toEqual([])
})

test('목록 필터에 한글과 띄어쓰기를 칠 수 있다', async ({ page, consoleErrors }) => {
  await signIn(page)
  await page.goto('/issues')
  const box = page.getByRole('textbox', { name: /^text$/i })
  await box.click()

  // 조합 중인 글자는 자판 이벤트로 흉내 낼 수 없다. 브라우저에 직접 넣는다.
  const input = await page.context().newCDPSession(page)
  const compose = async (steps: string[]) => {
    for (const text of steps) {
      await input.send('Input.imeSetComposition', {
        text,
        selectionStart: text.length,
        selectionEnd: text.length,
      })
      // 한 박자 쉰다. 주소를 한 바퀴 돌아온 값이 조합을 끊는 틈이 여기다.
      await page.waitForTimeout(80)
    }
    await input.send('Input.insertText', { text: steps.at(-1) ?? '' })
  }
  await compose(['ㅂ', '버'])
  await compose(['ㄱ', '그'])
  await page.keyboard.type(' login page', { delay: 30 })

  await expect(box).toHaveValue('버그 login page')
  await expect
    .poll(() => new URL(page.url()).searchParams.get('text'))
    .toBe('버그 login page')

  expect(consoleErrors).toEqual([])
})
