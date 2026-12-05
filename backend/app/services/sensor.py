"""传感器注册领域服务：登记时消费版本化设备装机对照表。"""
from __future__ import annotations

from typing import Any

from app.domain import DomainError, clean_text
from app.install_table import TABLE_VERSION, get_install_table
from app.services.base import BaseModuleService
from app.store import store


class SensorService(BaseModuleService):
    MODULE = "sensor"
    ENTITY = "传感器"
    OPERATION_TERM = "注册传感器"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "传感器编号",
        "安装桥段",
        "测量类型",
        "采样频率",
        "登记编号",
        "负责人",
        "生效版本",
        "备注说明",
        "交接编号",
        "装机编号",
        "桥段依据",
        "对照表版本",
    ]
    REQUIRED_FIELDS = ["传感器编号", "测量类型"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"注册传感器": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        values = dict(values)
        handoff = clean_text(values.get("交接编号"))
        device = clean_text(values.get("传感器编号"))

        table = get_install_table()
        install = None
        if handoff:
            install = table.install_for_sensor(handoff_no=handoff, device=device)
            if install is None:
                # 交接工位尚待办理：登记传感器即现场装机，按交接编号登记装机。
                # 归属由对照表判定；待补证工位会直接拒绝，不会落到别的桥。
                try:
                    install = table.register_installation(
                        handoff_no=handoff, device=device
                    )
                except DomainError as error:
                    return None, [error.message]
            reference = install.get("segment_reference") or {}
            # 版本化对照表给出的桥段依据优先于现场手填的安装桥段。
            values["安装桥段"] = (
                f"{reference.get('bridge_no')}/{reference.get('segment')}"
                if reference
                else values.get("安装桥段")
            )
            values.setdefault("装机编号", install["install_no"])
            values.setdefault("桥段依据", install.get("segment_reference"))
            values["对照表版本"] = install.get("对照表版本") or TABLE_VERSION

        missing = [
            field
            for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if not values.get("安装桥段"):
            missing.append("安装桥段")
        if missing:
            return None, missing

        if install is None and not handoff:
            # 未带交接编号时，主机桥段必须能对应到已核实桥段，避免凭空落到别的桥。
            bridge, segment = _split_reference(values["安装桥段"])
            if bridge and segment and table.find_segment(
                bridge, segment, verified_only=True
            ) is None:
                return None, [f"安装桥段 {values['安装桥段']} 没有已核实的桥段依据"]

        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        for field in self.LIST_FIELDS:
            if field in values:
                entry[field] = values.get(field)
        entry.setdefault("交接编号", handoff or None)
        entry["对照表版本"] = values.get("对照表版本") or TABLE_VERSION
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []


def _split_reference(reference: str) -> tuple[str | None, str | None]:
    from app.domain import split_install_reference

    return split_install_reference(reference)
