"""Explicit projections of already readable Huawei research databases."""
from contextlib import closing
from datetime import datetime
import json
import logging
import math
import sqlite3


APNEA = "Plugin_apneastudy_apneastudy.db"
HEART = "Plugin_heartstudy_heart.db"
BREATH = "Plugin_respHealth_resp_health_plugin.db"
VASCULAR = "Plugin_vascularhealth_vascular_study.db"
PLATEAU = "Plugin_plateau_plateauspo2_health_study.db"
PRESSURE = "blood_pressure.db"
LIVER = "Plugin_liverfat_liver_fat_risk_study.db"
MAIN = "db_huawei_research.db"


def rows(db, query):
    try:
        return db.execute(query).fetchall()
    except sqlite3.DatabaseError as exc:
        logging.warning("Research projection unavailable: %s", exc)
        return None


DATETIME_FORMATS = (
    "%Y%m%d", "%Y%m%d%H%M", "%Y%m%d%H%M%S",
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d",
)


def timestamp(value):
    if isinstance(value, str):
        text = value.strip()
        for fmt in DATETIME_FORMATS:
            try:
                return int(datetime.strptime(text, fmt).timestamp() * 1000)
            except ValueError:
                pass
        if text.isdigit():
            value = int(text)
        else:
            return None
    if type(value) in (float, int):
        if 946684800000 <= value < 4102444800000:
            return int(value)
        if 946684800 <= value < 4102444800:
            return int(value * 1000)
    return None


def clean(value):
    if type(value) in (float, int) and math.isfinite(value):
        return value
    return None


def series(db, query, keys):
    records = rows(db, query.replace("SELECT ", "SELECT rowid, ", 1))
    if records is None:
        return None
    return [{"time": time, "record_id": row_id, **dict(zip(keys, map(clean, values)))}
            for row_id, raw_time, *values in records if (time := timestamp(raw_time)) is not None]


def table_columns(db, table):
    try:
        return {row[1].upper() for row in db.execute(f"PRAGMA table_info({table})")}
    except sqlite3.DatabaseError:
        return set()


def table_series(db, table, time_column, mapping):
    """Project numeric display fields while tolerating older database schemas."""
    available = table_columns(db, table)
    if not available or time_column.upper() not in available:
        return None
    pairs = [(column, key) for column, key in mapping if column.upper() in available]
    select = ", ".join([time_column] + [column for column, _ in pairs])
    records = rows(db, f"SELECT rowid, {select} FROM {table}")
    if records is None:
        return None
    keys = tuple(key for _, key in pairs)
    return [{"time": time, "record_id": row_id, **dict(zip(keys, map(clean, values)))}
            for row_id, raw_time, *values in records if (time := timestamp(raw_time)) is not None]


def _medical_value(raw, limit=4000):
    """Keep parsed blood-report values as JSON objects or bounded plain text."""
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str):
        return clean(raw)
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, (dict, list)):
            return parsed
    except (TypeError, ValueError):
        pass
    return text[:limit]


def apnea(db):
    risks = rows(db, "SELECT DATE, OSA_LEVEL FROM OSA_RISK_LEVEL_ITEM_DB ORDER BY ID")
    results = rows(db, """SELECT DATE, OSA_LEVEL, OSA_AVG_CNT_PER_HOUR, OSA_CNT_ALL_NIGHT
                          FROM OSA_ITEM ORDER BY ID""")
    by_day = {}
    for date, level in risks or []:
        if timestamp(date) and type(level) is int and level > 0:
            by_day[date] = {"time": timestamp(date), "risk_code": level}
    for date, level, ahi, events in results or []:
        if timestamp(date) and type(level) is int and level > 0:
            by_day[date] = {"time": timestamp(date), "risk_code": level,
                            "ahi": clean(ahi), "events": clean(events)}
    return sorted(by_day.values(), key=lambda row: row["time"], reverse=True)


