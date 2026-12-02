"""Local adapter for the original dashboard endpoints. No network service is created."""

from contextlib import closing
import datetime as dt
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
from threading import RLock
from urllib.parse import parse_qs

from dashboard_api import (
    export_workout_gpx, get_body_measurements, get_day_detail, get_metric_detail,
    get_overview, get_pro_insights, get_workout_detail_full, get_workouts_list,
)
from db import open_health_db, upsert_batch
from research import extract_sleep_apnea, get_research, update_summary
from ecg import get_record, list_records
from research_archive import archive_path, commit_archive, prepare_archive
from research_records import VASCULAR
import vascular_research as vascular
import respiratory_research as respiratory
from health_import import (
    BODY_IMPORT_VERSION,
    VITALS_IMPORT_VERSION,
    WORKOUT_IMPORT_VERSION,
    extract_body_girths, extract_body_measurements, extract_daily_summary, extract_devices, extract_ecg,
    extract_sleep_sessions, extract_vitals, extract_workouts,
)

# _import_lock serializes background import_snapshot / clear_database calls;
# _db_lock only wraps brief read queries, incremental base copy, and final os.replace.
_import_lock = RLock()
_db_lock = RLock()

_optional_tables = {
    "hihealth_device": "_id deviceName model manufacturer firmwareVersion",
    "hihealth_stat_day": "date stat_type value modified_time _id",
    "sample_sequence": "start_time end_time type_id sub_type_id meta_data data modified_time merged",
    "sample_session_core": "start_time end_time type_id merged",
    "sample_point_health": "type_id start_time end_time value merged modified_time",
    "sample_point_health_stress": "type_id start_time value merged modified_time",
    "sample_point": "type_id start_time value merged",
}
_normalized_tables = {"daily_summary", "sleep_sessions", "workouts", "vitals_points"}
_source_modified_tables = (
    "hihealth_stat_day",
    "sample_point",
    "sample_point_health",
    "sample_point_health_stress",
    "sample_sequence",
    "sample_session",
    "sample_session_core",
)


def _get_max_source_modified_ms(con):
    max_ms = 0
    for tbl in _source_modified_tables:
        try:
            row = con.execute(f"SELECT MAX(modified_time) FROM {tbl};").fetchone()
            if row and row[0] is not None:
                max_ms = max(max_ms, int(row[0]))
        except sqlite3.OperationalError:
            continue
    return max_ms


def _prepare_incremental_base(database, temporary):
    """If a valid normalized DB exists, copy it as incremental base and return last_source_modified_ms."""
    with _db_lock:
        if not database.exists():
            return None
        try:
            with closing(open_health_db(database, readonly=True)) as existing:
                meta_row = existing.execute(
                    "SELECT value FROM sync_meta WHERE key = 'last_source_modified_ms';"
                ).fetchone()
                if not meta_row or not meta_row[0]:
                    return None
                last_mod = int(meta_row[0])
                if last_mod <= 0:
                    return None
                daily_cnt = existing.execute("SELECT COUNT(*) FROM daily_summary;").fetchone()[0]
                if daily_cnt <= 0:
                    return None
            shutil.copy2(database, temporary)
            return last_mod
        except (sqlite3.Error, ValueError, OSError):
            _remove_database(temporary)
            return None


