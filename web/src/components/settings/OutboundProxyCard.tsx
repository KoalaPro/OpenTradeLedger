import { useEffect, useState } from 'react'
import { useI18n } from '../../i18n'
import type { UserSettings } from '../../lib/types'

interface OutboundProxyCardProps {
  settings: UserSettings
  onUpdateSettings: (patch: Record<string, unknown>) => Promise<void | boolean>
  flashOk: (msg: string, ms?: number) => void
  setErrorMsg: (msg: string) => void
  embedded?: boolean
}

export function OutboundProxyCard({
  settings,
  onUpdateSettings,
  flashOk,
  setErrorMsg,
  embedded = false,
}: OutboundProxyCardProps) {
  const { locale, t } = useI18n()
  const isZh = locale === 'zh-CN'
  const [outboundProxyUrl, setOutboundProxyUrl] = useState(settings.outbound_proxy_url || '')

  useEffect(() => {
    setOutboundProxyUrl(settings.outbound_proxy_url || '')
  }, [settings.outbound_proxy_url])

  return (
    <div
      data-testid="outbound-proxy-card"
      className={embedded ? 'pt-4 border-t border-[var(--border)] space-y-2' : 'space-y-2.5'}
    >
      <div>
        <div className="text-[13px] font-semibold text-[var(--fg)]">
          {isZh ? '网络代理配置（国内 NAS 连币安可选）' : 'Outbound Network Proxy (Optional)'}
        </div>
        <p className="m-0 text-[12px] text-[var(--fg-3)] mt-0.5">
          {isZh
            ? '若 NAS 直连币安超时，可填局域网代理地址（Docker 容器内请填宿主机局域网 IP，勿填 127.0.0.1），留空使用系统网络设置'
            : 'Optional HTTP/HTTPS/SOCKS5 proxy. In Docker on NAS, use LAN IP rather than 127.0.0.1.'}
        </p>
      </div>
      {settings.outbound_proxy_warning && (
        <p role="status" className="text-[12px] text-[var(--fg-2)]">
          {isZh
            ? `启动时已清除旧代理并恢复系统网络设置。${settings.outbound_proxy_warning.message_zh}`
            : `The saved proxy was cleared at startup. System network settings are in use. ${settings.outbound_proxy_warning.message}`}
        </p>
      )}
      <div className="flex items-center gap-2">
        <input
          type="text"
          data-testid="outbound-proxy-input"
          value={outboundProxyUrl}
          onChange={e => setOutboundProxyUrl(e.target.value)}
          placeholder={
            isZh
              ? '例如 http://192.168.x.x:7890（可留空）'
              : 'e.g. http://192.168.x.x:7890 (optional)'
          }
          className="otl-input flex-1 font-mono"
        />
        <button
          type="button"
          data-testid="save-proxy-btn"
          onClick={async () => {
            try {
              const saved = await onUpdateSettings({ outbound_proxy_url: outboundProxyUrl.trim() })
              if (saved === false) return
              flashOk(
                isZh
                  ? outboundProxyUrl.trim()
                    ? '网络代理配置已保存'
                    : '已清除账本代理，恢复系统网络设置'
                  : 'Proxy settings saved',
                2500,
              )
            } catch (err) {
              setErrorMsg(err instanceof Error ? err.message : 'Invalid proxy URL')
            }
          }}
          className="otl-btn otl-btn-primary h-[34px]"
        >
          {t('save_config')}
        </button>
      </div>
    </div>
  )
}
