"""桥梁分段领域服务：v2 起每条桥段必须带桥梁编号与桩号单位。"""
from __future__ import annotations

from typing import Any

from app.domain import DomainError
from app.install_table import get_install_table
from app.services.base import BaseModuleService


class BridgeSegService(BaseModuleService):
    MODULE = "bridge_seg"
    ENTITY = "桥段"
    OPERATION_TERM = "登记桥段"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "桥梁编号",
        "段号",
        "起点桩号",
        "终点桩号",
        "桩号单位",
        "结构类型",
        "归档来源",
        "登记编号",
        "负责人",
        "生效版本",
        "备注说明",
        "对照表版本",
    ]
    REQUIRED_FIELDS = ["桥梁编号", "段号", "起点桩号", "终点桩号", "桩号单位", "归档来源"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记桥段": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        values = dict(values)
        try:
            segment = get_install_table().register_segment(values)
        except DomainError as error:
            return None, [error.message]
        values["桥梁编号"] = segment["桥梁编号"]
        values["段号"] = segment["段号"]
        values["起点桩号"] = segment["起点桩号"]
        values["终点桩号"] = segment["终点桩号"]
        values["桩号单位"] = segment["桩号单位"]
        values["对照表版本"] = segment["table_version"]

        rows = self._rows()
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        for field in self.LIST_FIELDS:
            entry[field] = values.get(field)
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    def _rows(self) -> list[dict[str, Any]]:
        from app.store import store

        return store.rows(self.MODULE)