def import_snapshot(
    source_path,
    database_path,
    offset_minutes,
    mode_label="本机导入",
    source_db_signature="",
    allow_incremental=True,
):
    """Validate, normalize (incrementally when possible), and atomically replace the local DB."""
    source, database = Path(source_path), Path(database_path)
    temporary = database.with_name("panel-import.sqlite")
    timezone = dt.timezone(dt.timedelta(minutes=int(offset_minutes)))
    now = dt.datetime.now(timezone)
    now_ms = int(now.timestamp() * 1000)

    with _import_lock:
        _remove_database(temporary)
        incremental = False
        daily_total = 0
        workouts_total = 0
        body_total = 0
        try:
            with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as source_db:
                source_db.row_factory = sqlite3.Row
                source_db.execute("PRAGMA trusted_schema=OFF")
                row = source_db.execute("PRAGMA quick_check(1)").fetchone()
                if not row or row[0] != "ok":
                    raise ValueError("数据库完整性检查失败，请选择完整快照")
                tables = {r[0] for r in source_db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if _normalized_tables <= tables:
                    with closing(sqlite3.connect(temporary)) as target:
                        source_db.backup(target)
                    meta = {
                        "last_synced_iso": now.isoformat(timespec="seconds"),
                        "last_mode": str(mode_label or "本机导入"),
                    }
                    if source_db_signature:
                        meta["source_db_signature"] = str(source_db_signature)
                    with closing(open_health_db(temporary)) as target:
                        upsert_batch(target, {"sync_meta": meta})
                        daily_total = target.execute("SELECT COUNT(*) FROM daily_summary;").fetchone()[0]
                        workouts_total = target.execute("SELECT COUNT(*) FROM workouts;").fetchone()[0]
                        body_total = target.execute("SELECT COUNT(*) FROM body_measurements;").fetchone()[0]
                        _finalize(target)
                elif tables.intersection({"hihealth_stat_day", "sample_sequence", "sample_session_core", "sample_point_health"}):
                    for name, columns in _optional_tables.items():
                        if name not in tables:
                            empty = ", ".join(f"NULL AS {column}" for column in columns.split())
                            source_db.execute(f"CREATE TEMP VIEW {name} AS SELECT {empty} WHERE 0")

                    last_mod = _prepare_incremental_base(database, temporary) if allow_incremental else None
                    if last_mod is not None:
                        incremental = True
                        min_mod_ms = max(0, last_mod - 86400_000)
                        today_dt = now.replace(hour=0, minute=0, second=0, microsecond=0)
                        lb_default = today_dt - dt.timedelta(days=2)
                        lb_from_mod = dt.datetime.fromtimestamp(min_mod_ms / 1000.0, tz=timezone).replace(
                            hour=0, minute=0, second=0, microsecond=0
                        )
                        lb_dt = min(lb_default, lb_from_mod)
                        min_date_str = lb_dt.strftime("%Y-%m-%d")
                        window_start_ms = int(lb_dt.timestamp() * 1000)
                        hourly_start_ms = min(window_start_ms, min_mod_ms)
                    else:
                        min_date_str = None
                        window_start_ms = None
                        min_mod_ms = None
                        hourly_start_ms = None

                    max_mod_ms = _get_max_source_modified_ms(source_db)
                    meta = {
                        "last_synced_iso": now.isoformat(timespec="seconds"),
                        "last_mode": str(mode_label or "本机导入"),
                        "last_source_modified_ms": str(max_mod_ms),
                        "body_import_version": str(BODY_IMPORT_VERSION),
                        "workout_import_version": str(WORKOUT_IMPORT_VERSION),
                        "vitals_import_version": str(VITALS_IMPORT_VERSION),
                    }
                    if source_db_signature:
                        meta["source_db_signature"] = str(source_db_signature)

                    with closing(open_health_db(temporary)) as target:
                        # Body-column set version: a mismatch means the app was upgraded and
                        # older weigh-ins still carry NULL in the newly added columns, so the
                        # full history has to be re-extracted once.
                        try:
                            row = target.execute(
                                "SELECT value FROM sync_meta WHERE key='body_import_version';"
                            ).fetchone()
                            body_prev_version = int(row[0]) if row else 0
                        except (sqlite3.Error, TypeError, ValueError):
                            body_prev_version = 0
                        try:
                            row = target.execute(
                                "SELECT value FROM sync_meta WHERE key='workout_import_version';"
                            ).fetchone()
                            workout_prev_version = int(row[0]) if row else 0
                        except (sqlite3.Error, TypeError, ValueError):
                            workout_prev_version = 0
                        # Workout detail streams (distance / power / running form) only exist
                        # on rows written after this version, so an upgrade re-walks them once.
                        if workout_prev_version < WORKOUT_IMPORT_VERSION:
                            wo_min_mod, wo_window = None, None
                        else:
                            wo_min_mod, wo_window = min_mod_ms, window_start_ms
                        workouts, workout_stats = extract_workouts(
                            source_db, timezone, now_ms, True, wo_window, wo_min_mod
                        )
                        upsert_batch(target, {"workouts": workouts})
                        upsert_batch(target, {
                            "daily_summary": extract_daily_summary(
                                source_db, timezone, now_ms, min_date_str, workout_stats
                            ),
                            "sleep_sessions": extract_sleep_sessions(
                                source_db, timezone, now_ms, window_start_ms
                            ),
                            "devices": extract_devices(source_db),
                            "sync_meta": meta,
                        })
                        # Vitals type map version: newly tracked point type_ids (e.g. the
                        # watch's 体温 readings) already exist in the source DB with an old
                        # modified_time, so the incremental cursor skips them forever
                        # unless the whole vitals history is walked once on upgrade.
                        try:
                            row = target.execute(
                                "SELECT value FROM sync_meta WHERE key='vitals_import_version';"
                            ).fetchone()
                            vitals_prev_version = int(row[0]) if row else 0
                        except (sqlite3.Error, TypeError, ValueError):
                            vitals_prev_version = 0
                        if vitals_prev_version < VITALS_IMPORT_VERSION:
                            vitals_min_mod, vitals_hourly = None, None
                        else:
                            vitals_min_mod, vitals_hourly = min_mod_ms, hourly_start_ms
                        vitals = extract_vitals(source_db, timezone, now_ms, vitals_min_mod, vitals_hourly)
                        # Body-scale data is written sparsely and its modified_time may be far
                        # older than the last sync cursor (e.g. on app upgrade, or when the
                        # scale was used offline). If the target table is empty or nearly so,
                        # re-extract the full history once so old weigh-ins are not lost.
                        try:
                            body_existing = target.execute(
                                "SELECT COUNT(*) FROM body_measurements;"
                            ).fetchone()[0]
                        except sqlite3.Error:
                            body_existing = 0
                        try:
                            girth_existing = target.execute(
                                "SELECT COUNT(*) FROM body_girths;"
                            ).fetchone()[0]
                        except sqlite3.Error:
                            girth_existing = 0
                        if body_existing < 10 or body_prev_version < BODY_IMPORT_VERSION:
                            body_min_mod, body_window = None, None
                        else:
                            body_min_mod, body_window = min_mod_ms, window_start_ms
                        # Circumference sessions are written just as sparsely as weigh-ins
                        # and arrive with their own timestamps, so the first sync after the
                        # upgrade has to walk the whole history once.
                        if girth_existing == 0:
                            girth_min_mod, girth_window = None, None
                        else:
                            girth_min_mod, girth_window = body_min_mod, body_window
                        upsert_batch(target, {
                            "vitals_points": vitals,
                            "ecg_records": extract_ecg(source_db, timezone, now_ms),
                            "body_measurements": extract_body_measurements(
                                source_db, timezone, now_ms, body_min_mod, body_window
                            ),
                            "body_girths": extract_body_girths(
                                source_db, timezone, now_ms, girth_min_mod, girth_window
                            ),
                        })
                        with target:
                            target.executemany("""
                                INSERT OR REPLACE INTO sleep_apnea_results(start_ms, end_ms, risk_code)
                                VALUES (?, ?, ?)
                            """, extract_sleep_apnea(source_db))
                        temperature_days = sorted({point["date"] for point in vitals
                                                   if point["metric"] == "body_temperature"})
                        temperature_summary = []
                        for day in temperature_days:
                            points = [row[0] for row in target.execute(
                                "SELECT value FROM vitals_points WHERE metric='body_temperature' AND date=? ORDER BY ts_ms", (day,))]
                            if points:
                                temperature_summary.append({
                                    "date": day, "temp_min": min(points), "temp_max": max(points),
                                    "temp_avg": sum(points) / len(points), "temp_last": points[-1],
                                })
                        upsert_batch(target, {"daily_summary": temperature_summary, "synced_at_ms": now_ms})
                        daily_total = target.execute("SELECT COUNT(*) FROM daily_summary;").fetchone()[0]
                        workouts_total = target.execute("SELECT COUNT(*) FROM workouts;").fetchone()[0]
                        body_total = target.execute("SELECT COUNT(*) FROM body_measurements;").fetchone()[0]
                        _finalize(target)
                else:
                    raise ValueError("未识别到华为运动健康或面板数据库")

            with _db_lock:
                os.replace(temporary, database)
        finally:
            _remove_database(temporary)

    return json.dumps(
        {"daily": int(daily_total), "workouts": int(workouts_total),
         "body": int(body_total), "incremental": incremental},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def clear_database(database_path):
    with _import_lock:
        with _db_lock:
            database = Path(database_path)
            _remove_database(database)
            _remove_database(archive_path(database))
            _remove_database(database.with_name(vascular.LOCAL_NAME))
            database.with_name("research-summary.json").unlink(missing_ok=True)
            database.with_name("respiratory-refresh.json").unlink(missing_ok=True)
            respiratory.invalidate(database)


def update_research_summary(source, output, plugin_state="absent", main_state="absent"):
    from time import time
    import tempfile
    changed = False
    states = {"plugin": plugin_state, "main": main_state}
    with _import_lock, _db_lock:
        try:
            changed = update_summary(source, output, respiratory_state=states) if source else False
        except (OSError, ValueError, sqlite3.DatabaseError) as exc:
            logging.warning("Research summary: %s", type(exc).__name__)
        health = Path(output).with_name("respiratory-refresh.json")
        try:
            previous = json.loads(health.read_text()) if health.is_file() else {}
        except (OSError, ValueError):
            previous = {}
        state = {
            key: {"state": value, "last_success_ms": int(time() * 1000) if value == "ok" else
                  previous.get(key, {}).get("last_success_ms")}
            for key, value in states.items()
        }
        if state != previous:
            with tempfile.NamedTemporaryFile(dir=health.parent, delete=False, mode="w", encoding="utf-8") as out:
                staging = Path(out.name)
                try:
                    json.dump(state, out)
                    out.close()
                    staging.replace(health)
                finally:
                    staging.unlink(missing_ok=True)
            changed = changed or any(previous.get(key, {}).get("state") != value["state"] for key, value in state.items())
        path = Path(source) / VASCULAR
        if path.is_file():
            try:
                changed = vascular.refresh(path, Path(output).with_name(vascular.LOCAL_NAME)) or changed
            except (OSError, ValueError, sqlite3.DatabaseError) as exc:
                logging.warning("Vascular index: %s", type(exc).__name__)
    return changed


def prepare_research_archive(path, prepared, offset):
    return prepare_archive(path, prepared, offset)


def commit_research_archive(database, prepared):
    with _import_lock, _db_lock:
        commit_archive(database, prepared)
        respiratory.invalidate(database, imported_only=True)


def clear_research_archive(database):
    with _import_lock, _db_lock:
        _remove_database(archive_path(database))
        respiratory.invalidate(database, imported_only=True)


def _ecg_record(database, record_id):
    if record_id < 0:
        return {**get_record(archive_path(database), -record_id),
                "start_ms": -record_id, "archive_id": record_id}
    return get_record(database, record_id)


def _finalize(connection):
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    connection.execute("PRAGMA journal_mode=DELETE")


def _remove_database(path):
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def _reply(status, data, mime="application/json", filename=""):
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":")) if mime == "application/json" else data
    return json.dumps([status, mime, filename, body], ensure_ascii=False, separators=(",", ":"))


