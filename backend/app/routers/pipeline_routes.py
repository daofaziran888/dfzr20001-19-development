"""跨模块流水线路由：批次追溯、工序推进、门禁、重量守恒、含水率回算、复工办理。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.services.pipeline import pipeline

router = APIRouter(prefix="/api/pipeline", tags=["批次流水线"])


class AdvanceBody(BaseModel):
    values: dict[str, Any] | None = None


class ResumeApplyBody(BaseModel):
    batch_no: str
    module: str
    entry_id: int
    defect_id: int
    operator: str = ""
    request_id: str = ""


class ResumeReceiptBody(BaseModel):
    operator: str = ""
    request_id: str = ""


class ResumeAdvanceBody(BaseModel):
    values: dict[str, Any] | None = None
    operator: str = ""
    request_id: str = ""


class RecheckBody(BaseModel):
    conclusion: str
    operator: str = ""


# ── 复工筛选 / 复工回执 / 工序复工推进 ──
# 注意：以下静态路径必须声明在任何以 /{batch_no}/... 开头的路由之前，
# 否则 /api/pipeline/resume-screening 会被 /{batch_no} 抢先匹配成批次号。

@router.get("/resume-applications")
def list_resume_applications(batch_no: str = Query(default="")) -> dict[str, Any]:
    """复工申请清单（供工作台展示）。"""
    rows = pipeline._resume_rows()
    items = [dict(r) for r in rows
             if not batch_no or r.get("批次号") == batch_no]
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/resume-receipts")
def list_resume_receipts(batch_no: str = Query(default="")) -> dict[str, Any]:
    """复工回执清单（班组重开旧回执用）。"""
    rows = pipeline._receipt_rows()
    items = [dict(r) for r in rows
             if not batch_no or r.get("批次号") == batch_no]
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/resume-screening")
def resume_screening(
    batch_no: str = Query(default=""),
    recheck_conclusion: str = Query(default=""),
    request_id: str = Query(default=""),
) -> dict[str, Any]:
    """复工筛选：只返回当前申请里已复查通过、可复工的实际工序记录。"""
    result = pipeline.screen_resume_candidates(
        batch_no=batch_no, recheck_conclusion=recheck_conclusion, request_id=request_id)
    return {"ok": True, **result}


@router.post("/resume-applications")
def create_resume_application(payload: ResumeApplyBody) -> dict[str, Any]:
    """班组从复工筛选结果发起复工申请。"""
    entry, message = pipeline.create_resume_application(
        payload.batch_no, payload.module, payload.entry_id,
        defect_id=payload.defect_id, operator=payload.operator,
        request_id=payload.request_id)
    if entry is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "entry": entry}


@router.get("/resume-applications/{resume_id}")
def get_resume_application(resume_id: int) -> dict[str, Any]:
    resume = pipeline._find_resume(resume_id)
    if resume is None:
        raise HTTPException(status_code=404, detail=f"复工申请 {resume_id} 不存在")
    return {"ok": True, "entry": resume}


@router.post("/resume-applications/{resume_id}/receipt")
def issue_resume_receipt(resume_id: int, payload: ResumeReceiptBody | None = None) -> dict[str, Any]:
    """按复工申请开复工回执；重复开单返回原回执。"""
    body = payload or ResumeReceiptBody()
    receipt, message = pipeline.issue_resume_receipt(
        resume_id, operator=body.operator, request_id=body.request_id)
    if receipt is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "entry": receipt}


@router.get("/resume-receipts/{receipt_id}")
def get_resume_receipt(receipt_id: int) -> dict[str, Any]:
    """重开旧回执读取：返回回执本身与它已办理出的草稿（若有）。"""
    receipt, message = pipeline.get_resume_receipt(receipt_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail=message)
    draft = None
    if receipt.get("已生成草稿") and receipt.get("生成草稿模块") and receipt.get("生成草稿ID"):
        draft = store().find(receipt["生成草稿模块"], int(receipt["生成草稿ID"]))
    pending = pipeline.pending_defects_on_receipt(receipt)
    return {"ok": True, "entry": receipt, "draft": draft, "pending_defects": pending}


@router.post("/resume-receipts/{receipt_id}/advance")
def advance_with_receipt(receipt_id: int, payload: ResumeAdvanceBody | None = None) -> dict[str, Any]:
    """班组重开旧回执后推进工序：最多生成一张真实工序草稿。"""
    body = payload or ResumeAdvanceBody()
    entry, message, receipt = pipeline.advance_with_receipt(
        receipt_id, operator=body.operator, values=body.values, request_id=body.request_id)
    if entry is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "entry": entry, "receipt": receipt}


@router.post("/defect/{defect_entry_id}/recheck")
def record_defect_recheck(defect_entry_id: int, payload: RecheckBody) -> dict[str, Any]:
    """品控登记缺陷复查结论，复工筛选据此判断是否放行。"""
    entry, message = pipeline.record_defect_recheck(
        defect_entry_id, payload.conclusion, payload.operator)
    if entry is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "entry": entry}


@router.get("/{batch_no}/frozen")
def get_frozen(batch_no: str) -> dict[str, Any]:
    """不合格处置可查到的冻结记录（只读明细，不放行）。"""
    from app.services import service_for
    defect_svc = service_for("defect")
    items = defect_svc.get_frozen_records(batch_no)
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/{batch_no}/trace")
def get_trace(batch_no: str) -> dict[str, Any]:
    """获取批次完整追溯链，按工序顺序排列。"""
    chain = pipeline.get_trace_chain(batch_no)
    if not chain.get("chain"):
        raise HTTPException(status_code=404, detail=f"批次 {batch_no} 尚无溯源记录")
    return chain


@router.post("/{batch_no}/advance")
def advance_batch(
    batch_no: str,
    current_module: str = Query(...),
    current_entry_id: int = Query(...),
    request_id: str = Query(default=""),
    values: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """将指定批次从当前工序推进到下一道工序。"""
    return _advance_impl(batch_no, current_module, current_entry_id, request_id, values)


def _advance_impl(batch_no: str, current_module: str, current_entry_id: int,
                  request_id: str, values: dict[str, Any] | None) -> dict[str, Any]:
    fingerprint = f"advance:{batch_no}:{current_module}:{current_entry_id}"
    entry, message = pipeline.advance_batch(
        current_module, current_entry_id, batch_no, request_id, values,
        request_fingerprint=fingerprint)
    if entry is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "entry": entry}


@router.get("/{batch_no}/gate")
def check_gate(batch_no: str) -> dict[str, Any]:
    """获取批次门禁检查结论。"""
    detail = pipeline.get_gate_detail(batch_no)
    return {"ok": detail["passed"], "detail": detail}


@router.get("/{batch_no}/weight-conservation")
def weight_conservation(batch_no: str) -> dict[str, Any]:
    """检查批次的重量守恒。"""
    result = pipeline.check_weight_conservation(batch_no)
    return {"ok": result["conservation_ok"], "detail": result}


@router.post("/{batch_no}/moisture-recalc")
def recalc_moisture(batch_no: str, process_module: str = Query(...)) -> dict[str, Any]:
    """回算指定工序节点的含水率。"""
    result = pipeline.recalc_moisture_at_node(batch_no, process_module)
    if result is None:
        raise HTTPException(status_code=404, detail=f"批次 {batch_no} 在工序 {process_module} 无记录")
    return {"ok": True, "detail": result}


@router.post("/{batch_no}/freeze-downstream")
def freeze_downstream(
    batch_no: str,
    defect_entry_id: int = Query(...),
    reason: str = Query(default="不合格处置"),
) -> dict[str, Any]:
    """冻结批次中不合格发现点之后的所有下游记录。"""
    count, keys = pipeline.freeze_batch_downstream(batch_no, defect_entry_id, reason)
    return {"ok": True, "frozen_count": count, "frozen_keys": keys}


@router.post("/sample/{sample_entry_id}/link")
def link_sample(
    sample_entry_id: int,
    process_module: str = Query(...),
    process_entry_id: int = Query(...),
) -> dict[str, Any]:
    """将样品留样关联到具体工序记录。"""
    sample, message = pipeline.link_sample_to_node(sample_entry_id, process_module, process_entry_id)
    if sample is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "sample": sample}


@router.post("/audit/{audit_entry_id}/review")
def update_audit_review(
    audit_entry_id: int,
    review_conclusion: str = Query(...),
) -> dict[str, Any]:
    """回写内审巡查的复查结论并同步关联整改事项。"""
    entry, message = pipeline.update_audit_review(audit_entry_id, review_conclusion)
    if entry is None:
        raise HTTPException(status_code=404, detail=message)
    return {"ok": True, "message": message, "entry": entry}


@router.get("/events")
def list_events(
    module: str | None = Query(default=None),
    entry_id: int | None = Query(default=None),
) -> dict[str, Any]:
    """获取事件日志。"""
    events = store().get_events(module=module, entry_id=entry_id)
    return {"ok": True, "events": events}


def store():
    from app.store import store as _store
    return _store