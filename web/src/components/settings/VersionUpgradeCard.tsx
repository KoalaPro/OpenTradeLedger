import { useEffect, useState } from 'react'
import { AlertTriangle, ArrowUpCircle, Check, ChevronDown, Copy, ExternalLink, RefreshCw } from 'lucide-react'
import { useI18n } from '../../i18n'
import { api } from '../../lib/api'
import type { UserSettings, VersionCheckPayload } from '../../lib/types'
import { AnimatedCollapse } from '../AnimatedCollapse'

interface VersionUpgradeCardProps {
  settings: UserSettings
  versionStatus?: VersionCheckPayload | null
  compact?: boolean
  onCheckVersion?: (force?: boolean) => Promise<VersionCheckPayload | null>
  onUpdateSettings: (patch: Record<string, unknown>) => Promise<void | boolean>
  flashOk: (msg: string, ms?: number) => void
  setErrorMsg: (msg: string) => void
}

export function VersionUpgradeCard({
  settings,
  versionStatus,
  compact = false,
  onCheckVersion,
  onUpdateSettings,
  flashOk,
  setErrorMsg,
}: VersionUpgradeCardProps) {
  const { locale } = useI18n()
  const isZh = locale === 'zh-CN'

  const [checkingVersion, setCheckingVersion] = useState(false)
  const [manualCheckError, setManualCheckError] = useState('')
  const [upgradingStep, setUpgradingStep] = useState<
    '' | 'downloading' | 'restarting' | 'timeout' | 'done'
  >('')
  const [pendingTargetVer, setPendingTargetVer] = useState('')
  const [retryingHealth, setRetryingHealth] = useState(false)
  const [manualGuideOpen, setManualGuideOpen] = useState(false)
  const [copiedKey, setCopiedKey] = useState<string>('')

  useEffect(() => {
    if (versionStatus && !versionStatus.error) {
      setManualCheckError('')
    }
  }, [versionStatus])

  const finishUpgradeReload = (ver: string) => {
    setUpgradingStep('done')
    flashOk(
      isZh
        ? `已成功升级至 v${ver}，正在自动加载新版界面…`
        : `Upgraded to v${ver} · reloading…`,
      3000,
    )
    window.setTimeout(() => {
      if (typeof window !== 'undefined' && typeof window.location?.reload === 'function') {
        window.location.reload()
      }
    }, 600)
  }

  const handleRetryHealthAfterTimeout = async () => {
    if (retryingHealth) return
    setRetryingHealth(true)
    setErrorMsg('')
    try {
      const targetVer = pendingTargetVer || versionStatus?.latest_version || ''
      const h = await api.getHealth()
      if (h?.status === 'ok' && (!targetVer || h.version === targetVer)) {
        finishUpgradeReload(h.version)
        return
      }
      setErrorMsg(
        isZh
          ? '服务仍在重启或尚未切换至目标版本，请稍后再试或手动刷新页面'
          : 'Service is still restarting or not on target version yet. Please retry shortly.',
      )
    } catch {
      setErrorMsg(
        isZh
          ? '暂未连上重启中的服务，容器可能仍在启动中，请稍后重试'
          : 'Could not reach server yet. Container may still be restarting.',
      )
    } finally {
      setRetryingHealth(false)
    }
  }

  const handleSelfUpgrade = async () => {
    if (upgradingStep && upgradingStep !== 'timeout') return
    setUpgradingStep('downloading')
    setErrorMsg('')
    try {
      const res = await api.triggerSelfUpdate()
      const targetVer = res.updated_to || versionStatus?.latest_version || ''
      setPendingTargetVer(targetVer)
      setUpgradingStep('restarting')
      const deadline = Date.now() + 25000
      while (Date.now() < deadline) {
        try {
          const h = await api.getHealth()
          if (h?.status === 'ok' && (!targetVer || h.version === targetVer)) {
            finishUpgradeReload(h.version)
            return
          }
        } catch {
          // Server is restarting; keep polling cleanly
        }
        await new Promise(resolve => window.setTimeout(resolve, 900))
      }
      setUpgradingStep('timeout')
    } catch (err) {
      setUpgradingStep('')
      setErrorMsg(err instanceof Error ? err.message : isZh ? '在线升级失败' : 'Self-update failed')
    }
  }

  const copyTextSafe = async (key: string, text: string) => {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text)
      } else {
        const ta = document.createElement('textarea')
        ta.value = text
        ta.style.position = 'fixed'
        ta.style.opacity = '0'
        document.body.appendChild(ta)
        ta.select()
        document.execCommand('copy')
        document.body.removeChild(ta)
      }
      setCopiedKey(key)
      window.setTimeout(() => setCopiedKey(prev => (prev === key ? '' : prev)), 1800)
    } catch {
      // Ignore clipboard permission errors silently
    }
  }

  return (
    <div data-testid="version-update-card" className={compact ? 'space-y-3' : 'py-6 space-y-3'}>
      <div className="flex items-baseline justify-between gap-2">
        <div className="flex items-baseline gap-2 min-w-0">
          <h3 className={compact ? 'text-[13px] font-semibold text-[var(--fg)] m-0 truncate' : 't-h2 truncate'}>
            {compact ? (isZh ? '当前版本' : 'Current Version') : isZh ? '版本与更新' : 'Version & Updates'}
          </h3>
          <span className="font-mono text-[12px] text-[var(--fg-2)]">
            {versionStatus?.current_version ? `v${versionStatus.current_version}` : '—'}
          </span>
        </div>

        {manualCheckError || versionStatus?.error ? (
          <span
            data-testid="version-status-badge"
            className="text-[12px] font-semibold text-[var(--err)] shrink-0"
          >
            {isZh ? '检测失败' : 'Check Error'}
          </span>
        ) : versionStatus?.update_available ? (
          <span
            data-testid="version-status-badge"
            className="text-[12px] font-semibold text-[var(--warn)] shrink-0"
          >
            {isZh
              ? `新版本 v${versionStatus.latest_version}`
              : `New v${versionStatus.latest_version}`}
          </span>
        ) : versionStatus?.checked_sec ? (
          <span
            data-testid="version-status-badge"
            className="text-[12px] font-medium text-[var(--ok)] shrink-0"
          >
            {isZh ? '已是最新' : 'Up to Date'}
          </span>
        ) : (
          <span
            data-testid="version-status-badge"
            className="text-[12px] text-[var(--fg-3)] shrink-0"
          >
            {settings.update_check_enabled === false
              ? isZh
                ? '自动检测关闭'
                : 'Auto-Check Off'
              : isZh
                ? '待检测'
                : 'Pending'}
          </span>
        )}
      </div>

      {(manualCheckError || versionStatus?.error) && (
        <div
          data-testid="version-error-box"
          className="pl-3 border-l-2 border-[var(--err)] text-[13px] text-[var(--err)]"
        >
          {manualCheckError ||
            (isZh ? versionStatus?.error_zh || versionStatus?.error : versionStatus?.error)}
          {versionStatus?.stale && !manualCheckError
            ? isZh
              ? '（缓存结果可能已过期，请稍后重试检测）'
              : ' (Cached version info is stale; please retry)'
            : ''}
        </div>
      )}

      {versionStatus?.update_available && (
        <div
          data-testid="version-release-box"
          className="py-3 border-y border-[var(--border)] space-y-2.5"
        >
          <div className="flex items-center justify-between gap-2 text-[13px]">
            <span className="font-semibold text-[var(--fg)] truncate">
              {versionStatus.release_name || `v${versionStatus.latest_version}`}
            </span>
            <a
              href={versionStatus.release_url}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 font-medium text-[var(--accent)] hover:underline shrink-0"
            >
              <span>{isZh ? '更新日志' : 'Release Notes'}</span>
              <ExternalLink size={12} />
            </a>
          </div>
          {versionStatus.release_notes && (
            <pre className="m-0 max-h-32 overflow-y-auto whitespace-pre-wrap font-sans text-[13px] leading-relaxed text-[var(--fg-2)]">
              {versionStatus.release_notes}
            </pre>
          )}

          <div className="space-y-2">
            {upgradingStep === 'timeout' ? (
              <div
                role="alert"
                data-testid="upgrade-timeout-box"
                className="otl-status-warn rounded-md p-3 space-y-2.5 text-[12.5px]"
              >
                <div className="flex items-start gap-2 font-medium">
                  <AlertTriangle size={14} className="shrink-0 mt-0.5" />
                  <span>
                    {isZh
                      ? `等待新版本 v${pendingTargetVer || versionStatus.latest_version} 就绪已超过 25 秒，容器可能仍在后台重启中（尚未确认升级完成）。`
                      : `Health check timed out after 25s while waiting for v${pendingTargetVer || versionStatus.latest_version}. The container may still be restarting.`}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    data-testid="upgrade-retry-health-btn"
                    disabled={retryingHealth}
                    onClick={() => void handleRetryHealthAfterTimeout()}
                    className="otl-btn otl-btn-primary h-8"
                  >
                    <RefreshCw size={12} className={retryingHealth ? 'animate-spin' : ''} />
                    <span>{isZh ? '重试连接' : 'Retry Connection'}</span>
                  </button>
                  <button
                    type="button"
                    data-testid="upgrade-manual-reload-btn"
                    onClick={() => {
                      if (typeof window !== 'undefined' && typeof window.location?.reload === 'function') {
                        window.location.reload()
                      }
                    }}
                    className="otl-btn h-8"
                  >
                    <span>{isZh ? '刷新页面' : 'Reload Page'}</span>
                  </button>
                </div>
              </div>
            ) : (
              <button
                type="button"
                data-testid="one-click-upgrade-btn"
                disabled={Boolean(upgradingStep)}
                onClick={() => void handleSelfUpgrade()}
                className="otl-btn otl-btn-primary w-full h-9 text-[13px]"
                style={
                  upgradingStep === 'done'
                    ? { background: 'var(--ok)', color: '#ffffff' }
                    : undefined
                }
              >
                {upgradingStep === 'done' ? (
                  <>
                    <Check size={14} />
                    <span>
                      {isZh
                        ? `已完成升级至 v${versionStatus.latest_version} · 正在刷新…`
                        : `Upgraded to v${versionStatus.latest_version} · Reloading…`}
                    </span>
                  </>
                ) : upgradingStep ? (
                  <>
                    <RefreshCw size={13} className="animate-spin" />
                    <span>
                      {upgradingStep === 'downloading'
                        ? isZh
                          ? `正在下载并 SHA-256 校验 v${versionStatus.latest_version} 更新包…`
                          : `Downloading & verifying v${versionStatus.latest_version}…`
                        : isZh
                          ? '校验通过 · 正在平滑热重启服务（约 2 秒）…'
                          : 'Verified · Restarting service (~2s)…'}
                    </span>
                  </>
                ) : (
                  <>
                    <ArrowUpCircle size={14} />
                    <span>
                      {isZh
                        ? `一键在线升级至 v${versionStatus.latest_version}（免终端 · 自动保留全部数据）`
                        : `One-Click Upgrade to v${versionStatus.latest_version} (Preserves All Data)`}
                    </span>
                  </>
                )}
              </button>
            )}
            {upgradingStep && upgradingStep !== 'done' && upgradingStep !== 'timeout' && (
              <div className="h-1 w-full rounded-full bg-[var(--track)] overflow-hidden">
                <div className="otl-ceremony-indeterminate" />
              </div>
            )}
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-2 text-[12px]">
        <div className="flex items-center gap-2">
          <button
            type="button"
            role="switch"
            aria-label={isZh ? '自动检查新版本' : 'Auto-check new versions'}
            aria-checked={settings.update_check_enabled !== false}
            data-testid="auto-update-check-switch"
            onClick={() =>
              void onUpdateSettings({
                update_check_enabled: settings.update_check_enabled === false,
              })
            }
            className="otl-switch"
          >
            <span className="otl-switch-knob" />
          </button>
          <span className="text-[var(--fg-2)]">{isZh ? '自动检查更新' : 'Auto-check updates'}</span>
          {versionStatus?.checked_at && (
            <span className="text-[12px] text-[var(--fg-3)] hidden sm:inline">
              · {versionStatus.checked_at}
            </span>
          )}
        </div>

        <button
          type="button"
          data-testid="check-version-btn"
          disabled={checkingVersion || !onCheckVersion}
          onClick={async () => {
            if (!onCheckVersion) return
            setCheckingVersion(true)
            setErrorMsg('')
            try {
              const res = await onCheckVersion(true)
              if (!res) {
                const failMsg = isZh
                  ? '检查更新失败，请检查网络连接或代理配置后重试'
                  : 'Failed to check for updates. Check network or proxy settings.'
                setManualCheckError(failMsg)
                setErrorMsg(failMsg)
              } else if (res.error) {
                setManualCheckError('')
                setErrorMsg(isZh ? res.error_zh || res.error : res.error)
              } else if (res.update_available) {
                setManualCheckError('')
                flashOk(
                  isZh
                    ? `检测到新版本 v${res.latest_version}`
                    : `New version v${res.latest_version} available`,
                  3000,
                )
              } else {
                setManualCheckError('')
                flashOk(
                  isZh
                    ? `当前 v${res.current_version} 已是最新版本`
                    : `v${res.current_version} is up to date`,
                  2500,
                )
              }
            } finally {
              setCheckingVersion(false)
            }
          }}
          className="otl-btn"
        >
          <RefreshCw size={12} className={checkingVersion ? 'animate-spin' : ''} />
          <span>
            {checkingVersion
              ? isZh
                ? '检查中…'
                : 'Checking…'
              : isZh
                ? '检查更新'
                : 'Check Now'}
          </span>
        </button>
      </div>

      <p className="m-0 text-[12px] text-[var(--fg-3)]">
        {isZh
          ? '开启后将在打开页面、切回标签页及常驻每 6 小时自动检测新版本，仅在左侧边栏提示。'
          : 'When enabled, checks automatically on load, tab return, and every 6 hours, showing a sidebar badge.'}
      </p>

      {/* Optional Collapsible NAS GUI / CLI Manual Upgrade Reference */}
      <div>
        <button
          type="button"
          data-no-press="true"
          data-testid="manual-upgrade-guide-toggle"
          onClick={() => setManualGuideOpen(v => !v)}
          className="inline-flex items-center gap-1 text-[12px] text-[var(--fg-3)] hover:text-[var(--fg)] hover:underline bg-transparent border-0 p-0 cursor-pointer text-left"
        >
          <span>
            {isZh
              ? '查看各品牌 NAS 图形界面重拉镜像 / 命令行更新说明'
              : 'NAS Docker GUI & CLI update instructions'}
          </span>
          <ChevronDown
            size={13}
            className={`shrink-0 transition-transform duration-150 ${manualGuideOpen ? 'rotate-180' : ''}`}
          />
        </button>

        <AnimatedCollapse open={manualGuideOpen} innerClassName="pt-2.5">
          <div className="pt-2.5 border-t border-[var(--border)] space-y-2 text-[12px] text-[var(--fg-2)]">
            <p className="m-0 leading-relaxed">
              {isZh
                ? '日常小版本直接点上方「一键在线升级」即可。若需更新底层基础镜像：打开 NAS 的 Docker 应用进入 Compose 项目点击「重新构建 / 更新」（保持 ./data 挂载目录不变，数据零丢失）。'
                : 'For routine updates, use One-Click Upgrade above. To refresh the base Docker image via NAS GUI: open Docker -> Compose -> Rebuild/Update while keeping ./data mounted.'}
            </p>
            <div className="flex items-center gap-2 rounded-md border border-[var(--border)] bg-[var(--surface-2)] px-3 py-1.5">
              <code className="flex-1 font-mono text-[12px] text-[var(--fg)] truncate select-all">
                docker compose pull &amp;&amp; docker compose up -d
              </code>
              <button
                type="button"
                data-testid="copy-nas-upgrade-cmd"
                onClick={() =>
                  void copyTextSafe('nas_pull', 'docker compose pull && docker compose up -d')
                }
                title={isZh ? '复制命令' : 'Copy command'}
                aria-label={isZh ? '复制命令' : 'Copy command'}
                className="otl-btn h-7 px-2 shrink-0"
              >
                {copiedKey === 'nas_pull' ? (
                  <>
                    <Check size={12} style={{ color: 'var(--ok)' }} />
                    <span style={{ color: 'var(--ok)' }}>{isZh ? '已复制' : 'Copied'}</span>
                  </>
                ) : (
                  <>
                    <Copy size={12} />
                    <span>{isZh ? '复制' : 'Copy'}</span>
                  </>
                )}
              </button>
            </div>
          </div>
        </AnimatedCollapse>
      </div>
    </div>
  )
}
