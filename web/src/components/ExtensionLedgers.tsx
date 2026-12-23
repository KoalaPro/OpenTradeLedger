import { Fragment, useMemo, useState } from 'react'
import { ChevronDown, CircleHelp } from 'lucide-react'
import { useI18n } from '../i18n'
import { useCurrency } from '../lib/currency'
import { fmtSignedPct, fmtUsd, pnlTone } from '../lib/format'
import { belongsToHolding, feeRateApplies, holdingKey, marketLabel, stockPrice, stockValue } from '../lib/stockDisplay'
import type { DashboardData } from '../lib/types'
import { StockMark } from './InstrumentMark'
import { VenueBadge } from './VenueBadge'
import { StockActivityChange, StockActivityTime } from './StockActivity'

type Copy = DashboardData['extensions']['copy_trading']
type Stocks = DashboardData['extensions']['stocks']
type Venue = Pick<Copy['platforms'][number], 'venue_id' | 'venue_name' | 'venue_name_zh'>
const colors = ['#719ff4', '#ad93ed', '#52b9c7', '#ddac58', '#8493ac', '#cd8fb7']
const pageSize = 25

function useLabels() {
  const { locale, t } = useI18n()
  const zh = locale !== 'en'
  const label = (en: string, cn?: string) => (zh && cn) || en
  const name = (v: Venue) => label(v.venue_name, v.venue_name_zh)
  const badge = (v: Venue) => <VenueBadge venueId={v.venue_id} name={name(v)} />
  return { locale, t, zh, label, name, badge }
}

function Strip({ parts }: { parts: { label: string; value: number }[] }) {
  const total = parts.reduce((sum, p) => sum + p.value, 0)
  if (!(total > 0) || parts.some((p) => p.value < 0)) return null
  return (
    <div className="ext-strip sensitive">
      <div>
        {parts.map((p, i) => (
          <i key={i} style={{ flex: p.value, background: colors[i % colors.length] }} />
        ))}
      </div>
      <div>
        {parts.map((p, i) => (
          <span key={i}>
            <i style={{ background: colors[i % colors.length] }} />
            {p.label} {((p.value / total) * 100).toFixed(1)}%
          </span>
        ))}
      </div>
    </div>
  )
}

function More({ limit, count, setLimit }: { limit: number; count: number; setLimit: (n: number) => void }) {
  const { zh } = useLabels()
  return count > limit ? (
    <button type="button" className="ext-more" onClick={() => setLimit(limit + pageSize)}>
      {zh ? '显示更多' : 'Show more'} · {limit} / {count} <ChevronDown size={14} />
    </button>
  ) : null
}

const redemptions = new Set([
  'Copy Pool Redemption',
  'Copy Pool Redemption (Copy -> Futures)',
  'Copy Pool Redemption (Copy -> Spot)',
  'Copy Pool Refund',
  'Withdraw from EasiCoin Copy Pool',
  'Redeem to Main Account',
])

