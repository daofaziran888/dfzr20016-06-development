"""意图预测领域服务：TF-IDF 文本分类 + 置信度阈值 + 低置信度转人工复核。"""
from __future__ import annotations

from collections import Counter
from math import log, sqrt
import re
from typing import Any

from app.services.base import BaseModuleService
from app.services.withdrawal import WithdrawalReceiptService, now_text
from app.store import store


def _tokenize(text: str) -> Counter:
    """中文按 bigram 切词，英文按单词切词。"""
    chunks = re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", text.lower())
    tokens: Counter = Counter()
    for chunk in chunks:
        if chunk.isascii() or len(chunk) == 1:
            tokens[chunk] += 1
        else:
            for i in range(len(chunk) - 1):
                tokens[chunk[i : i + 2]] += 1
    return tokens


def _tfidf_vector(counts: Counter, doc_count: int, freq: Counter) -> dict[str, float]:
    return {
        t: (1 + log(n)) * (1 + log((1 + doc_count) / (1 + freq[t])))
        for t, n in counts.items()
    }


def _cosine_sim(a: dict[str, float], b: dict[str, float]) -> float:
    dot = sum(v * b.get(t, 0) for t, v in a.items())
    na = sqrt(sum(v * v for v in a.values()))
    nb = sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def _get_threshold(param_name: str, default: float) -> float:
    """从阈值配置模块读取配置值，未配置时使用默认值。"""
    for row in store.rows("threshold"):
        if row.get("参数名称") == param_name and row.get("status") == "已确认":
            try:
                return float(row.get("当前阈值", default))
            except (ValueError, TypeError):
                return default
    return default


