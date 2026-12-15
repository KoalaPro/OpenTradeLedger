import { useCallback, useEffect, useRef, useState } from 'react'
import { AlertTriangle, CheckCircle2, FileSpreadsheet, FolderUp, RotateCcw, Upload } from 'lucide-react'
import { FloatingModal } from '../FloatingModal'
import { useI18n } from '../../i18n'
import {
  api,
  type ExchangeImportBatch,
  type ExchangeImportFileItem,
  type ExchangeImportPreviewResponse,
} from '../../lib/api'
import type { ExchangeAdapterInfo } from '../../lib/types'

export interface ImportingExchangeTarget {
  seq: number
  adapter: ExchangeAdapterInfo
  accountId: string
  accountLabel: string
}

interface ExchangeImportModalProps {
  target: ImportingExchangeTarget | null
  onClose: () => void
  onImportChanged?: () => Promise<void>
  flashOk: (msg: string, ms?: number) => void
  setErrorMsg: (msg: string) => void
}

async function fileToBase64(file: File): Promise<string> {
  const buf = await file.arrayBuffer()
  const bytes = new Uint8Array(buf)
  let binary = ''
  const chunk = 0x8000
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk))
  }
  return btoa(binary)
}

function isSupportedUpload(file: File): boolean {
  const lower = file.name.toLowerCase()
  if (file.name.startsWith('.') || lower.startsWith('__macosx')) return false
  return lower.endsWith('.csv') || lower.endsWith('.tsv') || lower.endsWith('.xlsx') || lower.endsWith('.zip')
}