def request(database, path, query):
    args = parse_qs(query)

    def arg(key, default=None):
        return args.get(key, [default])[0]

    try:
        if path == "/api/v1/dashboard/research" and arg("type") == respiratory.METRIC and arg("view") == "respiratory-v2":
            status, payload = respiratory.request(database, archive_path(database), arg, _db_lock)
            return _reply(status, payload)
        with _db_lock:
            if path == "/api/v1/dashboard/research":
                if arg("view") == "vascular-v2" and arg("type") == vascular.METRIC:
                    status, result = vascular.request(database, archive_path(database), arg)
                    return _reply(status, result)
                return _reply(200, get_research(database, arg("type"), arg("section"), max(0, int(arg("offset", "0")))))
            if path == "/api/v1/dashboard/overview":
                return _reply(200, get_overview(database, int(arg("days", "30"))))
            if path == "/api/v1/dashboard/insights":
                return _reply(200, get_pro_insights(database))
            if path == "/api/v1/dashboard/ecg.csv":
                record = _ecg_record(database, int(arg("id", "0")))
                hz = record["sample_rate_hz"]
                samples = record["waveform_mv"]
                if not samples or not hz:
                    raise KeyError("ECG waveform")
                body = "time_s,voltage_mv\n" + "".join(
                    f"{i / hz:.6f},{sample:.3f}\n" for i, sample in enumerate(samples))
                return _reply(200, body, "text/csv")
            if path == "/api/v1/dashboard/ecg":
                record_id = arg("id")
                if record_id is not None:
                    return _reply(200, _ecg_record(database, int(record_id)))
                return _reply(200, list_records(database, include_preview=True))
            if path == "/api/v1/dashboard/metric":
                metric = arg("type", "")
                detail = get_metric_detail(database, metric, scope=arg("scope", "W"), end_date=arg("end"))
                if metric == "heart_rate":
                    detail["latest_ecg"] = next(iter(list_records(database, days=1, include_preview=True)["records"]), None)
                return _reply(200, detail)
            if path == "/api/v1/dashboard/body":
                return _reply(200, get_body_measurements(
                    database,
                    int(arg("days", "180")),
                    arg("end", "") or None,
                ))
            if path == "/api/v1/dashboard/day":
                return _reply(200, get_day_detail(database, date_str=arg("date")))
            if path == "/api/v1/dashboard/workouts":
                return _reply(200, get_workouts_list(database, sport=arg("sport", ""), limit=int(arg("limit", "150"))))
            if path == "/api/v1/dashboard/workout":
                return _reply(200, get_workout_detail_full(database, int(arg("id", "0")), max_points=int(arg("max_points", "400"))))
            if path == "/api/v1/dashboard/workout.gpx":
                xml, filename = export_workout_gpx(database, int(arg("id", "0")))
                return _reply(200, xml, "application/gpx+xml", filename)
            return _reply(404, {"error": "此离线接口不存在"})
    except (FileNotFoundError, KeyError):
        return _reply(404, {"error": "本机没有对应的记录"})
    except ValueError as error:
        return _reply(400, {"error": str(error)})
    except sqlite3.Error:
        return _reply(500, {"error": "无法读取本机数据库"})


