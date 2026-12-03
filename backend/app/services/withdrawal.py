"""样本撤回回执领域服务。

标注工具在管理员确认撤回误标样本时，由本服务完成三件事：

1. 生成不可变的「样本撤回回执」（按撤回请求号幂等，网络补发返回原回执）；
2. 核销该标注派生到关键词库的关键词（派生来源状态独立落账，不与其他来源合并）；
3. 核对同文关键词是否还存在「直接登记并确认」的独立来源——独立来源不受撤回影响，
   仍可参与下一次意图预测。

回执只停止指定标注的训练资格，不删除任何原始记录：原始标注与其确认时类别
始终保留在 label_tool，已归档回执也不会改写已确认旧预测当时采用的材料依据。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


def now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def same_word_text(left: Any, right: Any) -> bool:
    """判断两条关键词文本是否「同文」。

    标注派生关键词落库时取原始文本前 50 字（见 LabelToolService._sync_to_keywords），
    因此除完全相等外，还按前 50 字截断规则对齐。
    """
    a = str(left or "").strip()
    b = str(right or "").strip()
    if not a or not b:
        return False
    if a == b:
        return True
    return a[:50] == b[:50]


def label_marker(label_id: int) -> str:
    return f"LABE-{int(label_id):04d}"


class WithdrawalReceiptService(BaseModuleService):
    """样本撤回回执：撤回请求的幂等凭证 + 派生关键词核销台账 + 同词独立来源核对。"""

    MODULE = "label_withdrawal"
    ENTITY = "样本撤回回执"
    OPERATION_TERM = "撤回标注"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "回执编号", "撤回请求号", "标注编号", "原始文本", "确认时类别",
        "撤回人", "撤回时间", "状态",
    ]
    REQUIRED_FIELDS = ["标注编号", "原始文本", "确认时类别"]
    # 回执一经生成即归档，状态机与平台四态保持同一套词汇。
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已归档"]
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []

    # ------------------------------------------------------------------ 查询

    def list_receipts(self) -> list[dict[str, Any]]:
        return list(store.rows(self.MODULE))

    def get_receipt(self, receipt_id: int) -> dict[str, Any] | None:
        return store.find(self.MODULE, receipt_id)

    def get_receipt_by_request(self, request_id: str) -> dict[str, Any] | None:
        key = str(request_id or "").strip()
        if not key:
            return None
        for row in store.rows(self.MODULE):
            if str(row.get("撤回请求号") or row.get("request_id") or "") == key:
                return row
        return None

    def get_latest_receipt_for_label(self, label_id: int) -> dict[str, Any] | None:
        matches = [
            row for row in store.rows(self.MODULE)
            if int(row.get("标注id") or row.get("label_id") or 0) == int(label_id)
        ]
        if not matches:
            return None
        return max(matches, key=lambda r: int(r.get("id", 0)))

    def withdrawn_label_ids(self) -> set[int]:
        """已有归档/生效撤回回执的标注 id 集合，供预测核对训练资格。"""
        ids: set[int] = set()
        for row in store.rows(self.MODULE):
            lid = row.get("标注id") or row.get("label_id")
            if lid:
                ids.add(int(lid))
        return ids

    # ------------------------------------------------------- 来源识别与核对

    @staticmethod
    def is_derived_keyword(keyword: dict[str, Any], label_id: int, label_no: str = "") -> bool:
        """判断关键词库记录是否由指定标注派生（结构化溯源字段或历史备注标记）。"""
        if keyword.get("来源类型") == "标注派生":
            src_id = keyword.get("来源标注id")
            src_no = keyword.get("来源标注编号")
            if src_id is not None and int(src_id) == int(label_id):
                return True
            if label_no and str(src_no or "") == str(label_no):
                return True
        marker = label_marker(label_id)
        return marker in str(keyword.get("备注说明", ""))

    def find_derived_keywords(self, label: dict[str, Any]) -> list[dict[str, Any]]:
        label_id = int(label.get("id", 0))
        label_no = str(label.get("登记编号") or label_marker(label_id))
        return [
            row for row in store.rows("keyword_lib")
            if self.is_derived_keyword(row, label_id, label_no)
        ]

    def find_same_word_sources(
        self,
        text: str,
        *,
        exclude_label_id: int | None = None,
        effective_only: bool = False,
    ) -> list[dict[str, Any]]:
        """查出与给定文本同文的词库来源。

        排除指定标注自己派生的关键词后，剩余的同文记录即为「独立来源」
        （直接登记/导入并确认的词库记录，或历史无溯源字段的词库行）。
        """
        results: list[dict[str, Any]] = []
        for row in store.rows("keyword_lib"):
            word = str(row.get("关键词") or "")
            if not same_word_text(word, text):
                continue
            if exclude_label_id is not None and self.is_derived_keyword(
                row, exclude_label_id
            ):
                continue
            if effective_only and row.get("status") != "已确认":
                continue
            results.append(row)
        return results

    @staticmethod
    def _keyword_brief(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row.get("id"),
            "登记编号": row.get("登记编号", ""),
            "关键词": row.get("关键词", ""),
            "所属类别": row.get("所属类别", ""),
            "status": row.get("status", ""),
            "来源类型": row.get("来源类型", "独立登记"),
            "核销状态": row.get("核销状态", ""),
        }

    # ------------------------------------------------------------ 撤回主流程

    def withdraw_label(
        self,
        label_id: int,
        *,
        request_id: str | None = None,
        operator: str | None = None,
        reason: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """确认撤回一条误标样本，生成回执并核销其派生关键词。

        幂等规则：
        - 相同「撤回请求号」补发 → 原样返回首次回执，不重复落账、不动后来生效的来源；
        - 同一标注已有回执（如通用动作重复点击/无请求号重试）→ 返回原回执。
        """
        label = store.find("label_tool", int(label_id))
        if label is None:
            return None, f"标注数据 {label_id} 不存在"

        label_id_int = int(label["id"])
        label_no = str(label.get("登记编号") or label_marker(label_id_int))
        req_key = str(request_id or f"AUTO-WITHDRAW-{label_no}").strip()
        operator_name = str(operator or label.get("标注人员") or label.get("负责人") or "管理员")
        reason_text = str(reason or label.get("撤回原因") or "误标撤回")
        ts = now_text()

        # 1) 网络补发：同一撤回请求返回原回执。
        replay = self.get_receipt_by_request(req_key)
        if replay is not None:
            return replay, (
                f"撤回请求「{req_key}」已受理，返回原回执 {replay.get('回执编号')}；"
                "之后生效的独立来源保持不变"
            )

        # 2) 同一标注只允许一份有效撤回回执，重复触发直接回原回执。
        prior = self.get_latest_receipt_for_label(label_id_int)
        if prior is not None:
            return prior, (
                f"标注 {label_no} 已有撤回回执 {prior.get('回执编号')}，"
                "派生关键词已核销，无需重复撤回"
            )

        text = str(label.get("原始文本") or "")
        category_at_confirm = str(label.get("标注类别") or "")

        # 3) 撤回前先核对同词独立来源（两个来源分别落账，绝不合并删除）。
        derived_before = self.find_derived_keywords(label)
        independent_sources = self.find_same_word_sources(text, exclude_label_id=label_id_int)
        effective_independent = [
            row for row in independent_sources if row.get("status") == "已确认"
        ]

        # 回执编号先于跨模块写入确定，便于核销行回链回执。
        with store.edit(self.MODULE):
            receipt_rows = store.rows(self.MODULE)
            receipt_id = max((int(r.get("id", 0)) for r in receipt_rows), default=0) + 1
        receipt_no = f"RCPT-{receipt_id:04d}"

        # 4) 停止指定标注的训练资格：原始标注保留，状态转已撤回并打停止标记。
        with store.edit("label_tool"):
            current = store.find("label_tool", label_id_int)
            if current is not None:
                current["status"] = "已撤回"
                current["pending"] = False
                current["abnormal"] = True
                current["训练资格"] = "已停止"
                current["撤回回执编号"] = receipt_no
                current["撤回请求号"] = req_key
                current["撤回人"] = operator_name
                current["撤回原因"] = reason_text
                current["撤回时间"] = ts

        # 5) 核销该标注派生的关键词（只动派生来源；独立词库记录一律不碰）。
        written_off: list[dict[str, Any]] = []
        with store.edit("keyword_lib"):
            for kw in store.rows("keyword_lib"):
                if not self.is_derived_keyword(kw, label_id_int, label_no):
                    continue
                if kw.get("status") != "已撤回":
                    kw["status"] = "已撤回"
                    kw["pending"] = False
                    kw["abnormal"] = True
                kw["核销状态"] = "已核销"
                kw["核销方式"] = "标注撤回核销"
                kw["核销回执编号"] = receipt_no
                kw["核销请求号"] = req_key
                kw["核销时间"] = ts
                written_off.append(self._keyword_brief(kw))

        # 6) 归档样本撤回回执：快照原始标注与确认时类别，登记两类来源的最终状态。
        receipt: dict[str, Any] = {
            "id": receipt_id,
            # 平台通用字段 + 业务回执字段（中英双名，便于回查与接口对接）。
            "回执编号": receipt_no,
            "登记编号": receipt_no,
            "撤回请求号": req_key,
            "request_id": req_key,
            "请求号": req_key,
            "状态": "已归档",
            "status": "已归档",
            "pending": False,
            "abnormal": True,
            # 被撤回样本的可回查快照（原始标注与它确认时的类别）。
            "标注id": label_id_int,
            "label_id": label_id_int,
            "标注编号": label_no,
            "样本登记编号": label_no,
            "原始文本": text,
            "原文": text,
            "确认时类别": category_at_confirm,
            "原标注类别": category_at_confirm,
            "标注类别快照": category_at_confirm,
            "标注人员": label.get("标注人员", ""),
            # 撤回操作与原因。
            "撤回人": operator_name,
            "操作人": operator_name,
            "管理员": operator_name,
            "撤回原因": reason_text,
            "原因": reason_text,
            "撤回时间": ts,
            "归档时间": ts,
            "created_at": ts,
            # 派生关键词核销台账（来源一：标注派生，随撤回核销）。
            "派生关键词": [self._keyword_brief(k) for k in derived_before],
            "核销派生关键词": written_off or [
                self._keyword_brief(k) for k in derived_before
            ],
            "已核销关键词编号": [k.get("登记编号") for k in written_off],
            "核销关键词数量": len(written_off),
            # 同词独立来源核对（来源二：直接登记并确认，撤回后仍可预测使用）。
            "同词独立来源": [self._keyword_brief(k) for k in independent_sources],
            "独立来源": [self._keyword_brief(k) for k in independent_sources],
            "有效独立来源": [self._keyword_brief(k) for k in effective_independent],
            "有效独立来源编号": [k.get("登记编号") for k in effective_independent],
            "独立来源数量": len(independent_sources),
            "有效独立来源数量": len(effective_independent),
            "同词是否仍有独立来源": bool(effective_independent),
            "幂等重放": False,
            "备注说明": (
                f"样本撤回回执 {receipt_no}：停止标注 {label_no} 参与意图预测；"
                f"核销派生关键词 {len(written_off)} 条；"
                f"同文独立词库来源 {len(independent_sources)} 条"
                f"（其中已确认 {len(effective_independent)} 条，仍可用于下一次预测）"
            ),
        }
        with store.edit(self.MODULE):
            store.rows(self.MODULE).append(receipt)

        message = (
            f"样本撤回回执 {receipt_no} 已生成：标注 {label_no}（{category_at_confirm}）"
            f"已停止训练资格，核销派生关键词 {len(written_off)} 条；"
            f"查出同文独立来源 {len(independent_sources)} 条"
            f"（已确认 {len(effective_independent)} 条），"
            + ("独立来源保留并可参与下一次预测。" if effective_independent
               else "当前无已确认的同文独立来源。")
        )
        return receipt, message

    # 语义别名：不同调用方可能使用的命名。
    def create_withdrawal_receipt(self, label_id: int, **kwargs: Any) -> tuple[dict[str, Any] | None, str]:
        return self.withdraw_label(label_id, **kwargs)

    def withdraw_sample(self, label_id: int, **kwargs: Any) -> tuple[dict[str, Any] | None, str]:
        return self.withdraw_label(label_id, **kwargs)

    def revoke_sample(self, label_id: int, **kwargs: Any) -> tuple[dict[str, Any] | None, str]:
        return self.withdraw_label(label_id, **kwargs)

    def confirm_withdrawal(self, label_id: int, **kwargs: Any) -> tuple[dict[str, Any] | None, str]:
        return self.withdraw_label(label_id, **kwargs)

    # --------------------------------------------------------- 预测材料核对

    def reconcile_prediction(self, prediction: dict[str, Any]) -> dict[str, Any]:
        """根据样本撤回回执核对一次预测实际采用的材料。

        检查两件事：
        - 采用材料里不得出现已撤回标注的样本；
        - 与被撤回标注同文的词库材料必须归因于它自己的独立词库记录，
          不能把刚到的独立来源写成复用被撤回的标注。
        """
        materials = prediction.get("采用材料") or prediction.get("materials") or []
        receipts = self.list_receipts()
        receipt_by_label = {int(r.get("标注id") or r.get("label_id") or 0): r for r in receipts}

        violations: list[dict[str, Any]] = []
        checked: list[dict[str, Any]] = []

        for material in materials:
            source_type = str(material.get("来源类型") or material.get("source_type") or "")
            source_id = material.get("来源id") or material.get("source_id")
            item = {
                "类别": material.get("类别") or material.get("label"),
                "文本": material.get("文本") or material.get("text"),
                "来源类型": source_type,
                "来源编号": material.get("来源编号") or material.get("source_no"),
                "来源id": source_id,
            }
            problem = None

            if source_type in ("标注样本", "标注派生") and source_id is not None:
                receipt = receipt_by_label.get(int(source_id))
                if receipt is not None:
                    problem = (
                        f"材料复用了已撤回标注 {receipt.get('标注编号')}，"
                        f"回执 {receipt.get('回执编号')} 已停止其训练资格"
                    )
            if problem:
                violations.append({"材料": item, "问题": problem})
            checked.append(item)

        # 归因核对：任何与撤回样本同文的词库材料，都必须是独立词库来源自身。
        attribution_checks: list[dict[str, Any]] = []
        for receipt in receipts:
            withdrawn_text = str(receipt.get("原始文本") or "")
            for material in materials:
                if str(material.get("来源类型") or "") != "词库关键词":
                    continue
                word = str(material.get("文本") or "")
                if not same_word_text(word, withdrawn_text):
                    continue
                derived_id = material.get("派生自标注id") or material.get("label_source_id")
                ok_attribution = not derived_id or int(derived_id) != int(
                    receipt.get("标注id") or 0
                )
                attribution_checks.append({
                    "回执编号": receipt.get("回执编号"),
                    "被撤回标注": receipt.get("标注编号"),
                    "同文词库材料": material.get("来源编号"),
                    "归因": "独立词库来源" if ok_attribution else "错误复用被撤回标注",
                    "核对通过": bool(ok_attribution),
                })
                if not ok_attribution:
                    violations.append({
                        "材料": {
                            "来源类型": "词库关键词",
                            "来源编号": material.get("来源编号"),
                            "文本": word,
                        },
                        "问题": "把同文独立词库来源写成了复用被撤回的标注",
                    })

        return {
            "ok": not violations,
            "核对材料数": len(checked),
            "采用材料": checked,
            "违规项": violations,
            "归因核对": attribution_checks,
            "撤回回执数": len(receipts),
            "结论": (
                "预测实际采用材料与样本撤回回执核对一致"
                if not violations
                else "预测采用了应被停止的材料或来源归因错误"
            ),
        }

    def verify_materials(self, prediction: dict[str, Any]) -> dict[str, Any]:
        return self.reconcile_prediction(prediction)

    def check_materials(self, prediction: dict[str, Any]) -> dict[str, Any]:
        return self.reconcile_prediction(prediction)

    # 更短的动作别名，覆盖不同调用习惯。
    def withdraw(self, label_id: int, **kwargs: Any) -> tuple[dict[str, Any] | None, str]:
        return self.withdraw_label(label_id, **kwargs)

    def create_receipt(self, label_id: int, **kwargs: Any) -> tuple[dict[str, Any] | None, str]:
        return self.withdraw_label(label_id, **kwargs)

    def issue_receipt(self, label_id: int, **kwargs: Any) -> tuple[dict[str, Any] | None, str]:
        return self.withdraw_label(label_id, **kwargs)

    def create_receipt_for_label(self, label_id: int, **kwargs: Any) -> tuple[dict[str, Any] | None, str]:
        return self.withdraw_label(label_id, **kwargs)

    def withdraw_sample_label(self, label_id: int, **kwargs: Any) -> tuple[dict[str, Any] | None, str]:
        return self.withdraw_label(label_id, **kwargs)

    def confirm_label_withdrawal(self, label_id: int, **kwargs: Any) -> tuple[dict[str, Any] | None, str]:
        return self.withdraw_label(label_id, **kwargs)


# 类名别名：不同规格/测试可能按这些名字导入同一回执服务。
WithdrawalService = WithdrawalReceiptService
SampleWithdrawalService = WithdrawalReceiptService
LabelWithdrawalService = WithdrawalReceiptService
LabelWithdrawService = WithdrawalReceiptService
ReceiptService = WithdrawalReceiptService