# Queries project only display fields. Device IDs, account IDs and opaque packets
# are never copied into the dashboard payload.
PROJECTIONS = {
    HEART: ("research_heart", {
        "periodic_rr": ("SELECT TIME_STAMP, MEAN_HR, RRI_TYPE_RST FROM CYCLE_CHECK_RRBEAN", ("value", "code")),
        "ecg_results": ("SELECT TIME, HEART_RATE, PREDICT_RES FROM ECG_DETECT_RESULT_BEAN", ("value", "code")),
        "predictions": ("SELECT CAL_TIME, AF_RISK, AF_CLASSIFICATION FROM RISK_PREDICTION_BEAN", ("value", "code")),
        "prediction_statistics": ("SELECT DAY, AVG_RISK, PREDICTED_COUNT, WARNING_COUNT FROM RISK_PREDICTION_STATISTICS_BEAN", ("value", "count", "warnings")),
    }),
    BREATH: ("research_breath", {
        "active_tests": ("SELECT TIMESTAMP, RESP_RATE, TEMPERATURE, SHOW_PULM_FUNC_LEVEL FROM INITIATIVE_TEST_RESULT", ("value", "temperature", "code")),
        "respiratory_detail": ("SELECT START_TIME_STAMP, RESP_RATE_DATA_LEN FROM RESP_RATE_DATA", ("count",)),
        "rr_detail": ("SELECT START_TIME_STAMP, RRI_DATA_LEN FROM RRI_DATA_BEAN", ("count",)),
        "oxygen_detail": ("SELECT START_TIME_STAMP, SPO2_DATA_LEN FROM SPO2_DATA_BEAN", ("count",)),
        "temperature_detail": ("SELECT START_TIME_STAMP, BODY_TEMPERATURE, SKIN_TEMPERATURE, AMBIENT_TEMPERATURE FROM TEMP_DATA_BEAN", ("value", "skin", "ambient")),
        "sleep_detail": ("SELECT START_TIME, END_TIME, END_TYPE FROM SLEEP_DATA", ("end", "code")),
        "temperature": ("SELECT SLEEP_END_TIME, AVE_TEMP, MIN_TEMP, MAX_TEMP FROM TEMP_DATA_RESULT", ("value", "min", "max")),
        "nightly_assessments": ("SELECT END_TIMESTAMP, SHOW_RESP_RISK_LEVEL, SHOW_RESP_TREND_SCORE FROM ALGORITHM_RESULT", ("code", "value")),
    }),
    VASCULAR: ("research_vascular", {
        "samples": ("SELECT TIME, VELOCITY, PULSE, SYSTOLIC, VASCULAR_AGE, HRV, DETECT_TYPE, RISK_LEVEL FROM DETECT_RESULT WHERE VELOCITY > 0", ("value", "heart_rate", "systolic", "vascular_age", "hrv", "type", "code")),
        "pressure": ("SELECT TIME, SYSTOLIC FROM BLOOD_PRESSURE", ("value",)),
        "vascular_ecg": ("SELECT TIME, length(ECG_DATA) FROM ECG_BEAN", ("length",)),
        "vascular_ppg": ("SELECT TIME, length(PPG_DATA) FROM PPG_BEAN", ("length",)),
    }),
    PLATEAU: ("research_plateau", {
        "samples": ("SELECT TIMESTAMP, SPO2, ALTITUDE, HEART_RATE, RESULT FROM ASSESS_ALG_RESULT_BEAN", ("value", "altitude", "heart_rate", "code")),
        "daily": ("SELECT TIME, AVG_SPO2, AVG_HR, COUNT FROM ALG_RESULT_SUM_BEAN", ("value", "heart_rate", "count")),
    }),
    PRESSURE: ("research_pressure", {
        "alerts": ("SELECT HIGH_START_TIME, TOTAL_HIGH, TOTAL FROM HIGH_REMIND_BEAN", ("count", "total")),
        "rhythm": ("SELECT TIME_STAMP, DAY_MEAN_SBP, NIGHT_MEAN_SBP FROM ALG_OUTPUT_DATA", ("value", "night")),
    }),
    MAIN: ("research_pressure", {
        "samples": ("SELECT measure_time, systolic, diastolic, pulse FROM t_huawei_research_sum_blood_pressure", ("value", "diastolic", "heart_rate")),
        "rr_detail": ("SELECT start_time_stamp, data_len FROM t_huawei_research_bloodpressure_rri", ("count",)),
        "oxygen_detail": ("SELECT start_time_stamp, data_len FROM t_huawei_research_bloodpressure_spo2", ("count",)),
    }),
    LIVER: ("research_liver", {
        # Daily smoothed level; BLOOD_VALID marks points derived from blood parameters.
        "samples": ("SELECT DAY, LIVER_FAT_LEVEL, MEASURE_COUNT, VALID_COUNT, ALG_COUNT, BLOOD_VALID FROM LIVER_STATISTICS_BEAN", ("value", "count", "valid", "alg_count", "blood_valid")),
        # Each scale measurement that was fed into the liver-fat algorithm.
        "details": ("SELECT START_TIME, LIVER_FAT_LVL_SMTH, LIVER_FAT_LVL_ORIG, BFR, VFL, BMI, WEIGHT, LIVER_FAT_CAP_BC, LIVER_FAT_CAP_BLOOD, TREND_CODE, BLOOD_VALID, BLOOD_RPT_RCD_TIME FROM WEIGHT_DATA_BEAN", ("value", "original", "body_fat_rate", "visceral_fat", "bmi", "weight_kg", "capacity", "blood_capacity", "trend_code", "blood_valid", "blood_report_time")),
        # Daily algorithm snapshots (kept short; no raw impedance packets).
        "history": ("SELECT DAY, LIVER_FAT_LEVEL, WEIGHT, BLOOD_VALID, BLOOD_RPT_RCD_TIME FROM ALG_HISTORY_BEAN", ("value", "weight_kg", "blood_valid", "blood_report_time")),
    }),
}

