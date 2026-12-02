"""Offline normalization of a user-provided, already decrypted Huawei Health snapshot."""
from __future__ import annotations

import base64
import bisect
import datetime
import gzip
import json
import sqlite3
from collections import defaultdict
from typing import Any

# Point metrics in sample_point_health (merged=0): type_id -> (metric_name, unit, round_digits)
SPH_METRICS: dict[int, tuple[str, str, int]] = {
    # HiHealthPointType.DATA_POINT_BODY_THERMOMETER, Huawei constant values.
    2104: ("body_temperature", "°C", 2),
    # The watch writes every manual body-temperature reading from the 体温 app as a
    # pair of point rows sharing one timestamp: 400011975 is the estimated core
    # temperature and 400012430 the wrist skin temperature measured at the same
    # moment (verified on a 2026-12-02 snapshot: 36.7 °C / 31.5 °C). Continuous
    # background monitoring never reaches this table — Huawei keeps it on-device —
    # so only readings explicitly taken on the watch show up here.
    400011975: ("body_temperature", "°C", 2),
    400012430: ("wrist_temperature", "°C", 2),
    2002: ("heart_rate", "bpm", 1),
    2105: ("resting_hr", "bpm", 1),
    2103: ("spo2", "%", 1),
    2200: ("ppg_irregular_hb", "flag", 1),
    500002847: ("osa_level", "level", 1),
    500031195: ("emotion_status", "level", 1),
    500031347: ("emotion_valence", "score", 3),
    500031842: ("emotion_arousal", "score", 3),
    500044831: ("hrv_rmssd", "ms", 1),
}

# Body-composition points in sample_point_health (merged=0), verified against a real
# hihealth_003.db snapshot on 2026-12-01. A single weigh-in writes ~45 point rows that
# share the same start_time; extract_body_measurements() groups them into one record.
# type_id -> (column_name, round_digits). Cross-checking a full weigh-in shows
# 2001 is body-fat rate (%) (19.4 alongside 77.65 kg) and 2031 is fat mass (kg).
BODY_CORE_TYPES: dict[int, tuple[str, int]] = {
    2004: ("weight_kg", 2),
    2022: ("bmi", 2),
    2001: ("body_fat_rate", 2),
    2031: ("body_fat_mass_kg", 2),
    2023: ("muscle_mass_kg", 3),
    2053: ("skeletal_muscle_mass_kg", 3),
    2025: ("moisture_kg", 3),
    2033: ("moisture_rate", 2),
    2027: ("bone_salt_kg", 3),
    2028: ("protein_rate", 2),
    2024: ("basal_metabolism_kcal", 1),
    2026: ("visceral_fat_level", 1),
    2029: ("body_score", 1),
    2030: ("body_age", 1),
    2056: ("height_cm", 1),
    2032: ("impedance_ohm", 2),
    # Huawei's own derived card values. 2051 is the heart rate the scale recorded
    # with the weigh-in (2002 carries the same number but is only written on a
    # minority of sessions), 2070 the estimated waist-to-hip ratio and 2072 the
    # appendicular skeletal muscle index (ASMI, kg/m²).
    2051: ("heart_rate_bpm", 0),
    2070: ("waist_hip_ratio", 3),
    2072: ("asmi", 2),
    # Huawei's own classification codes. 2054 is the body type (1 = 标准型 on the
    # official 2026-12-01 readout) and 2075 the body shape (2 = 匀称型). Kept as raw
    # integers in the DB; the API maps only the codes actually observed so no
    # invented labels ever reach the UI.
    2054: ("body_type_code", 0),
    2075: ("body_shape_code", 0),
}

# Segmental bio-impedance (ohm) -> stored as a compact JSON object on each weigh-in.
BODY_SEGMENT_TYPES: dict[int, str] = {
    2076: "LHRH", 2077: "LHLF", 2078: "LHRF", 2079: "RHLF", 2080: "RHRF",
    2081: "LFRF", 2083: "LHRHHF", 2084: "LHLFHF", 2085: "LHRFHF",
    2086: "RHLFHF", 2087: "RHRFHF", 2088: "LFRFHF",
}

# Segmental *composition* (kg) already solved by Huawei's own BIA model, so the app
# never has to invert the impedance values itself (that would need the vendor's
# proprietary regression coefficients). Verified on 300 real weigh-ins:
#   2060+2061+2062+2063+2064 == 2053 (skeletal muscle)  max error 0.04 kg
#   2065+2066+2067+2068+2069 == 2031 (fat mass)          max error 0.08 kg
# Order is legs -> arms -> trunk (legs and arms come in left/right pairs, trunk is
# the single largest segment), which matches the observed magnitudes on a ~84 kg
# adult: leg muscle ~10 kg, arm muscle ~3.7 kg, trunk muscle ~7 kg.
BODY_SEG_COMP_TYPES: dict[int, tuple[str, int]] = {
    2060: ("left_leg_muscle_kg", 3),
    2061: ("right_leg_muscle_kg", 3),
    2062: ("left_arm_muscle_kg", 3),
    2063: ("right_arm_muscle_kg", 3),
    2064: ("trunk_muscle_kg", 3),
    2065: ("left_leg_fat_kg", 3),
    2066: ("right_leg_fat_kg", 3),
    2067: ("left_arm_fat_kg", 3),
    2068: ("right_arm_fat_kg", 3),
    2069: ("trunk_fat_kg", 3),
}

# Body circumferences ("身体数据" in the official app). Huawei keeps every girth in
# millimetres under the 400020xxx KIT_* ids that its own 体重 / AI 体态 H5 bundles
# declare (files/h5pro/com.huawei.health.h5.weight/.../app.js):
#   KIT_CHEST_GIRTH 400020224, KIT_WAIST_GIRTH 400020916, KIT_HIP_GIRTH 400020363,
#   KIT_THIGH_GIRTH 400020146, KIT_SHANK_GIRTH 400020738, KIT_LARGE_ARM_GIRTH
#   400020525, KIT_SHOULDER_WIDTH 400020550, KIT_HEAD_GIRTH 400020135,
#   KIT_LEG_LENGTH 400020732, KIT_ARM_LENGTH 400020010.
# Cross-checked on a real 2026-12-01 record: 腰围 865 mm / 臀围 986 mm = 0.877, the
# same 0.88 waist-to-hip ratio the app reports. The H5 divides by 10 before display,
# so the panel stores centimetres. Girth sessions carry their own timestamp (minutes
# away from the weigh-in) and never repeat 2004, so they are imported into a separate
# table instead of being anchored to a weigh-in like the composition points.
BODY_GIRTH_TYPES: dict[int, tuple[str, int]] = {
    400020224: ("chest_cm", 1),
    400020916: ("waist_cm", 1),
    400020363: ("hip_cm", 1),
    400020146: ("thigh_cm", 1),
    400020738: ("calf_cm", 1),
    400020525: ("arm_cm", 1),
    400020550: ("shoulder_cm", 1),
    400020135: ("head_cm", 1),
    400020732: ("leg_length_cm", 1),
    400020010: ("arm_length_cm", 1),
}
BODY_GIRTH_RATIO_TYPE = 400020652  # 腰臀比: already a ratio, never divided by 10

# All body-related type_ids we scan for, so a group is only emitted when a real
# weight reading (2004) anchors it.
# Version of the body_measurements column set. Bumped whenever new type_ids start
# being written as columns: the importer compares it with the value stored in
# sync_meta and re-extracts the whole weigh-in history on upgrade, otherwise old
# rows keep NULL in the new columns (the incremental cursor never revisits them).
BODY_IMPORT_VERSION = 6

