"""响应时效领域服务：追踪首次响应时间和解决时长，超时标记并关联升级报送联动。"""
from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class SlaService(BaseModuleService):
    MODULE = "sla"
    ENTITY = "时效记录"
    OPERATION_TERM = "标记超时"
    ACTION_HOLD = None
    LIST_FIELDS = ["咨询编号", "首次响应", "解决时长", "是否超时", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["咨询编号", "首次响应", "解决时长"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"标记超时": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in self.REQUIRED_FIELDS if not str(values.get(f) or "").strip()]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        oversla = self._check_overtime(entry)
        entry["是否超时"] = "是" if oversla else "否"
        entry["登记编号"] = entry.get("登记编号") or f"SLA-{entry['id']:04d}"
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = oversla
        rows.append(entry)
        return entry, []

    def _check_overtime(self, sla: dict[str, Any]) -> bool:
        first_response = str(sla.get("首次响应", ""))
        resolution = str(sla.get("解决时长", ""))
        for indicator in ["超时", "逾期", "延迟", "超"]:
            if indicator in first_response or indicator in resolution:
                return True
        for time_str in [first_response, resolution]:
            match = re.search(r"(\d+)", str(time_str))
            if match:
                value = int(match.group(1))
                if "小时" in str(time_str) or "h" in str(time_str).lower():
                    value *= 60
                if value > 30:
                    return True
        return False

    def run_action(self, entry_id: int, action: str, **_context: Any) -> tuple[dict[str, Any] | None, str]:
        """分离本模块修改和跨模块 escalating 操作。"""
        with store.edit(self.MODULE):
            entry, msg = self._run_action_core(entry_id, action)
        if entry and action == "标记超时":
            self._create_escalation_on_overtime(entry)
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

        if action == "标记超时":
            entry["是否超时"] = "是"
            entry["abnormal"] = True
            entry["status"] = "已确认"
            entry["pending"] = False
            return entry, f"{self.ENTITY}已标记超时"

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    def _create_escalation_on_overtime(self, sla: dict[str, Any]) -> None:
        """SLAP超时自动创建升级记录。"""
        with store.edit("escalation"):
            esc_rows = store.rows("escalation")
            esc_id = max((int(row.get("id", 0)) for row in esc_rows), default=0) + 1
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
            esc_rows.append({
                "id": esc_id,
                "咨询编号": sla.get("咨询编号", ""),
                "升级原因": "SLA超时",
                "当前处理": sla.get("负责人", ""),
                "拟处理人": "值班经理",
                "登记编号": f"ESCA-{esc_id:04d}",
                "负责人": sla.get("负责人", ""),
                "生效版本": "v1.0",
                "备注说明": f"SLA等级超时自动触发升级 SLA-{sla['id']:04d} ({now})",
                "status": "草稿",
                "pending": True,
                "abnormal": True,
            })

    def get_overtime_stats(self) -> dict[str, Any]:
        all_sla = store.rows(self.MODULE)
        confirmed = [r for r in all_sla if r.get("status") == "已确认"]
        overtime = [r for r in confirmed if r.get("是否超时") == "是"]
        return {
            "total": len(confirmed),
            "overtime": len(overtime),
            "overtime_rate": f"{len(overtime)/len(confirmed):.2%}" if confirmed else "0%",
            "on_time": len(confirmed) - len(overtime) if confirmed else 0,
        }