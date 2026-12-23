"""Read-only research dashboard data and offline snapshot conversion."""
import argparse
from contextlib import closing
from datetime import datetime
import json
import logging
from pathlib import Path
import sqlite3
import tempfile

from research_records import APNEA, BREATH, HEART, MAIN, PROJECTIONS, augment


PROJECTS = {
    "heartstudy": "research_heart",
    "ziqypapk": "research_breath",
}


METRICS = (*PROJECTS.values(), "research_sleep", "research_vascular", "research_plateau", "research_pressure", "research_liver", "research_fatty_liver")

# The same on-device liver-fat study is presented both under its original
# "肝脏脂肪研究" name and the user-facing "脂肪肝研究" entry.
ALIASES = {"research_fatty_liver": "research_liver"}


def _open(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _object(text):
    try:
        value = json.loads(text or "{}")
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def _base_snapshot(source, name):
    result = {project: {} for project in METRICS}
    if name == MAIN:
        with closing(_open(source / "db_huawei_research.db")) as db:
            for project in PROJECTS.values():
                result[project]["reports"] = []
            for code, ts, record, raw in db.execute("""
                SELECT project_code, time_stamp, record, custom_data
                FROM t_huawei_research_measurement_result WHERE time_stamp > 0
                ORDER BY time_stamp DESC
            """):
                if code not in PROJECTS:
                    continue
                info, values = _object(record), _object(raw)
                result[PROJECTS[code]]["reports"].append({
                    "time": ts, "title": info.get("typeName"), "result": info.get("caption"),
                    "heart_rate": values.get("avgHeartRate"),
                })
            result["research_heart"]["detections"] = [
                {"time": ts, "value": avg, "code": code}
                for ts, avg, code in db.execute("""
                    SELECT measure_time, mean_hr, predict_value
                    FROM t_huawei_research_heart_rri_draw
                    WHERE measure_time > 0 AND mean_hr > 0 ORDER BY measure_time
                """)
            ]
            details = {}
            for ts, low, high, intervals, count, classes in db.execute("""
                SELECT measure_time, min_hr, max_hr, rri_array, rri_array_len, wave_class
                FROM t_huawei_research_heart_rri_draw
                WHERE measure_time > 0 AND predict_value IN (4, 8)
            """):
                try:
                    samples = json.loads(intervals or "[]")
                except (TypeError, ValueError):
                    samples = []
                if not isinstance(samples, list):
                    samples = []
                details[str(ts)] = {
                    "min": low, "max": high,
                    "intervals": samples[:max(0, min(count or 0, 512))],
                    "classes": list(classes[:max(0, min(count or 0, 512))]) if isinstance(classes, bytes) else [],
                }
            for table in ("t_huawei_research_heart_premature_beat", "t_huawei_research_heart_atrial_ppg"):
                for ts, raw in db.execute(f"SELECT measure_time, ppg_basic_point_clones FROM {table}"):
                    detail = details.get(str(ts))
                    if not detail or detail.get("amplitudes") or not detail["intervals"]:
                        continue
                    try:
                        packets = json.loads(raw or "[]")
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(packets, list):
                        continue
                    samples = []
                    origin = None
                    for packet in packets[:300]:
                        if not isinstance(packet, dict):
                            continue
                        tick = packet.get("sysTick", 0)
                        if type(tick) is not int or tick <= 0:
                            continue
                        if origin is None:
                            origin = tick
                        for index, value in enumerate(packet.get("dataArray", [])[:5]):
                            if type(value) is int and value > 0:
                                samples.append((tick - origin + index * 40, value))
                    boundary = 0
                    amplitudes = []
                    for interval in detail["intervals"]:
                        if type(interval) not in (int, float) or interval <= 0:
                            amplitudes.append(None)
                            continue
                        end = boundary + interval
                        values = [value for time, value in samples if boundary <= time < end]
                        amplitudes.append(max(values) - min(values) if len(values) >= 3 else None)
                        boundary = end
                    if any(value is not None for value in amplitudes):
                        detail["amplitudes"] = amplitudes
            result["research_heart"]["details"] = details
    if name == HEART:
        with closing(_open(source / "Plugin_heartstudy_heart.db")) as db:
            result["research_heart"]["samples"] = [
                {"time": ts, "value": avg, "min": low, "max": high}
                for ts, avg, low, high in db.execute("""
                    SELECT TIME, AVERAGEHR, LOWESTHR, HIGHESTHR FROM CYCLE_CHECK_PPGBEAN
                    WHERE TIME > 0 AND AVERAGEHR > 0 ORDER BY TIME
                """)
            ]
    if name == BREATH:
        with closing(_open(source / "Plugin_respHealth_resp_health_plugin.db")) as db:
            result["research_breath"]["samples"] = [
                {"time": ts, "value": avg, "min": low, "max": high}
                for ts, avg, low, high in db.execute("""
                    SELECT SLEEP_END_TIME, AVE_RESP, MIN_RESP, MAX_RESP FROM RESP_RATE_RESULT
                    WHERE SLEEP_END_TIME > 0 AND AVE_RESP > 0 ORDER BY SLEEP_END_TIME
                """)
            ]
    return result


def convert_snapshot(source, location="local", respiratory_state=None):
    result = {metric: {} for metric in METRICS}
    for name in (*PROJECTIONS, APNEA):
        if not (source / name).is_file():
            continue
        try:
            for metric, fields in _base_snapshot(source, name).items():
                result[metric].update(fields)
        except sqlite3.DatabaseError as exc:
            logging.warning("Research base projection unavailable for %s: %s", name, exc)
        try:
            augment(source, result, _open, name)
        except sqlite3.DatabaseError as exc:
            logging.warning("Research projection unavailable for %s: %s", name, exc)
    from respiratory_research import KEY, extract
    bundles, states = extract(source, location)
    if bundles:
        result["research_breath"][KEY] = bundles
    if respiratory_state is not None:
        respiratory_state.update(states)
    return result


def update_summary(source_path, output_path, respiratory_state=None):
    """Refresh fields from readable source libraries and preserve the others."""
    source = Path(source_path)
    output = Path(output_path)
    incoming = convert_snapshot(source, respiratory_state=respiratory_state)
    if not (source / APNEA).is_file():
        incoming["research_sleep"] = {"reports": [], "samples": []}
    previous = _object(output.read_text(encoding="utf-8")) if output.is_file() else {}
    merged = {metric: {**previous.get(metric, {}), **fields}
              for metric, fields in incoming.items()}
    from respiratory_research import KEY, merge
    breath = incoming["research_breath"]
    if KEY in breath:
        merged["research_breath"][KEY] = merge(previous.get("research_breath", {}).get(KEY, {}), breath[KEY])
    if not any(incoming.values()) or merged == previous:
        return False
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False, mode="w", encoding="utf-8") as out:
        temporary = Path(out.name)
        try:
            json.dump(merged, out, ensure_ascii=False, allow_nan=False)
            out.close()
            temporary.replace(output)
        finally:
            temporary.unlink(missing_ok=True)
    return True


