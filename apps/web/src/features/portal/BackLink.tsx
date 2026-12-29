import { Glyph } from '@/shared/ui/Journey'

/** 포털의 돌아가기. 고객은 브라우저의 뒤로 가기를 못 찾는 경우가 많다. */
export function BackLink({ label, onClick }: { label: string; onClick: () => void }) {
  return (
    <button
      type="button"
      className="inline-flex min-h-10 items-center gap-1.5 text-sm font-medium text-muted hover:text-accent"
      onClick={onClick}
    >
      <Glyph name="back" className="size-4" />
      {label}
    </button>
  )
}
