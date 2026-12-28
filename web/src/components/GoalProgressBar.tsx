interface GoalProgressBarProps {
  progressPct: number
  ready: boolean
  reached?: boolean
  showMilestones?: boolean
  className?: string
}

const MILESTONES = [25, 50, 75] as const

export function GoalProgressBar({
  progressPct,
  ready,
  reached = false,
  showMilestones = false,
  className = '',
}: GoalProgressBarProps) {
  const clamped = Math.min(100, Math.max(0, Number.isFinite(progressPct) ? progressPct : 0))
  const displayWidth = ready ? clamped : 0
  const isReached = reached || clamped >= 100

  return (
    <div className={`space-y-1.5 ${className}`}>
      <div
        className={`otl-goal-track ${isReached ? 'is-reached' : ''}`}
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(clamped * 10) / 10}
      >
        {showMilestones &&
          MILESTONES.map(mark => (
            <span
              key={mark}
              aria-hidden="true"
              className={`otl-goal-tick ${clamped >= mark ? 'is-passed' : ''}`}
              style={{ left: `${mark}%` }}
            />
          ))}

        <div
          className={`otl-bar-fill otl-goal-fill ${isReached ? 'is-reached' : ''}`}
          style={{ width: `${displayWidth}%` }}
        >
          {displayWidth > 2 && <span aria-hidden="true" className="otl-goal-shimmer" />}
          {displayWidth > 1 && displayWidth < 100 && (
            <span aria-hidden="true" className="otl-goal-tip" />
          )}
        </div>
      </div>

      {showMilestones && (
        <div
          aria-hidden="true"
          className="flex items-center justify-between text-[10.5px] font-mono text-[var(--fg-3)] select-none"
        >
          <span>0%</span>
          <span className={clamped >= 25 ? 'text-[var(--fg-2)]' : ''}>25%</span>
          <span className={clamped >= 50 ? 'text-[var(--fg-2)]' : ''}>50%</span>
          <span className={clamped >= 75 ? 'text-[var(--fg-2)]' : ''}>75%</span>
          <span className={isReached ? 'font-semibold text-[var(--ok)]' : ''}>100%</span>
        </div>
      )}
    </div>
  )
}
