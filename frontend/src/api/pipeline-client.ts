/** 跨模块流水线 API 客户端：批次追溯、工序推进、门禁检查。 */
import { fetchJson, request } from './client'

const API = '/api/pipeline'

export interface TraceNode {
  module: string
  entry_id: number
  data: Record<string, string | number>
}

export interface TraceChain {
  batch_no: string
  chain: TraceNode[]
  weight_chain: Record<string, any>[]
  chain_length: number
  complete: boolean
  frozen_count: number
}

export interface GateDetail {
  batch_no: string
  passed: boolean
  message: string
  testing_checks: { total: number; confirmed: number }
  certification_checks: { total: number; confirmed: number }
}

export interface WeightConservation {
  batch_no: string
  picking_weight: number
  final_weight: number
  total_loss_pct: number
  conservation_ok: boolean
}

export async function fetchTraceChain(batchNo: string): Promise<TraceChain> {
  return fetchJson<TraceChain>(`${API}/${batchNo}/trace`)
}

export async function advanceBatch(
  batchNo: string,
  currentModule: string,
  currentEntryId: number,
  requestId?: string
): Promise<{ ok: boolean; message: string; entry: Record<string, any> }> {
  const params = new URLSearchParams({
    current_module: currentModule,
    current_entry_id: String(currentEntryId),
  })
  if (requestId) params.set('request_id', requestId)
  return fetchJson(`${API}/${batchNo}/advance?${params.toString()}`)
}

export async function checkGate(batchNo: string): Promise<{ ok: boolean; detail: GateDetail }> {
  return fetchJson(`${API}/${batchNo}/gate`)
}

export async function checkWeightConservation(batchNo: string): Promise<{
  ok: boolean; detail: WeightConservation
}> {
  return fetchJson(`${API}/${batchNo}/weight-conservation`)
}

export async function recalcMoisture(
  batchNo: string,
  processModule: string
): Promise<{ ok: boolean; detail: Record<string, any> }> {
  return fetchJson(`${API}/${batchNo}/moisture-recalc?process_module=${processModule}`)
}

export async function freezeDownstream(
  batchNo: string,
  defectEntryId: number,
  reason: string
): Promise<{ ok: boolean; frozen_count: number; frozen_keys: string[] }> {
  const params = new URLSearchParams({
    defect_entry_id: String(defectEntryId),
    reason,
  })
  return fetchJson(`${API}/${batchNo}/freeze-downstream?${params.toString()}`)
}

export async function linkSample(
  sampleEntryId: number,
  processModule: string,
  processEntryId: number
): Promise<{ ok: boolean; message: string }> {
  const params = new URLSearchParams({
    process_module: processModule,
    process_entry_id: String(processEntryId),
  })
  const response = await request(
    `${API}/sample/${sampleEntryId}/link?${params.toString()}`,
    { method: 'POST' }
  )
  if (!response.ok) {
    throw new Error('SAMPLE_LINK_FAILED')
  }
  return response.json()
}

export async function updateAuditReview(
  auditEntryId: number,
  reviewConclusion: string
): Promise<{ ok: boolean; message: string }> {
  const response = await request(
    `${API}/audit/${auditEntryId}/review?review_conclusion=${encodeURIComponent(reviewConclusion)}`,
    { method: 'POST' }
  )
  if (!response.ok) {
    throw new Error('AUDIT_REVIEW_FAILED')
  }
  return response.json()
}

// ── 复工筛选 / 复工回执 / 工序复工推进 ──

export interface ResumeCandidate {
  module: string
  module_name: string
  entry_id: number
  batch_no: string
  branch: string
  branch_root: number
  defect_id: number
  defect_reason: string
  recheck_conclusion: string
  '登记编号'?: string
  status: string
}

export interface ResumeScreening {
  ok: boolean
  batch_no: string
  recheck_conclusion: string
  candidates: ResumeCandidate[]
  total: number
  screened_defects: number[]
}

export interface ResumeApplication {
  id: number
  批次号: string
  工序模块: string
  工序名称: string
  工序记录ID: number
  缺陷记录ID: number
  支路: string
  申请人: string
  复查结论: string
  状态: string
  已生成草稿ID?: number | null
  复工回执ID?: number | null
}

export interface ResumeReceipt {
  id: number
  复工申请ID: number
  批次号: string
  工序模块: string
  工序记录ID: number
  缺陷记录ID: number
  支路: string
  状态: string
  有效: boolean
  已生成草稿: boolean
  生成草稿ID: number | null
  生成草稿模块?: string
  失效原因?: string
}

export interface PendingDefect {
  defect_id: number
  缺陷类型?: string
  发现节点?: string
  status?: string
  登记编号?: string
}

export interface ReceiptDetail {
  ok: boolean
  entry: ResumeReceipt
  draft: Record<string, any> | null
  pending_defects: PendingDefect[]
}

export function screenResume(
  batchNo: string,
  recheckConclusion = '',
  requestId = ''
): Promise<ResumeScreening> {
  const params = new URLSearchParams()
  if (batchNo) params.set('batch_no', batchNo)
  if (recheckConclusion) params.set('recheck_conclusion', recheckConclusion)
  if (requestId) params.set('request_id', requestId)
  return fetchJson<ResumeScreening>(`${API}/resume-screening?${params.toString()}`)
}

export function applyResume(payload: {
  batch_no: string
  module: string
  entry_id: number
  defect_id: number
  operator?: string
  request_id?: string
}): Promise<{ ok: boolean; message: string; entry: ResumeApplication }> {
  return postJson(`${API}/resume-applications`, payload)
}

export function issueResumeReceipt(
  resumeId: number,
  payload: { operator?: string; request_id?: string } = {}
): Promise<{ ok: boolean; message: string; entry: ResumeReceipt }> {
  return postJson(`${API}/resume-applications/${resumeId}/receipt`, payload)
}

export function fetchResumeReceipt(receiptId: number): Promise<ReceiptDetail> {
  return fetchJson<ReceiptDetail>(`${API}/resume-receipts/${receiptId}`)
}

export function advanceWithReceipt(
  receiptId: number,
  payload: { values?: Record<string, any>; operator?: string; request_id?: string } = {}
): Promise<{ ok: boolean; message: string; entry: Record<string, any>; receipt: ResumeReceipt }> {
  return postJson(`${API}/resume-receipts/${receiptId}/advance`, payload)
}

export function recordDefectRecheck(
  defectId: number,
  conclusion: string,
  operator = ''
): Promise<{ ok: boolean; message: string; entry: Record<string, any> }> {
  return postJson(`${API}/defect/${defectId}/recheck`, { conclusion, operator })
}

async function postJson<T>(path: string, body: unknown): Promise<T> {
  const response = await request(path, { method: 'POST', body: JSON.stringify(body) })
  const payload = await response.json().catch(() => ({ ok: false, message: '接口返回无法解析' }))
  if (!response.ok) {
    throw new Error((payload as { message?: string; detail?: string }).detail
      || (payload as { message?: string }).message
      || `接口返回 ${response.status}`)
  }
  return payload as T
}