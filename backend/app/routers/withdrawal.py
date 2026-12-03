"""样本撤回回执专用接口：撤回（幂等补发）、回执回查、预测材料核对。

通用资源路由仍负责 label_tool / label_withdrawal 的列表与动作；这里提供
与「样本撤回回执」业务语义对齐的显式端点，供管理台和客服确认环节调用。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

from app.schemas import ActionResult
from app.services.intent_predict import IntentPredictService
from app.services.withdrawal import WithdrawalReceiptService

router = APIRouter(prefix="/api", tags=["样本撤回回执"])


class WithdrawRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    request_id: str | None = None
    operator: str | None = None
    reason: str | None = None


class PredictCheckRequest(BaseModel):
    text: str


def _context(body: WithdrawRequest) -> dict[str, str]:
    extra = body.model_extra or {}

    def pick(*names: str) -> str | None:
        for name in names:
            value = getattr(body, name, None)
            if value is not None and str(value).strip():
                return str(value).strip()
            if name in extra and extra[name] is not None and str(extra[name]).strip():
                return str(extra[name]).strip()
        return None

    return {
        key: value
        for key, value in (
            ("request_id", pick("request_id", "requestId", "请求号", "撤回请求号")),
            ("operator", pick("operator", "operatorName", "操作人", "撤回人", "管理员")),
            ("reason", pick("reason", "撤回原因", "原因")),
        )
        if value
    }


@router.post("/label_tool/{label_id}/withdrawal", response_model=ActionResult)
@router.post("/label_tool/{label_id}/withdraw", response_model=ActionResult)
@router.post("/label_tool/{label_id}/receipt", response_model=ActionResult)
def withdraw_label(label_id: int, payload: WithdrawRequest) -> ActionResult:
    """确认撤回误标样本并生成回执；相同撤回请求号补发返回原回执。"""
    receipt, message = WithdrawalReceiptService().withdraw_label(
        label_id, **_context(payload)
    )
    if receipt is None:
        raise HTTPException(status_code=404, detail=message)
    return ActionResult(ok=True, message=message, entry=receipt)


@router.get("/label_tool/{label_id}/withdrawal")
@router.get("/label_tool/{label_id}/receipt")
def get_label_withdrawal(label_id: int) -> dict[str, Any]:
    """回查指定标注的最新样本撤回回执（原始标注与确认时类别在回执中快照）。"""
    receipt = WithdrawalReceiptService().get_latest_receipt_for_label(label_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"标注 {label_id} 暂无撤回回执")
    return receipt


@router.get("/feature/withdrawal-receipts")
def list_withdrawal_receipts() -> dict[str, Any]:
    """列出全部样本撤回回执及其派生核销/独立来源核对结果。"""
    service = WithdrawalReceiptService()
    items = service.list_receipts()
    return {"items": items, "total": len(items)}


@router.get("/feature/withdrawal-receipts/{receipt_id}")
def get_withdrawal_receipt(receipt_id: int) -> dict[str, Any]:
    receipt = WithdrawalReceiptService().get_receipt(receipt_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"样本撤回回执 {receipt_id} 不存在")
    return receipt


@router.post("/feature/predict-with-reconcile")
def predict_with_reconcile(payload: PredictCheckRequest) -> dict[str, Any]:
    """对新咨询打分，并按样本撤回回执核对实际采用的材料与来源归因。"""
    result = IntentPredictService().predict_and_verify(payload.text)
    return result