def export_panel_database(source, destination):
    """Export a consistent SQLite copy using the same lock as database replacement."""
    with _db_lock, closing(open_health_db(source, readonly=True)) as original:
        with closing(sqlite3.connect(destination)) as target:
            original.backup(target)
            target.execute("PRAGMA journal_mode=DELETE").fetchall()



def verify_exported_sqlite(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as con:
        if con.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Invalid SQLite snapshot")


def mcp_read(database, tool, arguments):
    from mcp_tools import read
    with _db_lock:
        return json.dumps(read(database, tool, json.loads(arguments)), ensure_ascii=False,
                          separators=(",", ":"), allow_nan=False)


def research_cipher_apk_range(apk):
    import struct
    import zipfile

    with zipfile.ZipFile(apk) as archive, open(apk, "rb") as stream:
        entry = archive.getinfo("lib/arm64-v8a/libsqlcipher.so")
        if entry.compress_type != zipfile.ZIP_STORED:
            return ""
        stream.seek(entry.header_offset + 26)
        name_size, extra_size = struct.unpack("<HH", stream.read(4))
        return f"{entry.header_offset + 30 + name_size + extra_size} {entry.file_size}"


def merge_plain_research_snapshot(source, target):
    with open(source, "rb") as stream:
        if stream.read(16) != b"SQLite format 3\x00":
            raise ValueError("加密库存在未合并日志")
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    verify_exported_sqlite(target)