export function CopyLedger({ cp }: { cp: Copy }) {
  const cur = useCurrency()
  const { zh, t, name, badge, label } = useLabels()
  const [explain, setExplain] = useState(false)
  const [rebates, setRebates] = useState(false)
  const [filter, setFilter] = useState('')
  const [limit, setLimit] = useState(pageSize)
  const returned = useMemo(() => cp.transfers.filter(r => redemptions.has(r.direction)), [cp.transfers])
  const venues = useMemo(() => {
    const byId = new Map<string, Venue>()
    for (const rows of [cp.platforms, cp.transfers, cp.rebates]) for (const v of rows) byId.set(v.venue_id, v)
    return byId
  }, [cp])
  const venue = venues.has(filter) ? filter : ''
  const { rows, rebateTotal } = useMemo(() => {
    const match = (v: Venue) => v.venue_id === venue
    if (!rebates) return { rows: venue ? cp.transfers.filter(match) : cp.transfers, rebateTotal: 0 }
    const rows = venue ? cp.rebates.filter(match) : cp.rebates
    return { rows, rebateTotal: rows.reduce((sum, r) => sum + r.rebate_usd, 0) }
  }, [cp, venue, rebates])
  const book = zh ? '账面盈亏' : 'Book PnL'
  const rebate = zh ? '跟单返佣' : 'Copy rebates'
  const net = zh ? '综合净收益' : 'Net PnL'
  const active = cp.platforms.filter((p) => p.status === 'ACTIVE').length
  const status = (s: string) =>
    zh
      ? (
          { ACTIVE: '跟单中', SETTLED: '已结清', HISTORICAL: '历史跟单', WALLET_ONLY: '仅钱包' } as Record<
            string,
            string
          >
        )[s] || s
      : s
  return (
    <div data-testid="copy-module-view" className="ext-page otl-panel-swap">
      <div className="ext-head">
        <h2 className="t-h2">{t('ext_copy_tab')}</h2>
        <button type="button" aria-expanded={explain} className="ext-link" onClick={() => setExplain(!explain)}>
          <CircleHelp size={14} />
          {zh ? '收益怎么算' : 'How PnL works'}
        </button>
      </div>
      {explain && (
        <div className="ext-extra">
          {zh
            ? '综合净收益 = 账面盈亏 + 跟单返佣，收益率以累计投入本金计算。部分返佣归属由账本推算，估算扣费不会再次扣减。已识别转回只统计明确标注的赎回和退款，可能含收益。'
            : 'Net PnL is book PnL plus copy rebates. ROI uses cumulative principal. Some rebate attribution is inferred. Estimated fees are not deducted twice. Only identified redemptions and refunds are counted as returns and may include profits.'}
        </div>
      )}
      <section className="ext-card">
        <div className="ext-stats">
          <div>
            {net}
            <b className={'sensitive ' + pnlTone(cp.combined_pnl_usd)}>{cur.signedMoney(cp.combined_pnl_usd)}</b>
            <small className={'sensitive ' + pnlTone(cp.combined_roi_pct)}>
              ROI　{cp.total_invested_usd > 0 ? fmtSignedPct(cp.combined_roi_pct) : '—'}
            </small>
          </div>
          <div>
            {t('cp_invested')}
            <b className="sensitive">{cur.money(cp.total_invested_usd)}</b>
            <small>
              {cp.platforms.length} {zh ? '个平台' : 'venues'}
            </small>
          </div>
          <div>
            {t('cp_active_eq')}
            <b className="sensitive">{cur.money(cp.active_equity_usd)}</b>
            <small>
              {active} {zh ? '个平台跟单中' : 'active venues'}
            </small>
          </div>
          <div>
            {zh ? '已识别转回' : 'Identified returns'}
            <b className="sensitive">
              {returned.length ? cur.money(returned.reduce((n, r) => n + Math.abs(r.amount_usd), 0)) : '—'}
            </b>
            <small>
              {returned.length} {zh ? '笔赎回或退款' : 'redemptions / refunds'}
            </small>
          </div>
        </div>
        <div className="ext-composition">
          <div>
            {book}
            <b data-testid="copy-book-pnl-sub" className={'sensitive ' + pnlTone(cp.book_pnl_usd)}>
              {cur.signedMoney(cp.book_pnl_usd)}
            </b>
          </div>
          <Strip
            parts={[
              { label: book, value: cp.book_pnl_usd },
              { label: rebate, value: cp.rebate_total_usd },
            ]}
          />
          <div>
            {rebate}
            <b className={'sensitive ' + pnlTone(cp.rebate_total_usd)}>{cur.signedMoney(cp.rebate_total_usd)}</b>
          </div>
        </div>
      </section>
      <section className="ext-card">
        <div className="ext-head">
          <h3>{t('cp_platforms')}</h3>
          <small>{cur.code}</small>
        </div>
        <div className="ext-scroll">
          <table className="ext-table ext-platform">
            <thead>
              <tr>
                <th>{t('th_venue')}</th>
                <th>{zh ? '状态' : 'Status'}</th>
                <th>
                  {zh ? '累计投入' : 'Principal'}
                  <small className="ext-compact">{zh ? '在途净值' : 'Equity'}</small>
                </th>
                <th>{zh ? '在途净值' : 'Equity'}</th>
                <th>{book}</th>
                <th>{rebate}</th>
                <th>{net}</th>
              </tr>
            </thead>
            <tbody>
              {cp.platforms.map((p) => {
                const amount = p.book_pnl_usd ?? p.combined_pnl_usd - p.rebate_usd
                return (
                  <tr key={p.venue_id}>
                    <td>
                      {badge(p)}
                      <small className="ext-compact">{status(p.status)}</small>
                    </td>
                    <td>{status(p.status)}</td>
                    <td className="sensitive">
                      {cur.plainMoney(p.invested_usd)}
                      <small className="ext-compact">{cur.plainMoney(p.equity_usd)}</small>
                    </td>
                    <td className="sensitive">{cur.plainMoney(p.equity_usd)}</td>
                    <td className={'sensitive ' + pnlTone(amount)}>{cur.signedPlainMoney(amount)}</td>
                    <td className="sensitive">
                      {cur.signedPlainMoney(p.rebate_usd)} <small>({p.rebate_count})</small>
                    </td>
                    <td className={'sensitive font-semibold ' + pnlTone(p.combined_pnl_usd)}>
                      {cur.signedPlainMoney(p.combined_pnl_usd)}
                      <small className="ext-compact">
                        {book} {cur.signedPlainMoney(amount)}
                      </small>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
        {!cp.platforms.length && <p>{zh ? '暂无跟单记录' : 'No copy accounts'}</p>}
      </section>
      <section className="ext-card" data-testid="copy-rebates-fullwidth">
        <div className="ext-head">
          <h3>
            {zh ? '跟单流水' : 'Copy activity'} <small>{rows.length}</small>
          </h3>
          <div className="ext-controls">
            <div className="ext-switch">
              {[zh ? '本金划转' : 'Transfers', rebate].map((text, i) => (
                <button
                  key={text}
                  type="button"
                  aria-pressed={rebates === !!i}
                  onClick={() => {
                    setRebates(!!i)
                    setLimit(pageSize)
                  }}
                >
                  {text}
                </button>
              ))}
            </div>
            <select
              aria-label={t('th_venue')}
              value={venue}
              onChange={(e) => {
                setFilter(e.target.value)
                setLimit(pageSize)
              }}
            >
              <option value="">{zh ? '全部平台' : 'All venues'}</option>
              {Array.from(venues, ([id, platform]) => (
                <option key={id} value={id}>
                  {name(platform)}
                </option>
              ))}
            </select>
          </div>
        </div>
        <div className="ext-scroll">
          <table className="ext-table ext-flow">
            <thead>
              <tr>
                <th>{t('th_time')}</th>
                <th>{t('th_venue')}</th>
                <th>{rebates ? t('th_dest') : t('th_direction')}</th>
                {rebates && <th>{t('th_est_fee')}</th>}
                <th>{rebates ? t('th_real_rebate') : zh ? '金额' : 'Amount'}</th>
              </tr>
            </thead>
            <tbody>
              {rows.slice(0, limit).map((r, i) => (
                <tr key={i}>
                  <td>{r.time_str}</td>
                  <td>{badge(r)}</td>
                  {'direction' in r ? (
                    <>
                      <td>{label(r.direction, r.direction_zh)}</td>
                      <td className="sensitive">{cur.money(r.amount_usd)}</td>
                    </>
                  ) : (
                    <>
                      <td>{label(r.destination, r.destination_zh)}</td>
                      <td className="sensitive">
                        <small className="ext-mobile">{t('th_est_fee')}</small>≈{cur.money(r.est_gross_fee_usd, 3)}
                      </td>
                      <td className={'sensitive ' + pnlTone(r.rebate_usd)}>
                        <small className="ext-mobile">{t('th_real_rebate')}</small>
                        {cur.signedMoney(r.rebate_usd, 4)}
                      </td>
                    </>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {!rows.length ? (
          <p>{zh ? '暂无对应流水' : 'No matching activity'}</p>
        ) : (
          rebates && (
            <small className="sensitive">
              {zh ? '所列返佣合计' : 'Listed rebates'}　
              {cur.signedMoney(rebateTotal, 4)}
            </small>
          )
        )}
        <More limit={limit} count={rows.length} setLimit={setLimit} />
      </section>
    </div>
  )
}

export function StockLedger({ st }: { st: Stocks }) {
  const { zh, t, locale, label, badge, name } = useLabels()
  const cur = useCurrency()
  const [kind, setKind] = useState(0)
  const [open, setOpen] = useState('')
  const [filter, setFilter] = useState('')
  const [limit, setLimit] = useState(pageSize)
  const token = (h: Stocks['holdings'][number]) => /token/i.test(h.channel)
  const tokens = st.holdings.filter(token).length
  const holdings = st.holdings.filter((h) => !kind || token(h) === (kind === 2))
  const rates = st.venue_fee_rates.filter((r) => st.holdings.some((h) => feeRateApplies(r, h)))
  const symbolCounts = useMemo(() => {
    const counts = new Map<string, number>()
    for (const h of st.holdings) counts.set(h.symbol, (counts.get(h.symbol) ?? 0) + 1)
    return counts
  }, [st.holdings])
  const symbols = useMemo(() => Array.from(new Set(st.cash_ledger.map(r => r.symbol).filter(Boolean))).sort(), [st.cash_ledger])
  const symbol = symbols.includes(filter) ? filter : ''
  const flows = useMemo(() => symbol ? st.cash_ledger.filter(r => r.symbol === symbol) : st.cash_ledger, [st.cash_ledger, symbol])
  const complete = st.holdings.every((h) => h.market_value_usd != null && h.market_value_usd >= 0)
  const total = complete ? st.holdings.reduce((n, h) => n + (h.market_value_usd ?? 0), 0) : 0
  const shares = zh ? '正股' : 'Equities'
  const tokenTitle = zh ? '股票代币' : 'Tokens'
  const activity = (tx: Stocks['cash_ledger'][number], index: number) => (
    <tr key={tx.flow_id ? JSON.stringify([tx.venue_id, tx.flow_id]) : index}>
      <td>
        <StockActivityTime tx={tx} />
      </td>
      <td>{badge(tx)}</td>
      <td>
        {tx.symbol} <small>{marketLabel(tx.stock_market, locale)}</small>
      </td>
      <td>{label(tx.type, tx.type_zh)}</td>
      <td className="sensitive">{tx.price_detail ? cur.convertText(tx.price_detail) : '—'}</td>
      <td className="sensitive">
        <StockActivityChange tx={tx} showPrice={false} />
      </td>
    </tr>
  )
  const header = (
    <thead>
      <tr>
        <th>{t('th_time')}</th>
        <th>{t('th_venue')}</th>
        <th>{t('th_symbol')}</th>
        <th>{zh ? '类型' : 'Type'}</th>
        <th>{zh ? '成交价' : 'Price'}</th>
        <th>{t('th_change')}</th>
      </tr>
    </thead>
  )
  return (
    <div className="ext-page otl-panel-swap" data-testid="stock-module-view">
      <div className="ext-head">
        <h2 className="t-h2">{t('ext_stock_tab')}</h2>
        <small>
          {zh ? '金额折合' : 'Reporting currency'} {cur.code}
        </small>
      </div>
      <section className="ext-card">
        <div className="ext-stats">
          <div>
            {zh ? '账户总权益' : 'Total equity'}
            <b className="sensitive">{cur.money(st.equity_usd)}</b>
            <small>{zh ? '正股及股票代币' : 'Equities and stock tokens'}</small>
          </div>
          <div>
            {zh ? '持仓浮盈亏' : 'Unrealized PnL'}
            <b className={'sensitive ' + pnlTone(st.unrealized_pnl_usd)}>{cur.signedMoney(st.unrealized_pnl_usd)}</b>
            <small>
              {st.holdings.some((h) => h.pnl_usd == null)
                ? zh
                  ? '仅含可折算部分'
                  : 'Converted PnL only'
                : zh
                  ? '按当前持仓合计'
                  : 'Across open holdings'}
            </small>
          </div>
          <div>
            {zh ? '持仓标的' : 'Holdings'}
            <b>{st.holdings.length}</b>
            <small>
              {shares} {st.holdings.length - tokens} · {tokenTitle} {tokens}
            </small>
          </div>
          <div>
            {zh ? '累计手续费' : 'Total fees'}
            <b className="sensitive">{cur.money(st.non_perp_fees_usd, 4)}</b>
            {(st.stock_rebates_usd ?? 0) > 0 ? (
              <>
                <small className={'sensitive ' + pnlTone(1)}>
                  {zh ? '已返佣' : 'Rebates'} {cur.signedMoney(st.stock_rebates_usd ?? 0, 4)}
                  {st.non_perp_fees_usd > 0 && ` (${(((st.stock_rebates_usd ?? 0) / st.non_perp_fees_usd) * 100).toFixed(1)}%)`}
                </small>
                <small className="sensitive">
                  {zh ? '实付净费' : 'Net fees'} {cur.money(Math.max(0, st.non_perp_fees_usd - (st.stock_rebates_usd ?? 0)), 4)}
                </small>
              </>
            ) : (
              <small>{zh ? '不含永续合约' : 'Excludes perps'}</small>
            )}
            {Object.entries(st.non_perp_fee_unconverted ?? {}).map(([code, value]) => (
              <small key={code} className="sensitive">
                {zh ? '未折算' : 'Unconverted'} {value} {code}
              </small>
            ))}
          </div>
        </div>
        {!!st.holdings.length && (
          <div className="ext-allocation">
            <div className="ext-head">
              <span>{zh ? '持仓市值分布' : 'Market value allocation'}</span>
              <small>{zh ? '全部持仓' : 'All holdings'}</small>
            </div>
            {total > 0 ? (
              <Strip
                parts={st.holdings.map((h) => ({
                  label: (symbolCounts.get(h.symbol) ?? 0) > 1
                    ? h.symbol + ' · ' + name(h) + ' ' + marketLabel(h.stock_market, locale)
                    : h.symbol,
                  value: h.market_value_usd ?? 0,
                }))}
              />
            ) : (
              <small>
                {zh
                  ? '市值不完整或合计为零，暂不显示占比。'
                  : 'Allocation unavailable for incomplete or zero valuations.'}
              </small>
            )}
          </div>
        )}
      </section>
      <section className="ext-card">
        <div className="ext-head">
          <h3>
            {zh ? '当前持仓' : 'Current holdings'} <small>{holdings.length}</small>
          </h3>
          <div className="ext-switch">
            {[zh ? '全部' : 'All', shares, tokenTitle].map((text, i) => (
              <button
                type="button"
                key={text}
                aria-pressed={i === kind}
                onClick={() => {
                  setKind(i)
                  setOpen('')
                }}
              >
                {text}
              </button>
            ))}
          </div>
        </div>
        {!holdings.length ? (
          <p>{t('st_empty_holdings')}</p>
        ) : (
          <div className="ext-scroll">
            <table className="ext-table ext-holdings">
              <thead>
                <tr>
                  <th>{zh ? '标的 / 类型' : 'Asset / Type'}</th>
                  <th>{t('th_venue')}</th>
                  <th>{t('th_qty')}</th>
                  <th>{zh ? '成本 / 现价' : 'Cost / Price'}</th>
                  <th>{zh ? '市值 / 占比' : 'Value / Weight'}</th>
                  <th>{t('th_upnl')}</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {holdings.map((h) => {
                  const key = holdingKey(h)
                  const expanded = key === open
                  const related = expanded
                    ? st.cash_ledger.filter((tx) => tx.symbol === h.symbol && belongsToHolding(tx, h, st.holdings))
                    : []
                  const amount = h.pnl_usd ?? h.pnl_native
                  return (
                    <Fragment key={key}>
                      <tr
                        className={'ext-holding-row' + (expanded ? ' ext-holding-open' : '')}
                        onClick={() => setOpen(expanded ? '' : key)}
                      >
                        <td>
                          <button
                            className="lead-symbol"
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation()
                              setOpen(expanded ? '' : key)
                            }}
                            aria-expanded={expanded}
                          >
                            <StockMark holding={h} />
                            <span>
                              <b>{h.symbol}</b>
                              <small>{label(h.channel, h.channel_zh)}</small>
                            </span>
                          </button>
                        </td>
                        <td>{badge(h)}</td>
                        <td className="sensitive">{h.shares}</td>
                        <td>
                          <div className="sensitive">
                            {stockPrice(h, 'avg_cost', fmtUsd)}
                            <small>{stockPrice(h, 'current_price', fmtUsd)}</small>
                          </div>
                        </td>
                        <td className="sensitive">
                          {stockValue(h, cur.money)}
                          <small>
                            {total > 0 ? (((h.market_value_usd ?? 0) / total) * 100).toFixed(1) + '%' : '—'}
                          </small>
                        </td>
                        <td className={'sensitive ' + pnlTone(amount ?? 0)}>
                          {h.pnl_usd != null
                            ? cur.signedMoney(h.pnl_usd)
                            : amount != null && h.quote_currency
                              ? amount.toLocaleString('en-US', {
                                  signDisplay: 'exceptZero',
                                  maximumFractionDigits: 6,
                                }) +
                                ' ' +
                                h.quote_currency
                              : '—'}
                          <small className={pnlTone(h.pnl_pct ?? 0)}>
                            {h.pnl_pct == null ? '—' : fmtSignedPct(h.pnl_pct)}
                          </small>
                        </td>
                        <td>
                          <button
                            type="button"
                            aria-label={(zh ? '明细 ' : 'Details ') + h.symbol}
                            aria-expanded={expanded}
                            onClick={(e) => {
                              e.stopPropagation()
                              setOpen(expanded ? '' : key)
                            }}
                          >
                            <ChevronDown size={15} className={expanded ? 'ext-chevron-open' : undefined} />
                          </button>
                        </td>
                      </tr>
                      {expanded && (
                        <tr>
                          <td colSpan={7}>
                            <div className="ext-extra">
                              <b>{h.name}</b>
                              {name(h)} {marketLabel(h.stock_market, locale)}
                              <span className="sensitive">
                                {t('th_qty')} {h.shares} · {stockPrice(h, 'avg_cost', fmtUsd)} /{' '}
                                {stockPrice(h, 'current_price', fmtUsd)}
                              </span>
                              {(h.rebate_usd ?? 0) > 0 && (h.gross_fee_usd ?? 0) > 0 ? (
                                <span className="sensitive">
                                  {zh ? '手续费' : 'Fees'} {cur.money(h.gross_fee_usd ?? 0, 4)} ·{' '}
                                  <b className={pnlTone(1)}>
                                    {zh ? '返佣' : 'Rebates'} {cur.signedMoney(h.rebate_usd ?? 0, 4)} (
                                    {(((h.rebate_usd ?? 0) / (h.gross_fee_usd ?? 1)) * 100).toFixed(1)}%)
                                  </b>{' '}
                                  · {zh ? '净费' : 'Net'} {cur.money(Math.max(0, (h.gross_fee_usd ?? 0) - (h.rebate_usd ?? 0)), 4)}
                                </span>
                              ) : h.rebate_status === 'ZERO_FEE' ? (
                                <span>{zh ? '0 手续费免佣' : 'Zero-fee (no rebate)'}</span>
                              ) : h.rebate_status === 'PENDING' && (h.gross_fee_usd ?? 0) > 0 ? (
                                <span className="sensitive">
                                  {zh ? '手续费' : 'Fees'} {cur.money(h.gross_fee_usd ?? 0, 4)} · {zh ? '返佣待结算' : 'Rebate pending'}
                                </span>
                              ) : (h.gross_fee_usd ?? 0) > 0 ? (
                                <span className="sensitive">
                                  {zh ? '手续费' : 'Fees'} {cur.money(h.gross_fee_usd ?? 0, 4)} · {zh ? '暂无返佣记录' : 'No rebate on record'}
                                </span>
                              ) : null}
                              {rates
                                .filter((r) => feeRateApplies(r, h))
                                .map((r, i) => (
                                  <span key={i}>{label(r.summary, r.summary_zh)}</span>
                                ))}
                            </div>
                            {related.length > 0 && (
                              <>
                                <small className="ext-related-head">
                                  {zh ? `相关流水（共 ${related.length} 条）` : `Related activity (${related.length})`}
                                </small>
                                <div className="ext-related-scroll">
                                  <table className="ext-table ext-flow">
                                    {header}
                                    <tbody>{related.map(activity)}</tbody>
                                  </table>
                                </div>
                              </>
                            )}
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
        <details className="ext-fees">
          <summary>{zh ? '持仓平台费率' : 'Holding fee schedules'}</summary>
          <div className="ext-extra">
            {rates.length
              ? rates.map((r, i) => (
                  <span key={i}>
                    {name(r)}　{label(r.summary, r.summary_zh)}
                  </span>
                ))
              : zh
                ? '暂无适用费率'
                : 'No applicable rates'}
          </div>
        </details>
      </section>
      <section className="ext-card">
        <div className="ext-head">
          <h3>
            {zh ? '资金与权益流水' : 'Cash and equity activity'} <small>{flows.length}</small>
          </h3>
          <select
            aria-label={t('th_symbol')}
            value={symbol}
            onChange={(e) => {
              setFilter(e.target.value)
              setLimit(pageSize)
            }}
          >
            <option value="">{zh ? '全部标的' : 'All assets'}</option>
            {symbols.map((s) => (
              <option key={s}>{s}</option>
            ))}
          </select>
        </div>
        {flows.length ? (
          <div className="ext-scroll">
            <table className="ext-table ext-flow">
              {header}
              <tbody>{flows.slice(0, limit).map(activity)}</tbody>
            </table>
          </div>
        ) : (
          <p>{t('st_empty_cash')}</p>
        )}
        <More limit={limit} count={flows.length} setLimit={setLimit} />
      </section>
    </div>
  )
}
