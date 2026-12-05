"""装机对照表 v2 的行为契约：迁移、推断归属、导入核对与幂等装机。"""

import os
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from asgi_client import request

from app.domain import (
    DomainError,
    extract_bridge_hints,
    normalize_segment,
    parse_chainage,
    same_bridge,
)
from app.install_table import InstallTable, reset_install_tables
from app.seed import SEED_ROWS


LEGACY = (
    "段号,起点桩号,终点桩号,归档来源,交接编号\n"
    "T3,K2+100,K2+400,桥A T3 段归档扫描件 A-T3-ARCH-021,HAND-A-T3-2026\n"
    "T4,K2+450,K2+700,归档不全,HAND-T4-2026\n"
)


class InstallTableCase(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(temp) / "install.db")
        self.enterContext(patch.dict(os.environ, {"WORKBENCH_INSTALL_DB": self.path,
                                                  "WORKBENCH_DB": str(Path(temp) / "wb.db")}))
        reset_install_tables()
        self.table = InstallTable(self.path)

    def tearDown(self):
        reset_install_tables()

    # --------------------------------------------------------------- 迁移
    def test_legacy_rows_resolve_only_unique_evidence(self):
        summary = self.table.ingest_table(LEGACY, source_file="现场桥段交接表.csv")
        self.assertEqual(summary["total"], 2)
        t3, t4 = summary["rows"]
        self.assertEqual(t3["status"], "待办理")
        self.assertEqual(t3["segment_reference"]["bridge_no"], "桥A")
        self.assertEqual(t3["segment_reference"]["segment"], "T3")
        self.assertTrue(t3["independent"])
        self.assertEqual(t4["status"], "待补证")
        self.assertIsNone(t4["segment_reference"])
        # 归档不全的旧 T4 绝不能分给桥 B。
        self.assertNotIn("桥B", str(t4))
        self.assertTrue(summary["blocked_workstations"])

    def test_same_file_same_device_has_single_install_number(self):
        self.table.ingest_table(LEGACY, source_file="现场桥段交接表.csv")
        first = self.table.register_installation(
            handoff_no="HAND-A-T3-2026", device="SENS-T3-01"
        )
        replay = self.table.register_installation(
            handoff_no="HAND-A-T3-2026", device="SENS-T3-01"
        )
        self.assertEqual(first["install_no"], replay["install_no"])
        self.assertEqual(len(self.table.list_installs(device="SENS-T3-01")), 1)
        # 重交同一份文件：工位按文件指纹识别为重复，不新增第二条。
        summary = self.table.ingest_table(LEGACY, source_file="现场桥段交接表.csv")
        self.assertEqual(summary["duplicate"], 2)
        self.assertEqual(len(self.table.list_migrations()), 3)  # 含升级前已确认单

    def test_blocked_workstation_cannot_be_assigned_to_other_bridge(self):
        self.table.ingest_table(LEGACY, source_file="现场桥段交接表.csv")
        with self.assertRaises(DomainError) as raised:
            self.table.register_installation(
                handoff_no="HAND-T4-2026", device="SENS-T4-01"
            )
        self.assertIn("补证", raised.exception.message)
        # 已确定属桥 A 的 T3 仍可独立办理，不受同批 T4 阻塞。
        install = self.table.register_installation(
            handoff_no="HAND-A-T3-2026", device="SENS-T3-02"
        )
        self.assertEqual(install["segment_reference"]["bridge_no"], "桥A")
        with self.assertRaises(DomainError):
            self.table.register_installation(
                handoff_no="HAND-A-T3-2026", device="SENS-T3-03", bridge_no="桥B"
            )

    def test_ambiguous_legacy_t4_is_not_guessed(self):
        # 归档来源只写段号与桩号、且桥 A/桥 B 都有同名 T4 时，不得猜测。
        ambiguous = "段号,起点桩号,终点桩号,归档来源\nT4,K2+450,K2+700,T4 段现场记录\n"
        summary = self.table.ingest_table(ambiguous)
        row = summary["rows"][0]
        self.assertEqual(row["status"], "待补证")
        self.assertIn("需补证", row["reason"])

    def test_legacy_source_naming_bridge_b_keeps_bridge_b(self):
        table = InstallTable(self.path)
        text = (
            "段号,起点桩号,终点桩号,归档来源\n"
            "T4,K0+050,K0+300,桥B T4 段归档 B-T4-ARCH-011\n"
        )
        summary = table.ingest_table(text)
        row = summary["rows"][0]
        self.assertEqual(row["status"], "待办理")
        self.assertEqual(row["segment_reference"]["bridge_no"], "桥B")

    def test_pending_handoff_alone_can_be_processed_within_blocked_batch(self):
        # 同一批里 T4 待补证时，T3 仍可按自己的交接编号单独办理。
        summary = self.table.ingest_table(
            LEGACY, source_file="现场桥段交接表.csv", batch_ref="BATCH-MIX"
        )
        t3 = summary["rows"][0]
        install = self.table.register_installation(
            handoff_no=t3["handoff_no"], device="SENS-T3-01"
        )
        self.assertEqual(install["segment_reference"]["bridge_no"], "桥A")
        # 用批次号整批办理必须失败，不能把 T3/T4 一起挂到某一桥。
        with self.assertRaises(DomainError):
            self.table.register_installation(
                handoff_no="BATCH-MIX", device="SENS-T3-01"
            )

    # ------------------------------------------------------------- v2 文件
    def test_v2_requires_bridge_and_unit_and_range(self):
        self.table.register_segment(
            {
                "桥梁编号": "桥C",
                "段号": "T5",
                "起点桩号": "0",
                "终点桩号": "500000",
                "桩号单位": "mm",
                "归档来源": "桥C T5 归档",
            }
        )
        v2 = (
            "版本,桥梁编号,段号,起点桩号,终点桩号,桩号单位,设备编号,交接编号\n"
            "v2,桥A,T3,K2+150,K2+380,m,SENS-A,H-A\n"
            "v2,桥A,T4,K2+450,K2+700,cm,SENS-B,H-B\n"
            "v2,桥B,T4,K2+500,K2+560,m,SENS-C,H-C\n"
            "v2,桥C,T5,2000,3000,mm,SENS-D,H-D\n"
            "v2,桥C,T5,2200,2800,毫米,SENS-E,H-E\n"
        )
        summary = self.table.ingest_table(v2)
        rows = summary["rows"]
        self.assertEqual(rows[0]["status"], "待办理")
        # 单位与登记范围不一致：拒收，不能借 cm 把桩号缩到范围内。
        self.assertEqual(rows[1]["status"], "待补证")
        self.assertIn("单位", rows[1]["reason"])
        # 桥 B 的 T4 登记范围是 K0+000~K0+400，K2+500 超出范围。
        self.assertEqual(rows[2]["status"], "待补证")
        self.assertIn("范围", rows[2]["reason"])
        # mm 单位下桩号落在桥 C T5 的登记范围内。
        self.assertEqual(rows[3]["status"], "待办理")
        self.assertEqual(rows[3]["segment_reference"]["桥梁编号"], "桥C")
        # “毫米”是 mm 的同义写法，与登记单位等价。
        self.assertEqual(rows[4]["status"], "待办理")

    def test_synonym_bridge_names_land_same_segment(self):
        self.table.register_segment(
            {
                "桥梁编号": "白龙江大桥",
                "段号": "T1",
                "起点桩号": "K0+000",
                "终点桩号": "K0+500",
                "桩号单位": "m",
                "归档来源": "白龙江大桥 T1 归档",
            }
        )
        v2 = (
            "版本,桥梁编号,段号,起点桩号,终点桩号,桩号单位,设备编号\n"
            "v2,白龙江桥,T1,K0+050,K0+300,m,SENS-1\n"
            "v2,Bridge 白龙江大桥,T1,50,300,m,SENS-2\n"
        )
        summary = self.table.ingest_table(v2)
        for row in summary["rows"]:
            self.assertEqual(row["status"], "待办理")
            self.assertEqual(row["segment_reference"]["桥梁编号"], "白龙江大桥")

    def test_chainage_units_are_consistent(self):
        metres, unit = parse_chainage("K2+150")
        self.assertEqual(metres, 2150)
        self.assertEqual(parse_chainage("2150", "mm")[0], Decimal("2.15"))
        self.assertEqual(parse_chainage("1.2km")[0], 1200)
        self.assertTrue(same_bridge("桥A", "BR-A"))
        self.assertEqual(normalize_segment("t-03"), "T3")

    def test_new_segment_requires_unit_and_archive(self):
        with self.assertRaises(DomainError):
            self.table.register_segment(
                {"桥梁编号": "桥C", "段号": "T1", "起点桩号": "0", "终点桩号": "100",
                 "归档来源": "桥C T1 归档"}
            )
        with self.assertRaises(DomainError):
            self.table.register_segment(
                {"桥梁编号": "桥C", "段号": "T1", "起点桩号": "0", "终点桩号": "100",
                 "桩号单位": "m", "归档来源": "归档不全"}
            )
    # --------------------------------------------------------- 升级前依据
    def test_pre_upgrade_confirmation_keeps_segment_reference(self):
        refs = self.table.reference_for_handoff("HAND-A-T2-2025")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["segment_reference"]["bridge_no"], "桥A")
        self.assertEqual(refs[0]["segment_reference"]["segment"], "T2")
        single = self.table.reference_for_handoff(
            "HAND-A-T2-2025", device="SENS-A-T2-01"
        )
        self.assertEqual(single[0]["install_no"], refs[0]["install_no"])

    def test_install_reference_by_install_number(self):
        installs = self.table.reference_for_handoff("HAND-A-T2-2025")
        again = self.table.install_reference(installs[0]["install_no"])
        self.assertEqual(again["segment_reference"]["bridge_no"], "桥A")