class IntentPredictService(BaseModuleService):
    MODULE = "intent_predict"
    ENTITY = "预测结果"
    OPERATION_TERM = "确认预测"
    ACTION_HOLD = None
    LIST_FIELDS = ["原始咨询", "预测分类", "置信度分数", "预测时间", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["原始咨询", "预测分类", "置信度分数"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认预测": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def predict_intent(self, text: str) -> dict[str, Any]:
        """对咨询文本执行 TF-IDF 意图分类，返回预测分类、置信度分数、参考样本。"""
        text = text.strip()
        if len(text) < 2:
            return {"预测分类": None, "置信度分数": 0.0, "参考样本": None, "需人工复核": True}

        # 收集所有已确认的意图类别及其关键词
        categories = [
            row for row in store.rows("category")
            if row.get("status") == "已确认" and row.get("启用状态") == "已启用"
        ]
        if not categories:
            return {"预测分类": None, "置信度分数": 0.0, "参考样本": None, "需人工复核": True}

        # 收集已确认关键词库
        keywords = [
            row for row in store.rows("keyword_lib")
            if row.get("status") == "已确认"
        ]

        # 构建类别→关键词映射
        cat_keywords: dict[str, list[str]] = {}
        for cat in categories:
            cat_name = cat.get("类别名称", "")
            if cat_name not in cat_keywords:
                cat_keywords[cat_name] = []
            kw_set_raw = cat.get("关键词集", "")
            if kw_set_raw:
                cat_keywords[cat_name].extend(
                    [kw.strip() for kw in kw_set_raw.split(",") if kw.strip()]
                )
        for kw in keywords:
            cat_name = kw.get("所属类别", "")
            if cat_name in cat_keywords:
                cat_keywords[cat_name].append(kw.get("关键词", ""))

        # 构建训练样本：每个类别的关键词作为文档；三元组携带材料来源，
        # 使预测结果可按样本撤回回执核对「实际采用的材料」。
        examples: list[tuple[str, str, dict[str, Any]]] = []
        materials: list[dict[str, Any]] = []
        for cat_name, kw_list in cat_keywords.items():
            cat_row = next(
                (c for c in categories if c.get("类别名称", "") == cat_name), None
            )
            for kw_text in kw_list:
                if not kw_text:
                    continue
                # 词库关键词记录带完整溯源；类别关键词集里的逗号词作为类别内置词。
                kw_row = next(
                    (
                        k for k in keywords
                        if k.get("所属类别", "") == cat_name
                        and k.get("关键词", "") == kw_text
                    ),
                    None,
                )
                if kw_row is not None:
                    source = {
                        "来源类型": "词库关键词",
                        "类别": cat_name,
                        "文本": kw_text,
                        "来源id": kw_row.get("id"),
                        "来源编号": kw_row.get("登记编号", ""),
                        "关键词来源": kw_row.get("来源类型", "独立登记"),
                        "派生自标注id": kw_row.get("来源标注id"),
                        "派生自标注编号": kw_row.get("来源标注编号"),
                        "核销状态": kw_row.get("核销状态", ""),
                    }
                else:
                    source = {
                        "来源类型": "类别关键词集",
                        "类别": cat_name,
                        "文本": kw_text,
                        "来源id": (cat_row or {}).get("id"),
                        "来源编号": (cat_row or {}).get("登记编号", ""),
                    }
                examples.append((cat_name, kw_text, source))
                materials.append(source)

        # 添加已确认且仍具备训练资格的标注数据作为训练样本。
        # 撤回回执停止资格的标注（状态已撤回或带停止标记/回执）一律不进入模型。
        from app.services.label_tool import LabelToolService

        withdrawn_label_ids = WithdrawalReceiptService().withdrawn_label_ids()
        for row in store.rows("label_tool"):
            if not LabelToolService.is_training_eligible(row):
                continue
            if int(row.get("id", 0)) in withdrawn_label_ids:
                continue
            label = row.get("标注类别")
            raw_text = row.get("原始文本")
            if label and raw_text:
                source = {
                    "来源类型": "标注样本",
                    "类别": label,
                    "文本": raw_text,
                    "来源id": row.get("id"),
                    "来源编号": row.get("登记编号", ""),
                    "标注人员": row.get("标注人员", ""),
                }
                examples.append((label, raw_text, source))
                materials.append(source)

        # 添加 human_review 已确认的修正记录（反馈回流）
        for row in store.rows("human_review"):
            if row.get("status") == "已确认":
                corrected = row.get("人工判定")
                original_pred = row.get("原预测分类")
                reason = row.get("修正原因", "")
                if corrected and original_pred != corrected:
                    source = {
                        "来源类型": "复核回流",
                        "类别": corrected,
                        "文本": reason,
                        "来源id": row.get("id"),
                        "来源编号": row.get("登记编号", ""),
                    }
                    examples.append((corrected, reason, source))
                    materials.append(source)

        if not examples:
            return {"预测分类": None, "置信度分数": 0.0, "参考样本": None,
                    "参考来源": None, "采用材料": [], "需人工复核": True}

        # TF-IDF 计算
        documents = [_tokenize(sample) for _, sample, _ in examples]
        freq = Counter()
        for doc in documents:
            freq.update(doc)
        doc_count = len(documents)

        query_vec = _tfidf_vector(_tokenize(text), doc_count, freq)
        doc_vecs = [_tfidf_vector(doc, doc_count, freq) for doc in documents]

        scores: dict[str, tuple[float, str, dict[str, Any]]] = {}
        for (label, sample, source), vec in zip(examples, doc_vecs):
            sim = _cosine_sim(query_vec, vec)
            if label not in scores or sim > scores[label][0]:
                scores[label] = (sim, sample, source)

        ranked = sorted(scores, key=lambda lbl: scores[lbl][0], reverse=True)
        if not ranked:
            return {"预测分类": None, "置信度分数": 0.0, "参考样本": None,
                    "参考来源": None, "采用材料": materials, "需人工复核": True}

        best_label = ranked[0]
        best_score, best_sample, best_source = scores[best_label]
        runner_up_score = scores[ranked[1]][0] if len(ranked) > 1 else 0.0

        # 从阈值配置读取判断标准
        min_conf = _get_threshold("min_confidence", 0.15)
        margin = _get_threshold("confidence_margin", 0.05)
        certain = best_score >= min_conf and best_score - runner_up_score >= margin

        return {
            "预测分类": best_label if certain else f"{best_label}(低置信度)",
            "置信度分数": round(best_score, 4),
            "参考样本": best_sample,
            "参考来源": best_source,
            "采用材料": materials,
            "材料总数": len(materials),
            "需人工复核": not certain,
            "备选分类": ranked[1] if len(ranked) > 1 else None,
            "备选分数": round(runner_up_score, 4) if len(ranked) > 1 else 0.0,
        }

    def reconcile_materials(self, prediction: dict[str, Any]) -> dict[str, Any]:
        """按样本撤回回执核对一次预测实际采用的材料及其来源归因。"""
        return WithdrawalReceiptService().reconcile_prediction(prediction)

    def predict_and_verify(self, text: str) -> dict[str, Any]:
        """打分并立即用撤回回执核对实际采用的材料。"""
        prediction = self.predict_intent(text)
        reconciliation = self.reconcile_materials(prediction)
        return {"prediction": prediction, "reconciliation": reconciliation}

    def run_action(
        self,
        entry_id: int,
        action: str,
        **_context: Any,
    ) -> tuple[dict[str, Any] | None, str]:
        """确认预测时把当时的材料归因核对结果固化到预测记录上。

        预测记录保存的「采用材料」是打分当时的依据快照；之后归档的撤回记录
        不会回溯改写这条已确认旧预测的依据。
        """
        with store.edit(self.MODULE):
            entry, msg = self._run_action(entry_id, action)
            if entry is not None and action == "确认预测":
                self._stamp_confirmation_basis(entry)
        return entry, msg

    @staticmethod
    def _stamp_confirmation_basis(entry: dict[str, Any]) -> None:
        materials = entry.get("采用材料")
        if not materials:
            entry["材料核对"] = "无材料快照（历史预测，依据保持归档不变）"
            return
        reconciliation = WithdrawalReceiptService().reconcile_prediction(
            {"采用材料": materials}
        )
        entry["材料核对结论"] = reconciliation["结论"]
        entry["材料核对通过"] = reconciliation["ok"]
        entry["材料核对时间"] = now_text()
        if not reconciliation["ok"]:
            entry["abnormal"] = True

    def compute_model_stats(self) -> dict[str, Any]:
        """基于已确认的预测结果和人工复核计算模型统计数据。"""
        predictions = [
            row for row in store.rows("intent_predict")
            if row.get("status") == "已确认"
        ]
        reviews = [
            row for row in store.rows("human_review")
            if row.get("status") == "已确认"
        ]

        total = len(predictions)
        reviewed = len(reviews)
        correct = sum(
            1 for pred in predictions
            if any(
                rev.get("登记编号") == pred.get("登记编号") and
                rev.get("原预测分类") == rev.get("人工判定")
                for rev in reviews
            )
        )

        return {
            "total_predictions": total,
            "reviewed_count": reviewed,
            "correct_count": correct,
            "accuracy": round(correct / total, 4) if total else 0.0,
            "review_ratio": round(reviewed / total, 4) if total else 0.0,
        }