# Version of the persisted workout detail payload. Bumped whenever new sample
# streams (per-second distance, power, running form) start being written, so the
# whole workout history is re-extracted once instead of waiting for a new sync.
WORKOUT_IMPORT_VERSION = 2

# Version of the SPH metric map. Bumped when new point type_ids become tracked
# vitals: their historical rows carry an old modified_time, so the incremental
# cursor would never pick them up and the whole vitals history must be re-walked.
# v2 added the watch's 体温 app readings (400011975 / 400012430).
VITALS_IMPORT_VERSION = 2

BODY_ALL_TYPES: set[int] = set(BODY_CORE_TYPES) | set(BODY_SEGMENT_TYPES) | {
    2002, 2051, 2054, 2055, 2059, 2060, 2061, 2062, 2063, 2064,
    2065, 2066, 2067, 2068, 2069, 2070, 2072, 2075, 2090,
}

# Hourly aggregated metrics in sample_point (merged=0): type_id -> (metric_name, unit, scale, round_digits)
HOURLY_METRICS: dict[int, tuple[str, str, float, int]] = {
    2: ("steps_hourly", "steps", 1.0, 1),
    4: ("calories_hourly", "kcal", 0.001, 2),
    7: ("intensity_hourly", "min", 1.0, 1),
}

# Sport type ID -> Chinese name matching server mcp_tools / workouts table
SPORT_NAMES: dict[int, str] = {
    140: "力量训练",
    210: "攀岩",
    257: "户外步行",
    258: "户外跑步",
    259: "户外骑行",
    260: "室内骑行",
    262: "泳池游泳",
    264: "室内跑步",
    265: "椭圆机",
    266: "开放水域游泳",
    273: "徒步",
    274: "登山",
    280: "越野跑",
    281: "划船机",
    282: "跳绳",
    283: "自由训练",
    10001: "HIIT",
}

SLEEP_STAGE_MAP: dict[int, str] = {
    22101: "light",
    22102: "rem",
    22103: "deep",
    22104: "awake",
    22105: "nap",
}

BASELINE_KEYS = (
    "minHeartrateBaseline",
    "maxHeartrateBaseline",
    "minHrvBaseline",
    "maxHrvBaseline",
    "minOxygenSaturationBaseline",
    "maxOxygenSaturationBaseline",
    "minBreathrateBaseline",
    "maxBreathrateBaseline",
)

def make_tz(offset_hours: int) -> datetime.timezone:
    return datetime.timezone(datetime.timedelta(hours=offset_hours))


def ms_to_dt(ms: int, tz: datetime.timezone) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(ms / 1000.0, tz=tz)


def ms_to_iso(ms: int, tz: datetime.timezone) -> str:
    return ms_to_dt(ms, tz).strftime("%Y-%m-%dT%H:%M:%S%z")[:-2] + ":" + ms_to_dt(ms, tz).strftime("%z")[-2:]


def ms_to_date(ms: int, tz: datetime.timezone) -> str:
    return ms_to_dt(ms, tz).strftime("%Y-%m-%d")


def int_date_to_str(d_int: int) -> str:
    s = str(int(d_int))
    if len(s) != 8:
        return s
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}"


def date_str_to_int(d_str: str) -> int:
    return int(d_str.replace("-", ""))


def _clean_float(val: Any, min_v: float = -1e6, max_v: float = 1e9) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if f != f or abs(f) > max_v or f < min_v:
        return None
    if 0 < abs(f) < 1e-12:  # Java Float.MIN_VALUE sentinel
        return None
    return f


def _clean_alti(val: Any) -> float | None:
    f = _clean_float(val, min_v=-500.0, max_v=10000.0)
    if f is None:
        return None
    return round(f, 1)


def _decode_sequence_text(raw: Any) -> str:
    if not raw:
        return ""
    if isinstance(raw, str):
        raw_bytes = raw.encode("latin-1", errors="ignore")
    elif isinstance(raw, (bytes, bytearray)):
        raw_bytes = bytes(raw)
    else:
        return ""
    if raw_bytes.startswith(b"\x1f\x8b"):
        try:
            return gzip.decompress(raw_bytes).decode("utf-8", errors="replace")
        except Exception:
            return ""
    return raw_bytes.decode("utf-8", errors="replace")


