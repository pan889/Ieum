import type { QueryClient } from '@tanstack/react-query'

/**
 * 이슈 하나가 바뀌면 낡는 화면들.
 *
 * 같은 이슈를 목록·상세·보드·스프린트·달력이 각자의 키로 들고 있다. 바꾼 화면이
 * 자기 키만 새로 받으면 다른 화면은 30초 동안(`staleTime`) 옛 모습이고, 거기서
 * 이어 고치면 옛 `version` 이라 아무도 안 고쳤는데 409 가 난다.
 *
 * 떠 있는 것만 바로 다시 받고 나머지는 다음에 열 때 받으므로 넓게 잡아도 싸다.
 */
const VIEWS = [
  ['issues'],
  ['boards'],
  ['sprints'],
  ['calendar'],
  ['gantt'],
  ['home'],
  ['queues'],
  // SLA 시계는 상태가 바뀌면 멈추거나 끝난다.
  ['desk', 'ticket'],
  // 문서·코멘트 안의 이슈 목록과 차트.
  ['markdown'],
]

/** 떠 있는 화면이 새로 다 받으면 끝난다. */
export async function invalidateIssueViews(queryClient: QueryClient): Promise<void> {
  await Promise.all(
    VIEWS.map((queryKey) => queryClient.invalidateQueries({ queryKey })),
  )
}