export function ExchangeImportModal({
  target,
  onClose,
  onImportChanged,
  flashOk,
  setErrorMsg,
}: ExchangeImportModalProps) {
  const { locale } = useI18n()
  const isZh = locale === 'zh-CN'

  const [tzOffset, setTzOffset] = useState<number>(8)
  const [encodedFiles, setEncodedFiles] = useState<ExchangeImportFileItem[]>([])
  const [preview, setPreview] = useState<ExchangeImportPreviewResponse | null>(null)
  const [batches, setBatches] = useState<ExchangeImportBatch[]>([])
  const [loadingPreview, setLoadingPreview] = useState(false)
  const [committing, setCommitting] = useState(false)
  const [rollingBackId, setRollingBackId] = useState('')
  const [dragOver, setDragOver] = useState(false)
  const [showAllFiles, setShowAllFiles] = useState(false)
  const [localErr, setLocalErr] = useState('')

  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const folderInputRef = useRef<HTMLInputElement | null>(null)

  const refreshBatches = useCallback(async (accountId: string) => {
    try {
      const res = await api.listExchangeImports(accountId)
      setBatches(res.batches ?? [])
    } catch {
      setBatches([])
    }
  }, [])

  useEffect(() => {
    if (!target) return
    setEncodedFiles([])
    setPreview(null)
    setLocalErr('')
    setShowAllFiles(false)
    void refreshBatches(target.accountId)
  }, [target, refreshBatches])

  const runPreview = useCallback(
    async (accountId: string, files: ExchangeImportFileItem[], tz: number) => {
      if (!files.length) {
        setPreview(null)
        return
      }
      setLoadingPreview(true)
      setLocalErr('')
      try {
        const res = await api.previewExchangeImport(accountId, {
          tz_offset_hours: tz,
          files,
        })
        setPreview(res)
      } catch (err) {
        setPreview(null)
        setLocalErr(err instanceof Error ? err.message : String(err))
      } finally {
        setLoadingPreview(false)
      }
    },
    [],
  )

  const handleSelectedFiles = useCallback(
    async (rawList: FileList | File[]) => {
      if (!target) return
      const valid = Array.from(rawList).filter(isSupportedUpload)
      if (!valid.length) {
        setLocalErr(
          isZh
            ? '未找到支持的导出文件（支持 .csv / .tsv / .xlsx / .zip）。'
            : 'No supported files found (.csv / .tsv / .xlsx / .zip).',
        )
        return
      }
      setLoadingPreview(true)
      setLocalErr('')
      try {
        const items: ExchangeImportFileItem[] = await Promise.all(
          valid.slice(0, 200).map(async f => ({
            name: f.name,
            content_b64: await fileToBase64(f),
          })),
        )
        setEncodedFiles(items)
        await runPreview(target.accountId, items, tzOffset)
      } catch (err) {
        setLocalErr(err instanceof Error ? err.message : String(err))
        setLoadingPreview(false)
      }
    },
    [target, tzOffset, isZh, runPreview],
  )

  const handleTimezoneChange = async (nextTz: number) => {
    setTzOffset(nextTz)
    if (target && encodedFiles.length > 0) {
      await runPreview(target.accountId, encodedFiles, nextTz)
    }
  }

  const handleCommit = async () => {
    if (!target || !encodedFiles.length || !preview || preview.uid_mismatch) return
    setCommitting(true)
    setLocalErr('')
    try {
      const res = await api.commitExchangeImport(target.accountId, {
        tz_offset_hours: tzOffset,
        files: encodedFiles,
      })
      setBatches(res.batches ?? [])
      setPreview(res)
      setEncodedFiles([])
      await onImportChanged?.()
      flashOk(
        isZh
          ? `${target.accountLabel} 导入完成：新增 ${res.totals.new} 条，去重跳过 ${res.totals.duplicates} 条`
          : `${target.accountLabel}: imported ${res.totals.new} new, skipped ${res.totals.duplicates} duplicates`,
      )
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      setLocalErr(msg)
      setErrorMsg(msg)
    } finally {
      setCommitting(false)
    }
  }

  const handleRollback = async (batchId: string) => {
    if (!target) return
    setRollingBackId(batchId)
    setLocalErr('')
    try {
      const res = await api.rollbackExchangeImport(target.accountId, batchId)
      setBatches(res.batches ?? [])
      await onImportChanged?.()
      flashOk(
        isZh
          ? `已撤销导入批次，清理 ${res.deleted_count} 条导入记录（API 数据不受影响）`
          : `Rolled back batch (${res.deleted_count} imported records removed)`,
      )
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      setLocalErr(msg)
      setErrorMsg(msg)
    } finally {
      setRollingBackId('')
    }
  }

  const parsedFiles = preview?.files.filter(f => f.status === 'parsed') ?? []
  const skippedFiles = preview?.files.filter(f => f.status !== 'parsed') ?? []
  const visibleFiles = showAllFiles ? preview?.files ?? [] : parsedFiles

  return (
    <FloatingModal
      open={Boolean(target)}
      onClose={onClose}
      testId="import-exchange-modal"
      maxWidthClass="max-w-[680px]"
      title={
        target
          ? isZh
            ? `导入历史账单 · ${target.accountLabel}`
            : `Import History · ${target.accountLabel}`
          : ''
      }
    >
      {target && (
        <div className="p-5 space-y-4 text-[12.5px] max-h-[82vh] overflow-y-auto">
          <div className="flex flex-wrap items-center justify-between gap-2 text-[12px] text-[var(--fg-2)]">
            <span>
              {isZh
                ? '支持上传交易所网页端导出的历史仓位、成交、委托、资金流水与充提记录（自动嵌套解压 ZIP，API 记录优先自动去重）。'
                : 'Upload exchange web exports (positions, fills, orders, bills, deposits/withdrawals). Nested ZIPs & API-first deduplication supported.'}
            </span>
            <label className="inline-flex items-center gap-1.5 shrink-0 text-[var(--fg-2)]">
              <span>{isZh ? '导出时区' : 'Export TZ'}</span>
              <select
                data-testid="import-tz-select"
                value={tzOffset}
                onChange={e => void handleTimezoneChange(Number(e.target.value))}
                className="rounded border border-[var(--border)] bg-[var(--surface-2)] px-2 py-1 text-[12px] text-[var(--fg)]"
              >
                <option value={8}>{isZh ? 'UTC+8（北京时间）' : 'UTC+8 (Beijing)'}</option>
                <option value={0}>UTC+0 (GMT)</option>
              </select>
            </label>
          </div>

          {/* Dropzone */}
          <div
            data-testid="import-dropzone"
            onDragOver={e => {
              e.preventDefault()
              setDragOver(true)
            }}
            onDragLeave={() => setDragOver(false)}
            onDrop={e => {
              e.preventDefault()
              setDragOver(false)
              if (e.dataTransfer.files?.length) {
                void handleSelectedFiles(e.dataTransfer.files)
              }
            }}
            className="rounded-md border border-dashed p-5 text-center space-y-3 transition-colors"
            style={{
              borderColor: dragOver ? 'var(--accent)' : 'var(--border)',
              background: dragOver ? 'var(--accent-soft)' : 'var(--surface-2)',
            }}
          >
            <div className="flex items-center justify-center gap-2 text-[var(--fg)] font-medium">
              <Upload size={16} />
              <span>
                {isZh
                  ? '拖拽 CSV / XLSX / ZIP 文件到这里，或点击下方按钮选择'
                  : 'Drag & drop CSV / XLSX / ZIP files here, or choose below'}
              </span>
            </div>
            <div className="flex flex-wrap items-center justify-center gap-2">
              <button
                type="button"
                data-testid="import-pick-files"
                onClick={() => fileInputRef.current?.click()}
                className="otl-btn inline-flex items-center gap-1.5"
              >
                <FileSpreadsheet size={13} />
                <span>{isZh ? '选择文件（可多选）' : 'Choose Files'}</span>
              </button>
              <button
                type="button"
                data-testid="import-pick-folder"
                onClick={() => folderInputRef.current?.click()}
                className="otl-btn inline-flex items-center gap-1.5"
              >
                <FolderUp size={13} />
                <span>{isZh ? '选择整个导出文件夹' : 'Choose Folder'}</span>
              </button>
              <input
                ref={fileInputRef}
                type="file"
                multiple
                accept=".csv,.tsv,.xlsx,.zip"
                className="hidden"
                onChange={e => {
                  if (e.target.files?.length) void handleSelectedFiles(e.target.files)
                  e.target.value = ''
                }}
              />
              <input
                ref={folderInputRef}
                type="file"
                multiple
                // @ts-expect-error webkitdirectory is supported by Chromium/Safari/Firefox for folder upload
                webkitdirectory=""
                className="hidden"
                onChange={e => {
                  if (e.target.files?.length) void handleSelectedFiles(e.target.files)
                  e.target.value = ''
                }}
              />
            </div>
          </div>

          {localErr && (
            <div
              data-testid="import-error-banner"
              className="rounded-md border border-[var(--err)]/40 bg-[var(--err)]/10 px-3 py-2 text-[12px] text-[var(--err)] flex items-start gap-2"
            >
              <AlertTriangle size={14} className="shrink-0 mt-0.5" />
              <span>{localErr}</span>
            </div>
          )}

          {loadingPreview && (
            <div className="text-center py-3 text-[var(--fg-2)]">
              {isZh ? '正在解析文件并执行 API 去重核对…' : 'Parsing files and checking duplicates against existing records…'}
            </div>
          )}

          {preview && !loadingPreview && (
            <div data-testid="import-preview-panel" className="space-y-3 rounded-md border border-[var(--border)] bg-[var(--surface-2)]/50 p-4">
              {preview.uid_mismatch && (
                <div
                  data-testid="import-uid-mismatch"
                  className="rounded border border-[var(--err)]/50 bg-[var(--err)]/10 px-3 py-2 text-[12px] text-[var(--err)] flex items-start gap-2"
                >
                  <AlertTriangle size={14} className="shrink-0 mt-0.5" />
                  <span>{preview.uid_error}</span>
                </div>
              )}

              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                <div className="rounded border border-[var(--border)] bg-[var(--surface)] px-3 py-2">
                  <div className="text-[11px] text-[var(--fg-3)]">{isZh ? '识别文件' : 'Files'}</div>
                  <div className="font-mono text-[15px] font-semibold text-[var(--fg)]">
                    {parsedFiles.length} / {preview.totals.files}
                  </div>
                </div>
                <div className="rounded border border-[var(--border)] bg-[var(--surface)] px-3 py-2">
                  <div className="text-[11px] text-[var(--fg-3)]">{isZh ? '预计新增' : 'New Rows'}</div>
                  <div className="font-mono text-[15px] font-semibold text-[var(--up)]">
                    +{preview.totals.new}
                  </div>
                </div>
                <div className="rounded border border-[var(--border)] bg-[var(--surface)] px-3 py-2">
                  <div className="text-[11px] text-[var(--fg-3)]">{isZh ? '自动去重跳过' : 'Duplicates'}</div>
                  <div className="font-mono text-[15px] font-semibold text-[var(--fg-2)]">
                    {preview.totals.duplicates}
                  </div>
                </div>
                <div className="rounded border border-[var(--border)] bg-[var(--surface)] px-3 py-2">
                  <div className="text-[11px] text-[var(--fg-3)]">{isZh ? '忽略空表/非核账' : 'Skipped Files'}</div>
                  <div className="font-mono text-[15px] font-semibold text-[var(--fg-3)]">
                    {skippedFiles.length}
                  </div>
                </div>
              </div>

              {Object.keys(preview.categories).length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {Object.entries(preview.categories).map(([key, stat]) => (
                    <span
                      key={key}
                      className="inline-flex items-center gap-1.5 rounded border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1 text-[11.5px]"
                    >
                      <span className="text-[var(--fg)] font-medium">{stat.label_zh}</span>
                      <span className="font-mono text-[var(--up)]">+{stat.new}</span>
                      {stat.duplicates > 0 && (
                        <span className="font-mono text-[var(--fg-3)]">({isZh ? '去重' : 'dup'} {stat.duplicates})</span>
                      )}
                    </span>
                  ))}
                </div>
              )}

              {visibleFiles.length > 0 && (
                <div className="space-y-1 max-h-[190px] overflow-y-auto border-t border-[var(--border)] pt-2">
                  {visibleFiles.map((f, idx) => (
                    <div
                      key={`${f.filename}-${idx}`}
                      className="flex flex-wrap items-center justify-between gap-2 text-[11.5px] py-1 border-b border-[var(--border)]/50 last:border-b-0"
                    >
                      <div className="min-w-0 truncate max-w-[340px]" title={f.filename}>
                        <span className="text-[var(--fg)]">{f.filename}</span>
                        {f.min_time_bj && f.max_time_bj && (
                          <span className="ml-2 font-mono text-[10.5px] text-[var(--fg-3)]">
                            {f.min_time_bj} ~ {f.max_time_bj}
                          </span>
                        )}
                      </div>
                      <div className="shrink-0 font-mono">
                        {f.status === 'parsed' ? (
                          <>
                            <span className="text-[var(--fg-2)] mr-2">{f.category_zh}</span>
                            <span className="text-[var(--up)]">+{f.new_rows}</span>
                            {f.duplicate_rows > 0 && (
                              <span className="text-[var(--fg-3)] ml-1.5">/{f.duplicate_rows} {isZh ? '重' : 'dup'}</span>
                            )}
                          </>
                        ) : (
                          <span className="text-[var(--fg-3)]">{f.reason || (isZh ? '已跳过' : 'Skipped')}</span>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}

              {skippedFiles.length > 0 && (
                <button
                  type="button"
                  onClick={() => setShowAllFiles(v => !v)}
                  className="text-[11.5px] text-[var(--fg-3)] hover:text-[var(--fg)] underline cursor-pointer"
                >
                  {showAllFiles
                    ? isZh
                      ? '收起已跳过的非核账/空文件'
                      : 'Hide skipped files'
                    : isZh
                      ? `查看已跳过的 ${skippedFiles.length} 个空文件/非核账文件`
                      : `Show ${skippedFiles.length} skipped files`}
                </button>
              )}

              <div className="flex items-center justify-end gap-2 pt-2 border-t border-[var(--border)]">
                {preview.committed ? (
                  <span className="inline-flex items-center gap-1.5 text-[var(--up)] font-medium">
                    <CheckCircle2 size={14} />
                    <span>{isZh ? '本批记录已写入账本' : 'Batch imported'}</span>
                  </span>
                ) : (
                  <button
                    type="button"
                    data-testid="import-commit-btn"
                    disabled={committing || preview.uid_mismatch || preview.totals.new === 0}
                    onClick={() => void handleCommit()}
                    className="otl-btn otl-btn-primary disabled:opacity-50"
                  >
                    {committing
                      ? isZh
                        ? '导入写入中…'
                        : 'Importing…'
                      : isZh
                        ? `确认导入 ${preview.totals.new} 条新记录`
                        : `Import ${preview.totals.new} New Rows`}
                  </button>
                )}
              </div>
            </div>
          )}

          {/* Previous import batches (one-click rollback) */}
          <div className="space-y-2 border-t border-[var(--border)] pt-3">
            <div className="text-[12px] font-medium text-[var(--fg-2)]">
              {isZh ? `历史导入批次（${batches.length}）` : `Import History (${batches.length})`}
            </div>
            {batches.length === 0 ? (
              <div className="text-[11.5px] text-[var(--fg-3)]">
                {isZh ? '暂无手动导入记录。' : 'No manual file imports yet.'}
              </div>
            ) : (
              <div className="space-y-1.5 max-h-[150px] overflow-y-auto">
                {batches.map(b => (
                  <div
                    key={b.batch_id}
                    data-testid={`import-batch-${b.batch_id}`}
                    className="flex flex-wrap items-center justify-between gap-2 rounded border border-[var(--border)] bg-[var(--surface-2)]/40 px-3 py-2 text-[11.5px]"
                  >
                    <div className="space-y-0.5 min-w-0">
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className="font-mono text-[var(--fg)]">{b.created_at_bj}</span>
                        <span className="font-mono text-[var(--up)]">+{b.new_count}</span>
                        {b.duplicate_count > 0 && (
                          <span className="font-mono text-[var(--fg-3)]">
                            ({isZh ? '去重' : 'dup'} {b.duplicate_count})
                          </span>
                        )}
                      </div>
                      {b.source_files?.length > 0 && (
                        <div className="text-[11px] text-[var(--fg-3)] truncate max-w-[420px]">
                          {b.source_files.join(', ')}
                        </div>
                      )}
                    </div>
                    <button
                      type="button"
                      data-testid={`rollback-batch-${b.batch_id}`}
                      disabled={rollingBackId === b.batch_id}
                      onClick={() => void handleRollback(b.batch_id)}
                      className="otl-btn inline-flex items-center gap-1 text-[var(--fg-2)] hover:text-[var(--err)]"
                    >
                      <RotateCcw size={11} />
                      <span>{rollingBackId === b.batch_id ? (isZh ? '撤销中…' : 'Undoing…') : isZh ? '撤销' : 'Undo'}</span>
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}
    </FloatingModal>
  )
}
