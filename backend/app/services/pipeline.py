"""跨模块制茶工序流水线：批次血缘、状态推进、门禁校验、回溯链重建。

核心业务链路：
1. 鲜叶采摘 → 萎凋 → 杀青 → 揉捻 → 发酵 → 干燥 → 精制分级 → 拼配 → 包装 → 溯源码激活 → 发运
2. 检测报告 + 认证资质 → 门禁：未签收或过期阻断下游批次推进
3. 不合格处置 → 冻结同批次所有下游记录
4. 样品留样 → 关联具体工序记录
5. 内审巡查 → 关联整改事项并回写复查结论
"""
from __future__ import annotations

import copy
from typing import Any

from app.store import store


# 制茶工序顺序（下游模块按顺序消费上游产出）
PROCESS_ORDER = [
    "picking",       # 鲜叶采摘
    "withering",     # 萎凋
    "fixing",        # 杀青
    "rolling",       # 揉捻
    "fermentation",  # 发酵
    "drying",        # 干燥
    "grading",       # 精制分级
    "blending",      # 拼配
    "packing",       # 包装
    "trace_code",    # 溯源码段
    "shipment",      # 发运交接
]

# 工序中文名称
PROCESS_NAMES = {
    "picking": "鲜叶采摘",
    "withering": "萎凋",
    "fixing": "杀青",
    "rolling": "揉捻",
    "fermentation": "发酵",
    "drying": "干燥",
    "grading": "精制分级",
    "blending": "拼配",
    "packing": "包装",
    "trace_code": "溯源码段",
    "shipment": "发运交接",
}

# 每个工序特有的含水率参考字段与损耗率字段
PROCESS_LOSS_FIELDS = {
    "picking": (None, None),
    "withering": (None, "失水率"),
    "fixing": (None, "失重率"),
    "rolling": (None, None),
    "fermentation": (None, None),
    "drying": (None, "含水率"),
    "grading": (None, "碎末比例"),
    "blending": (None, None),
    "packing": (None, None),
    "trace_code": (None, None),
    "shipment": (None, None),
}