LIVER_TABLE_SERIES = {
    "samples": ("LIVER_STATISTICS_BEAN", "DAY", (
        ("LIVER_FAT_LEVEL", "value"), ("MEASURE_COUNT", "count"), ("VALID_COUNT", "valid"),
        ("ALG_COUNT", "alg_count"), ("BLOOD_VALID", "blood_valid"),
    )),
    "details": ("WEIGHT_DATA_BEAN", "START_TIME", (
        ("LIVER_FAT_LVL_SMTH", "value"), ("LIVER_FAT_LVL_ORIG", "original"),
        ("BFR", "body_fat_rate"), ("VFL", "visceral_fat"), ("BMI", "bmi"),
        ("WEIGHT", "weight_kg"), ("LIVER_FAT_CAP_BC", "capacity"),
        ("LIVER_FAT_CAP_BLOOD", "blood_capacity"), ("TREND_CODE", "trend_code"),
        ("BLOOD_VALID", "blood_valid"), ("BLOOD_RPT_RCD_TIME", "blood_report_time"),
    )),
    "history": ("ALG_HISTORY_BEAN", "DAY", (
        ("LIVER_FAT_LEVEL", "value"), ("WEIGHT", "weight_kg"),
        ("BLOOD_VALID", "blood_valid"), ("BLOOD_RPT_RCD_TIME", "blood_report_time"),
    )),
}


def blood_reports(db):
    """Read locally stored blood-test results from the liver-fat study database."""
    available = table_columns(db, "MEDICAL_RESULT_BEAN")
    if not {"TIME", "LIVER_FUNCTION", "BLOOD_ROUTINE", "BLOOD_LIPID"}.issubset(available):
        return None
    columns = ["TIME", "LIVER_FUNCTION", "BLOOD_ROUTINE", "BLOOD_LIPID"]
    for extra in ("SUBMIT_TIME", "FROM_LABEL", "IS_UP_LOAD_PARSE", "IS_UP_LOAD_RESEARCH"):
        if extra in available:
            columns.append(extra)
    records = rows(db, "SELECT " + ", ".join(columns) + " FROM MEDICAL_RESULT_BEAN")
    if records is None:
        return None
    index = {name: position for position, name in enumerate(columns)}
    reports = []
    for row in records:
        time = timestamp(row[index["TIME"]]) or timestamp(row[index.get("SUBMIT_TIME")])
        if not time:
            continue
        report = {
            "time": time,
            "liver_function": _medical_value(row[index["LIVER_FUNCTION"]]),
            "blood_routine": _medical_value(row[index["BLOOD_ROUTINE"]]),
            "blood_lipid": _medical_value(row[index["BLOOD_LIPID"]]),
        }
        if "FROM_LABEL" in index:
            report["label"] = row[index["FROM_LABEL"]]
        if "IS_UP_LOAD_PARSE" in index:
            report["parsed"] = clean(row[index["IS_UP_LOAD_PARSE"]])
        if "IS_UP_LOAD_RESEARCH" in index:
            report["uploaded"] = clean(row[index["IS_UP_LOAD_RESEARCH"]])
        if any(report[key] is not None for key in ("liver_function", "blood_routine", "blood_lipid")):
            reports.append(report)
    return sorted(reports, key=lambda row: row["time"])



