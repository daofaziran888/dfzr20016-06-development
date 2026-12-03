"""标注工具领域服务：为意图分类模型提供训练数据标注，支持人工标注和反馈回流标注。

撤回误标时通过 WithdrawalReceiptService 生成「样本撤回回执」：
- 停止指定标注的训练资格（状态转已撤回并打 训练资格=已停止 标记）；
- 核销该标注派生的关键词（派生来源单独落账为已撤回/已核销）；
- 同文的直接登记独立词库来源保持已确认，仍可参与下一次预测。
"""
from __future__ import annotations

from datetime import date
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class LabelToolService(BaseModuleService):
    MODULE = "label_tool"
    ENTITY = "标注数据"
    OPERATION_TERM = "提交标注"
    ACTION_HOLD = None
    LIST_FIELDS = ["原始文本", "标注类别", "标注人员", "标注日期", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["原始文本", "标注类别", "标注人员"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "提交标注": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "确认撤回": "已撤回",
        "撤回标注": "已撤回",
        "撤回样本": "已撤回",
        "确认撤回回执": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录", "确认撤回", "撤回标注", "撤回样本", "确认撤回回执"]
    # 触发样本撤回回执流程的动作；这些动作都走幂等的撤回主流程。
    WITHDRAWAL_ACTIONS = {
        "撤回记录", "确认撤回", "撤回标注", "撤回样本", "确认撤回回执",
    }

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in self.REQUIRED_FIELDS if not str(values.get(f) or "").strip()]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["标注日期"] = entry.get("标注日期") or date.today().strftime("%Y-%m-%d")
        entry["登记编号"] = entry.get("登记编号") or f"LABE-{entry['id']:04d}"
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    def run_action(
        self,
        entry_id: int,
        action: str,
        *,
        request_id: str | None = None,
        operator: str | None = None,
        reason: str | None = None,
        **_context: Any,
    ) -> tuple[dict[str, Any] | None, str]:
        """分离本模块修改和跨模块关键词同步；撤回动作走回执状态流转。"""
        if action in self.WITHDRAWAL_ACTIONS:
            receipt, msg = self.withdraw_label(
                entry_id, request_id=request_id, operator=operator, reason=reason
            )
            if receipt is None:
                return None, msg
            # 动作接口的 entry 仍返回标注记录本身（已转已撤回），并内联本次回执，
            # 方便通用动作调用方直接拿到回执编号与来源核对结果；回执台账另存于
            # label_withdrawal 模块，可经专用接口回查。
            label_entry = store.find(self.MODULE, entry_id)
            if label_entry is not None:
                label_entry["撤回回执"] = receipt
                label_entry["回执编号"] = receipt.get("回执编号")
                label_entry["撤回回执编号"] = receipt.get("回执编号")
            return label_entry, msg

        with store.edit(self.MODULE):
            entry, msg = self._run_action_core(entry_id, action)
        if entry and action == "提交标注":
            self._sync_to_keywords(entry)
        return entry, msg

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        return self._run_action_core(entry_id, action)

    def _run_action_core(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不在可执行范围内"

        if action == "提交标注":
            entry["标注日期"] = date.today().strftime("%Y-%m-%d")
            entry["status"] = "已确认"
            entry["pending"] = False
            # 撤回是终局性的训练资格停止：即使再次提交同一标注，也不得借重新确认
            # 把已核销的派生关键词恢复；训练资格标记保持停止，需新建修正样本。
            if entry.get("训练资格") == "已停止":
                entry.setdefault("备注说明", "")
                entry["备注说明"] = (
                    f"{entry.get('备注说明', '')}；该标注已有撤回回执 {entry.get('撤回回执编号')}，"
                    "重新提交不恢复已核销派生关键词与训练资格".strip("；")
                )
            else:
                entry["训练资格"] = "有效"
            return entry, f"{self.ENTITY}已提交标注"

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    # ------------------------------------------------------------- 撤回回执

    def withdraw_label(
        self,
        entry_id: int,
        *,
        request_id: str | None = None,
        operator: str | None = None,
        reason: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """委托样本撤回回执服务执行完整状态流转（幂等）。"""
        from app.services.withdrawal import WithdrawalReceiptService

        return WithdrawalReceiptService().withdraw_label(
            entry_id, request_id=request_id, operator=operator, reason=reason
        )

    def list_withdrawal_receipts(self) -> list[dict[str, Any]]:
        from app.services.withdrawal import WithdrawalReceiptService

        return WithdrawalReceiptService().list_receipts()

    def find_independent_sources(
        self, label_id: int, *, effective_only: bool = True
    ) -> list[dict[str, Any]]:
        """查出指定标注同文关键词是否还有直接登记的独立来源。"""
        from app.services.withdrawal import WithdrawalReceiptService

        label = store.find(self.MODULE, int(label_id))
        if label is None:
            return []
        return WithdrawalReceiptService().find_same_word_sources(
            str(label.get("原始文本") or ""),
            exclude_label_id=int(label_id),
            effective_only=effective_only,
        )

    @staticmethod
    def is_training_eligible(row: dict[str, Any]) -> bool:
        """标注是否具备训练资格：已确认且未被撤回回执停止。"""
        if row.get("status") != "已确认":
            return False
        if row.get("训练资格") == "已停止":
            return False
        return True

    def _sync_to_keywords(self, label: dict[str, Any]) -> None:
        """已确认的标注数据自动同步生成关键词条目。

        溯源字段记录来源标注；同一标注只保留一条派生关键词。若该派生关键词已被
        撤回回执核销，则重新提交标注也不会复活它（也不重复生成）。
        """
        from app.services.withdrawal import WithdrawalReceiptService

        category = label.get("标注类别", "")
        text = label.get("原始文本", "")
        if not category or not text:
            return
        label_id = int(label["id"])
        label_no = label.get("登记编号") or f"LABE-{label_id:04d}"
        word = text[:50]

        with store.edit("keyword_lib"):
            kw_rows = store.rows("keyword_lib")
            existing = next(
                (
                    row for row in kw_rows
                    if WithdrawalReceiptService.is_derived_keyword(row, label_id, label_no)
                ),
                None,
            )
            if existing is not None:
                # 已存在派生记录（含已核销）：不重复建条、不恢复已撤回状态。
                existing["所属类别"] = category or existing.get("所属类别", "")
                return

            kw_id = max((int(row.get("id", 0)) for row in kw_rows), default=0) + 1
            kw_rows.append({
                "id": kw_id,
                "关键词": word,
                "所属类别": category,
                "匹配权重": "1.0",
                "添加日期": date.today().strftime("%Y-%m-%d"),
                "登记编号": f"KEYW-{kw_id:04d}",
                "负责人": label.get("标注人员", "系统"),
                "生效版本": "v1.0",
                "备注说明": f"从标注数据自动生成 {label_no}",
                # 结构化来源：与「直接登记」的独立词库记录区分，撤回时按来源分别核销。
                "来源类型": "标注派生",
                "来源模块": self.MODULE,
                "来源标注id": label_id,
                "来源标注编号": label_no,
                "派生依据类别": category,
                "核销状态": "有效",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            })

    def get_training_dataset(self) -> list[dict[str, str]]:
        dataset: list[dict[str, str]] = []
        for row in store.rows(self.MODULE):
            if self.is_training_eligible(row):
                dataset.append({
                    "text": row.get("原始文本", ""),
                    "label": row.get("标注类别", ""),
                })
        for row in store.rows("human_review"):
            if row.get("status") == "已确认":
                orig = row.get("原预测分类", "")
                human = row.get("人工判定", "")
                if orig != human:
                    dataset.append({"text": row.get("修正原因", ""), "label": human})
        return dataset

    def get_label_distribution(self) -> dict[str, int]:
        distribution: dict[str, int] = {}
        for row in store.rows(self.MODULE):
            cat = row.get("标注类别", "未分类")
            distribution[cat] = distribution.get(cat, 0) + 1
        return distribution
