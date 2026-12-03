"""回执服务的兼容导入路径：主实现见 app.services.withdrawal。"""
from app.services.withdrawal import (
    ReceiptService,
    WithdrawalReceiptService,
)

__all__ = ["WithdrawalReceiptService", "ReceiptService"]
