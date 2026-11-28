"""不合格处置领域服务：记录缺陷、触发冻结、关联发现节点与处置方式。

复工链路的关键约定：
- 缺陷登记（草稿/待确认）时就占住它的发现节点，旧复工放行立刻失效；
- 关闭缺陷只冻结发现节点所在支路，同批次其他支路继续停工、互不接管；
- 复工筛选、复工回执、回执推进由 pipeline 统一实现，缺陷表负责记录与复查结论。
"""
from __future__ import annotations
from typing import Any
from app.services.base import BaseModuleService
from app.services.pipeline import pipeline
from app.store import store

class DefectService(BaseModuleService):
    MODULE = "defect"
    ENTITY = "缺陷记录"
    OPERATION_TERM = "关闭缺陷"
    LIST_FIELDS = ["缺陷类型", "发现节点", "处置方式", "责任人", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["缺陷类型", "发现节点", "处置方式", "责任人"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"关闭缺陷": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []

    VALID_DEFECT_TYPES = ["农残超标", "含水率不合格", "外形缺陷", "异味污染", "包装破损",
                          "标签错误", "重量不足", "霉菌污染", "异物混入", "仓储条件不达标"]

    def validate_entry(self, values: dict[str, Any]) -> list[str]:
        errors = []
        dtype = values.get("缺陷类型", "")
        if dtype not in self.VALID_DEFECT_TYPES:
            pass  # 允许自定义缺陷类型
        # 校验发现节点对应的工序记录存在
        process_module = values.get("process_module")
        process_entry_id = values.get("process_entry_id")
        if process_module and process_entry_id is not None:
            process_entry = store.find(process_module, int(process_entry_id))
            if process_entry is None:
                errors.append(f"发现节点工序记录 {process_module}/{process_entry_id} 不存在")
        return errors

    def _resolve_found_node(self, entry: dict[str, Any], values: dict[str, Any]) -> dict[str, Any] | None:
        """把缺陷解析到批次血缘里的一条真实工序记录（发现问题的那条）。"""
        batch_no = str(values.get("批次号") or entry.get("批次号") or "")
        if not batch_no:
            return None
        explicit_module = values.get("process_module") or entry.get("process_module")
        explicit_id = values.get("process_entry_id", entry.get("process_entry_id"))
        if explicit_module and explicit_id is not None:
            row = store.find(str(explicit_module), int(explicit_id))
            if row is not None:
                return {"module": str(explicit_module), "entry_id": int(explicit_id), "row": row}
        discovered = str(values.get("发现节点", entry.get("发现节点", "")))
        module = pipeline._resolve_module_from_node(discovered)
        if not module:
            return None
        # 未明确指向记录时：优先取当前仍在停工、尚未复查放行的记录作为发现节点；
        # 都放行/不冻结时退回该工序在批次里的第一条记录。
        candidate = None
        for node in store.get_batch_lineage_nodes(batch_no):
            if node["module"] != module:
                continue
            row = store.find(module, node["entry_id"])
            if row is None:
                continue
            if candidate is None:
                candidate = {"module": module, "entry_id": int(node["entry_id"]), "row": row}
            if store.is_frozen(module, int(node["entry_id"])):
                return {"module": module, "entry_id": int(node["entry_id"]), "row": row}
        return candidate

    def after_create(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        """新缺陷一登记就占住它的发现节点，避免旧放行结果被直接带过去。

        即便缺陷还停留在草稿/待确认、尚未“关闭缺陷”，只要它指向一条真实工序记录，
        这条记录上原有的复工申请与未办理回执就立即失效；后续推进会在写草稿前拦住。
        该占位同时把“发现的是哪条实际工序记录”锁定下来，关闭缺陷时按同一支路冻结。
        """
        node = self._resolve_found_node(entry, values)
        if node is not None:
            entry["批次号"] = str(values.get("批次号") or entry.get("批次号") or
                                 node["row"].get("批次号", ""))
            entry["process_module"] = node["module"]
            entry["process_entry_id"] = node["entry_id"]
            entry["支路"] = store.get_branch_of(entry["批次号"], node["module"], node["entry_id"])
            store.add_defect_block(
                int(entry["id"]),
                batch_no=entry["批次号"],
                branch=entry["支路"],
                module=node["module"],
                entry_id=node["entry_id"],
            )
            invalidated = pipeline._invalidate_receipts_for(
                node["module"], node["entry_id"],
                f"不合格处置#{entry['id']} 新登记待处置",
            )
            # 旧的复工申请一并作废，班组需要按新缺陷重新筛选、重开回执。
            pipeline.expire_resume_application(node["module"], entry_id=node["entry_id"])
            entry["失效复工回执"] = invalidated
        store.log_event("defect", entry["id"], "entry_block",
                        {"module": entry.get("process_module"),
                         "process_entry_id": entry.get("process_entry_id"),
                         "batch_no": entry.get("批次号", "")})

    def on_confirm(self, entry: dict[str, Any], action: str) -> tuple[bool, str | None]:
        """不合格处置确认时，自动冻结发现节点所在支路的下游记录。"""
        if action == "关闭缺陷":
            batch_no = entry.get("批次号", "") or str(entry.get("process_batch", ""))
            reason = entry.get("缺陷类型", "不合格")
            discovered = entry.get("发现节点", "")
            if not batch_no:
                node_row = store.find(str(entry.get("process_module", "")),
                                      int(entry.get("process_entry_id", -1))) \
                    if entry.get("process_module") and entry.get("process_entry_id") is not None else None
                if node_row is not None:
                    batch_no = node_row.get("批次号", "")
                    entry["批次号"] = batch_no
            if batch_no and discovered:
                count, keys = pipeline.freeze_batch_downstream(batch_no, int(entry["id"]), reason)
                entry["冻结记录数"] = count
                entry["冻结记录"] = keys
        return True, None

    def on_withdraw(self, entry: dict[str, Any], action: str) -> bool:
        """撤回缺陷即解除该缺陷的全部冻结来源与待处置占位。"""
        for module in store.module_names():
            for row in store.rows(module):
                if int(entry["id"]) in store.get_freezing_defect_ids(module, int(row.get("id", 0))):
                    store.remove_freeze_source(module, int(row["id"]), int(entry["id"]))
        store.remove_defect_block(int(entry["id"]))
        return True

    def get_defects_by_batch(self, batch_no: str) -> list[dict[str, Any]]:
        """获取指定批次的不合格处置记录。"""
        rows = store.rows(self.MODULE)
        return [r for r in rows if r.get("批次号") == batch_no]

    def get_open_defects(self) -> list[dict[str, Any]]:
        """获取所有未关闭的缺陷记录。"""
        return [r for r in store.rows(self.MODULE) if r.get("status") != "已确认"]

    def get_defects_by_node(self, process_module: str, process_entry_id: int) -> list[dict[str, Any]]:
        """获取关联到指定工序的不合格处置记录。"""
        rows = store.rows(self.MODULE)
        return [r for r in rows
                if r.get("process_module") == process_module
                and r.get("process_entry_id") is not None
                and int(r["process_entry_id"]) == int(process_entry_id)]

    def get_frozen_records(self, batch_no: str) -> list[dict[str, Any]]:
        """获取批次中被冻结的记录（含冻结来源缺陷），供不合格处置页面核对。"""
        lineage = store.get_batch_lineage_nodes(batch_no)
        frozen = []
        for node in lineage:
            if store.is_frozen(node["module"], node["entry_id"]):
                row = store.find(node["module"], node["entry_id"])
                if row:
                    record = dict(row)
                    record["freeze_defect_ids"] = store.get_freezing_defect_ids(
                        node["module"], node["entry_id"])
                    record["branch"] = store.get_branch_of(batch_no, node["module"], node["entry_id"])
                    frozen.append(record)
        return frozen
