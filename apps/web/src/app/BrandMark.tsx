/** 옅은 바탕에 강조색 그림. 꽉 찬 색 상자는 옆 칸에서 제일 시끄러운 것이 된다. */
export function BrandMark({ className = '' }: { className?: string }) {
  return (
    <span
      aria-hidden="true"
      className={`grid size-9 shrink-0 place-items-center rounded-xl bg-accent-soft text-accent ${className}`}
    >
      <svg viewBox="0 0 32 32" className="size-6" fill="none">
        <path d="M13 11h-2.5a5 5 0 0 0 0 10H14a5 5 0 0 0 5-5m0 5h2.5a5 5 0 0 0 0-10H18a5 5 0 0 0-5 5" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" />
      </svg>
    </span>
  )
}