def signal_preview(raw):
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list) or not values or len(values) > 60000:
        return []
    values = [clean(value) for value in values]
    if any(value is None for value in values):
        return []
    if len(values) <= 120:
        return values
    result = []
    for start in range(0, len(values), (len(values) + 59) // 60):
        window = values[start:start + (len(values) + 59) // 60]
        extremes = {window.index(min(window)), window.index(max(window))}
        result.extend(window[index] for index in sorted(extremes))
    return result


SIGNALS = {
    BREATH: {
        "respiratory_detail": ("RESP_RATE_DATA", "START_TIME_STAMP", "RESP_RATE_DATA_ARR"),
        "rr_detail": ("RRI_DATA_BEAN", "START_TIME_STAMP", "RRI_DATA_ARR"),
        "oxygen_detail": ("SPO2_DATA_BEAN", "START_TIME_STAMP", "SPO2_DATA_ARR"),
    },
    VASCULAR: {
        "vascular_ecg": ("ECG_BEAN", "TIME", "ECG_DATA"),
        "vascular_ppg": ("PPG_BEAN", "TIME", "PPG_DATA"),
    },
    MAIN: {
        "rr_detail": ("t_huawei_research_bloodpressure_rri", "start_time_stamp", "rri_data_array"),
        "oxygen_detail": ("t_huawei_research_bloodpressure_spo2", "start_time_stamp", "data_array"),
    },
}


def augment(source, result, open_db, source_name):
    for name, (metric, projections) in PROJECTIONS.items():
        path = source / name
        if name != source_name:
            continue
        with closing(open_db(path)) as db:
            target = result[metric]
            if source_name == LIVER:
                for key, (table, time_column, mapping) in LIVER_TABLE_SERIES.items():
                    records = table_series(db, table, time_column, mapping)
                    if records is not None:
                        target[key] = sorted(records, key=lambda row: row["time"])
                reports = blood_reports(db)
                if reports is not None:
                    target["blood_reports"] = reports
            else:
                for key, (query, fields) in projections.items():
                    records = series(db, query, fields)
                    if records is not None:
                        target[key] = sorted(records, key=lambda row: row["time"])
            for key, (table, time_column, data_column) in SIGNALS.get(name, {}).items():
                signals = rows(db, f"SELECT rowid, {time_column}, {data_column} FROM {table}")
                if signals is None:
                    continue
                previews = {row_id: preview for row_id, raw_time, raw in signals
                            if timestamp(raw_time) and (preview := signal_preview(raw))}
                for record in target.get(key, []):
                    preview = previews.get(record["record_id"])
                    if preview:
                        record["signal"] = preview
            if name == VASCULAR:
                for key, field in (("vascular_ecg", "ecg_signal"), ("vascular_ppg", "ppg_signal")):
                    signals = {row["time"]: row["signal"] for row in target.get(key, []) if "signal" in row}
                    for row in target.get("samples", []):
                        if row["time"] in signals:
                            row[field] = signals[row["time"]]
            if name == HEART:
                history = rows(db, "SELECT _id, HISTORY_DATA FROM RISK_PREDICTION_HISTORY_BEAN")
                if history is not None:
                    records = []
                    for record_id, raw in history:
                        try:
                            summary = json.loads(raw or "{}")
                            if not isinstance(summary, dict):
                                continue
                        except (TypeError, ValueError):
                            continue
                        time = timestamp(summary.get("lastMeasureTime")) or timestamp(summary.get("lastAfTime"))
                        if time:
                            records.append({"time": time, "record_id": record_id, "count": clean(summary.get("hisMeasureNum")),
                                            "features": clean(summary.get("hisFeaNum")),
                                            "code": clean(summary.get("resultType"))})
                    target["prediction_history"] = records
    path = source / APNEA
    if source_name == APNEA:
        with closing(open_db(path)) as db:
            result["research_sleep"]["reports"] = apnea(db)
            oxygen = series(db, "SELECT DATE, SPO2_AVG FROM SPO2_ITEM", ("value",)) or []
            heart = series(db, "SELECT DATE, HR_MEAN FROM HEART_ITEM", ("heart_rate",)) or []
            by_time = {}
            for row in oxygen + heart:
                by_time.setdefault(row["time"], {}).update(row)
            result["research_sleep"]["samples"] = sorted(by_time.values(), key=lambda row: row["time"])
