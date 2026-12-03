"""样本撤回回执服务的兼容导入路径。

主实现位于 app.services.withdrawal.WithdrawalReceiptService；
本模块保留按业务对象命名的导入路径，方便按「标注撤回 / 样本回执」语义引用。
"""
from app.services.withdrawal import (
    LabelWithdrawService,
    LabelWithdrawalService,
    ReceiptService,
    SampleWithdrawalService,
    WithdrawalReceiptService,
    WithdrawalService,
    same_word_text,
)

__all__ = [
    "WithdrawalReceiptService",
    "WithdrawalService",
    "SampleWithdrawalService",
    "LabelWithdrawalService",
    "LabelWithdrawService",
    "ReceiptService",
    "same_word_text",
]
