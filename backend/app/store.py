"""内存数据仓库：支持批次血缘、事件日志、状态冻结与幂等校验。

真实项目里这里会换成数据库访问层；当前实现只依赖标准库，保证克隆下来就能起。
"""
from __future__ import annotations

import copy
import time
from typing import Any

from app.seed import SEED_ROWS


class Store:
    def __init__(self) -> None:
        self._tables: dict[str, list[dict[str, Any]]] = {
            name: [dict(row) for row in rows] for name, rows in SEED_ROWS.items()
        }
        # 批次号 -> 跨模块记录引用列表，每项 {"module": str, "entry_id": int}
        self._lineage: dict[str, list[dict[str, Any]]] = {}
        # 事件日志：每项 {"ts": float, "module": str, "entry_id": int, "action": str, "detail": dict}
        self._events: list[dict[str, Any]] = []
        # 幂等请求缓存：request_id -> 上次执行结果
        self._idempotency: dict[str, dict[str, Any]] = {}
        # 冻结标记：被不合格处置关联的记录 id -> True
        self._frozen: dict[tuple[str, int], str] = {}
        # 冻结来源：记录 -> {缺陷记录ID: 原因}，用于区分同一批次不同缺陷造成的冻结。
        # 复工时只解除当前申请关联缺陷的来源，其他缺陷造成的冻结仍然保留。
        self._freeze_sources: dict[tuple[str, int], dict[int, str]] = {}
        # 冻结记录所属支路：记录 -> 支路标识
        self._freeze_branch: dict[tuple[str, int], str] = {}
        # 缺陷待处置占位：缺陷记录ID -> {"batch_no","branch","module","entry_id"}
        # 缺陷刚登记（草稿/待确认）尚未处置完毕时，即使还没走关闭缺陷，也要拦住旧的复工放行。
        self._defect_blocks: dict[int, dict[str, Any]] = {}
        # 初始化建种子血缘索引
        self._build_lineage_from_seed()
        # 复工申请与复工回执是新增模块，种子文件里允许缺省。
        self._tables.setdefault("resume", [])
        self._tables.setdefault("resume_receipt", [])

    # ── 表操作 ──

    def reset(self) -> None:
        """把仓库恢复到种子状态（测试与本地重放用）。"""
        self._tables = {name: [dict(row) for row in rows] for name, rows in SEED_ROWS.items()}
        self._tables.setdefault("resume", [])
        self._tables.setdefault("resume_receipt", [])
        self._lineage = {}
        self._events = []
        self._idempotency = {}
        self._frozen = {}
        self._freeze_sources = {}
        self._freeze_branch = {}
        self._defect_blocks = {}
        self._build_lineage_from_seed()

    def module_names(self) -> list[str]:
        return sorted(self._tables)

    def rows(self, module: str) -> list[dict[str, Any]]:
        return self._tables.setdefault(module, [])

    def find(self, module: str, entry_id: int) -> dict[str, Any] | None:
        for row in self.rows(module):
            if int(row.get("id", 0)) == entry_id:
                return row
        return None

    # ── 概览 ──

    def overview(self) -> dict[str, object]:
        modules: list[dict[str, object]] = []
        for name in self.module_names():
            rows = self.rows(name)
            modules.append({
                "name": name,
                "created": len(rows),
                "pending": sum(1 for row in rows if row.get("pending")),
                "abnormal": sum(1 for row in rows if row.get("abnormal")),
                "frozen": sum(1 for row in rows if row.get("frozen")),
            })
        cards = [
            {"label": "业务模块", "value": len(modules)},
            {"label": "今日新增", "value": sum(int(item["created"]) for item in modules)},
            {"label": "待处理", "value": sum(int(item["pending"]) for item in modules)},
            {"label": "异常量", "value": sum(int(item["abnormal"]) for item in modules)},
            {"label": "冻结数", "value": sum(int(item["frozen"]) for item in modules)},
        ]
        return {"cards": cards, "modules": modules}

    # ── 事件日志 ──

    def log_event(self, module: str, entry_id: int, action: str, detail: dict[str, Any] | None = None) -> None:
        self._events.append({
            "ts": time.time(),
            "module": module,
            "entry_id": entry_id,
            "action": action,
            "detail": detail or {},
        })

    def get_events(self, module: str | None = None, entry_id: int | None = None) -> list[dict[str, Any]]:
        result = self._events
        if module:
            result = [e for e in result if e["module"] == module]
        if entry_id is not None:
            result = [e for e in result if e["entry_id"] == entry_id]
        return result

    # ── 批次血缘 ──

    def register_lineage(self, batch_no: str, module: str, entry_id: int) -> None:
        if batch_no not in self._lineage:
            self._lineage[batch_no] = []
        # 避免重复注册
        if not any(e["module"] == module and e["entry_id"] == entry_id for e in self._lineage[batch_no]):
            self._lineage[batch_no].append({"module": module, "entry_id": entry_id})

    def get_lineage(self, batch_no: str) -> list[dict[str, Any]]:
        """返回批次的完整血缘链，包含每条记录的当前数据。"""
        entries = self._lineage.get(batch_no, [])
        result = []
        for entry in entries:
            row = self.find(entry["module"], entry["entry_id"])
            if row:
                result.append({
                    "module": entry["module"],
                    "entry_id": entry["entry_id"],
                    "data": dict(row),
                })
        return result

    def get_batch_lineage_nodes(self, batch_no: str) -> list[dict[str, Any]]:
        """返回批次血缘链中所有原始记录引用（不含当前数据副本）。"""
        return [dict(e) for e in self._lineage.get(batch_no, [])]

    def get_branch_of(self, batch_no: str, module: str, entry_id: int) -> str:
        """返回某条记录在批次血缘中的独立支路标识。

        沿“上游记录ID”向上回溯：只要父记录在本批次里只有这一个下游，就继续向上；
        一旦遇到父记录分出了多条下游（分流点），就把分出去的那条记录当作支路标识。
        这样同一批茶不同工位/不同支路上的记录不会互相冒用放行结果。
        """
        lineage = self._lineage.get(batch_no, [])
        entries = [(e["module"], int(e["entry_id"])) for e in lineage]
        ids = set(entries)
        cur = (module, int(entry_id))
        branch = cur
        seen = set()
        while cur not in seen:
            seen.add(cur)
            row = self.find(*cur)
            if row is None:
                break
            up_module = row.get("上游工序")
            up_id = row.get("上游记录ID")
            if not up_module or up_id is None or (up_module, int(up_id)) not in ids:
                break
            parent = (up_module, int(up_id))
            children = self.get_children_of(batch_no, *parent)
            other_children = [c for c in children if c != cur]
            if other_children:
                # 父记录在本批次分出了多条下游：当前这条记录就是支路入口。
                return f"{cur[0]}/{cur[1]}"
            cur = parent
            branch = cur
        return f"{branch[0]}/{branch[1]}"

    def get_children_of(self, batch_no: str, module: str, entry_id: int) -> list[tuple[str, int]]:
        """返回批次血缘中直接以指定记录为上游的记录引用。"""
        children = []
        for entry in self._lineage.get(batch_no, []):
            row = self.find(entry["module"], entry["entry_id"])
            if row is None:
                continue
            if row.get("上游工序") == module and row.get("上游记录ID") is not None \
                    and int(row["上游记录ID"]) == int(entry_id):
                children.append((entry["module"], int(entry["entry_id"])))
        return children

    def get_descendants_of(self, batch_no: str, module: str, entry_id: int) -> list[dict[str, Any]]:
        """返回批次血缘中位于指定记录下游（含自身）的所有记录引用。"""
        lineage = self._lineage.get(batch_no, [])
        target = (module, int(entry_id))

        def parent(entry: dict[str, Any]) -> tuple[str, int] | None:
            row = self.find(entry["module"], entry["entry_id"])
            if row is None:
                return None
            up_module = row.get("上游工序")
            up_id = row.get("上游记录ID")
            if up_module and up_id is not None:
                return (up_module, int(up_id))
            return None

        def is_descendant(entry: dict[str, Any]) -> bool:
            seen = set()
            cur = (entry["module"], int(entry["entry_id"]))
            while cur is not None and cur not in seen:
                if cur == target:
                    return True
                seen.add(cur)
                up = parent({"module": cur[0], "entry_id": cur[1]})
                cur = up
            return False

        return [dict(e) for e in lineage if is_descendant(e)]

    def filter_branch(self, batch_no: str, nodes: list[dict[str, Any]],
                      module: str, entry_id: int, include_upstream: bool = False) -> list[dict[str, Any]]:
        """从血缘节点中筛出属于指定记录所在支路的节点。"""
        branch = self.get_branch_of(batch_no, module, entry_id)
        result = []
        for node in nodes:
            node_branch = self.get_branch_of(batch_no, node["module"], node["entry_id"])
            if node_branch == branch:
                result.append(node)
            elif include_upstream and (node["module"], int(node["entry_id"])) == (
                    *branch.split("/")[:1], int(branch.split("/")[1])):
                result.append(node)
        return result

    # ── 幂等 ──

    def check_idempotent(self, request_id: str) -> dict[str, Any] | None:
        return self._idempotency.get(request_id)

    def record_idempotent(self, request_id: str, result: dict[str, Any]) -> None:
        self._idempotency[request_id] = dict(result)

    # ── 冻结 ──

    def freeze_entry(self, module: str, entry_id: int, reason: str) -> bool:
        row = self.find(module, entry_id)
        if row is None:
            return False
        row["frozen"] = True
        row["freeze_reason"] = reason
        self._frozen[(module, entry_id)] = reason
        return True

    def is_frozen(self, module: str, entry_id: int) -> bool:
        return self._frozen.get((module, entry_id)) is not None

    def get_frozen_reason(self, module: str, entry_id: int) -> str | None:
        return self._frozen.get((module, entry_id))

    def get_freeze_sources(self, module: str, entry_id: int) -> dict[int, str]:
        """返回某条记录当前所有冻结来源 {缺陷记录ID: 原因}。"""
        return dict(self._freeze_sources.get((module, entry_id), {}))

    def get_freezing_defect_ids(self, module: str, entry_id: int) -> list[int]:
        return sorted(self._freeze_sources.get((module, entry_id), {}).keys())

    def set_freeze_branch(self, module: str, entry_id: int, branch: str) -> None:
        self._freeze_branch[(module, entry_id)] = branch

    def get_freeze_branch(self, module: str, entry_id: int) -> str | None:
        return self._freeze_branch.get((module, entry_id))

    def add_freeze_source(self, module: str, entry_id: int, defect_id: int, reason: str,
                          branch: str = "") -> bool:
        """登记一条冻结来源；多个缺陷同时冻结同一记录时来源会累加。"""
        row = self.find(module, entry_id)
        if row is None:
            return False
        sources = self._freeze_sources.setdefault((module, entry_id), {})
        sources[int(defect_id)] = reason
        self._frozen[(module, entry_id)] = "；".join(
            f"不合格处置#{did}: {why}" for did, why in sorted(sources.items())
        )
        row["frozen"] = True
        row["freeze_reason"] = self._frozen[(module, entry_id)]
        row["freeze_defect_ids"] = sorted(sources.keys())
        if branch:
            self._freeze_branch[(module, entry_id)] = branch
        return True

    def remove_freeze_source(self, module: str, entry_id: int, defect_id: int) -> bool:
        """解除某一条缺陷来源造成的冻结；还有其他来源时记录保持冻结。"""
        sources = self._freeze_sources.get((module, entry_id), {})
        sources.pop(int(defect_id), None)
        row = self.find(module, entry_id)
        if not sources:
            self._frozen.pop((module, entry_id), None)
            self._freeze_branch.pop((module, entry_id), None)
            if row is not None:
                row["frozen"] = False
                row.pop("freeze_reason", None)
                row.pop("freeze_defect_ids", None)
            return True
        self._frozen[(module, entry_id)] = "；".join(
            f"不合格处置#{did}: {why}" for did, why in sorted(sources.items())
        )
        if row is not None:
            row["frozen"] = True
            row["freeze_reason"] = self._frozen[(module, entry_id)]
            row["freeze_defect_ids"] = sorted(sources.keys())
        return False

    def add_defect_block(self, defect_id: int, *, batch_no: str, branch: str,
                         module: str, entry_id: int) -> None:
        """登记一个“待处置缺陷”的门禁占位。"""
        self._defect_blocks[int(defect_id)] = {
            "batch_no": batch_no, "branch": branch, "module": module, "entry_id": entry_id,
        }

    def remove_defect_block(self, defect_id: int) -> None:
        self._defect_blocks.pop(int(defect_id), None)

    def pending_defect_blocks(self) -> list[dict[str, Any]]:
        """返回仍在待处置的缺陷占位；已处置完毕或已撤回的缺陷不再挡住复工放行。"""
        result = []
        for defect_id, block in self._defect_blocks.items():
            row = self.find("defect", int(defect_id))
            if row is not None and row.get("status") in ("已确认", "已撤回"):
                continue
            result.append({"defect_id": defect_id, **block})
        return result

    def get_defect_block_for(self, module: str, entry_id: int, defect_id: int | None = None) -> dict[str, Any] | None:
        for defect_id_key, block in self._defect_blocks.items():
            row = self.find("defect", int(defect_id_key))
            if row is not None and row.get("status") in ("已确认", "已撤回"):
                continue
            if block["module"] == module and int(block["entry_id"]) == int(entry_id):
                if defect_id is None or defect_id_key == int(defect_id):
                    return {"defect_id": defect_id_key, **block}
        return None

    # ── 重量/损耗计算辅助 ──

    def parse_weight(self, val: Any) -> float:
        """将业务字段值转为公斤数。"""
        try:
            return float(str(val).replace("kg", "").replace("斤", "").strip())
        except (ValueError, TypeError):
            return 0.0

    def record_weight_after_loss(self, row: dict[str, Any], input_weight_field: str,
                                  loss_field: str) -> float:
        """根据投入重量和损耗率计算产出重量并写入记录。"""
        input_weight = self.parse_weight(row.get(input_weight_field, 0))
        loss_rate = self.parse_weight(row.get(loss_field, 0)) / 100.0
        output_weight = round(input_weight * (1.0 - loss_rate), 3)
        row["产出重量"] = output_weight
        return output_weight

    # ── 种子血缘初始化 ──

    def _build_lineage_from_seed(self) -> None:
        """从种子数据中提取批次号并建立初始血缘索引。"""
        batch_modules = ["picking", "withering", "fixing", "rolling",
                         "fermentation", "drying", "grading", "blending",
                         "packing", "trace_code", "shipment"]
        for mod in batch_modules:
            for row in self.rows(mod):
                batch_no = row.get("批次号") or row.get("登记编号", "")
                if batch_no and "BATCH-" in str(batch_no):
                    self.register_lineage(batch_no, mod, int(row["id"]))


store = Store()