"""设备装机对照表 v2：分段主数据、交接表迁移、导入核对和装机登记。

模型说明：
- ``segments``       桥段主数据（v2 起每条桥段都带桥梁编号与桩号单位）。
- ``migrations``     一份交接表里的一行 = 一个"交接工位"，导入时分配交接编号。
- ``installs``       现场员凭交接编号 + 设备编号办理的装机登记。

幂等约定：
- 同一份交接文件重交：按 (文件指纹, 行号) 识别为重复工位，不重复入库。
- 同一份文件、同一台设备重交：按 (交接编号, 设备) 与 (设备, 所属桥段)
  双重唯一约束，返回原装机编号，不会生成第二个。
- 旧文件（v1）没有桥梁编号，只按归档来源核实归属；来源不能唯一指向某桥某段
  时标记为待补证，绝不猜测到其他桥梁。
- 新版文件（v2）必须带桥梁编号与桩号单位；单位不一致、桩号超出登记范围、
  或桥梁同义写法指向不同桥段时拒收。
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from app.domain import (
    DomainError,
    clean_text,
    device_key,
    extract_bridge_hints,
    format_chainage,
    installation_number,
    is_ambiguous_source,
    normalize_bridge_key,
    normalize_segment,
    normalize_unit,
    parse_chainage,
    same_bridge,
    same_segment,
)

TABLE_VERSION = "2.0"

STATUS_PENDING = "待办理"
STATUS_INSTALLED = "已装机"
STATUS_BLOCKED = "待补证"
STATUS_ARCHIVED = "已归档"
STATUS_CONFIRMED = "已确认"

def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _cell(row: dict, *names: str) -> str:
    for name in names:
        if name in row and row[name] is not None:
            return clean_text(row[name])
    return ""


def _public_segment(row: dict | None) -> dict | None:
    if not row:
        return None
    data = {
        "id": row["id"],
        "bridge_no": row["bridge_no"],
        "segment": row["segment"],
        "start": row["display_start"],
        "end": row["display_end"],
        "unit": row["unit"],
        "table_version": row["table_version"],
        "provenance": row["provenance"],
        "status": row["status"],
        "verified": bool(row["verified"]),
        "archive_source": row["archive_source"],
    }
    # 中英双键，方便现场脚本直接消费。
    data.update(
        {
            "桥梁编号": row["bridge_no"],
            "段号": row["segment"],
            "起点桩号": row["display_start"],
            "终点桩号": row["display_end"],
            "桩号单位": row["unit"],
        }
    )
    return data


class InstallTable:
    """SQLite 持久化的桥段主数据、交接迁移与装机登记。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else default_install_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            self._schema(db)
        self._seed()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _schema(db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS segments (
                id INTEGER PRIMARY KEY,
                bridge_no TEXT NOT NULL,
                bridge_key TEXT NOT NULL,
                segment TEXT NOT NULL,
                segment_key TEXT NOT NULL,
                start_m REAL NOT NULL,
                end_m REAL NOT NULL,
                unit TEXT NOT NULL,
                display_start TEXT NOT NULL,
                display_end TEXT NOT NULL,
                archive_source TEXT NOT NULL DEFAULT '',
                provenance TEXT NOT NULL DEFAULT 'v1',
                table_version TEXT NOT NULL,
                status TEXT NOT NULL,
                verified INTEGER NOT NULL DEFAULT 1,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS segments_identity
                ON segments(bridge_key, segment_key, start_m, end_m);

            CREATE TABLE IF NOT EXISTS migrations (
                id INTEGER PRIMARY KEY,
                source_file TEXT NOT NULL DEFAULT '',
                source_fingerprint TEXT NOT NULL DEFAULT '',
                source_version TEXT NOT NULL,
                batch_ref TEXT NOT NULL,
                row_no INTEGER NOT NULL DEFAULT 0,
                bridge_no TEXT,
                segment TEXT,
                start_m REAL,
                end_m REAL,
                unit TEXT,
                device TEXT,
                device_key TEXT NOT NULL DEFAULT '',
                provenance TEXT,
                status TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                segment_id INTEGER,
                handoff_no TEXT,
                created_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS migrations_file_row
                ON migrations(source_fingerprint, row_no);
            CREATE UNIQUE INDEX IF NOT EXISTS migrations_handoff
                ON migrations(handoff_no) WHERE handoff_no IS NOT NULL AND handoff_no <> '';

            CREATE TABLE IF NOT EXISTS installs (
                id INTEGER PRIMARY KEY,
                install_no TEXT NOT NULL UNIQUE,
                handoff_no TEXT NOT NULL,
                device_key TEXT NOT NULL,
                device TEXT NOT NULL,
                migration_id INTEGER,
                segment_id INTEGER NOT NULL,
                source_fingerprint TEXT NOT NULL DEFAULT '',
                displayed_bridge TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS installs_handoff_device
                ON installs(handoff_no, device_key);
            CREATE UNIQUE INDEX IF NOT EXISTS installs_file_device
                ON installs(source_fingerprint, device_key)
                WHERE source_fingerprint <> '';
            """
        )
        # 兼容早期数据库：补齐新列。
        columns = {row[1] for row in db.execute("PRAGMA table_info(migrations)")}
        for name, ddl in [
            ("row_no", "ALTER TABLE migrations ADD COLUMN row_no INTEGER NOT NULL DEFAULT 0"),
            ("device_key", "ALTER TABLE migrations ADD COLUMN device_key TEXT NOT NULL DEFAULT ''"),
        ]:
            if name not in columns:
                db.execute(ddl)
        install_columns = {row[1] for row in db.execute("PRAGMA table_info(installs)")}
        if "source_fingerprint" not in install_columns:
            db.execute(
                "ALTER TABLE installs ADD COLUMN source_fingerprint TEXT NOT NULL DEFAULT ''"
            )

    # ------------------------------------------------------------------ 查询
    def segment_row(self, segment_id: int) -> dict | None:
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM segments WHERE id=?", (segment_id,)).fetchone()
        return dict(row) if row else None

    def find_segment(
        self, bridge_no: str, segment: str, *, verified_only: bool = False
    ) -> dict | None:
        """按桥梁同义写法 + 段号查找唯一桥段；多于一条时返回 None。"""

        with closing(self.connect()) as db:
            rows = [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM segments WHERE segment_key=?",
                    (normalize_segment(segment),),
                )
            ]
        matches = [row for row in rows if same_bridge(row["bridge_no"], bridge_no)]
        if verified_only:
            matches = [
                row
                for row in matches
                if row["verified"] and row["status"] != STATUS_BLOCKED
            ]
        return matches[0] if len(matches) == 1 else None

    def segments_for_bridge(self, bridge_no: str) -> list[dict]:
        with closing(self.connect()) as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM segments ORDER BY id")]
        return [row for row in rows if same_bridge(row["bridge_no"], bridge_no)]

    def all_segments(self) -> list[dict]:
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute("SELECT * FROM segments ORDER BY id")]

    def list_segments(self) -> list[dict]:
        return [_public_segment(row) for row in self.all_segments()]

    def list_migrations(
        self,
        *,
        status: str | None = None,
        batch_ref: str | None = None,
        handoff_no: str | None = None,
    ) -> list[dict]:
        query = "SELECT * FROM migrations"
        filters: list[str] = []
        params: list[object] = []
        if status:
            filters.append("status=?")
            params.append(status)
        if batch_ref:
            filters.append("batch_ref=?")
            params.append(batch_ref)
        if handoff_no:
            filters.append("handoff_no=?")
            params.append(handoff_no)
        if filters:
            query += " WHERE " + " AND ".join(filters)
        with closing(self.connect()) as db:
            rows = [dict(row) for row in db.execute(query + " ORDER BY id", params)]
        return [self._public_migration(row, self.segment_row(row["segment_id"])) for row in rows]

    @staticmethod
    def _requirement(row: dict) -> str:
        if row["status"] == STATUS_BLOCKED:
            return (
                "该工位尚未能按归档来源唯一确定桥梁归属，需补充原始交接单或归档来源；"
                "补证前不得分配到任何其他桥梁。"
            )
        if row["status"] == STATUS_PENDING:
            return "可凭交接编号与设备编号办理装机登记。"
        if row["status"] == STATUS_INSTALLED:
            return "已完成装机登记。"
        return "记录已归档。"

    def _public_migration(self, row: dict, segment: dict | None = None) -> dict:
        data = dict(row)
        data["requirement"] = self._requirement(row)
        data["segment_reference"] = _public_segment(segment)
        data.update(
            {
                "交接编号": row.get("handoff_no") or "",
                "文件版本": row.get("source_version"),
                "状态": row.get("status"),
                "原因": row.get("reason") or "",
            }
        )
        return data

    def list_installs(
        self,
        *,
        handoff_no: str | None = None,
        device: str | None = None,
        fingerprint: str | None = None,
    ) -> list[dict]:
        query = "SELECT * FROM installs"
        filters: list[str] = []
        params: list[object] = []
        if handoff_no:
            filters.append("handoff_no=?")
            params.append(handoff_no)
        if device:
            filters.append("device_key=?")
            params.append(device_key(device))
        if fingerprint:
            filters.append("source_fingerprint=?")
            params.append(fingerprint)
        if filters:
            query += " WHERE " + " AND ".join(filters)
        with closing(self.connect()) as db:
            rows = [dict(row) for row in db.execute(query + " ORDER BY id", params)]
        return [self._public_install(row) for row in rows]

    def _public_install(self, row: dict) -> dict:
        segment = self.segment_row(row["segment_id"])
        data = dict(row)
        data["segment_reference"] = _public_segment(segment)
        data["桥段依据"] = data["segment_reference"]
        data["对照表版本"] = TABLE_VERSION
        return data

    def find_install(self, install_no: str) -> dict | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM installs WHERE install_no=?", (install_no,)
            ).fetchone()
        return self._public_install(dict(row)) if row else None

    def install_for_sensor(self, *, handoff_no: str, device: str) -> dict | None:
        handoff = clean_text(handoff_no)
        if not handoff:
            return None
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM installs WHERE handoff_no=? AND device_key=?",
                (handoff, device_key(device)),
            ).fetchone()
        return self._public_install(dict(row)) if row else None

    # ------------------------------------------------------------ 主数据操作
    def register_segment(self, values: dict, *, table_version: str = "2.0") -> dict:
        bridge_no = clean_text(values.get("桥梁编号"))
        segment = clean_text(values.get("段号"))
        if not bridge_no or not segment:
            raise DomainError("新桥段必须同时给出桥梁编号与段号", 422)
        unit_value = clean_text(values.get("桩号单位"))
        if not unit_value:
            raise DomainError("新版桥段必须给出桩号单位（mm/cm/m/km）", 422)
        unit = normalize_unit(unit_value)
        start_m, start_unit = parse_chainage(values.get("起点桩号"), unit)
        end_m, end_unit = parse_chainage(values.get("终点桩号"), unit)
        if normalize_unit(start_unit) != unit or normalize_unit(end_unit) != unit:
            raise DomainError("桩号单位与桩号内标注的单位不一致", 422)
        if start_m >= end_m:
            raise DomainError("起点桩号必须小于终点桩号", 422)
        source = clean_text(values.get("归档来源"))
        if is_ambiguous_source(source):
            raise DomainError("新桥段缺少可核实的归档来源，需补证后再登记", 422)
        verified = 1
        with closing(self.connect()) as db, db:
            existing = db.execute(
                """SELECT * FROM segments
                   WHERE bridge_key=? AND segment_key=? AND start_m=? AND end_m=?""",
                (
                    normalize_bridge_key(bridge_no),
                    normalize_segment(segment),
                    float(start_m),
                    float(end_m),
                ),
            ).fetchone()
            if existing:
                return _public_segment(dict(existing))
            cursor = db.execute(
                """INSERT INTO segments(
                    bridge_no,bridge_key,segment,segment_key,start_m,end_m,unit,
                    display_start,display_end,archive_source,provenance,table_version,
                    status,verified,note,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    bridge_no,
                    normalize_bridge_key(bridge_no),
                    segment,
                    normalize_segment(segment),
                    float(start_m),
                    float(end_m),
                    unit,
                    format_chainage(start_m, unit, values.get("起点桩号")),
                    format_chainage(end_m, unit, values.get("终点桩号")),
                    source,
                    "v2",
                    table_version,
                    STATUS_CONFIRMED,
                    verified,
                    clean_text(values.get("备注说明")),
                    _now(),
                    _now(),
                ),
            )
            row = db.execute(
                "SELECT * FROM segments WHERE id=?", (cursor.lastrowid,)
            ).fetchone()
        return _public_segment(dict(row))

    # ------------------------------------------------------------------ 导入
    def ingest_table(
        self, text: str, *, source_file: str = "", batch_ref: str = ""
    ) -> dict:
        """登记一份交接表（v1 旧格式或 v2 新版），逐行判定，不因一行失败而中断。"""

        version, rows = _parse_rows(text)
        version = _detect_version(version, rows)
        fingerprint = _fingerprint(text)
        batch = clean_text(batch_ref) or "BATCH-" + fingerprint[:12]

        summary: dict = {
            "ok": True,
            "table_version": TABLE_VERSION,
            "source_version": version,
            "source_fingerprint": fingerprint,
            "batch_ref": batch,
            "source_file": source_file,
            "total": len(rows),
            "accepted": 0,
            "blocked": 0,
            "duplicate": 0,
            "pending": 0,
            "installed": 0,
            "errors": [],
            "rows": [],
        }
        for row_no, row in enumerate(rows, start=1):
            result = self._stage_row(
                row,
                version=version,
                source_file=source_file,
                fingerprint=fingerprint,
                batch_ref=batch,
                row_no=row_no,
            )
            summary["rows"].append(result)
            if result["outcome"] == "duplicate":
                summary["duplicate"] += 1
            elif result["status"] == STATUS_BLOCKED:
                summary["blocked"] += 1
                summary["errors"].append(
                    {"row": row_no, "handoff_no": result.get("handoff_no"), "error": result.get("reason")}
                )
            elif result["status"] == STATUS_INSTALLED:
                summary["installed"] += 1
            else:
                summary["pending"] += 1
                summary["accepted"] += 1
            result["independent"] = result["status"] == STATUS_PENDING

        summary["complete"] = summary["blocked"] == 0
        summary["independent_workstations"] = [
            {
                "handoff_no": row["handoff_no"],
                "segment_reference": row["segment_reference"],
            }
            for row in summary["rows"]
            if row["status"] == STATUS_PENDING
        ]
        summary["blocked_workstations"] = [
            {"handoff_no": row["handoff_no"], "reason": row["reason"]}
            for row in summary["rows"]
            if row["status"] == STATUS_BLOCKED
        ]
        return summary

    def _stage_row(
        self,
        row: dict,
        *,
        version: str,
        source_file: str,
        fingerprint: str,
        batch_ref: str,
        row_no: int,
    ) -> dict:
        device = _cell(row, "设备编号", "传感器编号", "device", "device_no")
        handoff = _cell(row, "交接编号", "handoff_no") or f"{batch_ref}-R{row_no}"
        segment_raw = _cell(row, "段号", "segment", "segment_no")
        source = _cell(row, "归档来源", "archive_source", "来源")
        # 旧文件只含段号与起讫桩号；只有当行内没有可核实来源、文件本身
        # 明确带桥名时，才把文件名当作补充证据，避免把文件名当成万能依据。
        effective_source = source
        if is_ambiguous_source(source) and not is_ambiguous_source(source_file):
            effective_source = source_file

        with closing(self.connect()) as db:
            existing = db.execute(
                "SELECT * FROM migrations WHERE source_fingerprint=? AND row_no=?",
                (fingerprint, row_no),
            ).fetchone()
            if existing is None and handoff:
                # 仍是同一份交接表、同一个工位重交（例如文件换行/编码变化），
                # 工位以文件内交接编号为准；不同文件里出现同一工位时另行处理。
                existing = db.execute(
                    "SELECT * FROM migrations WHERE handoff_no=? AND "
                    "device_key=? AND (batch_ref=? OR source_fingerprint=?)",
                    (handoff, device_key(device), batch_ref, fingerprint),
                ).fetchone()
        if existing:
            record = dict(existing)
            record = self._public_migration(record, self.segment_row(record["segment_id"]))
            record["outcome"] = "duplicate"
            record["install_no"] = _install_no_for(self, record["id"])
            record["independent"] = record["status"] == STATUS_PENDING
            return record

        try:
            if version == "v1":
                staged = self._stage_v1(row, segment_raw, effective_source, device)
            else:
                staged = self._stage_v2(row, segment_raw)
        except DomainError as error:
            staged = {
                "status": STATUS_BLOCKED,
                "reason": error.message,
                "provenance": "v1" if version == "v1" else "v2",
            }

        with closing(self.connect()) as db:
            try:
                with db:
                    cursor = db.execute(
                        """INSERT INTO migrations(
                            source_file,source_fingerprint,source_version,batch_ref,row_no,
                            bridge_no,segment,start_m,end_m,unit,device,device_key,provenance,
                            status,reason,segment_id,handoff_no,created_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            source_file,
                            fingerprint,
                            version,
                            batch_ref,
                            row_no,
                            staged.get("bridge_no"),
                            staged.get("segment"),
                            staged.get("start_m"),
                            staged.get("end_m"),
                            staged.get("unit"),
                            device,
                            device_key(device),
                            staged.get("provenance"),
                            staged["status"],
                            staged.get("reason", ""),
                            staged.get("segment_id"),
                            handoff,
                            _now(),
                        ),
                    )
                    record = dict(
                        db.execute(
                            "SELECT * FROM migrations WHERE id=?", (cursor.lastrowid,)
                        ).fetchone()
                    )
            except sqlite3.IntegrityError:
                # 交接编号已被占用：说明这不是本文件的新工位，按重复处理，
                # 不再新建第二条迁移记录。
                prior = db.execute(
                    "SELECT * FROM migrations WHERE handoff_no=?", (handoff,)
                ).fetchone()
                if prior is None:
                    raise
                record = dict(prior)
                record = self._public_migration(
                    record, self.segment_row(record["segment_id"])
                )
                record["outcome"] = "duplicate"
                record["install_no"] = _install_no_for(self, record["id"])
                return record
        # 新工位在默认归档来源下已核实：导入时即分配交接编号，
        # 施工现场可凭它单独办理该桥段，不必等同批其他工位补齐。
        public = self._public_migration(record, self.segment_row(record["segment_id"]))
        public["outcome"] = "blocked" if record["status"] == STATUS_BLOCKED else "accepted"
        public["install_no"] = None
        public["independent"] = record["status"] == STATUS_PENDING
        return public

    def _stage_v1(
        self, row: dict, segment_raw: str, source: str, device: str
    ) -> dict:
        """旧文件：只能凭归档来源核实归属，绝不猜测其他桥梁。"""

        if not segment_raw:
            raise DomainError("旧文件缺少段号，无法确定桥段")
        start_raw = row.get("起点桩号") or row.get("start")
        end_raw = row.get("终点桩号") or row.get("end")
        if start_raw in (None, "") or end_raw in (None, ""):
            raise DomainError("旧文件缺少完整起讫桩号，归档不全")
        start_m, unit = parse_chainage(start_raw)
        end_m, _ = parse_chainage(end_raw, unit)
        if start_m >= end_m:
            raise DomainError("旧文件起讫桩号顺序异常，归档不全")
        if is_ambiguous_source(source):
            raise DomainError(
                "旧文件缺少可核实的归档来源，无法唯一确定桥梁归属；需补证后再办理"
            )

        candidates = self._v1_candidates(segment_raw, start_m, end_m, source)
        if not candidates:
            raise DomainError(
                "归档来源不能唯一确定该段属于哪一桥，需补充原始交接单后再办理"
            )
        if len(candidates) > 1:
            raise DomainError(
                "归档来源同时指向多个桥段，无法唯一确定归属；需补证后再办理"
            )
        segment = candidates[0]
        return {
            "status": STATUS_PENDING,
            "reason": "归档来源可唯一确定原桥段归属，保留原归属",
            "provenance": "v1",
            "segment_id": segment["id"],
            "bridge_no": segment["bridge_no"],
            "segment": segment["segment"],
            "start_m": segment["start_m"],
            "end_m": segment["end_m"],
            "unit": segment["unit"],
        }

    def _v1_candidates(self, segment_raw: str, start_m, end_m, source: str) -> list[dict]:
        """以段号为主、归档来源为证据；同名段出现在多桥时不允许猜。"""

        matches = [
            row for row in self.all_segments() if same_segment(row["segment"], segment_raw)
        ]
        if not matches:
            raise DomainError(f"归档来源中找不到段 {segment_raw} 的桥段依据")

        known = sorted({row["bridge_no"] for row in self.all_segments()})
        hints = extract_bridge_hints(source, known)
        if hints:
            matches = [
                row
                for row in matches
                if any(same_bridge(hint, row["bridge_no"]) for hint in hints)
            ]
            if not matches:
                # 来源明确指向别的桥，不能为了办结就挂到这条同名段上。
                raise DomainError(
                    "归档来源指向的桥梁与已登记桥段不一致，需补证后再办理"
                )
        else:
            bridges = {normalize_bridge_key(row["bridge_no"]) for row in matches}
            if len(bridges) > 1:
                return matches  # 交由调用方按"多候选"处理，不选任何一条。

        contained = [
            row
            for row in matches
            if float(row["start_m"]) <= float(start_m) and float(end_m) <= float(row["end_m"])
        ]
        if not contained:
            raise DomainError(
                "旧文件桩号不在归档桥段的登记范围内，无法确认归属；需补证后再办理"
            )
        return contained

    def _stage_v2(self, row: dict, segment_raw: str) -> dict:
        """新版文件：桥梁编号、桩号单位、登记范围三方一致才可办理。"""

        bridge = _cell(row, "桥梁编号", "bridge", "bridge_no")
        unit_raw = _cell(row, "桩号单位", "unit")
        if not bridge:
            raise DomainError("新版交接文件缺少桥梁编号", 422)
        if not unit_raw:
            raise DomainError("新版交接文件缺少桩号单位", 422)
        if not segment_raw:
            raise DomainError("新版交接文件缺少段号", 422)
        unit = normalize_unit(unit_raw)
        start_raw = row.get("起点桩号") or row.get("start")
        end_raw = row.get("终点桩号") or row.get("end")
        if start_raw in (None, "") or end_raw in (None, ""):
            raise DomainError("新版交接文件缺少完整起讫桩号", 422)
        start_m, start_unit = parse_chainage(start_raw, unit)
        end_m, end_unit = parse_chainage(end_raw, unit)
        if normalize_unit(start_unit) != unit or normalize_unit(end_unit) != unit:
            raise DomainError("桩号内标注的单位与桩号单位不一致", 422)
        if start_m >= end_m:
            raise DomainError("起点桩号必须小于终点桩号", 422)

        segment = self.find_segment(bridge, segment_raw, verified_only=True)
        if segment is None:
            loose = self.find_segment(bridge, segment_raw)
            if loose is not None:
                raise DomainError("该桥段尚未核实归档来源，需补证后再办理")
            raise DomainError(f"桥梁 {bridge} 下没有段 {segment_raw} 的登记桥段", 422)

        if normalize_unit(segment["unit"]) != unit:
            raise DomainError(
                f"文件桩号单位 {unit_raw} 与桥段登记单位 {segment['unit']} 不一致；"
                "请按登记单位换算后重新提交",
                422,
            )
        if not (
            float(segment["start_m"]) <= float(start_m)
            and float(end_m) <= float(segment["end_m"])
        ):
            raise DomainError(
                f"桩号 {start_raw}~{end_raw} 超出桥段登记范围 "
                f"{segment['display_start']}~{segment['display_end']}"
                f"（{segment['unit']}）",
                422,
            )

        return {
            "status": STATUS_PENDING,
            "reason": "新版文件与登记桥段一致",
            "provenance": "v2",
            "segment_id": segment["id"],
            "bridge_no": segment["bridge_no"],
            "segment": segment["segment"],
            "start_m": float(start_m),
            "end_m": float(end_m),
            "unit": unit,
        }

    # ---------------------------------------------------------------- 装机登记
    def register_installation(
        self,
        *,
        handoff_no: str,
        device: str,
        bridge_no: str | None = None,
        segment: str | None = None,
    ) -> dict:
        """凭交接编号 + 设备编号办理装机；重复提交返回原记录。"""

        handoff = clean_text(handoff_no)
        device_text = clean_text(device)
        if not handoff or not device_text:
            raise DomainError("装机登记需要交接编号与设备编号", 422)

        with closing(self.connect()) as db, db:
            existing = db.execute(
                "SELECT * FROM installs WHERE handoff_no=? AND device_key=?",
                (handoff, device_key(device_text)),
            ).fetchone()
            if existing:
                install = self._public_install(dict(existing))
                self._assert_same_bridge(install, bridge_no, segment)
                return install

            target = self._migration_for_handoff(db, handoff, device_key(device_text))
            if target is None:
                raise DomainError("交接编号没有对应的交接工位", 404)
            if target["status"] == STATUS_BLOCKED:
                raise DomainError(
                    target["reason"] or "该工位待补证，不能办理装机登记；不得分配到其他桥梁"
                )
            if target["status"] == STATUS_ARCHIVED:
                raise DomainError("交接工位已归档，不能办理装机登记")

            record = self.segment_row(target["segment_id"]) if target["segment_id"] else None
            if record is None:
                raise DomainError("交接工位缺少已登记的桥段依据", 409)

            # 现场员补充的桥梁/段号只能与核实结果一致，不能借此改挂到别的桥。
            self._assert_same_bridge({"segment_reference": _public_segment(record)}, bridge_no, segment)

            # 同一台设备只允许一条装机记录；设备已在同一桥段装机时，重交只
            # 返回原记录，不生成第二个装机编号。若同一份文件把同一台设备
            # 指到两个桥段，属于数据冲突，不能静默改挂。
            fingerprint = target["source_fingerprint"] or ""
            for installed in db.execute(
                "SELECT * FROM installs WHERE device_key=? ORDER BY id",
                (device_key(device_text),),
            ):
                installed = dict(installed)
                if installed["segment_id"] == record["id"]:
                    return self._public_install(installed)
                if fingerprint and installed["source_fingerprint"] == fingerprint:
                    raise DomainError(
                        "同一份交接文件中同一设备对应了不同桥段，需核实后再办理"
                    )

            number = installation_number(fingerprint or handoff, device_text)
            occupied = db.execute(
                "SELECT * FROM installs WHERE install_no=?", (number,)
            ).fetchone()
            if occupied:
                occupied = dict(occupied)
                if occupied["device_key"] == device_key(device_text) and (
                    not fingerprint or occupied["source_fingerprint"] == fingerprint
                ):
                    return self._public_install(occupied)
                raise DomainError("装机编号发生冲突，请核对交接编号与设备编号")

            cursor = db.execute(
                """INSERT INTO installs(
                    install_no,handoff_no,device_key,device,migration_id,segment_id,
                    source_fingerprint,displayed_bridge,status,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    number,
                    handoff,
                    device_key(device_text),
                    device_text,
                    target["id"],
                    record["id"],
                    fingerprint,
                    record["bridge_no"],
                    STATUS_INSTALLED,
                    _now(),
                    _now(),
                ),
            )
            db.execute(
                "UPDATE migrations SET status=?, reason=? WHERE id=?",
                (STATUS_INSTALLED, "已完成装机登记", target["id"]),
            )
            row = db.execute(
                "SELECT * FROM installs WHERE id=?", (cursor.lastrowid,)
            ).fetchone()
        return self._public_install(dict(row))

    @staticmethod
    def _assert_same_bridge(
        install: dict, bridge_no: str | None, segment: str | None
    ) -> None:
        reference = install.get("segment_reference") or {}
        if bridge_no and not same_bridge(bridge_no, reference.get("bridge_no", "")):
            raise DomainError(
                f"交接编号对应的工位不属于桥 {bridge_no}，不能改配到其他桥梁"
            )
        if segment and not same_segment(segment, reference.get("segment", "")):
            raise DomainError("补充的段号与交接工位不一致")

    def _migration_for_handoff(
        self, db: sqlite3.Connection, handoff: str, key: str
    ) -> dict | None:
        row = db.execute(
            "SELECT * FROM migrations WHERE handoff_no=?", (handoff,)
        ).fetchone()
        if row:
            return dict(row)
        # 兼容把批次号当作交接编号的写法：批次内唯一待办理工位且设备吻合时
        # 才可推导。同一批里还有待补证工位时，仍可按具体交接编号单独办理已
        # 确定归属的那一件，但绝不整批挂到某一桥。
        batch_rows = [
            dict(item)
            for item in db.execute(
                "SELECT * FROM migrations WHERE batch_ref=? ORDER BY id", (handoff,)
            )
        ]
        usable = [
            item
            for item in batch_rows
            if item["status"] != STATUS_BLOCKED
            and (not item["device_key"] or item["device_key"] == key)
        ]
        if len(usable) == 1:
            return usable[0]
        if len(usable) > 1:
            blocked = [item for item in batch_rows if item["status"] == STATUS_BLOCKED]
            if blocked:
                raise DomainError(
                    "该批次仍有工位待补证，请按交接编号逐件办理，不能整批挂到某一桥"
                )
            raise DomainError("批次下存在多个交接工位，请使用具体交接编号")
        return None

    # ------------------------------------------------------------ 升级前依据
    def install_reference(self, install_no: str) -> dict:
        install = self.find_install(install_no)
        if install is None:
            raise DomainError("装机编号不存在", 404)
        if install["segment_reference"] is None and install.get("migration_id"):
            migration = self._migration_row(install["migration_id"])
            if migration and migration["segment_id"]:
                install["segment_reference"] = _public_segment(
                    self.segment_row(migration["segment_id"])
                )
        return install

    def _migration_row(self, migration_id: int) -> dict | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM migrations WHERE id=?", (migration_id,)
            ).fetchone()
        return dict(row) if row else None

    def reference_for_handoff(self, handoff_no: str, device: str | None = None) -> list[dict]:
        """升级前的已确认单也按交接编号/设备找回原桥段依据。"""

        handoff = clean_text(handoff_no)
        if device:
            install = self.install_for_sensor(handoff_no=handoff, device=device)
            return [install] if install else []
        return self.list_installs(handoff_no=handoff)

    # -------------------------------------------------------------------- 种子
    def _seed(self) -> None:
        with closing(self.connect()) as db:
            if db.execute("SELECT COUNT(*) FROM segments").fetchone()[0]:
                return
            if os.environ.get("WORKBENCH_SEED", "1") == "0":
                return

        # 桥 A 的 T3 有可核实归档；T4 在桥 A/B 同名，旧表无法凭段号猜桥。
        self.register_segment(
            {
                "桥梁编号": "桥A",
                "段号": "T3",
                "起点桩号": "K2+100",
                "终点桩号": "K2+400",
                "桩号单位": "m",
                "归档来源": "桥A T3 段竣工归档 A-T3-ARCH-021",
                "备注说明": "示例：可核实原归属",
            }
        )
        self.register_segment(
            {
                "桥梁编号": "桥A",
                "段号": "T4",
                "起点桩号": "K2+450",
                "终点桩号": "K2+700",
                "桩号单位": "m",
                "归档来源": "桥A T4 段竣工归档 A-T4-ARCH-022",
            }
        )
        self.register_segment(
            {
                "桥梁编号": "桥B",
                "段号": "T4",
                "起点桩号": "K0+000",
                "终点桩号": "K0+400",
                "桩号单位": "m",
                "归档来源": "桥B T4 段竣工归档 B-T4-ARCH-011",
            }
        )
        self.register_segment(
            {
                "桥梁编号": "白龙江大桥",
                "段号": "T1",
                "起点桩号": "K0+000",
                "终点桩号": "K0+500",
                "桩号单位": "m",
                "归档来源": "白龙江大桥 T1 段竣工归档 BZJ-T1-ARCH",
                "备注说明": "示例：地名同义写法（白龙江桥/白龙江大桥）",
            }
        )
        self.register_segment(
            {
                "桥梁编号": "桥A",
                "段号": "T2",
                "起点桩号": "K1+600",
                "终点桩号": "K2+100",
                "桩号单位": "m",
                "归档来源": "桥A T2 段竣工归档 A-T2-ARCH-020",
                "备注说明": "示例：升级前已确认单的桥段依据",
            }
        )

        # 现场待办理的旧交接表：T3 可核实，T4 归档不全。
        legacy = (
            "段号,起点桩号,终点桩号,归档来源,交接编号,备注说明\n"
            "T3,K2+100,K2+400,桥A T3 段归档扫描件 A-T3-ARCH-021,HAND-A-T3-2026,现场待办理\n"
            "T4,K2+450,K2+700,归档不全,HAND-T4-2026,归档材料缺失\n"
        )
        self.ingest_table(
            legacy, source_file="现场桥段交接表-2026.csv", batch_ref="BATCH-LEGACY-2026"
        )

        # 升级前已确认的传感器单，仍可找到其原桥段依据。
        self._seed_legacy_confirm()

    def _seed_legacy_confirm(self) -> None:
        segment = self.find_segment("桥A", "T2", verified_only=True)
        if segment is None:
            return
        fingerprint = _fingerprint("LEGACY-CONFIRMED-A-T2")
        handoff = "HAND-A-T2-2025"
        device = "SENS-A-T2-01"
        with closing(self.connect()) as db, db:
            migration = db.execute(
                "SELECT * FROM migrations WHERE handoff_no=?", (handoff,)
            ).fetchone()
            if migration is None:
                cursor = db.execute(
                    """INSERT INTO migrations(
                        source_file,source_fingerprint,source_version,batch_ref,row_no,
                        bridge_no,segment,start_m,end_m,unit,device,device_key,provenance,
                        status,reason,segment_id,handoff_no,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        "升级前已确认单汇总",
                        fingerprint,
                        "v1",
                        "BATCH-LEGACY-2025",
                        1,
                        "桥A",
                        "T2",
                        segment["start_m"],
                        segment["end_m"],
                        segment["unit"],
                        device,
                        device_key(device),
                        "v1",
                        STATUS_INSTALLED,
                        "升级前已确认，保留原桥段依据",
                        segment["id"],
                        handoff,
                        _now(),
                    ),
                )
                migration_id = cursor.lastrowid
            else:
                migration_id = migration["id"]
            existing = db.execute(
                "SELECT * FROM installs WHERE handoff_no=? AND device_key=?",
                (handoff, device_key(device)),
            ).fetchone()
            if existing is None:
                db.execute(
                    """INSERT INTO installs(
                        install_no,handoff_no,device_key,device,migration_id,segment_id,
                        source_fingerprint,displayed_bridge,status,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        installation_number(fingerprint, device),
                        handoff,
                        device_key(device),
                        device,
                        migration_id,
                        segment["id"],
                        fingerprint,
                        segment["bridge_no"],
                        STATUS_INSTALLED,
                        _now(),
                        _now(),
                    ),
                )


def _install_no_for(table: InstallTable, migration_id: int) -> str | None:
    with closing(table.connect()) as db:
        row = db.execute(
            "SELECT install_no FROM installs WHERE migration_id=?", (migration_id,)
        ).fetchone()
    return row[0] if row else None


def default_install_path() -> Path:
    explicit = os.environ.get("WORKBENCH_INSTALL_DB")
    if explicit:
        return Path(explicit)
    base = os.environ.get("WORKBENCH_DB")
    if base:
        path = Path(base)
        return path.with_name(path.name + ".install")
    return Path("runtime/workbench.install.sqlite3")


_TABLES: dict[str, InstallTable] = {}


def get_install_table() -> InstallTable:
    path = str(default_install_path())
    table = _TABLES.get(path)
    if table is None:
        table = InstallTable(path)
        _TABLES[path] = table
    return table


def reset_install_tables() -> None:
    """测试辅助：清空按路径缓存的实例。"""

    _TABLES.clear()


# ------------------------------------------------------------------ 文件解析
def _parse_rows(text: str) -> tuple[str, list[dict]]:
    stripped = text.lstrip("﻿ \t\r\n")
    if stripped.startswith("{"):
        data = json.loads(stripped)
        version = clean_text(data.get("version") or data.get("格式版本") or "").lower()
        rows = data.get("rows") or data.get("segments") or data.get("工位") or []
        return version, [dict(row) for row in rows]
    if stripped.startswith("["):
        return "", [dict(row) for row in json.loads(stripped)]

    import csv
    import io

    rows = list(csv.DictReader(io.StringIO(stripped)))
    headers = {clean_text(key) for key in (rows[0].keys() if rows else [])}
    version = ""
    if rows:
        version = clean_text(
            rows[0].get("版本") or rows[0].get("version") or ""
        ).lower()
    return version, [{key: value for key, value in row.items() if key} for row in rows]


def _detect_version(version: str, rows: list[dict]) -> str:
    if version.startswith(("v1", "1")):
        return "v1"
    if version.startswith(("v2", "2")):
        return "v2"
    for row in rows:
        fields = set(row)
        if "桥梁编号" in fields or "桩号单位" in fields:
            return "v2"
    return "v1"
