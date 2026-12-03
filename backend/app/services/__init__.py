"""领域服务注册表：通用资源路由按模块 key 分派到独立业务服务。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.inquiry import InquiryService
from app.services.intent_predict import IntentPredictService
from app.services.human_review import HumanReviewService
from app.services.category import CategoryService
from app.services.keyword_lib import KeywordLibService
from app.services.similar_case import SimilarCaseService
from app.services.feedback import FeedbackService
from app.services.routing import RoutingService
from app.services.model_stats import ModelStatsService
from app.services.batch_load import BatchLoadService
from app.services.agent import AgentService
from app.services.escalation import EscalationService
from app.services.template_reply import TemplateReplyService
from app.services.sla import SlaService
from app.services.quality import QualityService
from app.services.knowledge import KnowledgeService
from app.services.label_tool import LabelToolService
from app.services.threshold import ThresholdService
from app.services.withdrawal import WithdrawalReceiptService

# 样本撤回回执是标注撤回流程的配套台账；主 key 为 label_withdrawal，
# 同时登记几个语义别名，便于按「撤回回执 / withdrawal」等入口查询同一台账。
WITHDRAWAL_SERVICE = WithdrawalReceiptService()

SERVICES: dict[str, BaseModuleService] = {
    "inquiry": InquiryService(),
    "intent_predict": IntentPredictService(),
    "human_review": HumanReviewService(),
    "category": CategoryService(),
    "keyword_lib": KeywordLibService(),
    "similar_case": SimilarCaseService(),
    "feedback": FeedbackService(),
    "routing": RoutingService(),
    "model_stats": ModelStatsService(),
    "batch_load": BatchLoadService(),
    "agent": AgentService(),
    "escalation": EscalationService(),
    "template_reply": TemplateReplyService(),
    "sla": SlaService(),
    "quality": QualityService(),
    "knowledge": KnowledgeService(),
    "label_tool": LabelToolService(),
    "threshold": ThresholdService(),
    "label_withdrawal": WITHDRAWAL_SERVICE,
    "withdrawal_receipt": WITHDRAWAL_SERVICE,
    "withdrawal": WITHDRAWAL_SERVICE,
    "sample_withdrawal": WITHDRAWAL_SERVICE,
}


def service_for(module: str) -> BaseModuleService | None:
    return SERVICES.get(module)
