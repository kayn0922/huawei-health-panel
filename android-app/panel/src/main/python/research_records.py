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


def timestamp(value):
    if isinstance(value, str):
        for fmt in ("%Y%m%d", "%Y-%m-%d"):
            try:
                return int(datetime.strptime(value, fmt).timestamp() * 1000)
            except ValueError:
                pass
    if type(value) in (float, int) and 946684800000 <= value < 4102444800000:
        return int(value)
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
        # Daily smoothed level, exactly the number shown in the official study card.
        "samples": ("SELECT DAY, LIVER_FAT_LEVEL, MEASURE_COUNT, VALID_COUNT FROM LIVER_STATISTICS_BEAN", ("value", "count", "valid")),
        # Each scale measurement that was fed into the liver-fat algorithm.
        "details": ("SELECT START_TIME, LIVER_FAT_LVL_SMTH, LIVER_FAT_LVL_ORIG, BFR, VFL, BMI, WEIGHT, LIVER_FAT_CAP_BC, TREND_CODE FROM WEIGHT_DATA_BEAN", ("value", "original", "body_fat_rate", "visceral_fat", "bmi", "weight_kg", "capacity", "trend_code")),
        # Daily algorithm snapshots (kept short; no raw impedance packets).
        "history": ("SELECT DAY, LIVER_FAT_LEVEL, WEIGHT FROM ALG_HISTORY_BEAN", ("value", "weight_kg")),
    }),
}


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
