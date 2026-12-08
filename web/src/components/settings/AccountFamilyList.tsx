import type { ReactNode } from 'react'
import type { ExchangeAccountInstance, ExchangeAdapterInfo, ExchangeSubaccountView } from '../../lib/types'
import { ExchangeSubaccounts } from './ExchangeSubaccounts'

type Child = ExchangeSubaccountView['accounts'][number]

export function familyChildren(account: ExchangeAccountInstance) {
  return (account.subaccounts ?? account.gate_subaccounts)?.accounts.filter(child => child.tree_key) ?? []
}

type Props = {
  adapter: ExchangeAdapterInfo
  accounts: ExchangeAccountInstance[]
  platform: string
  isZh: boolean
  demoMode: boolean
  renderAccount: (account: ExchangeAccountInstance, displayLabel: string, inferredRole: string) => ReactNode
}

export function AccountFamilyList({ adapter, accounts, platform, isZh, demoMode, renderAccount }: Props) {
  const defaultLabels = [adapter.venue_id, adapter.display_name, adapter.display_name_zh].map(name => name?.toLowerCase())
  const byId = new Map(accounts.map((account, index) => [account.account_id, index]))
  const belowParent = new Set(accounts.flatMap(account => demoMode ? [] :
    familyChildren(account).map(child => child.linked_account_id).filter(Boolean)))

  function renderBranch(account: ExchangeAccountInstance, isChild = false): ReactNode {
    const children = demoMode ? [] : familyChildren(account)
    const view = account.subaccounts ?? account.gate_subaccounts
    const index = byId.get(account.account_id)!
    const savedLabel = (account.credential?.label || account.label || '').trim()
    const label = !savedLabel || defaultLabels.includes(savedLabel.toLowerCase()) ? `${platform} #${index + 1}` : savedLabel
    return <>
      {renderAccount(account, label, isChild ? 'subaccount' : children.length ? 'master' : '')}
      {!!children.length && view && (
        <ul role="list" className="otl-account-children" aria-label={isZh ? `${label}的子账户` : `Subaccounts of ${label}`}>
          {children.map(child => {
            const boundIndex = child.linked_account_id ? byId.get(child.linked_account_id) : undefined
            return <li key={child.tree_key} className="otl-account-branch">
              {boundIndex !== undefined ? renderBranch(accounts[boundIndex], true) :
                <DiscoveredAccount child={child} view={view} platform={platform} parentLabel={label} isZh={isZh} />}
            </li>
          })}
        </ul>
      )}
    </>
  }

  return <ul role="list" className="otl-account-families">
    {accounts.filter(account => !belowParent.has(account.account_id)).map(account =>
      <li key={account.account_id} data-testid={`family-root-${account.account_id}`}>{renderBranch(account)}</li>
    )}
  </ul>
}

function DiscoveredAccount({ child, view, platform, parentLabel, isZh }: {
  child: Child; view: ExchangeSubaccountView; platform: string; parentLabel: string; isZh: boolean
}) {
  const label = child.name || (isZh ? '子账户' : 'Subaccount')
  return <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 py-2">
    <div className="min-w-0">
      <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <span className="sensitive break-all text-[13px] font-medium">{label}</span>
        <span className="text-[12px] text-[var(--fg-2)]">{isZh ? '由主账户读取' : 'Via main account'}</span>
      </div>
      <span className="sensitive break-all font-mono text-[12px] text-[var(--fg-2)]">UID {child.masked_uid}</span>
    </div>
    <ExchangeSubaccounts view={view} child={child} platform={platform} accountLabel={parentLabel} />
  </div>
}