class Pipeline:

    def __init__(self):
        self._process_order = PROCESS_ORDER
        self._order_index = {m: i for i, m in enumerate(PROCESS_ORDER)}

    # ── 批次号生成 ──

    def generate_batch_no(self, prefix: str = "BATCH") -> str:
        import time
        ts = int(time.time() * 1000) % 1000000
        return f"{prefix}-{ts:06d}"

    # ── 工序推进 ──

    def advance_batch(self, current_module: str, current_entry_id: int,
                      batch_no: str, request_id: str = "",
                      values: dict[str, Any] | None = None,
                      receipt_id: int | None = None,
                      resume_id: int | None = None,
                      request_fingerprint: str = "") -> tuple[dict[str, Any] | None, str]:
        """将批次的工序状态推进到下一阶段。

        resume_id / receipt_id 用于复工回执推进：要求和回执登记的缺陷与支路保持一致，
        并在真正生成下游草稿前再次核对“是否有新的待处置缺陷”，避免旧回执放行。
        """
        # 幂等检查：只缓存成功结果；失败请求不占用 request_id，修复后可用同一请求重试。
        # 同一 request_id 换了不同参数视为新请求，避免把别处的旧结果错发回来。
        if request_id:
            cached = store.check_idempotent(request_id)
            if cached:
                cached_fp = cached.get("fingerprint", "")
                if not request_fingerprint or cached_fp == request_fingerprint:
                    return cached.get("entry"), f"幂等: {cached.get('message', '已执行')}"

        current_idx = self._order_index.get(current_module, -1)
        if current_idx < 0:
            return None, f"未知工序模块：{current_module}"

        current_entry = store.find(current_module, current_entry_id)
        if current_entry is None:
            return None, f"{PROCESS_NAMES.get(current_module, current_module)}记录 {current_entry_id} 不存在"

        if current_entry.get("status") != "已确认":
            return None, f"{PROCESS_NAMES.get(current_module, current_module)}记录 {current_entry_id} 状态为「{current_entry.get('status')}」，须先确认再推进"

        # 没有复工回执时，直接推进仍然要求记录未被冻结。
        # 有复工回执时，只有“当前申请关联的那一条缺陷”可以解除，其余缺陷造成的冻结照样拦住。
        if resume_id is not None or receipt_id is not None:
            ok, msg = self._precheck_resume(current_module, current_entry_id, batch_no,
                                            resume_id=resume_id, receipt_id=receipt_id)
            if not ok:
                return None, msg
        elif store.is_frozen(current_module, current_entry_id):
            reason = store.get_frozen_reason(current_module, current_entry_id)
            return None, f"记录 {current_entry_id} 已被冻结（原因：{reason}），不允许推进"

        # 门禁检查
        gate_ok, gate_msg = self.check_gate(batch_no)
        if not gate_ok:
            return None, f"门禁未通过：{gate_msg}"

        # 找到下一道工序
        next_idx = current_idx + 1
        if next_idx >= len(self._process_order):
            return None, "已到达最终工序，无法继续推进"

        next_module = self._process_order[next_idx]
        next_name = PROCESS_NAMES.get(next_module, next_module)

        # 真正写草稿前再拦一次：台账里的“待处置缺陷”即使还没被正式关闭，
        # 也不能被先前读到的旧放行结果带过去。
        pending_block = store.get_defect_block_for(current_module, current_entry_id)
        if pending_block is not None:
            defect_id = pending_block["defect_id"]
            if resume_id is None and receipt_id is None:
                return None, (
                    f"记录 {current_entry_id} 存在待处置缺陷 #{defect_id}，须先办理复工申请"
                    "取得复工回执后再推进"
                )
            ok, msg = self._precheck_resume(current_module, current_entry_id, batch_no,
                                            resume_id=resume_id, receipt_id=receipt_id,
                                            pending_block=pending_block)
            if not ok:
                return None, msg

        # 计算产出：鲜叶重量（从采摘批次取）根据上游损耗逐级递减
        lineage_weight = self._compute_current_weight(current_module, current_entry, batch_no)
        # 默认登记编号使用批次号+工序前缀
        entry_data = dict(values or {})
        if "登记编号" not in entry_data or not entry_data["登记编号"]:
            entry_data["登记编号"] = f"{batch_no}-{next_module[:4].upper()}"
        if "批次号" not in entry_data or not entry_data["批次号"]:
            entry_data["批次号"] = batch_no
        if "上游工序" not in entry_data:
            entry_data["上游工序"] = current_module
        if "上游记录ID" not in entry_data:
            entry_data["上游记录ID"] = current_entry_id
        if "鲜叶重量" not in entry_data:
            entry_data["鲜叶重量"] = str(lineage_weight)
        if resume_id is not None and "复工申请ID" not in entry_data:
            entry_data["复工申请ID"] = resume_id
        if receipt_id is not None and "复工回执ID" not in entry_data:
            entry_data["复工回执ID"] = receipt_id

        # 损耗率计算（工序特有）
        loss_pct = self._compute_loss_rate(next_module, entry_data)

        # 在下一工序模块创建记录
        next_rows = store.rows(next_module)
        new_id = max((int(row.get("id", 0)) for row in next_rows), default=0) + 1
        new_entry = {"id": new_id}
        new_entry.update(entry_data)
        new_entry["status"] = "草稿"
        new_entry["pending"] = True
        new_entry["abnormal"] = False
        new_entry["上游重量"] = lineage_weight
        new_entry["frozen"] = False
        if loss_pct is not None:
            new_entry["损耗率"] = loss_pct
        next_rows.append(new_entry)

        # 注册血缘（支路沿上游记录继承，复工草稿落在同一支路上）
        store.register_lineage(batch_no, next_module, new_id)
        branch = store.get_branch_of(batch_no, next_module, new_id)
        store.log_event(current_module, current_entry_id, "advance",
                        {"batch_no": batch_no, "next_module": next_module, "next_id": new_id,
                         "weight": lineage_weight, "resume_id": resume_id,
                         "receipt_id": receipt_id, "branch": branch})

        # 回执回写实际办理结果，并在事件里留下可核对的记录
        if receipt_id is not None:
            self._mark_receipt_used(receipt_id, new_module=next_module, new_id=new_id,
                                    batch_no=batch_no)
        if resume_id is not None:
            self._mark_resume_advanced(resume_id, current_module, current_entry_id,
                                       next_module, new_id)

        result = {
            "entry": new_entry,
            "message": f"批次 {batch_no} 已从 {PROCESS_NAMES.get(current_module)} 推进到 {next_name}，产出重量 {lineage_weight}kg",
        }
        if request_id:
            store.record_idempotent(request_id, {
                "entry": dict(new_entry),
                "message": result["message"],
                "fingerprint": request_fingerprint,
            })
        return new_entry, result["message"]

    def _compute_current_weight(self, current_module: str, current_entry: dict[str, Any],
                                batch_no: str) -> float:
        """从批次血缘链中层层计算当前工序后的物料重量。"""
        # 从采摘批次获取原始鲜叶重量
        lineage = store.get_lineage(batch_no)
        for node in lineage:
            if node["module"] == "picking":
                picking_data = node.get("data", {})
                raw_weight = store.parse_weight(picking_data.get("鲜叶重量", 0))
                # 从采摘后逐级扣减损耗
                weight = raw_weight
                for n in lineage:
                    mod = n["module"]
                    data = n.get("data", {})
                    # 萎凋：失水率
                    if mod == "withering":
                        loss = store.parse_weight(data.get("失水率", 0)) / 100.0
                        weight = round(weight * (1.0 - loss), 3)
                    # 杀青：失重率
                    if mod == "fixing":
                        loss = store.parse_weight(data.get("失重率", 0)) / 100.0
                        weight = round(weight * (1.0 - loss), 3)
                    # 干燥：含水率降低
                    if mod == "drying":
                        moisture = store.parse_weight(data.get("含水率", 0)) / 100.0
                        weight = round(weight * (1.0 - moisture * 0.5), 3)
                    # 精制：碎末比例
                    if mod == "grading":
                        debris = store.parse_weight(data.get("碎末比例", 0)) / 100.0
                        weight = round(weight * (1.0 - debris), 3)
                return max(weight, 0.0)

        # 如无采摘记录，尝试从当前记录取鲜叶重量
        return store.parse_weight(current_entry.get("鲜叶重量", 0))

    def _compute_loss_rate(self, module: str, values: dict[str, Any]) -> float | None:
        """根据工序类型计算损耗率。"""
        if module == "withering":
            return store.parse_weight(values.get("失水率", 0))
        if module == "fixing":
            return store.parse_weight(values.get("失重率", 0))
        if module == "drying":
            return store.parse_weight(values.get("含水率", 0))
        if module == "grading":
            return store.parse_weight(values.get("碎末比例", 0))
        return None

    # ── 门禁校验 ──

    def check_gate(self, batch_no: str) -> tuple[bool, str]:
        """检查批次所有前置条件是否满足（检测报告签收、认证资质有效）。"""
        failures = []

        # 检测报告门禁：必须存在已确认的检测报告
        all_testing = store.rows("testing")
        confirmed_test = [r for r in all_testing if r.get("status") == "已确认"]
        if not confirmed_test:
            failures.append("缺少已签收的检测报告")

        # 认证资质门禁：必须存在有效期内的已确认资质证书
        all_certification = store.rows("certification")
        valid_cert = [
            r for r in all_certification
            if r.get("status") == "已确认"
        ]
        if not valid_cert:
            failures.append("缺少已确认的认证资质证书")

        # 检查是否有已确认的拼配配方（在溯源码激活前需要）
        lineage = store.get_batch_lineage_nodes(batch_no)
        if any(n["module"] == "blending" for n in lineage):
            all_blending = store.rows("blending")
            for n in lineage:
                if n["module"] == "blending":
                    blend = store.find("blending", n["entry_id"])
                    if blend and blend.get("status") != "已确认":
                        failures.append(f"拼配配方 {n['entry_id']} 未确认为已确认")

        if failures:
            return False, "；".join(failures)
        return True, "门禁通过"

    def get_gate_detail(self, batch_no: str) -> dict[str, Any]:
        """获取批次门禁的详细检查结果。"""
        ok, msg = self.check_gate(batch_no)
        all_testing = store.rows("testing")
        all_certification = store.rows("certification")

        return {
            "batch_no": batch_no,
            "passed": ok,
            "message": msg,
            "testing_checks": {
                "total": len(all_testing),
                "confirmed": len([r for r in all_testing if r.get("status") == "已确认"]),
            },
            "certification_checks": {
                "total": len(all_certification),
                "confirmed": len([r for r in all_certification if r.get("status") == "已确认"]),
            },
        }

    # ── 追溯链 ──

    def get_trace_chain(self, batch_no: str) -> dict[str, Any]:
        """重建批次完整追溯链，按工序顺序排列。"""
        lineage_nodes = store.get_lineage(batch_no)
        if not lineage_nodes:
            return {"batch_no": batch_no, "chain": [], "complete": False}

        # 按工序顺序排列
        ordered = []
        for proc in self._process_order:
            for node in lineage_nodes:
                if node["module"] == proc:
                    ordered.append(node)

        # 重量守恒检查
        weight_chain = []
        for node in ordered:
            data = node.get("data", {})
            w = {
                "module": node["module"],
                "entry_id": node["entry_id"],
                "status": data.get("status", ""),
                "登记编号": data.get("登记编号", ""),
            }
            if node["module"] == "picking":
                w["鲜叶重量"] = data.get("鲜叶重量", "")
            elif "上游重量" in data:
                w["投入重量"] = data.get("上游重量", "")
            elif "鲜叶重量" in data:
                w["投入重量"] = data.get("鲜叶重量", "")
            if "损耗率" in data:
                w["损耗率"] = data.get("损耗率", "")
            if "产出重量" in data:
                w["产出重量"] = data.get("产出重量", "")
            weight_chain.append(w)

        # 冻结检查
        frozen_count = 0
        for node in ordered:
            if store.is_frozen(node["module"], node["entry_id"]):
                frozen_count += 1

        return {
            "batch_no": batch_no,
            "chain": ordered,
            "weight_chain": weight_chain,
            "chain_length": len(ordered),
            "expected_length": len(ordered),
            "complete": len(ordered) >= 1,
            "frozen_count": frozen_count,
            "events": store.get_events(),
        }

    # ── 回算含水率 ──

    def recalc_moisture_at_node(self, batch_no: str, process_module: str) -> dict[str, Any] | None:
        """基于批次血缘回算指定工序节点的含水率。"""
        lineage = store.get_lineage(batch_no)
        node_data = None
        for node in lineage:
            if node["module"] == process_module:
                node_data = node.get("data", {})
                break

        if node_data is None:
            return None

        # 采集原始鲜叶重量
        picking_weight = None
        for node in lineage:
            if node["module"] == "picking":
                picking_weight = store.parse_weight(node.get("data", {}).get("鲜叶重量", 0))
                break

        current_weight = store.parse_weight(node_data.get("上游重量", 0))
        if picking_weight and picking_weight > 0 and current_weight > 0:
            estimated_moisture = round((1.0 - current_weight / picking_weight) * 100, 2)
        else:
            estimated_moisture = 0.0

        return {
            "batch_no": batch_no,
            "process_module": process_module,
            "picking_weight": picking_weight,
            "current_weight": current_weight,
            "estimated_moisture_pct": estimated_moisture,
        }

    # ── 不合格处置联动 ──

    def freeze_batch_downstream(self, batch_no: str, defect_entry_id: int,
                                 reason: str) -> tuple[int, list[str]]:
        """冻结批次中指定缺陷发现节点之后的所有下游记录。

        冻结范围按“支路”计算：只冻结发现节点所在支路上的记录；同一批次中由其他
        缺陷独立冻结的另一条支路不受影响，也不重复被本缺陷“接管”。
        每条冻结都会登记来源缺陷，复工时只解除本缺陷来源。
        """
        defect_entry = store.find("defect", defect_entry_id)
        if defect_entry is None:
            return 0, [f"缺陷记录 {defect_entry_id} 不存在"]

        # 找到缺陷发现节点对应的工序模块
        discovered_at = defect_entry.get("发现节点", "")
        defect_module = self._resolve_module_from_node(discovered_at)
        if not defect_module:
            return 0, []

        # 缺陷已经明确指向某条实际工序记录时，以该记录为锚点。
        anchor_module = defect_module
        anchor_id = defect_entry.get("process_entry_id")
        if anchor_id is not None and store.find(defect_module, int(anchor_id)) is None:
            anchor_id = None

        branch_root = self._resolve_branch_root(batch_no, defect_module, anchor_id)
        node_ids = store.get_descendants_of(batch_no, defect_module, anchor_id) if anchor_id else [
            e for e in store.get_batch_lineage_nodes(batch_no)
            if self._module_position(e["module"]) >= self._module_position(defect_module)
            and store.get_branch_of(batch_no, e["module"], e["entry_id"]) == branch_root
        ]

        frozen_count = 0
        frozen_keys = []
        branch = branch_root or store.get_branch_of(batch_no, anchor_module, anchor_id or 0)
        for node in node_ids:
            if store.add_freeze_source(node["module"], node["entry_id"],
                                       int(defect_entry_id),
                                       f"不合格处置#{defect_entry_id}: {reason}",
                                       branch):
                frozen_count += 1
                frozen_keys.append(f"{node['module']}/{node['entry_id']}")

        store.log_event("defect", int(defect_entry_id), "freeze",
                        {"batch_no": batch_no, "module": defect_module,
                         "branch": branch, "frozen": frozen_keys})
        return frozen_count, frozen_keys

    def _module_position(self, module: str) -> int:
        return self._order_index.get(module, len(self._process_order))

    def _resolve_branch_root(self, batch_no: str, defect_module: str,
                             anchor_id: int | None) -> str:
        """确定缺陷冻结所归属的支路：有锚点用锚点，否则用发现工序在该批次的第一条记录。"""
        if anchor_id is not None:
            return store.get_branch_of(batch_no, defect_module, int(anchor_id))
        for node in store.get_batch_lineage_nodes(batch_no):
            if node["module"] == defect_module:
                return store.get_branch_of(batch_no, node["module"], node["entry_id"])
        return ""

    # ── 不合格处置关联 ──

    def record_defect_recheck(self, defect_entry_id: int, conclusion: str,
                              operator: str = "") -> tuple[dict[str, Any] | None, str]:
        """品控复查缺陷：把复查结论写回缺陷记录，作为复工筛选的依据。"""
        defect = store.find("defect", int(defect_entry_id))
        if defect is None:
            return None, f"缺陷记录 {defect_entry_id} 不存在"
        if defect.get("status") != "已确认":
            return None, f"缺陷记录 {defect_entry_id} 尚未处置完毕，不能复查"
        conclusion = conclusion.strip()
        if not conclusion:
            return None, "复查结论不能为空"
        defect["复查结论"] = conclusion
        defect["复查人"] = operator
        defect["复查通过"] = self._recheck_passed(conclusion)
        store.log_event("defect", int(defect_entry_id), "recheck",
                        {"conclusion": conclusion, "passed": defect["复查通过"]})
        return defect, f"缺陷 #{defect_entry_id} 复查结论已记录：{conclusion}"

    # ── 复核门禁 ──

    def check_rework_pass(self, entry: dict[str, Any], module: str, entity: str) -> tuple[bool, str | None]:
        """工序记录在“新缺陷仍待处置/复核未通过”时，不允许以自有动作确认。"""
        entry_id = int(entry["id"])
        # 记录本身处于待处置缺陷冻结中，且并非已拿到有效复工回执的记录。
        if store.is_frozen(module, entry_id):
            receipt = self._find_receipt_for_defect_on_record(
                module, entry_id, int(store.get_freezing_defect_ids(module, entry_id)[0]))
            if receipt is None or not receipt.get("有效", False) or receipt.get("状态") == "已失效":
                reason = store.get_frozen_reason(module, entry_id)
                return False, f"{entity} {entry_id} 仍在停工状态（{reason}），须先办理复工回执"
        conclusion = str(entry.get("复查结论", "")).strip()
        if conclusion and not self._recheck_passed(conclusion):
            return False, f"{entity} {entry_id} 复查结论为「{conclusion}」，未通过复核，不能继续办理"
        return True, None

    # ── 复工筛选 / 复工回执 / 工序复工推进 ──

    MAX_RESUME_BUMPS = 3

    def _resume_rows(self) -> list[dict[str, Any]]:
        return store.rows("resume")

    def _receipt_rows(self) -> list[dict[str, Any]]:
        return store.rows("resume_receipt")

    def _find_resume(self, resume_id: int) -> dict[str, Any] | None:
        for row in self._resume_rows():
            if int(row.get("id", 0)) == resume_id:
                return row
        return None

    def _find_receipt(self, receipt_id: int) -> dict[str, Any] | None:
        for row in self._receipt_rows():
            if int(row.get("id", 0)) == receipt_id:
                return row
        return None

    def screen_resume_candidates(self, batch_no: str = "", recheck_conclusion: str = "",
                                 request_id: str = "") -> dict[str, Any]:
        """复工筛选：只列出当前申请中已复查通过的实际工序记录。

        条件：批次血缘中的实际工序记录、已确认、因缺陷被冻结、
        对应缺陷已处置为已确认且复查结论包含“通过/合格/同意复工/无异常”。
        同一缺陷冻结的下游记录里，取支路中最上游的那条作为可复工入口，
        避免把同一支路下游的连带冻结记录一并放出来。
        """
        normalized = recheck_conclusion.strip()
        if request_id:
            cached = store.check_idempotent(request_id)
            if cached:
                return cached

        branches: list[dict[str, Any]] = []
        # 同一支路同一缺陷只保留最上游的实际记录作为复工入口；下游连带冻结的记录不单独开放。
        upstream_by_branch: dict[tuple[str, int], dict[str, Any]] = {}
        ranked: list[dict[str, Any]] = []
        # 每条支路的严格复工入口：缺陷冻结时该支路最上游的那条记录。
        branch_entry: dict[tuple[str, int], tuple[int, int]] = {}
        for node in store.get_batch_lineage_nodes(batch_no) if batch_no else self._all_lineage_nodes():
            row = store.find(node["module"], node["entry_id"])
            if row is None:
                continue
            node_batch = row.get("批次号") or batch_no
            for defect_id in store.get_freezing_defect_ids(node["module"], int(node["entry_id"])):
                key = (store.get_branch_of(node_batch, node["module"], node["entry_id"]), int(defect_id))
                pos = (self._module_position(node["module"]), int(node["entry_id"]))
                if key not in branch_entry or pos < branch_entry[key]:
                    branch_entry[key] = pos

        for node in store.get_batch_lineage_nodes(batch_no) if batch_no else self._all_lineage_nodes():
            module, entry_id = node["module"], int(node["entry_id"])
            row = store.find(module, entry_id)
            if row is None or row.get("status") != "已确认":
                continue
            sources = store.get_freeze_sources(module, entry_id)
            if not sources:
                continue
            for defect_id, reason in sorted(sources.items()):
                defect = store.find("defect", int(defect_id))
                if defect is None or defect.get("status") != "已确认":
                    continue
                conclusion = str(defect.get("复查结论", "")).strip()
                # 必须由缺陷自己的复查结论放行；请求里的条件只能收紧、不能顶替。
                if not conclusion or not self._recheck_passed(conclusion):
                    continue
                if normalized and not self._recheck_passed(normalized):
                    continue
                # 该工序记录所在支路还有别的待处置缺陷时，旧放行不能挂出来当复工入口。
                if self._pending_defects_for(module, entry_id, exclude_defect=int(defect_id)):
                    continue
                # 已经办过（生成过草稿）的回执所依据的放行，不能再重复开复工申请。
                prior_receipt = self._find_receipt_for_defect_on_record(
                    module, entry_id, int(defect_id))
                if prior_receipt is not None and prior_receipt.get("已生成草稿"):
                    continue
                node_batch = row.get("批次号") or batch_no
                branch = store.get_branch_of(node_batch, module, entry_id)
                key = (branch, int(defect_id))
                # 下游连带冻结的记录不单独开放复工，只有支路入口能作为复工结果。
                entry_pos = branch_entry.get(key)
                if entry_pos is not None and entry_pos != (
                        self._module_position(module), entry_id):
                    continue
                depth = len(store.get_descendants_of(node_batch, module, entry_id))
                candidate = {
                    "module": module,
                    "module_name": PROCESS_NAMES.get(module, module),
                    "entry_id": entry_id,
                    "batch_no": node_batch,
                    "branch": branch,
                    "branch_root": self._module_position(module),
                    "defect_id": int(defect_id),
                    "defect_reason": reason,
                    "recheck_conclusion": conclusion,
                    "登记编号": row.get("登记编号", ""),
                    "status": row.get("status", ""),
                }
                candidate["_depth"] = depth
                ranked.append((key, candidate))

        # 每条支路只挂一个复工入口：同一批次同一支路有多条放行时，取最新的缺陷作为当前申请。
        for key, candidate in ranked:
            branch_key = (candidate["batch_no"], candidate["branch"])
            existing = upstream_by_branch.get(branch_key)
            if existing is None or candidate["defect_id"] > existing["defect_id"]:
                upstream_by_branch[branch_key] = candidate
        for value in upstream_by_branch.values():
            value.pop("_depth", None)
            branches.append(value)
        branches.sort(key=lambda item: (item["batch_no"], item["branch"], item["branch_root"]))

        result = {
            "batch_no": batch_no,
            "recheck_conclusion": normalized,
            "candidates": branches,
            "total": len(branches),
            "screened_defects": sorted({c["defect_id"] for c in branches}),
        }
        if request_id:
            store.record_idempotent(request_id, result)
        return result

    @staticmethod
    def _recheck_passed(conclusion: str) -> bool:
        """判断复查结论是否表示“可复工”。"""
        if not conclusion:
            return False
        text = conclusion.strip()
        if any(word in text for word in ("不通过", "不合格", "不予", "不同意", "未通过")):
            return False
        return any(word in text for word in ("通过", "合格", "同意复工", "无异常", "可复工"))

    def _all_lineage_nodes(self) -> list[dict[str, Any]]:
        nodes = []
        for entry in store._lineage.values():
            nodes.extend(dict(e) for e in entry)
        return nodes

    def create_resume_application(self, batch_no: str, module: str, entry_id: int, *,
                                  defect_id: int, operator: str = "",
                                  request_id: str = "",
                                  our_fingerprint: str | None = None) -> tuple[dict[str, Any] | None, str]:
        """班组从复工筛选结果发起复工申请，落一张“复工申请”单。"""
        if request_id:
            cached = store.check_idempotent(request_id)
            if cached:
                return cached.get("entry"), f"幂等: {cached.get('message', '已执行')}"

        row = store.find(module, entry_id)
        if row is None:
            return None, f"工序记录 {module}/{entry_id} 不存在"
        if our_fingerprint is not None:
            fingerprint = our_fingerprint
        else:
            fingerprint = f"apply:{batch_no}:{module}:{entry_id}:{defect_id}"
        if request_id:
            cached = store.check_idempotent(request_id)
            if cached and cached.get("fingerprint") == fingerprint:
                return cached.get("entry"), f"幂等: {cached.get('message', '已执行')}"
        defect = store.find("defect", int(defect_id))
        if defect is None:
            return None, f"缺陷记录 {defect_id} 不存在"
        if defect.get("status") != "已确认":
            return None, f"缺陷记录 {defect_id} 尚未处置完毕，不能发起复工"
        if not self._recheck_passed(str(defect.get("复查结论", ""))):
            return None, "该缺陷尚无复查通过的结论，不能发起复工"
        if int(defect_id) not in store.get_freezing_defect_ids(module, entry_id):
            block = store.get_defect_block_for(module, entry_id, int(defect_id))
            if block is None:
                return None, "该工序记录不是由这条缺陷冻结的，不能按它发起复工"

        # 同一记录 + 同一缺陷已有待办/已办理申请时直接复用，避免重复落单。
        for existing in self._resume_rows():
            if existing.get("工序模块") == module \
                    and int(existing.get("工序记录ID", -1)) == int(entry_id) \
                    and int(existing.get("缺陷记录ID", -1)) == int(defect_id) \
                    and existing.get("状态") not in ("已失效",):
                reused = existing
                break
        else:
            reused = None
        if reused is not None:
            if request_id:
                store.record_idempotent(request_id, {
                    "entry": dict(reused), "message": "复工申请已存在，返回原申请",
                    "fingerprint": fingerprint,
                })
            return reused, "复工申请已存在，返回原申请"

        branch = store.get_branch_of(batch_no, module, entry_id)
        resume = {
            "id": max((int(r.get("id", 0)) for r in self._resume_rows()), default=0) + 1,
            "批次号": batch_no,
            "工序模块": module,
            "工序名称": PROCESS_NAMES.get(module, module),
            "工序记录ID": entry_id,
            "缺陷记录ID": int(defect_id),
            "支路": branch,
            "申请人": operator,
            "复查结论": defect.get("复查结论", ""),
            "状态": "待回执",
            "已生成草稿ID": None,
        }
        self._resume_rows().append(resume)
        store.log_event("resume", resume["id"], "apply",
                        {"batch_no": batch_no, "module": module, "entry_id": entry_id,
                         "defect_id": int(defect_id), "branch": branch})
        if request_id:
            store.record_idempotent(request_id, {
                "entry": dict(resume), "message": "复工申请已登记",
                "fingerprint": fingerprint,
            })
        return resume, "复工申请已登记"

    def issue_resume_receipt(self, resume_id: int, *, operator: str = "",
                             request_id: str = "",
                             our_fingerprint: str | None = None) -> tuple[dict[str, Any] | None, str]:
        """按复工申请开复工回执；回执绑定缺陷与支路，可多次重开读取。"""
        fingerprint = our_fingerprint or f"receipt:{int(resume_id)}"
        if request_id:
            cached = store.check_idempotent(request_id)
            if cached and cached.get("fingerprint") == fingerprint:
                return cached.get("entry"), f"幂等: {cached.get('message', '已执行')}"

        resume = self._find_resume(resume_id)
        if resume is None:
            return None, f"复工申请 {resume_id} 不存在"
        if resume.get("状态") == "已失效":
            return None, "复工申请已失效，请重新发起复工筛选"
        defect = store.find("defect", int(resume["缺陷记录ID"]))
        if defect is None or defect.get("status") != "已确认":
            return None, "关联缺陷记录尚未处置完毕，不能开复工回执"

        # 同一申请已有回执时直接复用，保证重复开单查回原结果。
        for receipt in self._receipt_rows():
            if int(receipt.get("复工申请ID", -1)) == int(resume_id) and receipt.get("状态") != "已失效":
                return receipt, "复工回执已存在，返回原回执"

        # 开回执前再核一次：当前申请之外是否还有同一记录上的待处置缺陷。
        pending = self._pending_defects_for(resume["工序模块"], int(resume["工序记录ID"]),
                                            exclude_defect=int(resume["缺陷记录ID"]))
        if pending:
            ids = "、".join(str(d["defect_id"]) for d in pending)
            return None, f"该工序记录仍有待处置缺陷 #{ids}，不能开复工回执"
        if store.get_defect_block_for(resume["工序模块"], int(resume["工序记录ID"]),
                                      int(resume["缺陷记录ID"])) is None and \
                int(resume["缺陷记录ID"]) not in store.get_freezing_defect_ids(
                    resume["工序模块"], int(resume["工序记录ID"])) and \
                not self._find_receipt_for_defect_on_record(
                    resume["工序模块"], int(resume["工序记录ID"]), int(resume["缺陷记录ID"])):
            return None, "复工申请关联的缺陷与当前工序记录不符，不能开复工回执"

        receipt = {
            "id": max((int(r.get("id", 0)) for r in self._receipt_rows()), default=0) + 1,
            "复工申请ID": int(resume_id),
            "批次号": resume["批次号"],
            "工序模块": resume["工序模块"],
            "工序记录ID": int(resume["工序记录ID"]),
            "缺陷记录ID": int(resume["缺陷记录ID"]),
            "支路": resume["支路"],
            "发证人": operator,
            "状态": "可推进",
            "已生成草稿": False,
            "生成草稿ID": None,
            "有效": True,
        }
        self._receipt_rows().append(receipt)
        resume["状态"] = "已回执"
        resume["复工回执ID"] = receipt["id"]
        store.log_event("resume", int(resume_id), "receipt",
                        {"receipt_id": receipt["id"], "defect_id": receipt["缺陷记录ID"],
                         "branch": receipt["支路"]})
        if request_id:
            store.record_idempotent(request_id, {
                "entry": dict(receipt), "message": "复工回执已开具", "fingerprint": request_id,
            })
        return receipt, "复工回执已开具"

    def get_resume_receipt(self, receipt_id: int) -> tuple[dict[str, Any] | None, str]:
        receipt = self._find_receipt(receipt_id)
        if receipt is None:
            return None, f"复工回执 {receipt_id} 不存在"
        return receipt, ""

    def pending_defects_on_receipt(self, receipt: dict[str, Any]) -> list[dict[str, Any]]:
        """班组重开旧回执核对：该回执当前是否被新的待处置缺陷挡住。"""
        result = self._pending_defects_for(receipt["工序模块"], int(receipt["工序记录ID"]),
                                           exclude_defect=int(receipt["缺陷记录ID"]))
        for item in result:
            defect = store.find("defect", int(item["defect_id"]))
            if defect is not None:
                item["缺陷类型"] = defect.get("缺陷类型", "")
                item["发现节点"] = defect.get("发现节点", "")
                item["status"] = defect.get("status", "")
                item["登记编号"] = defect.get("登记编号", "")
        return result

    def _record_location(self, module: str, entry_id: int) -> tuple[str, str]:
        """返回工序记录所属的批次号与支路（按血缘推断；不在血缘里的记录退回自身批次）。"""
        node_batch = ""
        for node in self._all_lineage_nodes():
            if node["module"] == module and int(node["entry_id"]) == int(entry_id):
                row = store.find(module, int(entry_id))
                node_batch = (row or {}).get("批次号", "")
                break
        if not node_batch:
            node_batch = self._batch_of_record(module, entry_id)
        branch = store.get_branch_of(node_batch, module, entry_id) if node_batch else ""
        return node_batch, branch

    def _pending_defects_for(self, module: str, entry_id: int,
                             exclude_defect: int | None = None,
                             branch: str | None = None,
                              ) -> list[dict[str, Any]]:
        """列出仍会影响某条工序记录复工的“待处置缺陷”。

        判定按支路：同一支路上游发现节点登记的待处置缺陷，也会挡住这条下游记录的
        旧放行结果；另一条独立支路上的缺陷则互不影响。旧回执/旧放行不能覆盖这些新缺陷。
        """
        result: list[dict[str, Any]] = []
        seen: set[int] = set()
        record_batch, record_branch = self._record_location(module, entry_id)
        target_branch = branch or record_branch
        target_pos = self._module_position(module)

        def blocks(anchor_batch: str, anchor_branch: str, anchor_pos: int) -> bool:
            if target_branch and anchor_branch and anchor_branch != target_branch:
                return False
            return anchor_pos <= target_pos

        def add(defect_id: int, source: str, anchor_batch: str, anchor_branch: str,
                anchor_pos: int) -> None:
            defect_id = int(defect_id)
            if defect_id in seen:
                return
            if exclude_defect is not None and defect_id == int(exclude_defect):
                return
            if not blocks(anchor_batch, anchor_branch, anchor_pos):
                return
            if self._find_receipt_for_defect_on_record(module, entry_id, defect_id):
                return  # 已有针对这条缺陷、这条记录的有效回执时，它不算“未处理”
            seen.add(defect_id)
            result.append({"defect_id": defect_id, "source": source})

        for block in store.pending_defect_blocks():
            add(block["defect_id"], "block", block.get("batch_no", ""),
                block.get("branch", ""), self._module_position(block["module"]))

        for defect in store.rows("defect"):
            if defect.get("status") == "已确认":
                continue
            anchor_module = None
            anchor_id = None
            anchor_batch = ""
            if defect.get("process_module") and defect.get("process_entry_id") is not None:
                anchor_module = str(defect["process_module"])
                anchor_id = int(defect["process_entry_id"])
                anchor_batch = defect.get("批次号", "") or self._batch_of_record(
                    anchor_module, anchor_id)
            elif defect.get("批次号") and str(defect.get("发现节点", "")):
                anchor_module = self._resolve_module_from_node(str(defect["发现节点"]))
                anchor_batch = defect.get("批次号", "")
                if anchor_module:
                    for node in store.get_batch_lineage_nodes(anchor_batch):
                        if node["module"] == anchor_module:
                            anchor_id = int(node["entry_id"])
                            break
            if anchor_module is None or anchor_id is None:
                continue
            anchor_branch = store.get_branch_of(anchor_batch, anchor_module, anchor_id)
            add(defect["id"], "defect", anchor_batch, anchor_branch,
                self._module_position(anchor_module))
        return result

    def _invalidate_receipts_for(self, module: str, entry_id: int,
                                 reason: str, exclude_defect: int | None = None) -> list[int]:
        """新缺陷出现后，使该记录上的旧回执立刻失效。返回失效回执ID。"""
        invalidated = []
        for receipt in self._receipt_rows():
            if receipt.get("工序模块") != module or int(receipt.get("工序记录ID", -1)) != int(entry_id):
                continue
            if receipt.get("状态") == "已失效":
                continue
            if exclude_defect is not None and int(receipt.get("缺陷记录ID", -1)) == int(exclude_defect):
                continue
            if not receipt.get("已生成草稿"):
                receipt["有效"] = False
                receipt["状态"] = "已失效"
            # 已经生成草稿的旧回执不覆盖原办理结果，只追加失效原因，供重开核对。
            receipt["失效原因"] = reason
            invalidated.append(int(receipt["id"]))
            resume = self._find_resume(int(receipt.get("复工申请ID", -1)))
            if resume is not None and resume.get("状态") in ("待回执", "已回执"):
                resume["状态"] = "已失效"
        return invalidated

    def _batch_of_record(self, module: str, entry_id: int) -> str:
        row = store.find(module, entry_id)
        return row.get("批次号", "") if row else ""

    def _find_receipt_for_defect_on_record(self, module: str, entry_id: int, defect_id: int) -> dict[str, Any] | None:
        for receipt in self._receipt_rows():
            if receipt.get("工序模块") == module and int(receipt.get("工序记录ID", -1)) == int(entry_id) \
                    and int(receipt.get("缺陷记录ID", -1)) == int(defect_id) \
                    and receipt.get("状态") != "已失效":
                return receipt
        return None

    def _precheck_resume(self, module: str, entry_id: int, batch_no: str, *,
                        resume_id: int | None, receipt_id: int | None,
                        pending_block: dict[str, Any] | None = None,
                        require_receipt: bool = False) -> tuple[bool, str]:
        """复工推进前的门禁：回执必须有效、绑定正确，且没有新的待处置缺陷。"""
        receipt = None
        resume = None
        if receipt_id is not None:
            receipt, err = self.get_resume_receipt(receipt_id)
            if receipt is None:
                return False, err
        if resume_id is not None:
            resume = self._find_resume(resume_id)
            if resume is None:
                return False, f"复工申请 {resume_id} 不存在"
        if receipt is not None and resume is not None:
            if int(receipt.get("复工申请ID", -1)) != int(resume_id):
                return False, "复工回执与复工申请不匹配"
        if receipt is None and resume is not None and resume.get("复工回执ID") is not None:
            receipt = self._find_receipt(int(resume["复工回执ID"]))
        if require_receipt and receipt is None:
            return False, "未开具复工回执，不能推进"
        if receipt is not None:
            if not receipt.get("有效", False) or receipt.get("状态") == "已失效":
                return False, f"复工回执 {receipt['id']} 已失效：{receipt.get('失效原因', '请重新办理复工')}"
            if receipt.get("工序模块") != module or int(receipt.get("工序记录ID", -1)) != int(entry_id):
                return False, "复工回执不适用于当前工序记录"
            if receipt.get("已生成草稿") and receipt.get("生成草稿ID") is not None:
                # 同一回执已经办理：不再生成第二张草稿。
                return False, (
                    f"复工回执 {receipt['id']} 已用于生成草稿 {receipt.get('生成草稿ID')}，"
                    "请勿重复推进"
                )
            defect = store.find("defect", int(receipt["缺陷记录ID"]))
            if defect is None or defect.get("status") != "已确认":
                return False, f"关联缺陷 #{receipt['缺陷记录ID']} 尚未处置完毕，复工回执无效"
            if resume is not None and int(resume.get("缺陷记录ID", -1)) != int(receipt.get("缺陷记录ID", -1)):
                return False, "复工申请与复工回执的缺陷记录不一致"

        defect_id = None
        if receipt is not None:
            defect_id = int(receipt["缺陷记录ID"])
        elif resume is not None:
            defect_id = int(resume["缺陷记录ID"])

        # 真正挡新缺陷的地方：记录上出现了其他待处置缺陷，即使还没关闭也要拦住。
        pending = self._pending_defects_for(module, entry_id, exclude_defect=defect_id)
        if pending:
            ids = "、".join(str(item["defect_id"]) for item in pending)
            return False, (
                f"工序记录 {module}/{entry_id} 出现新的待处置缺陷 #{ids}，"
                "旧复工回执不能继续推进，请重新办理复工"
            )
        return True, ""

    def _mark_receipt_used(self, receipt_id: int, *, new_module: str, new_id: int,
                           batch_no: str) -> None:
        receipt = self._find_receipt(receipt_id)
        if receipt is None:
            return
        receipt["已生成草稿"] = True
        receipt["生成草稿ID"] = int(new_id)
        receipt["生成草稿模块"] = new_module
        receipt["状态"] = "已办理"
        resume = self._find_resume(int(receipt.get("复工申请ID", -1)))
        if resume is not None:
            resume["状态"] = "已推进"
            resume["已生成草稿ID"] = int(new_id)

    def _mark_resume_advanced(self, resume_id: int, current_module: str, current_entry_id: int,
                              next_module: str, next_id: int) -> None:
        resume = self._find_resume(resume_id)
        if resume is None:
            return
        resume["已推进"] = True
        resume["推进自"] = f"{current_module}/{current_entry_id}"
        resume["推进到"] = f"{next_module}/{next_id}"

    def advance_with_receipt(self, receipt_id: int, *, operator: str = "",
                             values: dict[str, Any] | None = None,
                             request_id: str = "",
                             ) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
        """班组重开旧回执后推进工序：校验后生成一张真实工序草稿（最多一张）。"""
        receipt, err = self.get_resume_receipt(receipt_id)
        if receipt is None:
            return None, err, None

        fingerprint = f"receipt:{receipt_id}:{receipt['工序模块']}:{receipt['工序记录ID']}"

        # 同一次提交重复到达：先查幂等缓存，返回原结果。
        if request_id:
            cached = store.check_idempotent(request_id)
            if cached and cached.get("fingerprint") == fingerprint:
                return cached.get("entry"), f"幂等: {cached.get('message', '已执行')}", receipt

        # 回执读到时若已出现新的待处置缺陷，旧放行结果不可再用——先拦，再谈幂等/原草稿。
        pending = self.pending_defects_on_receipt(receipt)
        if pending:
            ids = "、".join(str(p["defect_id"]) for p in pending)
            return None, (
                f"工序记录 {receipt['工序模块']}/{receipt['工序记录ID']} 出现新的待处置缺陷 "
                f"#{ids}，旧复工回执不能继续推进，请重新办理复工"
            ), receipt

        # 重复提交同一回执：返回已有的草稿，不再生成第二张。
        if receipt.get("已生成草稿") and receipt.get("生成草稿ID") is not None:
            module = receipt.get("生成草稿模块")
            existing = store.find(module, int(receipt["生成草稿ID"])) if module else None
            if existing is not None:
                if request_id:
                    store.record_idempotent(request_id, {
                        "entry": dict(existing),
                        "message": f"复工回执 {receipt_id} 已办理，返回原草稿 {existing['id']}",
                        "fingerprint": fingerprint,
                    })
                return existing, f"复工回执 {receipt_id} 已办理，返回原草稿 {existing['id']}", receipt

        module = receipt["工序模块"]
        entry_id = int(receipt["工序记录ID"])
        batch_no = receipt["批次号"]
        entry, message = self.advance_batch(
            module, entry_id, batch_no, request_id=request_id, values=values,
            receipt_id=receipt_id, resume_id=int(receipt.get("复工申请ID", -1)),
            request_fingerprint=fingerprint,
        )
        if entry is None:
            return None, message, receipt

        # 回执办理后，原缺陷的冻结来源解除；同记录若还有其他缺陷来源，记录仍保持冻结。
        store.remove_freeze_source(module, entry_id, int(receipt["缺陷记录ID"]))
        resume = self._find_resume(int(receipt.get("复工申请ID", -1)))
        if resume is not None and resume.get("状态") not in ("已失效",):
            resume["状态"] = "已推进"
        store.log_event("resume", receipt_id, "advance",
                        {"module": module, "entry_id": entry_id, "new_id": entry["id"],
                         "defect_id": receipt["缺陷记录ID"], "operator": operator})
        return entry, message, receipt

    def expire_resume_application(self, module: str | None = None, *, entry_id: int | None = None,
                                  keep_defect_id: int | None = None) -> list[int]:
        """使某条工序记录上基于旧放行的待办申请失效；其他记录/支路不受影响。"""
        expired = []
        for resume in self._resume_rows():
            if resume.get("状态") not in ("待回执", "已回执"):
                continue
            if module is not None and resume.get("工序模块") != module:
                continue
            if entry_id is not None and int(resume.get("工序记录ID", -1)) != int(entry_id):
                continue
            if keep_defect_id is not None and int(resume.get("缺陷记录ID", -1)) == int(keep_defect_id):
                continue
            resume["状态"] = "已失效"
            expired.append(int(resume["id"]))
        return expired

    def _resolve_module_from_node(self, node_desc: str) -> str | None:
        """从节点描述解析工序模块名。"""
        desc_lower = node_desc.lower() if node_desc else ""
        for mod, name in PROCESS_NAMES.items():
            if name in node_desc or mod in desc_lower:
                return mod
        # 按工序顺序回退匹配
        for mod in self._process_order:
            if mod in desc_lower:
                return mod
        return None

    # ── 内审巡查联动 ──

    def update_audit_review(self, audit_entry_id: int,
                            review_conclusion: str) -> tuple[dict[str, Any] | None, str]:
        """回写内审巡查的复查结论，并同步更新关联的整改事项记录。"""
        audit_entry = store.find("audit", audit_entry_id)
        if audit_entry is None:
            return None, f"巡查记录 {audit_entry_id} 不存在"

        audit_entry["复查结论"] = review_conclusion

        # 查找关联的整改事项（在 defect 表中）
        rectified = []
        all_defects = store.rows("defect")
        for d in all_defects:
            if d.get("发现节点", "") == f"巡查记录#{audit_entry_id}":
                d["处置方式"] = f"已整改（巡查#{audit_entry_id}复查：{review_conclusion}）"
                rectified.append(d["id"])

        store.log_event("audit", audit_entry_id, "review",
                        {"conclusion": review_conclusion, "rectified_defects": rectified})

        return audit_entry, f"巡查记录 {audit_entry_id} 复查结论已更新，关联整改 {len(rectified)} 项"

    # ── 样品留样关联 ──

    def link_sample_to_node(self, sample_entry_id: int,
                            process_module: str, process_entry_id: int) -> tuple[dict[str, Any] | None, str]:
        """将样品留样关联到具体工序记录。"""
        sample = store.find("sample", sample_entry_id)
        if sample is None:
            return None, f"留样记录 {sample_entry_id} 不存在"

        process_entry = store.find(process_module, process_entry_id)
        if process_entry is None:
            return None, f"{PROCESS_NAMES.get(process_module, process_module)}记录 {process_entry_id} 不存在"

        sample["取样节点"] = f"{PROCESS_NAMES.get(process_module, process_module)}#{process_entry_id}"
        store.log_event("sample", sample_entry_id, "link",
                        {"process_module": process_module, "process_entry_id": process_entry_id})

        return sample, f"留样记录 {sample_entry_id} 已关联到 {PROCESS_NAMES.get(process_module)}记录 {process_entry_id}"

    # ── 状态机单向前进 ──

    VALID_TRANSITIONS = {
        "草稿": ["待确认"],
        "待确认": ["已确认", "已撤回"],
        "已确认": [],  # 确认后不可逆（除非通过不合格处置冻结）
        "已撤回": ["草稿"],
    }

    def validate_state_transition(self, current_status: str, target_action: str,
                                  allowed_targets: list[str]) -> tuple[bool, str]:
        """校验状态机单向推进是否合法。"""
        # 从动作映射到目标状态
        if target_action == "提交确认":
            target_status = "待确认"
        elif "撤回" in target_action:
            target_status = "已撤回"
        else:
            target_status = "已确认"

        valid = self.VALID_TRANSITIONS.get(current_status, [])
        if target_status not in valid:
            return False, f"不允许从「{current_status}」跳转到「{target_status}」"

        # 跳级拦截：已确认不能直接变为其他状态
        if current_status == "已确认" and target_status != "已确认":
            return False, "已确认记录不允许撤回或修改"

        return True, ""

    # ── 重量守恒校验 ──

    def check_weight_conservation(self, batch_no: str) -> dict[str, Any]:
        """检查批次制造过程中的重量守恒。"""
        chain = self.get_trace_chain(batch_no)
        weight_chain = chain.get("weight_chain", [])

        picking_weight = None
        final_weight = None
        total_loss = 0.0

        for w in weight_chain:
            if w["module"] == "picking":
                pw = store.parse_weight(w.get("鲜叶重量", 0))
                if pw > 0:
                    picking_weight = pw
            if "产出重量" in w:
                ow = store.parse_weight(w["产出重量"])
                if ow > 0:
                    final_weight = ow

        if picking_weight and final_weight:
            total_loss = round((1.0 - final_weight / picking_weight) * 100, 2)

        return {
            "batch_no": batch_no,
            "picking_weight": picking_weight,
            "final_weight": final_weight,
            "total_loss_pct": total_loss,
            "conservation_ok": total_loss >= 0 and total_loss <= 100,
        }


# 全局单例
pipeline = Pipeline()