def _parse_kv_line(line: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in line.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v
    return out


def _nearest_series_val(
    ts_list: list[int],
    vals: list[float],
    target_ms: int,
    max_diff_ms: int = 10000,
) -> float | None:
    if not ts_list:
        return None
    idx = bisect.bisect_left(ts_list, target_ms)
    best_diff = max_diff_ms + 1
    best_val: float | None = None
    for cand in (idx - 1, idx):
        if 0 <= cand < len(ts_list):
            diff = abs(ts_list[cand] - target_ms)
            if diff < best_diff:
                best_diff = diff
                best_val = vals[cand]
    return best_val if best_diff <= max_diff_ms else None


def extract_devices(con: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = con.execute(
        "SELECT _id, deviceName, model, manufacturer, firmwareVersion "
        "FROM hihealth_device ORDER BY _id ASC;"
    ).fetchall()
    return [
        {
            "id": int(r["_id"]),
            "device_name": r["deviceName"],
            "model": r["model"],
            "manufacturer": r["manufacturer"],
            "firmware_version": r["firmwareVersion"],
        }
        for r in rows
    ]


def extract_vitals(
    con: sqlite3.Connection,
    tz: datetime.timezone,
    now_ms: int,
    min_mod_ms: int | None,
    hourly_start_ms: int | None,
) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []

    # 1. Point vitals from sample_point_health
    sph_sql = (
        "SELECT type_id, start_time, value FROM sample_point_health "
        f"WHERE merged = 0 AND type_id IN ({','.join(str(k) for k in SPH_METRICS)})"
    )
    sph_params: list[Any] = []
    if min_mod_ms is not None:
        sph_sql += " AND modified_time >= ?"
        sph_params.append(min_mod_ms)
    if hourly_start_ms is not None and min_mod_ms is None:
        sph_sql += " AND start_time >= ?"
        sph_params.append(hourly_start_ms)

    for r in con.execute(sph_sql, sph_params):
        metric, unit, ndigits = SPH_METRICS[int(r["type_id"])]
        ts_ms = int(r["start_time"])
        val = _clean_float(r["value"])
        # Guard against scale/unit glitches: a core temperature outside 25–45 °C and
        # a wrist temperature outside 20–42 °C are both physically impossible.
        if val is None or (metric == "body_temperature" and not 25 <= val <= 45) \
                or (metric == "wrist_temperature" and not 20 <= val <= 42):
            continue
        points.append({
            "metric": metric,
            "ts_ms": ts_ms,
            "date": ms_to_date(ts_ms, tz),
            "ts_iso": ms_to_iso(ts_ms, tz),
            "value": round(val, ndigits),
            "unit": unit,
            "updated_at_ms": now_ms,
        })

    # 2. Stress from sample_point_health_stress
    str_sql = "SELECT start_time, value FROM sample_point_health_stress WHERE merged = 0 AND type_id = 2034"
    str_params: list[Any] = []
    if min_mod_ms is not None:
        str_sql += " AND modified_time >= ?"
        str_params.append(min_mod_ms)
    elif hourly_start_ms is not None:
        str_sql += " AND start_time >= ?"
        str_params.append(hourly_start_ms)

    for r in con.execute(str_sql, str_params):
        ts_ms = int(r["start_time"])
        val = _clean_float(r["value"])
        if val is None:
            continue
        points.append({
            "metric": "stress",
            "ts_ms": ts_ms,
            "date": ms_to_date(ts_ms, tz),
            "ts_iso": ms_to_iso(ts_ms, tz),
            "value": round(val, 1),
            "unit": "score",
            "updated_at_ms": now_ms,
        })

    # 3. Hourly aggregated metrics from sample_point (recompute complete hours)
    sp_sql = (
        "SELECT type_id, start_time, value FROM sample_point "
        f"WHERE merged = 0 AND type_id IN ({','.join(str(k) for k in HOURLY_METRICS)})"
    )
    sp_params: list[Any] = []
    if hourly_start_ms is not None:
        aligned_start = (hourly_start_ms // 3600000) * 3600000
        sp_sql += " AND start_time >= ?"
        sp_params.append(aligned_start)

    buckets: dict[tuple[int, int], float] = defaultdict(float)
    for r in con.execute(sp_sql, sp_params):
        tid = int(r["type_id"])
        val = _clean_float(r["value"])
        if val is None:
            continue
        hour_ms = (int(r["start_time"]) // 3600000) * 3600000
        buckets[(tid, hour_ms)] += val

    for (tid, hour_ms), raw_sum in sorted(buckets.items()):
        metric, unit, scale, ndigits = HOURLY_METRICS[tid]
        scaled = round(raw_sum * scale, ndigits)
        if scaled <= 0:
            continue
        points.append({
            "metric": metric,
            "ts_ms": hour_ms,
            "date": ms_to_date(hour_ms, tz),
            "ts_iso": ms_to_iso(hour_ms, tz),
            "value": scaled,
            "unit": unit,
            "updated_at_ms": now_ms,
        })

    return points


def extract_body_measurements(
    con: sqlite3.Connection,
    tz: datetime.timezone,
    now_ms: int,
    min_mod_ms: int | None,
    window_start_ms: int | None,
) -> list[dict[str, Any]]:
    """Group body-composition points by weighing timestamp into one row per weigh-in.

    Huawei writes a whole set of type_ids (weight, BMI, fat %, impedance, segmental
    impedance, ...) with an identical start_time for each measurement. We anchor a
    weigh-in on type_id 2004 (weight); rows without a weight reading are skipped so
    unrelated future point types cannot create false records.
    """
    placeholders = ",".join(str(k) for k in sorted(BODY_ALL_TYPES))
    sql = (
        "SELECT type_id, start_time, value FROM sample_point_health "
        f"WHERE merged = 0 AND type_id IN ({placeholders})"
    )
    params: list[Any] = []
    if min_mod_ms is not None:
        # Body scale records are sparse; always include them on incremental syncs.
        sql += " AND (modified_time >= ? OR start_time >= ?)"
        params.extend([min_mod_ms, min_mod_ms])
    elif window_start_ms is not None:
        sql += " AND start_time >= ?"
        params.append(window_start_ms)
    sql += " ORDER BY start_time ASC, type_id ASC"

    grouped: dict[int, dict[int, float]] = defaultdict(dict)
    for r in con.execute(sql, params):
        ts_ms = int(r["start_time"])
        tid = int(r["type_id"])
        val = _clean_float(r["value"], min_v=0.0, max_v=5000.0)
        if val is None:
            continue
        grouped[ts_ms][tid] = val

    out: list[dict[str, Any]] = []
    for ts_ms in sorted(grouped):
        points = grouped[ts_ms]
        if 2004 not in points:  # anchor: a real weight reading
            continue
        row: dict[str, Any] = {
            "start_ms": ts_ms,
            "date": ms_to_date(ts_ms, tz),
            "start_iso": ms_to_iso(ts_ms, tz),
            "updated_at_ms": now_ms,
        }
        for tid, (col, ndigits) in BODY_CORE_TYPES.items():
            if tid in points:
                row[col] = round(points[tid], ndigits)

        for tid, (col, ndigits) in BODY_SEG_COMP_TYPES.items():
            if tid in points:
                row[col] = round(points[tid], ndigits)

        segments = {name: round(points[tid], 1)
                    for tid, name in BODY_SEGMENT_TYPES.items() if tid in points}
        row["segment_impedance_json"] = (
            json.dumps(segments, ensure_ascii=False, separators=(",", ":")) if segments else None
        )

        extra = {str(tid): round(points[tid], 3)
                 for tid in points
                 if tid not in BODY_CORE_TYPES
                 and tid not in BODY_SEGMENT_TYPES
                 and tid not in BODY_SEG_COMP_TYPES}
        row["extra_json"] = (
            json.dumps(extra, ensure_ascii=False, separators=(",", ":")) if extra else None
        )
        out.append(row)
    return out


def extract_body_girths(
    con: sqlite3.Connection,
    tz: datetime.timezone,
    now_ms: int,
    min_mod_ms: int | None,
    window_start_ms: int | None,
) -> list[dict[str, Any]]:
    """Group Huawei's circumference points by measurement timestamp.

    Unlike the composition points these sessions are not anchored on a weight
    reading: the app stores a girth set on its own timestamp (usually a few minutes
    from the weigh-in). A row is emitted only when it actually carries at least one
    girth, so the 400020332/400020598 flags alone never create an empty record.
    """
    ids = sorted(BODY_GIRTH_TYPES) + [BODY_GIRTH_RATIO_TYPE]
    placeholders = ",".join(str(k) for k in ids)
    sql = (
        "SELECT type_id, start_time, value FROM sample_point_health "
        f"WHERE merged = 0 AND type_id IN ({placeholders})"
    )
    params: list[Any] = []
    if min_mod_ms is not None:
        sql += " AND (modified_time >= ? OR start_time >= ?)"
        params.extend([min_mod_ms, min_mod_ms])
    elif window_start_ms is not None:
        sql += " AND start_time >= ?"
        params.append(window_start_ms)
    sql += " ORDER BY start_time ASC, type_id ASC"

    grouped: dict[int, dict[int, float]] = defaultdict(dict)
    for r in con.execute(sql, params):
        # Girths are millimetres (hundreds), the waist-to-hip ratio is a fraction
        # just under 1, so the two need different sanity floors.
        floor = 0.3 if int(r["type_id"]) == BODY_GIRTH_RATIO_TYPE else 1.0
        val = _clean_float(r["value"], min_v=floor, max_v=5000.0)
        if val is None:
            continue
        grouped[int(r["start_time"])][int(r["type_id"])] = val

    out: list[dict[str, Any]] = []
    for ts_ms in sorted(grouped):
        points = grouped[ts_ms]
        row: dict[str, Any] = {
            "start_ms": ts_ms,
            "date": ms_to_date(ts_ms, tz),
            "start_iso": ms_to_iso(ts_ms, tz),
            "updated_at_ms": now_ms,
        }
        filled = False
        for tid, (col, ndigits) in BODY_GIRTH_TYPES.items():
            if tid in points:
                row[col] = round(points[tid] / 10.0, ndigits)  # mm -> cm
                filled = True
        if BODY_GIRTH_RATIO_TYPE in points:
            row["waist_hip_ratio"] = round(points[BODY_GIRTH_RATIO_TYPE], 3)
            filled = True
        if filled:
            out.append(row)
    return out


def _parse_workout_track(
    raw_text: str,
    start_ms: int,
    include_gps: bool,
) -> dict[str, Any]:
    """Parse the semicolon key-value track stream Huawei writes into sample_sequence.

    Besides the GPS track this yields the device's own per-second distance
    (`tp=dis`) and power (`tp=apw` / `tp=ext`) samples, the running-form stream
    (`tp=rp`) and — for treadmill sessions that carry no `tp=sec` rows — a split
    table rebuilt from the per-kilometre pace map (`tp=pm2`).
    """
    out: dict[str, Any] = {
        "splits_json": None,
        "cadence_series": [],
        "rp_samples_count": 0,
        "posture_series": [],
        "track_gz_b64": None,
        "has_gps": 0,
        "gps_point_count": 0,
        "distance_series": [],
        "power_series": [],
    }
    if not raw_text:
        return out

    splits: list[dict[str, Any]] = []
    sr_pairs: list[tuple[int, int]] = []
    hr_pairs: list[tuple[int, int]] = []
    alti_pairs: list[tuple[int, float]] = []
    lbs_raw: list[tuple[int, float, float, float]] = []
    dist_pairs: list[tuple[float, float]] = []
    ext_power: list[tuple[float, float]] = []
    apw_power: list[tuple[float, float]] = []
    km_paces: list[tuple[float, float]] = []  # (distance_m, pace_s_per_km)
    rp_count = 0
    posture_series: list[list[Any]] = []

    for line in raw_text.splitlines():
        if not line.startswith("tp="):
            continue
        kv = _parse_kv_line(line)
        tp = kv.get("tp")
        if tp == "sec":
            kv.pop("tp", None)
            if kv:
                splits.append(kv)
        elif tp == "s-r":
            try:
                ts_ms = int(float(kv["k"]))
                spm = int(float(kv["v"]))
                if spm > 0:
                    sr_pairs.append((ts_ms, spm))
            except (KeyError, ValueError):
                pass
        elif tp == "h-r":
            try:
                ts_ms = int(float(kv["k"]))
                hr = int(float(kv["v"]))
                if hr > 0:
                    hr_pairs.append((ts_ms, hr))
            except (KeyError, ValueError):
                pass
        elif tp == "alti":
            try:
                ts_ms = int(float(kv["k"]))
                alt = _clean_alti(kv["v"])
                if alt is not None:
                    alti_pairs.append((ts_ms, alt))
            except (KeyError, ValueError):
                pass
        elif tp == "dis":
            # k = elapsed second, v = cumulative metres (indoor sessions included)
            try:
                el = float(kv["k"])
                dv = _clean_float(kv["v"], min_v=0.0, max_v=300000.0)
                if dv is not None:
                    dist_pairs.append((el, dv))
            except (KeyError, ValueError):
                pass
        elif tp == "ext":
            # k = elapsed second; analogPower is the watch's running/cycling power
            try:
                el = float(kv["k"])
                pw = _clean_float(kv.get("analogPower"), min_v=0.0, max_v=3000.0)
                if pw is not None and pw > 0:
                    ext_power.append((el, pw))
            except (KeyError, ValueError):
                pass
        elif tp == "apw":
            try:
                k = float(kv["k"])
                el = (k - start_ms) / 1000.0 if k > 1e11 else k
                pw = _clean_float(kv["v"], min_v=0.0, max_v=3000.0)
                if pw is not None and pw > 0 and el >= 0:
                    apw_power.append((el, pw))
            except (KeyError, ValueError):
                pass
        elif tp == "pm2":
            try:
                d = float(kv["d"])
                p = _clean_float(kv["p"], min_v=0.0, max_v=3000.0)
                if d > 0 and p is not None and p > 0:
                    km_paces.append((d, p))
            except (KeyError, ValueError):
                pass
        elif tp == "rp":
            rp_count += 1
            try:
                gct = int(float(kv.get("gct", 0)))
                if gct > 0:
                    el_s = round(float(kv["k"]), 1)
                    gtb = round(float(kv.get("gtb", 0.0)), 2)
                    vo = round(float(kv.get("vo", 0.0)), 2)
                    gia = _clean_float(kv.get("gia"), min_v=0.0, max_v=30.0)
                    sa = _clean_float(kv.get("sa"), min_v=0.0, max_v=90.0)
                    vr = _clean_float(kv.get("vr"), min_v=0.0, max_v=30.0)
                    sl = _clean_float(kv.get("sl"), min_v=0.0, max_v=300.0)
                    aht = _clean_float(kv.get("aht"), min_v=0.0, max_v=500.0)
                    row = [
                        el_s, gct, gtb, vo,
                        round(gia, 2) if gia else None,
                        round(sa, 1) if sa else None,
                        round(vr, 2) if vr else None,
                        round(sl, 1) if sl else None,
                        round(aht, 1) if aht else None,
                    ]
                    # Most firmware leaves the extra form channels empty; drop the
                    # trailing nulls so the stored payload stays compact.
                    while len(row) > 4 and row[-1] is None:
                        row.pop()
                    posture_series.append(row)
            except (KeyError, ValueError):
                pass
        elif tp == "lbs" and include_gps:
            try:
                lat = float(kv["lat"])
                lon = float(kv["lon"])
                # Filter Huawei's invalid pause/placeholder GPS coordinates (90.0, -80.0 / 0, 0)
                if abs(lat) >= 89.9 or abs(lon) > 180.0 or (lat == 0.0 and lon == 0.0):
                    continue
                t_sec = float(kv["t"])
                ts_ms = int(round(t_sec * 1000.0)) if t_sec < 1e11 else int(round(t_sec))
                alt_lbs = float(kv.get("alt", 0.0))
                lbs_raw.append((ts_ms, lat, lon, alt_lbs))
            except (KeyError, ValueError):
                pass

    sr_pairs.sort(key=lambda x: x[0])
    hr_pairs.sort(key=lambda x: x[0])
    alti_pairs.sort(key=lambda x: x[0])
    dist_pairs.sort(key=lambda x: x[0])
    # `ext` and `apw` carry the same watt samples; prefer the elapsed-second one.
    power_pairs = ext_power if ext_power else apw_power
    power_pairs.sort(key=lambda x: x[0])

    cadence_series = [
        [round((ts - start_ms) / 1000.0, 1), spm]
        for ts, spm in sr_pairs
    ]
    if len(cadence_series) > 600:
        step = len(cadence_series) / 600.0
        cadence_series = [cadence_series[min(len(cadence_series) - 1, int(round(i * step)))] for i in range(600)]
    if len(posture_series) > 600:
        step = len(posture_series) / 600.0
        posture_series = [posture_series[min(len(posture_series) - 1, int(round(i * step)))] for i in range(600)]

    # The watch logs one distance sample per second; thin it to ~300 points so the
    # JSON stays small while keeping the shape of the curve.
    if dist_pairs:
        step = max(1, len(dist_pairs) // 300)
        sampled = dist_pairs[::step]
        if sampled[-1] != dist_pairs[-1]:
            sampled.append(dist_pairs[-1])
        out["distance_series"] = [[round(el, 1), round(m, 1)] for el, m in sampled]

    if power_pairs:
        step = max(1, len(power_pairs) // 300)
        sampled_pw = power_pairs[::step]
        if sampled_pw[-1] != power_pairs[-1]:
            sampled_pw.append(power_pairs[-1])
        out["power_series"] = [[round(el, 1), int(round(w))] for el, w in sampled_pw if w >= 0]

    # Treadmill sessions have no `tp=sec` rows: rebuild the per-kilometre split
    # table from the pm2 pace map (its `d` is the cumulative split distance).
    if not splits and km_paces:
        t_cursor = 0.0
        prev_d = 0.0
        for idx, (d_cum, pace) in enumerate(sorted(km_paces), start=1):
            d_m = d_cum - prev_d
            prev_d = d_cum
            if d_m <= 1:
                continue
            seg_s = (d_m / 1000.0) * pace
            t0, t1 = t_cursor, t_cursor + seg_s
            hrs = [v for ts, v in hr_pairs if t0 * 1000 + start_ms <= ts <= t1 * 1000 + start_ms]
            cads = [v for ts, v in sr_pairs if t0 * 1000 + start_ms <= ts <= t1 * 1000 + start_ms]
            splits.append({
                "sn": str(idx),
                "st": str(int(round(seg_s))),
                "sd": str(int(round(d_m * 100.0))),
                "sp": str(int(round(pace))),
                "shr": str(int(round(sum(hrs) / len(hrs)))) if hrs else "-",
                "sc": str(int(round(sum(cads) / len(cads)))) if cads else "-",
            })
            t_cursor = t1

    track_gz_b64: str | None = None
    has_gps = 0
    gps_count = 0
    if include_gps and lbs_raw:
        lbs_raw.sort(key=lambda x: x[0])
        alti_ts = [x[0] for x in alti_pairs]
        alti_vs = [x[1] for x in alti_pairs]
        hr_ts = [x[0] for x in hr_pairs]
        hr_vs = [float(x[1]) for x in hr_pairs]
        sr_ts = [x[0] for x in sr_pairs]
        sr_vs = [float(x[1]) for x in sr_pairs]

        pts: list[list[Any]] = []
        for ts_ms, lat, lon, alt_lbs in lbs_raw:
            alt = _nearest_series_val(alti_ts, alti_vs, ts_ms)
            if alt is None and alt_lbs != 0.0:
                alt = _clean_alti(alt_lbs)
            hr_v = _nearest_series_val(hr_ts, hr_vs, ts_ms)
            sr_v = _nearest_series_val(sr_ts, sr_vs, ts_ms)
            pts.append([
                ts_ms,
                round(lat, 6),
                round(lon, 6),
                round(alt, 1) if alt is not None else None,
                int(round(hr_v)) if hr_v is not None else None,
                int(round(sr_v)) if sr_v is not None else None,
            ])

        if pts:
            gz_bytes = gzip.compress(json.dumps(pts, separators=(",", ":")).encode("utf-8"))
            track_gz_b64 = base64.b64encode(gz_bytes).decode("ascii")
            has_gps = 1
            gps_count = len(pts)

    out["splits_json"] = json.dumps(splits, ensure_ascii=False) if splits else None
    out["cadence_series"] = cadence_series
    out["rp_samples_count"] = rp_count
    out["posture_series"] = posture_series
    out["track_gz_b64"] = track_gz_b64
    out["has_gps"] = has_gps
    out["gps_point_count"] = gps_count
    return out


def extract_workouts(
    con: sqlite3.Connection,
    tz: datetime.timezone,
    now_ms: int,
    include_gps: bool,
    window_start_ms: int | None,
    min_mod_ms: int | None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, float]]]:
    """Extract workouts (computing continuous EWMA running_index across all runs)."""
    rows = con.execute(
        "SELECT start_time, end_time, sub_type_id, meta_data, data, modified_time "
        "FROM sample_sequence WHERE type_id = 30001 AND merged = 0 "
        "ORDER BY start_time ASC;"
    ).fetchall()

    workouts_out: list[dict[str, Any]] = []
    daily_workout_stats: dict[str, dict[str, float]] = defaultdict(dict)
    ewma_rai: float | None = None

    for r in rows:
        start_ms = int(r["start_time"])
        end_ms = int(r["end_time"])
        sport_id = int(r["sub_type_id"] or 0)
        mod_ms = int(r["modified_time"] or 0)
        date_str = ms_to_date(start_ms, tz)

        try:
            md = json.loads(r["meta_data"] or "{}")
        except Exception:
            md = {}

        ext = md.get("mExtendTrackDataMap") or {}
        wear = md.get("wearSportData") or {}

        duration_s = round((float(md.get("totalTime") or (end_ms - start_ms))) / 1000.0, 1)
        dist_m = _clean_float(md.get("totalDistance"), min_v=0.0)
        cal_raw = _clean_float(md.get("totalCalories"), min_v=0.0)
        calories_kcal = round(cal_raw / 1000.0, 2) if cal_raw is not None else None
        steps = int(md["totalSteps"]) if md.get("totalSteps") is not None else None

        hr_min = int(md["minHeartRate"]) if md.get("minHeartRate") and int(md["minHeartRate"]) > 0 else None
        hr_avg = round(float(md["avgHeartRate"]), 1) if md.get("avgHeartRate") and float(md["avgHeartRate"]) > 0 else None
        hr_max = int(md["maxHeartRate"]) if md.get("maxHeartRate") and int(md["maxHeartRate"]) > 0 else None

        pace_avg = _clean_float(md.get("avgPace"), min_v=0.0)
        pace_best = _clean_float(md.get("bestPace"), min_v=0.0)
        cadence_avg = _clean_float(md.get("avgStepRate"), min_v=0.0)
        cadence_best = _clean_float(md.get("bestStepRate"), min_v=0.0)
        elev_gain = _clean_float(md.get("creepingWave"), min_v=0.0, max_v=50000.0)
        elev_loss = _clean_float(md.get("mTotalDescent"), min_v=0.0, max_v=50000.0)
        max_alti = _clean_alti(md.get("mMaxAlti"))
        min_alti = _clean_alti(md.get("mMinAlti"))

        gct_raw = md.get("mAvgGroundContactTime")
        avg_gct_ms = float(gct_raw) if gct_raw is not None and float(gct_raw) > 0 else None

        max_met = wear.get("max_met") or 0
        vo2max = round(float(max_met) / 65536.0 * 3.5, 1) if max_met and float(max_met) > 0 else None

        load_raw = wear.get("load_peak")
        if not load_raw and ext.get("aerobicLoadPeak"):
            try:
                load_raw = int(float(ext["aerobicLoadPeak"]))
            except ValueError:
                load_raw = None
        training_load = int(load_raw) if load_raw and int(load_raw) > 0 else None

        # Continuous EWMA running_index matching server dashboard_api.py formula
        running_index: float | None = None
        if sport_id in (258, 264):
            eff_est = None
            if (
                dist_m is not None
                and dist_m >= 800
                and duration_s >= 180
                and pace_avg is not None
                and 0 < pace_avg <= 600
                and hr_avg is not None
                and 100 <= hr_avg <= 210
            ):
                vel = dist_m / (duration_s / 60.0)
                vo2_spd = -4.60 + 0.182258 * vel + 0.000104 * vel * vel
                pct_hrr = max(0.55, min(0.98, (hr_avg - 60.0) / 135.0))
                eff_est = vo2_spd / pct_hrr
            raw_idx: float | None = None
            if vo2max is not None and eff_est is not None:
                raw_idx = 0.75 * vo2max + 0.25 * max(vo2max - 12.0, min(vo2max + 3.0, eff_est))
            elif vo2max is not None:
                raw_idx = 0.95 * vo2max
            elif eff_est is not None and 20.0 <= eff_est <= 85.0:
                raw_idx = eff_est
            if raw_idx is not None:
                ewma_rai = raw_idx if ewma_rai is None else (0.35 * raw_idx + 0.65 * ewma_rai)
                running_index = round(ewma_rai, 1)

        # Accumulate daily performance metrics across all workouts on that date
        if vo2max is not None:
            daily_workout_stats[date_str]["vo2max"] = vo2max
        if training_load is not None:
            daily_workout_stats[date_str]["training_load"] = (
                daily_workout_stats[date_str].get("training_load", 0.0) + float(training_load)
            )
        if running_index is not None:
            daily_workout_stats[date_str]["running_index"] = running_index

        in_window = (
            (window_start_ms is None and min_mod_ms is None)
            or (window_start_ms is not None and start_ms >= window_start_ms)
            or (min_mod_ms is not None and mod_ms >= min_mod_ms)
        )
        if not in_window:
            continue

        raw_text = _decode_sequence_text(r["data"])
        track = _parse_workout_track(raw_text, start_ms, include_gps)
        splits_json = track["splits_json"]
        cadence_series = track["cadence_series"]
        rp_count = track["rp_samples_count"]
        posture_series = track["posture_series"]
        track_gz_b64 = track["track_gz_b64"]
        has_gps = track["has_gps"]
        gps_count = track["gps_point_count"]

        # Device-reported aerobic/anaerobic load and running-ability figures.
        hr_zone_cfg: list[int] = []
        hr_zone_sec: list[int] = []
        try:
            cfg_raw = json.loads(ext.get("hrZoneConfig") or "[]")
            if isinstance(cfg_raw, list) and len(cfg_raw) >= 2:
                hr_zone_cfg = [int(float(x)) for x in cfg_raw]
        except (TypeError, ValueError):
            hr_zone_cfg = []
        for key in ("hrZ1", "hrZ2", "hrZ3", "hrZ4", "hrZ5"):
            try:
                hr_zone_sec.append(max(0, int(float(ext.get(key) or 0))))
            except (TypeError, ValueError):
                hr_zone_sec.append(0)

        pace_zone_cfg: list[float] = []
        pace_zone_sec: list[int] = []
        try:
            pcfg = json.loads(ext.get("runPaceZoneConfig") or "[]")
            if isinstance(pcfg, list) and len(pcfg) >= 5:
                pace_zone_cfg = [float(x) for x in pcfg if float(x) > 60][:5]
        except (TypeError, ValueError):
            pace_zone_cfg = []
        try:
            pstat = json.loads(ext.get("runPaceZoneStatistics") or "[]")
            if isinstance(pstat, list):
                pace_zone_sec = [max(0, int(float(x))) for x in pstat]
        except (TypeError, ValueError):
            pace_zone_sec = []

        dyn: dict[str, Any] = {}
        if avg_gct_ms is not None:
            dyn["mAvgGroundContactTime"] = int(avg_gct_ms)
        if md.get("paceMap"):
            dyn["paceMap"] = md["paceMap"]
        if avg_gct_ms is not None:
            dyn["avg_gct_ms"] = int(avg_gct_ms)
        if ext.get("avg_gc_tb"):
            v = _clean_float(ext["avg_gc_tb"], min_v=0.0, max_v=100.0)
            if v is not None and v > 0:
                dyn["avg_gc_tb"] = round(v, 2)
        if ext.get("avg_v_osc"):
            v = _clean_float(ext["avg_v_osc"], min_v=0.0, max_v=50.0)
            if v is not None and v > 0:
                dyn["avg_v_osc_cm"] = round(v, 2)
        if vo2max is not None:
            dyn["vo2max"] = vo2max
        if training_load is not None:
            dyn["training_load"] = training_load
        if wear.get("etraining_effect"):
            te = float(wear["etraining_effect"]) / 10.0
            if te > 0:
                dyn["aerobic_te"] = round(te, 1)
        if wear.get("anaerobic_exercise_etraining_effect"):
            ate = float(wear["anaerobic_exercise_etraining_effect"]) / 10.0
            if ate > 0:
                dyn["anaerobic_te"] = round(ate, 1)
        if wear.get("recovery_time") and int(wear["recovery_time"]) > 0:
            dyn["recovery_time_min"] = int(wear["recovery_time"])
        if cadence_series:
            dyn["cadence_series"] = cadence_series
        if rp_count > 0:
            dyn["rp_samples_count"] = rp_count
        if posture_series:
            dyn["posture_series"] = posture_series
        if running_index is not None:
            dyn["running_index"] = running_index

        # --- Extended metrics mirrored from the official workout detail screen ----
        if track["distance_series"]:
            dyn["distance_series"] = track["distance_series"]
        if track["power_series"]:
            dyn["power_series"] = track["power_series"]
        try:
            active_raw = _clean_float(ext.get("activeCalorie"), min_v=0.0)
            if active_raw and active_raw > 0:
                dyn["active_calories_kcal"] = round(active_raw / 1000.0, 1)
        except (TypeError, ValueError):
            pass
        try:
            avg_pw = _clean_float(ext.get("avgAnalogPower"), min_v=0.0, max_v=3000.0)
            if avg_pw and avg_pw > 0:
                dyn["avg_power_w"] = int(round(avg_pw))
        except (TypeError, ValueError):
            pass
        if len(hr_zone_cfg) >= 2 and any(hr_zone_sec):
            dyn["hr_zone_cfg"] = hr_zone_cfg
            dyn["hr_zone_sec"] = hr_zone_sec
        if len(pace_zone_cfg) >= 4 and any(pace_zone_sec):
            dyn["pace_zone_cfg"] = [round(v, 1) for v in pace_zone_cfg]
            dyn["pace_zone_sec"] = pace_zone_sec
        try:
            ra = _clean_float(ext.get("runningAbility"), min_v=0.0, max_v=100.0)
            if ra and ra > 0:
                dyn["running_ability"] = round(ra, 1)
        except (TypeError, ValueError):
            pass
        try:
            lpl = int(float(ext.get("loadPeakLevel") or 0))
            if lpl > 0:
                dyn["load_peak_level"] = lpl
        except (TypeError, ValueError):
            pass
        for src_key, dst_key, hi in (
            ("mAvgGroundImpactAcceleration", "avg_impact_g", 30.0),
            ("mAvgSwingAngle", "avg_swing_angle_deg", 90.0),
            ("mAverageHangTime", "avg_hang_time_ms", 500.0),
            ("mGroundHangTimeRate", "hang_time_rate", 100.0),
        ):
            try:
                v = _clean_float(md.get(src_key), min_v=0.0, max_v=hi)
                if v and v > 0:
                    dyn[dst_key] = round(v, 2)
            except (TypeError, ValueError):
                pass
        # Stride length and vertical ratio cannot be read from the summary block
        # on every firmware, so derive them from distance/steps and the rp stream.
        if dist_m and steps and steps > 0:
            dyn["stride_cm"] = round(dist_m * 100.0 / steps, 1)
        vr_vals = [p[6] for p in posture_series if len(p) > 6 and p[6]]
        if vr_vals:
            dyn["avg_vertical_ratio"] = round(sum(vr_vals) / len(vr_vals), 1)

        row_dict: dict[str, Any] = {
            "start_ms": start_ms,
            "end_ms": end_ms,
            "date": date_str,
            "start_iso": ms_to_iso(start_ms, tz),
            "end_iso": ms_to_iso(end_ms, tz),
            "duration_s": duration_s,
            "sport_type_id": sport_id,
            "sport_name": SPORT_NAMES.get(sport_id, f"运动({sport_id})"),
            "distance_m": dist_m,
            "calories_kcal": calories_kcal,
            "steps": steps,
            "hr_min": hr_min,
            "hr_avg": hr_avg,
            "hr_max": hr_max,
            "pace_avg_s_per_km": round(pace_avg, 4) if pace_avg is not None else None,
            "pace_best_s_per_km": round(pace_best, 4) if pace_best is not None else None,
            "cadence_avg_spm": round(cadence_avg, 1) if cadence_avg is not None else None,
            "cadence_best_spm": round(cadence_best, 1) if cadence_best is not None else None,
            "elevation_gain_m": elev_gain,
            "elevation_loss_m": elev_loss,
            "max_alti_m": max_alti,
            "min_alti_m": min_alti,
            "avg_gct_ms": avg_gct_ms,
            "has_gps": has_gps,
            "gps_point_count": gps_count,
            "splits_json": splits_json,
            "running_dynamics_json": json.dumps(dyn, ensure_ascii=False) if dyn else None,
            "updated_at_ms": now_ms,
        }
        if track_gz_b64 is not None:
            row_dict["track_points_gz_b64"] = track_gz_b64
        workouts_out.append(row_dict)

    return workouts_out, daily_workout_stats


def extract_sleep_sessions(
    con: sqlite3.Connection,
    tz: datetime.timezone,
    now_ms: int,
    window_start_ms: int | None,
) -> list[dict[str, Any]]:
    # Load 700013 sleep summaries
    meta_rows: list[tuple[int, int, dict[str, Any]]] = []
    for r in con.execute(
        "SELECT start_time, end_time, meta_data FROM sample_sequence "
        "WHERE type_id = 700013 AND merged = 0 ORDER BY start_time ASC;"
    ):
        try:
            md = json.loads(r["meta_data"] or "{}")
        except Exception:
            md = {}
        meta_rows.append((int(r["start_time"]), int(r["end_time"]), md))

    core_sql = (
        "SELECT start_time, end_time, type_id FROM sample_session_core "
        "WHERE merged = 0 AND type_id IN (22101,22102,22103,22104,22105) "
        "ORDER BY start_time ASC;"
    )
    core_rows = con.execute(core_sql).fetchall()

    # Group contiguous segments into sessions (> 30 min gap or nap<->night switch starts a new session)
    sessions_raw: list[list[tuple[int, int, str]]] = []
    cur: list[tuple[int, int, str]] = []
    prev_end = 0
    prev_is_nap: bool | None = None

    for r in core_rows:
        st = int(r["start_time"])
        et = int(r["end_time"])
        if et <= st:
            continue
        stage = SLEEP_STAGE_MAP[int(r["type_id"])]
        is_nap = stage == "nap"
        if cur and (st - prev_end > 30 * 60 * 1000 or is_nap != prev_is_nap):
            sessions_raw.append(cur)
            cur = []
        cur.append((st, et, stage))
        prev_end = max(prev_end, et)
        prev_is_nap = is_nap
    if cur:
        sessions_raw.append(cur)

    sessions_out: list[dict[str, Any]] = []
    for segs in sessions_raw:
        s_ms = segs[0][0]
        e_ms = max(x[1] for x in segs)
        if window_start_ms is not None and e_ms < window_start_ms:
            continue

        is_nap = segs[0][2] == "nap"
        totals = defaultdict(float)
        stages_list = []
        for st, et, stage in segs:
            mins = round((et - st) / 60000.0, 2)
            totals[stage] += mins
            stages_list.append({"stage": stage, "start_ms": st, "end_ms": et, "min": mins})

        deep_m = round(totals["deep"], 1)
        light_m = round(totals["light"], 1)
        rem_m = round(totals["rem"], 1)
        awake_m = round(totals["awake"], 1)
        nap_m = round(totals["nap"], 1)
        total_m = nap_m if is_nap else round(deep_m + light_m + rem_m, 1)

        # Find overlapping 700013 summary within ±30 min
        matched_md: dict[str, Any] = {}
        best_overlap = -1
        pad = 30 * 60 * 1000
        for ms0, me0, md in meta_rows:
            ov = min(e_ms + pad, me0 + pad) - max(s_ms - pad, ms0 - pad)
            if ov > 0 and ov > best_overlap:
                # Avoid matching a night summary to a nap or vice versa when lengths wildly differ
                best_overlap = ov
                matched_md = md

        # Normalize session boundaries from 700013 bedTime/wakeupTime if available for night sleep
        if matched_md and not is_nap:
            bt = matched_md.get("bedTime")
            wt = matched_md.get("wakeupTime")
            if bt and int(bt) > 0:
                bt_ms = int(bt) * 1000 if int(bt) < 1e11 else int(bt)
                if abs(bt_ms - s_ms) <= 2 * 3600 * 1000:
                    s_ms = min(s_ms, bt_ms)
            if wt and int(wt) > 0:
                wt_ms = int(wt) * 1000 if int(wt) < 1e11 else int(wt)
                if abs(wt_ms - e_ms) <= 2 * 3600 * 1000:
                    e_ms = max(e_ms, wt_ms)

        baselines = {k: matched_md[k] for k in BASELINE_KEYS if k in matched_md}

        sessions_out.append({
            "start_ms": s_ms,
            "end_ms": e_ms,
            "date": ms_to_date(e_ms, tz),
            "start_iso": ms_to_iso(s_ms, tz),
            "end_iso": ms_to_iso(e_ms, tz),
            "session_type": "nap" if is_nap else "night",
            "total_sleep_min": total_m,
            "deep_min": deep_m,
            "light_min": light_m,
            "rem_min": rem_m,
            "awake_min": awake_m,
            "nap_min": nap_m,
            "sleep_score": float(matched_md["sleepScore"]) if "sleepScore" in matched_md else None,
            "sleep_latency_min": float(matched_md["sleepLatency"]) if "sleepLatency" in matched_md else None,
            "avg_hr": float(matched_md["avgHeartrate"]) if "avgHeartrate" in matched_md else None,
            "avg_hrv": float(matched_md["avgHrv"]) if "avgHrv" in matched_md else None,
            "avg_breath_rate": float(matched_md["avgBreathrate"]) if "avgBreathrate" in matched_md else None,
            "snore_freq": float(matched_md["snoreFreq"]) if "snoreFreq" in matched_md else None,
            "deep_part_score": float(matched_md["deepPart"]) if "deepPart" in matched_md else None,
            "baselines_json": json.dumps(baselines, ensure_ascii=False) if baselines else None,
            "stages_json": json.dumps(stages_list, ensure_ascii=False),
            "updated_at_ms": now_ms,
        })

    return sessions_out


def extract_daily_summary(
    con: sqlite3.Connection,
    tz: datetime.timezone,
    now_ms: int,
    min_date_str: str | None,
    daily_workout_stats: dict[str, dict[str, float]],
) -> list[dict[str, Any]]:
    sql = "SELECT date, stat_type, value, modified_time, _id FROM hihealth_stat_day"
    params: list[Any] = []
    if min_date_str is not None:
        sql += " WHERE date >= ?"
        params.append(date_str_to_int(min_date_str))
    sql += " ORDER BY date ASC, modified_time ASC, _id ASC;"

    stats_by_date: dict[str, dict[int, float]] = defaultdict(dict)
    for r in con.execute(sql, params):
        d_str = int_date_to_str(int(r["date"]))
        stats_by_date[d_str][int(r["stat_type"])] = float(r["value"])

    # Supplement daily HR avg/last, HRV avg, and basal metabolism from sample_point_health
    supp_sql = (
        "SELECT type_id, start_time, value FROM sample_point_health "
        "WHERE merged = 0 AND type_id IN (2002, 500044831, 500018055, 500025628)"
    )
    supp_params: list[Any] = []
    if min_date_str is not None:
        dt_0 = datetime.datetime.strptime(min_date_str, "%Y-%m-%d").replace(tzinfo=tz)
        supp_sql += " AND start_time >= ?"
        supp_params.append(int(dt_0.timestamp() * 1000))
    supp_sql += " ORDER BY start_time ASC;"

    hr_by_date: dict[str, list[float]] = defaultdict(list)
    hrv_by_date: dict[str, list[float]] = defaultdict(list)
    basal_by_date: dict[str, float] = {}

    for r in con.execute(supp_sql, supp_params):
        tid = int(r["type_id"])
        ts_ms = int(r["start_time"])
        val = _clean_float(r["value"])
        if val is None:
            continue
        d_str = ms_to_date(ts_ms, tz)
        if tid == 2002:
            hr_by_date[d_str].append(val)
        elif tid == 500044831:
            hrv_by_date[d_str].append(val)
        elif tid == 500018055:
            basal_by_date[d_str] = round(val / 1000.0, 1)
        elif tid == 500025628 and d_str not in basal_by_date:
            basal_by_date[d_str] = round(val / 1000.0, 1)

    all_dates = sorted(
        set(stats_by_date.keys())
        | set(hr_by_date.keys())
        | set(basal_by_date.keys())
        | {d for d in daily_workout_stats if min_date_str is None or d >= min_date_str}
    )

    rows_out: list[dict[str, Any]] = []
    for d_str in all_dates:
        st = stats_by_date.get(d_str, {})
        row: dict[str, Any] = {"date": d_str, "updated_at_ms": now_ms}

        def set_int(col: str, *codes: int) -> None:
            for c in codes:
                if c in st:
                    row[col] = int(round(st[c]))
                    return

        def set_float(col: str, *codes: int, scale: float = 1.0, ndigits: int = 2) -> None:
            for c in codes:
                if c in st:
                    row[col] = round(st[c] * scale, ndigits)
                    return

        def set_iso(col: str, code: int) -> None:
            if code in st and st[code] > 1e11:
                row[col] = ms_to_iso(int(round(st[code])), tz)

        set_int("steps", 40002)
        set_float("calories_kcal", 40003, scale=0.001, ndigits=2)
        set_float("distance_m", 40004, scale=1.0, ndigits=1)
        set_int("active_duration_s", 40006)
        set_int("active_hours", 300002748, 200005921)
        set_int("moderate_high_min", 47101, 300002182)
        set_int("step_goal", 300002058)
        set_float("calorie_goal_kcal", 300002125, scale=0.001, ndigits=1)

        if d_str in basal_by_date:
            row["basal_metabolism_kcal"] = basal_by_date[d_str]

        set_float("hr_rest", 46020, ndigits=1)
        set_float("hr_min", 46017, ndigits=1)
        set_float("hr_max", 46016, ndigits=1)
        if d_str in hr_by_date:
            vals = hr_by_date[d_str]
            row["hr_avg"] = round(sum(vals) / len(vals), 1)
            row["hr_last"] = round(vals[-1], 1)

        set_float("hrv_min", 500044018, ndigits=1)
        if d_str in hrv_by_date:
            vals = hrv_by_date[d_str]
            row["hrv_avg"] = round(sum(vals) / len(vals), 1)
        set_float("hrv_max", 500044760, ndigits=1)
        set_float("hrv_last", 500044710, ndigits=1)

        set_float("spo2_min", 47202, ndigits=1)
        set_float("spo2_avg", 47203, ndigits=2)
        set_float("spo2_max", 47201, ndigits=1)
        set_float("spo2_last", 47204, ndigits=1)

        set_float("stress_min", 44304, ndigits=1)
        set_float("stress_max", 44305, ndigits=1)
        set_float("stress_avg", 44306, ndigits=1)
        set_float("stress_last", 44307, ndigits=1)
        set_int("stress_count", 44308)

        set_int("emotion_total_count", 500031670)
        set_int("emotion_peace_count", 500031335)
        set_int("emotion_pleasant_count", 500031801)
        set_int("emotion_unpleasant_count", 500031872)

        set_float("sleep_score", 44203, ndigits=1)
        set_float("sleep_total_min", 44105, ndigits=1)
        set_float("sleep_deep_min", 44102, ndigits=1)
        set_float("sleep_light_min", 44103, ndigits=1)
        set_float("sleep_rem_min", 44101, ndigits=1)
        set_float("sleep_awake_min", 44104, ndigits=1)
        set_float("sleep_nap_min", 44107, ndigits=1)
        set_float("sleep_efficiency", 44207, ndigits=1)
        set_float("sleep_latency_min", 44204, ndigits=1)
        set_iso("sleep_fall_asleep_iso", 44201)
        set_iso("sleep_wakeup_iso", 44202)
        set_iso("sleep_bed_iso", 44205)
        set_iso("sleep_rising_iso", 44216)
        set_float("sleep_avg_hr", 44219, ndigits=1)
        set_float("sleep_avg_hrv", 44231, ndigits=1)
        set_float("sleep_avg_spo2", 44223, ndigits=1)
        set_float("sleep_avg_breath_rate", 44227, ndigits=1)
        set_float("sleep_snore_freq", 44208, ndigits=1)

        wo_st = daily_workout_stats.get(d_str)
        if wo_st:
            if "vo2max" in wo_st:
                row["vo2max"] = round(wo_st["vo2max"], 1)
            if "training_load" in wo_st:
                row["training_load"] = round(wo_st["training_load"], 1)
            if "running_index" in wo_st:
                row["running_index"] = round(wo_st["running_index"], 1)

        if len(row) > 2:
            rows_out.append(row)

    return rows_out




def extract_ecg(con: sqlite3.Connection, tz: datetime.timezone, now_ms: int):
    """Read full Huawei ECG sequences. simple_data holds only a thumbnail."""
    from ecg import MAX_SAMPLES, encode_waveform
    import io
    import json

    rows = []
    for start, end, raw, metadata in con.execute("""
        SELECT start_time, end_time, data, meta_data
        FROM sample_sequence
        WHERE type_id = 700009 AND merged = 0 AND start_time > 0
        ORDER BY modified_time, start_time
    """):
        try:
            meta = json.loads(metadata or "{}")
        except (ValueError, TypeError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        signal = None
        duration = (end - start) / 1000 if end and end > start else None
        try:
            encoded = raw.encode("latin-1") if isinstance(raw, str) else raw
            with gzip.GzipFile(fileobj=io.BytesIO(encoded or b"")) as stream:
                decoded = stream.read(3_000_001)
            if len(decoded) > 3_000_000:
                raise ValueError("ECG payload too large")
            samples = json.loads(decoded)
            if (not isinstance(samples, list) or not 1 <= len(samples) <= MAX_SAMPLES
                    or len(samples) * 4 != meta.get("ecgDataLength")
                    or duration is None or abs(len(samples) / 500 - duration) > 1):
                raise ValueError("Unrecognized Huawei ECG format")
            signal = encode_waveform([sample / 1_000_000 for sample in samples])
            duration = len(samples) / 500
        except (OSError, EOFError, ValueError, TypeError, OverflowError):
            pass
        code = meta.get("ecgArrhyType")
        device = meta.get("dataSources")
        rows.append({
            "start_ms": start, "end_ms": end or start, "date": ms_to_date(start, tz),
            "start_iso": ms_to_iso(start, tz), "classification": "华为心电图记录",
            "classification_code": code if type(code) is int else None,
            "avg_hr": _clean_float(meta.get("averageHeartRate"), 1, 300),
            "sample_rate_hz": 500 if signal else None, "duration_s": duration,
            "device_name": device if isinstance(device, str) else None,
            "waveform_gz": signal, "updated_at_ms": now_ms,
        })
    return rows