class HttpContractCase(unittest.TestCase):
    """经 FastAPI 路由跑同样场景，确认字段别名与状态码。"""

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "WORKBENCH_INSTALL_DB": str(Path(temp) / "install.db"),
                    "WORKBENCH_DB": str(Path(temp) / "wb.sqlite3"),
                },
            )
        )
        reset_install_tables()
        from app.main import app
        from app.store import store

        store.path = Path(temp) / "wb.sqlite3"
        store.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(store.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )
        self.app = app

    def tearDown(self):
        reset_install_tables()

    def call(self, method, path, params=None, json_body=None):
        response = request(self.app, method, path, params=params, json_body=json_body)
        return response.status_code, response.json()

    def test_sensor_intake_consumes_versioned_table(self):
        status, describe = self.call("GET", "/api/install-table")
        self.assertEqual(status, 200)
        self.assertEqual(describe["table_version"], "2.0")

        status, result = self.call(
            "POST",
            "/api/intake/sensor",
            json_body={
                "传感器编号": "SENS-T3-01",
                "测量类型": "应变",
                "交接编号": "HAND-A-T3-2026",
            },
        )
        self.assertEqual(status, 201)
        entry = result["entry"]
        self.assertEqual(entry["安装桥段"], "桥A/T3")
        self.assertEqual(entry["对照表版本"], "2.0")
        self.assertTrue(entry["装机编号"].startswith("INST-"))

        # 待补证的 T4 不能借登记接口落到桥 B。
        status, blocked = self.call(
            "POST",
            "/api/intake/sensor",
            json_body={
                "传感器编号": "SENS-T4-01",
                "测量类型": "应变",
                "交接编号": "HAND-T4-2026",
            },
        )
        self.assertEqual(status, 422)
        self.assertIn("补证", blocked["detail"]["missing"][0])

    def test_install_endpoint_replay_and_cross_bridge(self):
        status, first = self.call(
            "POST",
            "/api/install-table/installs",
            json_body={"交接编号": "HAND-A-T3-2026", "设备编号": "SENS-T3-01"},
        )
        self.assertEqual(status, 201)
        number = first["install"]["install_no"]
        status, replay = self.call(
            "POST",
            "/api/install-table/installs",
            json_body={"交接编号": "HAND-A-T3-2026", "设备编号": "SENS-T3-01"},
        )
        self.assertEqual(replay["install"]["install_no"], number)
        status, cross = self.call(
            "POST",
            "/api/install-table/installs",
            json_body={
                "交接编号": "HAND-A-T3-2026",
                "设备编号": "SENS-T3-01",
                "桥梁编号": "桥B",
            },
        )
        self.assertEqual(status, 409)
        status, total = self.call("GET", "/api/install-table/installs")
        self.assertEqual(total["total"], 2)  # 升级前已确认单 + 本次装机

    def test_reference_endpoint_serves_pre_upgrade_confirmations(self):
        status, result = self.call(
            "GET", "/api/install-table/reference", params={"交接编号": "HAND-A-T2-2025"}
        )
        self.assertEqual(status, 200)
        reference = result["items"][0]["segment_reference"]
        self.assertEqual(reference["桥梁编号"], "桥A")
        self.assertEqual(reference["段号"], "T2")
        self.assertEqual(reference["table_version"], "2.0")

    def test_bridge_seg_intake_needs_unit_and_surfaces_reason(self):
        status, result = self.call(
            "POST",
            "/api/intake/bridge_seg",
            json_body={
                "桥梁编号": "桥C",
                "段号": "T1",
                "起点桩号": "K0+000",
                "终点桩号": "K0+500",
                "桩号单位": "m",
            },
        )
        self.assertEqual(status, 422)
        self.assertIn("归档来源", json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
