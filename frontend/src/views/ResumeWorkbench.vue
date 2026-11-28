<template>
  <section class="page resume-page" data-testid="resume-workbench">
    <header class="page-head">
      <div>
        <h2>不合格处置 · 复工办理</h2>
        <p class="page-desc">
          先查被冻结的工序记录，再按复查结论做复工筛选；筛选结果只放行当前申请中已复查通过的实际工序。
          班组领到复工回执后可重开旧回执核对，并推进生成真实工序草稿。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" data-testid="refresh-resume" type="button" @click="refreshAll">刷新</button>
      </div>
    </header>

    <div class="stat-row">
      <article class="stat-card">
        <span class="stat-label">被冻结记录</span>
        <strong class="stat-value" data-testid="frozen-count">{{ frozenRecords.length }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">可复工工序</span>
        <strong class="stat-value" data-testid="candidate-count">{{ candidates.length }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">复工回执</span>
        <strong class="stat-value" data-testid="receipt-count">{{ receipts.length }}</strong>
      </article>
    </div>

    <!-- ① 被冻结记录：不合格处置能查到，但不再从这里直接“放行” -->
    <div class="panel" data-testid="frozen-panel">
      <h3>被冻结的工序记录</h3>
      <div class="query-bar">
        <label>
          <span>批次号</span>
          <input v-model="batchNo" data-testid="frozen-batch" placeholder="如 BATCH-000001" />
        </label>
        <label>
          <span>复查结论</span>
          <input v-model="recheckConclusion" data-testid="recheck-conclusion"
                 placeholder="如 复查合格，同意复工" />
        </label>
        <button class="btn primary" data-testid="screen-resume" type="button" @click="doScreen">
          复工筛选
        </button>
      </div>
      <table class="data-table">
        <thead>
          <tr>
            <th>工序</th><th>记录ID</th><th>登记编号</th><th>状态</th>
            <th>支路</th><th>冻结缺陷</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in frozenRecords" :key="`${row.process_module}-${row.id}`"
              :data-testid="`frozen-row-${row.id}`">
            <td>{{ processNames[row.process_module] || row.process_module }}</td>
            <td>{{ row.id }}</td>
            <td>{{ row['登记编号'] || '—' }}</td>
            <td>{{ row.status }}</td>
            <td>{{ row.branch }}</td>
            <td>{{ (row.freeze_defect_ids || []).join('、') }}</td>
          </tr>
          <tr v-if="!frozenRecords.length">
            <td colspan="6" class="empty-state">该批次没有被冻结的工序记录</td>
          </tr>
        </tbody>
      </table>
      <p class="hint">
        提示：从这里只能查看冻结明细；可复工的工序必须走“复工筛选”，并按筛选结果办理复工申请与回执。
      </p>
    </div>

    <!-- ② 复工筛选：只放行当前申请里已复查通过的实际工序记录 -->
    <div class="panel" data-testid="screening-panel">
      <h3>复工筛选结果</h3>
      <p class="hint" v-if="screeningNote">{{ screeningNote }}</p>
      <table class="data-table">
        <thead>
          <tr>
            <th>工序</th><th>记录ID</th><th>批次</th><th>支路</th>
            <th>关联缺陷</th><th>复查结论</th><th>办理</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in candidates" :key="`${item.module}-${item.entry_id}-${item.defect_id}`"
              :data-testid="`candidate-${item.entry_id}`">
            <td>{{ item.module_name }}</td>
            <td>{{ item.entry_id }}</td>
            <td>{{ item.batch_no }}</td>
            <td>{{ item.branch }}</td>
            <td>#{{ item.defect_id }}</td>
            <td>{{ item.recheck_conclusion }}</td>
            <td class="row-actions">
              <button class="link" type="button"
                      :data-testid="`apply-resume-${item.entry_id}`"
                      @click="applyAndOpen(item)">
                发起复工申请
              </button>
            </td>
          </tr>
          <tr v-if="!candidates.length">
            <td colspan="7" class="empty-state">
              没有可复工的工序：需要缺陷已关闭、复查通过，且该工序仍处于冻结状态
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- ③ 复工回执：班组重开旧回执核对，并推进生成真实工序草稿 -->
    <div class="panel" data-testid="receipt-panel">
      <h3>复工回执与工序推进</h3>
      <p class="hint">同一回执重复推进只形成一张后续草稿；若推进前新缺陷已登记，旧回执会被拦住。</p>
      <table class="data-table">
        <thead>
          <tr>
            <th>回执</th><th>工序</th><th>记录ID</th><th>缺陷</th>
            <th>状态</th><th>已生成草稿</th><th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="receipt in receipts" :key="receipt.id" :data-testid="`receipt-row-${receipt.id}`">
            <td>#{{ receipt.id }}</td>
            <td>{{ processNames[receipt.工序模块] || receipt.工序模块 }}</td>
            <td>{{ receipt.工序记录ID }}</td>
            <td>#{{ receipt.缺陷记录ID }}</td>
            <td :data-testid="`receipt-status-${receipt.id}`">{{ receipt.状态 }}</td>
            <td data-testid="`receipt-draft-${receipt.id}`">
              {{ receipt.生成草稿ID != null ? `#${receipt.生成草稿ID}` : '无' }}
            </td>
            <td class="row-actions">
              <button class="link" type="button" :data-testid="`reopen-receipt-${receipt.id}`"
                      @click="reopenReceipt(receipt.id)">重开旧回执</button>
              <button class="link" type="button" :data-testid="`advance-receipt-${receipt.id}`"
                      @click="advance(receipt.id)">按回执推进</button>
            </td>
          </tr>
          <tr v-if="!receipts.length">
            <td colspan="7" class="empty-state">还没有复工回执</td>
          </tr>
        </tbody>
      </table>

      <div v-if="receiptDetail" class="receipt-detail" data-testid="receipt-detail">
        <h4>回执 #{{ receiptDetail.entry.id }} 核对结果</h4>
        <dl>
          <dt>回执状态</dt>
          <dd data-testid="detail-receipt-status">{{ receiptDetail.entry.状态 }}</dd>
          <dt>已办实际草稿</dt>
          <dd data-testid="detail-draft">
            {{ receiptDetail.draft ? `#${receiptDetail.draft.id}（${processNames[receiptDetail.entry.生成草稿模块 || ''] || receiptDetail.entry.生成草稿模块} · ${receiptDetail.draft.status}）` : '无' }}
          </dd>
          <dt>新缺陷编号</dt>
          <dd data-testid="detail-pending">
            <span v-if="!receiptDetail.pending_defects.length">无</span>
            <span v-for="p in receiptDetail.pending_defects" :key="p.defect_id" class="pending-tag">
              #{{ p.defect_id }} {{ p.缺陷类型 || '' }}（{{ p.status || '待处置' }}）
            </span>
          </dd>
          <dt>失效原因</dt>
          <dd>{{ receiptDetail.entry.失效原因 || '—' }}</dd>
        </dl>
      </div>
    </div>

    <!-- ④ 工序草稿：复工推进落下的真实草稿 -->
    <div class="panel" data-testid="draft-panel">
      <h3>复工生成的工序草稿</h3>
      <table class="data-table">
        <thead>
          <tr><th>工序模块</th><th>记录ID</th><th>登记编号</th><th>状态</th>
            <th>上游记录</th><th>复工回执</th></tr>
        </thead>
        <tbody>
          <tr v-for="draft in drafts" :key="`${draft.module}-${draft.id}`"
              :data-testid="`draft-${draft.module}-${draft.id}`">
            <td>{{ processNames[draft.module] || draft.module }}</td>
            <td>{{ draft.id }}</td>
            <td>{{ draft['登记编号'] || '—' }}</td>
            <td>{{ draft.status }}</td>
            <td>{{ draft['上游工序'] }}#{{ draft['上游记录ID'] }}</td>
            <td>{{ draft['复工回执ID'] != null ? `#${draft['复工回执ID']}` : '—' }}</td>
          </tr>
          <tr v-if="!drafts.length">
            <td colspan="6" class="empty-state">还没有通过复工回执生成的工序草稿</td>
          </tr>
        </tbody>
      </table>
    </div>

    <p v-if="errorMessage" class="error-text" data-testid="resume-error">{{ errorMessage }}</p>
    <p v-if="statusMessage" class="success-text" data-testid="resume-notice">{{ statusMessage }}</p>
  </section>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'

import { listEntries } from '@/api/backend-service'
import { fetchJson } from '@/api/client'
import {
  advanceWithReceipt,
  applyResume,
  fetchResumeReceipt,
  issueResumeReceipt,
  screenResume,
  type ReceiptDetail,
  type ResumeCandidate,
  type ResumeReceipt,
} from '@/api/pipeline-client'

const processNames: Record<string, string> = {
  picking: '鲜叶采摘', withering: '萎凋', fixing: '杀青', rolling: '揉捻',
  fermentation: '发酵', drying: '干燥', grading: '精制分级', blending: '拼配',
  packing: '包装', trace_code: '溯源码段', shipment: '发运交接',
}

const route = useRoute()
const batchNo = ref(typeof route.query.batch === 'string' ? route.query.batch : '')
const recheckConclusion = ref('')
const frozenRecords = ref<Record<string, any>[]>([])
const candidates = ref<ResumeCandidate[]>([])
const receipts = ref<ResumeReceipt[]>([])
const drafts = ref<{ module: string; id: number; [key: string]: any }[]>([])
const receiptDetail = ref<ReceiptDetail | null>(null)
const errorMessage = ref('')
const statusMessage = ref('')
const screeningNote = ref('')
// 同一次查找的“请求号”：重复点击筛选复用同一次查找结果，不会把别处结果混进来。
let screenRequestId = ''
let lastScreenKey = ''

function note(message: string) {
  errorMessage.value = ''
  statusMessage.value = message
}

function fail(error: unknown) {
  statusMessage.value = ''
  errorMessage.value = error instanceof Error ? error.message : String(error)
}

function freshRequestId(prefix: string): string {
  const stamp = Date.now()
  return `${prefix}-${stamp}`
}

async function refreshAll() {
  await Promise.all([loadFrozen(), loadReceipts(), loadDrafts()])
}

async function loadFrozen() {
  if (!batchNo.value) {
    frozenRecords.value = []
    return
  }
  try {
    const result = await fetchJson<{ items: Record<string, any>[] }>(
      `/api/pipeline/${encodeURIComponent(batchNo.value)}/frozen`)
    frozenRecords.value = (result.items || []).map((row) => ({
      ...row,
      branch: row.branch ?? '',
    }))
  } catch (error) {
    fail(error)
  }
}

async function loadReceipts() {
  try {
    const result = await fetchJson<{ items: ResumeReceipt[] }>('/api/pipeline/resume-receipts')
    receipts.value = result.items || []
  } catch {
    receipts.value = []
  }
}

async function loadDrafts() {
  const draftModules = ['picking', 'withering', 'fixing', 'rolling', 'fermentation',
    'drying', 'grading', 'blending', 'packing', 'trace_code', 'shipment']
  const found: { module: string; id: number; [key: string]: any }[] = []
  for (const module of draftModules) {
    try {
      const payload = await listEntries(module, {})
      for (const row of payload.items) {
        if (row['复工回执ID'] != null) {
          found.push({ ...row, module })
        }
      }
    } catch {
      break
    }
  }
  drafts.value = found
}

async function doScreen() {
  errorMessage.value = ''
  statusMessage.value = ''
  screeningNote.value = ''
  // 换了批次或复查条件就换一次请求号；同一条件重复点击沿用同一个，查回原结果。
  const screenKey = `${batchNo.value}|${recheckConclusion.value}`
  if (!screenRequestId || lastScreenKey !== screenKey) {
    screenRequestId = freshRequestId('screen-resume')
    lastScreenKey = screenKey
  }
  try {
    const result = await screenResume(batchNo.value, recheckConclusion.value, screenRequestId)
    candidates.value = result.candidates
    // 刷新一次冻结明细，让班组看到同一批次里仍停工的另一条支路。
    await loadFrozen()
    if (!result.candidates.length) {
      screeningNote.value = '本次筛选没有可复工的工序；请确认缺陷已关闭并复查通过、且该工序仍在冻结中。'
    }
  } catch (error) {
    fail(error)
  }
}

async function applyAndOpen(item: ResumeCandidate) {
  errorMessage.value = ''
  try {
    const apply = await applyResume({
      batch_no: item.batch_no,
      module: item.module,
      entry_id: item.entry_id,
      defect_id: item.defect_id,
      operator: '班组',
      request_id: freshRequestId(`apply-${item.entry_id}`),
    })
    const receipt = await issueResumeReceipt(apply.entry.id, {
      operator: '品控',
      request_id: freshRequestId(`receipt-${apply.entry.id}`),
    })
    await loadReceipts()
    note(`已领取复工回执 #${receipt.entry.id}（${processNames[item.module] || item.module}#${item.entry_id}）`)
  } catch (error) {
    fail(error)
  }
}

async function reopenReceipt(receiptId: number) {
  errorMessage.value = ''
  statusMessage.value = ''
  try {
    receiptDetail.value = await fetchResumeReceipt(receiptId)
    await loadReceipts()
    await loadDrafts()
  } catch (error) {
    fail(error)
  }
}

async function advance(receiptId: number) {
  errorMessage.value = ''
  try {
    const result = await advanceWithReceipt(receiptId, {
      operator: '班组',
      request_id: freshRequestId(`advance-${receiptId}`),
    })
    await Promise.all([loadReceipts(), loadDrafts()])
    if (receiptDetail.value?.entry.id === receiptId) {
      receiptDetail.value = await fetchResumeReceipt(receiptId)
    }
    note(result.message)
  } catch (error) {
    fail(error)
    // 被拦住时也重开一次回执，让班组立刻看到新缺陷编号与当前草稿状态。
    try {
      receiptDetail.value = await fetchResumeReceipt(receiptId)
      await Promise.all([loadReceipts(), loadDrafts()])
    } catch {
      // 保持原始错误信息
    }
  }
}

onMounted(refreshAll)
</script>

<style scoped>
.panel {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 14px 16px;
  margin-bottom: 14px;
}
.panel h3 { margin: 0 0 10px; font-size: 15px; }
.query-bar { display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; margin-bottom: 10px; }
.query-bar label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }
.query-bar input { padding: 6px 10px; border: 1px solid var(--border); border-radius: 6px; min-width: 200px; }
.hint { color: var(--muted); font-size: 12px; margin: 8px 0 0; }
.receipt-detail { margin-top: 12px; padding: 10px 12px; background: #f3f8ff; border-radius: 8px; }
.receipt-detail h4 { margin: 0 0 8px; font-size: 13px; }
.receipt-detail dl { display: grid; grid-template-columns: 110px 1fr; gap: 6px 10px; margin: 0; font-size: 12px; }
.receipt-detail dt { color: var(--muted); }
.receipt-detail dd { margin: 0; }
.pending-tag { display: inline-block; margin-right: 6px; padding: 1px 6px; background: #fde2e1; color: #b42318; border-radius: 4px; }
.success-text { color: #15803d; font-size: 13px; }
</style>