def extract_sleep_apnea(db):
    # HiHealthPointType.DATA_POINT_OSA_LEVEL in Huawei Health.
    columns = {row[1] for row in db.execute("PRAGMA table_info(sample_point_health)")}
    end_time = "MAX(start_time, COALESCE(end_time, start_time))" if "end_time" in columns else "start_time"
    return db.execute(f"""
        SELECT start_time, {end_time}, CAST(value AS INTEGER)
        FROM sample_point_health
        WHERE type_id = 500002847 AND merged = 0 AND start_time > 0
          AND value IS NOT NULL AND value = CAST(value AS INTEGER)
        ORDER BY modified_time
    """).fetchall()


def get_research(database, metric, section=None, offset=0):
    if metric not in METRICS:
        raise KeyError(metric)
    source_metric = ALIASES.get(metric, metric)
    snapshot = Path(database).with_name("research-summary.json")
    data = {"reports": [], "samples": []}
    if snapshot.is_file():
        data.update(json.loads(snapshot.read_text(encoding="utf-8")).get(source_metric, {}))
    from research_archive import read_imported
    data = read_imported(database, source_metric, data)
    if metric == "research_breath":
        data.pop("respiratory_v2", None)
    if metric == "research_sleep":
        research_wins = bool(data["reports"])
        data["source"] = "华为创新研究" if research_wins else "华为运动健康"
        for row in data["samples"]:
            row["date"] = datetime.fromtimestamp(row["time"] / 1000).date().isoformat()
        if Path(database).is_file():
            with closing(_open(Path(database))) as db:
                if not research_wins and db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='sleep_apnea_results'").fetchone():
                    data["reports"] = [
                        {"time": start, "risk_code": level}
                        for start, level in db.execute("""
                            SELECT start_ms, risk_code FROM sleep_apnea_results ORDER BY start_ms DESC
                        """)
                    ]
                local_samples = {
                    day: {"date": day, "value": oxygen, "heart_rate": heart_rate}
                    for day, oxygen, heart_rate in db.execute("""
                        SELECT date, sleep_avg_spo2, sleep_avg_hr FROM daily_summary
                        WHERE sleep_avg_spo2 IS NOT NULL OR sleep_avg_hr IS NOT NULL
                        ORDER BY date DESC LIMIT 14
                    """)
                }
                if research_wins:
                    by_day = {row["date"]: row for row in data["samples"]}
                    for report in data["reports"][:30]:
                        day = datetime.fromtimestamp(report["time"] / 1000).date().isoformat()
                        if report.get("origin") or day not in local_samples:
                            continue
                        row = by_day.setdefault(day, {"date": day})
                        for field in ("value", "heart_rate"):
                            if row.get(field) is None and local_samples[day][field] is not None:
                                row[field] = local_samples[day][field]
                                row["supplement"] = "华为运动健康补充"
                    data["samples"] = sorted(by_day.values(), key=lambda row: row["date"])
                else:
                    data["samples"] = sorted(local_samples.values(), key=lambda row: row["date"])
    if metric == "research_heart":
        from ecg import list_records
        from research_archive import merge_records
        local_ecg = [{"id": row["start_ms"], "time": row["start_ms"], "value": row["avg_hr"]}
                     for row in list_records(database)["records"]]
        data = merge_records(data, {"ecg": local_ecg})
    if metric == "research_heart" and data["samples"]:
        data["cycle_ppg"] = data["samples"]
        data["samples"] = []
    if metric in ("research_vascular", "research_plateau", "research_pressure") and data["samples"]:
        data["measurements"] = data["samples"]
        data["samples"] = [{key: value for key, value in row.items() if not key.endswith("_signal")}
                           for row in data["samples"]]
    if metric == "research_sleep":
        data["results"] = data["reports"]
    if section is not None:
        records = data.get(section)
        if not isinstance(records, list):
            raise KeyError(section)
        ordered = sorted(records, key=lambda row: row.get("time", 0), reverse=True)
        return {"records": ordered[offset:offset + 30], "total": len(ordered)}
    keep_lists = {"samples", "detections", "reports"}
    if source_metric == "research_liver":
        # The liver detail view uses the real weigh-in timestamps in details and
        # the local blood-test values in blood_reports; never strip them to counts.
        keep_lists |= {"details", "history", "blood_reports"}
    for key, value in list(data.items()):
        if isinstance(value, list) and key not in keep_lists:
            data.setdefault("sections", {})[key] = len(value)
            del data[key]
    return {"metric": metric, **data}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Convert decrypted Huawei Research data into panel summaries")
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    payload = convert_snapshot(args.source)
    with tempfile.NamedTemporaryFile(dir=args.output.parent, delete=False, mode="w", encoding="utf-8") as out:
        json.dump(payload, out, ensure_ascii=False, allow_nan=False)
    Path(out.name).replace(args.output)
