"""Dashboard queries, scale-derived metrics and presentation values for weigh-ins."""

from __future__ import annotations

from contextlib import closing
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path

from db import open_health_db

BODY_TYPES = {
    1: "隐形肥胖型", 2: "运动不足型", 3: "偏瘦型", 4: "偏瘦肌肉型", 5: "标准型",
    6: "标准肌肉型", 7: "微胖型", 8: "偏胖型", 9: "肥胖肌肉型",
}
BODY_SHAPES = {1: "苹果型", 2: "匀称型", 3: "梨型"}
SEGMENT_LABELS = {
    "right_arm": "右上肢", "left_arm": "左上肢", "trunk": "躯干",
    "right_leg": "右下肢", "left_leg": "左下肢",
}
# Segment total-mass estimates use a classic Dempster-style anthropometric model.
# These are not Huawei's proprietary segment masses: they are a transparent
# project convention for converting segment fat/muscle kg into segment rates.
# Head/neck mass is intentionally outside the five regions shown by the scale.
_SEGMENT_BODY_MASS_FRACTIONS = {
    "right_arm": .05, "left_arm": .05, "trunk": .497,
    "right_leg": .161, "left_leg": .161,
}
# Huawei H5 adult (18+) segment fat-rate thresholds, percent. H5 gender index:
# female=0, male=1; panel gender: female=0, male=1.
_HUAWEI_FAT_RATE_BANDS = {
    "arm": ((21.6, 34.9), (11.7, 18.7)),
    "leg": ((28.4, 37.3), (15.0, 22.6)),
    "trunk": ((17.5, 30.0), (14.0, 27.0)),
}
# Research reference for trunk/appendicular fat-mass ratio (Xiao et al., 2016,
# Table 7) is not applied as a device-level grade: the panel's segment values
# come from BIA, while the study used DXA on a specific scanner. Until agreement
# is validated, report the raw ratio only and do not infer a percentile or tone.
# Huawei Health H5 segmental skeletal-muscle reference coefficients.
# H5 gender index: female=0, male=1. Adult body-weight reference always uses
# the last BODY_WEIGHTS column (index 11); limb/trunk coefficients use age bands.
_HUAWEI_BODY_WEIGHTS = (
    (15.7, 16.1, 16.7, 17.3, 18.05, 18.7, 19.4, 20.0, 20.25, 20.6, 20.7, 21.0),
    (16.45, 17.05, 17.65, 18.25, 18.9, 19.35, 19.75, 20.2, 20.55, 20.9, 21.3, 22.0),
)
_HUAWEI_UPPER_MUSCLE = (
    (.03906, .03744, .03519, .034291, .0442, .0424, .0411),
    (.0396, .03726, .03951, .04059, .049, .0478, .0466),
)
_HUAWEI_LOWER_MUSCLE = (
    (.12152, .11648, .10948, .10668, .12155, .1166, .11303),
    (.1232, .11592, .12292, .12628, .13475, .13145, .12815),
)
_HUAWEI_TRUNK_MUSCLE = ((.11041, .10588, .10285), (.12251, .11949, .11646))
_HUAWEI_TRUNK_COEFFICIENT = (
    ((.83, 1.03), (.99, 1.21), (1.23, 1.46)),
    ((.86, 1.05), (.96, 1.16), (1.0, 1.53)),
)
SUMMARY_FIELDS = "start_ms, date, ts_iso, weight_kg, body_fat_pct, skeletal_muscle_kg"
NORMAL = ("标准", "normal")
LOW = ("偏低", "low")
HIGH = ("偏高", "high")
OK = ("正常", "normal")
UNCLASSIFIED = (None, None)


def _has_table(con):
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='body_composition'"
    ).fetchone() is not None


def _difference(current, previous):
    return round(current - previous, 6) if current is not None and previous is not None else None


def get_body_composition_summary(db_path):
    if not Path(db_path).is_file():
        return None
    with closing(open_health_db(db_path, readonly=True)) as con:
        if not _has_table(con):
            return None
        rows = con.execute(f"""
            SELECT {SUMMARY_FIELDS}, bmi, body_score FROM body_composition ORDER BY start_ms DESC LIMIT 14
        """).fetchall()
        if not rows:
            return None
        total = con.execute("SELECT COUNT(*) FROM body_composition").fetchone()[0]
    return {
        **dict(rows[0]),
        "weight_delta_kg": _difference(rows[0]["weight_kg"], rows[1]["weight_kg"]) if len(rows) > 1 else None,
        "series": [row["weight_kg"] for row in reversed(rows)],
        "total_count": total,
    }


def _derive(row):
    record = dict(row)
    weight = record["weight_kg"]
    fat_pct = record["body_fat_pct"]
    fat = weight * fat_pct / 100 if fat_pct is not None else None
    record["fat_mass_kg"] = fat
    record["ffm_kg"] = weight - fat if fat is not None else None
    water = record["water_mass_kg"]
    water_pct = record["water_pct"]
    if water is None and water_pct is not None:
        water = record["water_mass_kg"] = weight * water_pct / 100
    if water_pct is None and water is not None:
        record["water_pct"] = water * 100 / weight
    bone = record["bone_salt_kg"]
    protein = record["protein_mass_kg"]
    if fat is not None and water is not None and bone is not None:
        protein = max(0, weight - water - fat - bone)
    if protein is None and record["protein_pct"] is not None:
        protein = weight * record["protein_pct"] / 100
    record["protein_mass_kg"] = protein
    if record["protein_pct"] is None and protein is not None:
        record["protein_pct"] = protein * 100 / weight
    return record


def _band(value, low, high, *, normal=NORMAL, above=HIGH):
    if value is None:
        return UNCLASSIFIED
    if value < low:
        return LOW
    return above if value > high else normal


def _metric(key, label, value, unit="", digits=1, status=UNCLASSIFIED, **extra):
    return {
        "key": key, "label": label, "value": value, "unit": unit, "digits": digits,
        "status_label": status[0], "status_tone": status[1], **extra,
    }


def _metrics(record, ffm_delta):
    r = record
    male = r["gender"] == 1 if r["gender"] in (0, 1, 2) else None
    height, age, weight = r["height_cm"], r["age"], r["weight_kg"]
    bmi, fat, muscle = r["bmi"], r["body_fat_pct"], r["skeletal_muscle_kg"]
    visceral, smi, whr = r["visceral_fat"], r["smi"], r["whr"]
    water, bone, protein, ffm = r["water_pct"], r["bone_salt_kg"], r["protein_pct"], r["ffm_kg"]

    bmi_status = UNCLASSIFIED
    if bmi is not None:
        if bmi < 18.5:
            bmi_status = ("偏瘦", "low")
        elif bmi < 24:
            bmi_status = NORMAL
        else:
            bmi_status = ("超重" if bmi < 28 else "肥胖", "high")

    visceral_status = UNCLASSIFIED
    if visceral is not None:
        if visceral >= 10:
            visceral_status = ("过高" if visceral >= 15 else "偏高", "high")
        else:
            visceral_status = NORMAL if visceral < 8 else ("标准（临界）", "warn")

    fat_status = muscle_status = smi_status = whr_status = UNCLASSIFIED
    bmr_status = water_status = bone_status = ffm_status = UNCLASSIFIED
    if male is not None:
        fat_low, fat_warn, fat_high = (10, 20, 25) if male else (20, 30, 35)
        if fat is not None:
            if fat >= fat_high:
                fat_status = ("过高", "high")
            elif fat >= fat_warn:
                fat_status = ("偏高", "warn")
            else:
                fat_status = LOW if fat < fat_low else NORMAL
        muscle_status = _band(muscle * 100 / weight if muscle is not None else None,
                              *((40, 48) if male else (32, 40)))
        smi_status = _band(smi, *((7, 9.5) if male else (5.7, 7.8)))
        if whr is not None:
            whr_status = OK if whr < (0.90 if male else 0.85) else HIGH
        water_status = _band(water, *((55, 65) if male else (45, 60)))
        bone_status = _band(bone, *((2.5, 3.2) if male else (1.8, 2.5)), above=("较多", "high"))
        if height is not None:
            # Keep a constant fat-free mass index across heights.
            low, high, reference_cm = (54, 68, 176) if male else (36, 50, 164)
            height_factor = (height / reference_cm) ** 2
            ffm_status = _band(ffm, low * height_factor, high * height_factor)
            if age is not None:
                bmr_reference = 10 * weight + 6.25 * height - 5 * age + (5 if male else -161)
                if bmr_reference > 0:
                    bmr_status = _band(r["bmr_kcal"], bmr_reference * .88, bmr_reference * 1.12)

    return [
        _metric("bmi", "BMI", bmi, status=bmi_status),
        _metric("body_fat_pct", "脂肪率", fat, "%", status=fat_status),
        _metric("skeletal_muscle_kg", "骨骼肌量", muscle, "kg", status=muscle_status),
        _metric("visceral_fat", "内脏脂肪等级", visceral, "级", status=visceral_status),
        _metric("smi", "四肢骨骼肌指数", smi, "kg/m²", status=smi_status),
        _metric("whr", "推测腰臀比", whr, digits=2, status=whr_status,
                display_value=float(_decimal(whr, ".01", ROUND_DOWN)) if whr is not None else None),
        _metric("body_type", "身体类型", BODY_TYPES.get(r["body_type"])),
        _metric("body_shape", "身体形态", BODY_SHAPES.get(r["body_shape"])),
        _metric("bmr_kcal", "基础代谢率", r["bmr_kcal"], "千卡/日", 0, bmr_status),
        _metric("water_pct", "水分率", water, "%", status=water_status),
        _metric("bone_salt_kg", "骨盐量", bone, "kg", 2, bone_status),
        _metric("protein_pct", "蛋白质", protein, "%", status=_band(protein, 18, 20)),
        _metric("ffm_kg", "去脂体重", ffm, "kg", status=ffm_status, delta_kg=ffm_delta),
        _metric("body_age", "身体年龄", r["body_age"], "岁", 0),
        _metric("heart_rate", "心率", r["heart_rate"], "次/分", 0, _band(r["heart_rate"], 60, 100, normal=OK)),
    ]


def _advice(metrics):
    readings = {metric["key"]: metric for metric in metrics}
    fat_tone = readings["body_fat_pct"]["status_tone"]
    visceral_tone = readings["visceral_fat"]["status_tone"]
    bmi_label = readings["bmi"]["status_label"]
    findings = []
    if fat_tone:
        findings.append(f"脂肪率{readings['body_fat_pct']['status_label']}")
    if visceral_tone in ("warn", "high"):
        findings.append("内脏脂肪处在标准上限附近" if visceral_tone == "warn" else "内脏脂肪偏高")
    if bmi_label:
        findings.append(f"BMI {bmi_label}")
    if not findings:
        return "本次可用于记录体重变化。积累更多身体成分测量后，即可查看指标变化。"
    summary = "，".join(findings) + "。"
    if fat_tone in ("warn", "high") or visceral_tone in ("warn", "high") or bmi_label in ("超重", "肥胖"):
        return summary + "建议饮食清淡，增加富含膳食纤维的食物，结合规律运动和力量训练，并持续观察变化。"
    if fat_tone == "low" or bmi_label == "偏瘦":
        return summary + "建议规律饮食，保持均衡摄入，结合自身情况安排运动。"
    return summary + "建议保持均衡饮食和规律运动，在相近条件下测量以观察趋势。"


def _decimal(value, quantum, rounding=ROUND_HALF_UP):
    return Decimal(str(value)).quantize(Decimal(quantum), rounding=rounding)


def _composition(record):
    weight = record["weight_kg"]
    fields = [
        ("water", "水分", "water_mass_kg"), ("protein", "蛋白质", "protein_mass_kg"),
        ("fat", "脂肪量", "fat_mass_kg"), ("bone", "骨盐量", "bone_salt_kg"),
    ]
    parts = []
    for key, label, field in fields:
        kg = record[field]
        jin = None
        if kg is not None:
            # The screenshot's water and fat use centikilogram precision before conversion.
            jin = _decimal(kg, ".01") * 2 if key in ("water", "fat") else _decimal(2 * kg, ".01")
        parts.append({
            "key": key, "label": label, "mass_kg": kg,
            "percent": kg * 100 / weight if kg is not None else None, "display_jin": jin,
        })
    if all(part["display_jin"] is not None for part in parts):
        balance = _decimal(weight * 2, ".01") - sum(parts[i]["display_jin"] for i in (0, 2, 3))
        parts[1]["display_jin"] = max(Decimal(0), balance)
    for part in parts:
        if part["display_jin"] is not None:
            part["display_jin"] = float(part["display_jin"])
    return parts


def _huawei_muscle_limits(record, area):
    """Return Huawei H5 lower/upper mass limits (kg) for a muscle segment."""
    gender, age, height = record.get("gender"), record.get("age"), record.get("height_cm")
    if gender not in (0, 1, 2) or age is None or height is None or age < 18:
        return None
    gender_idx = 1 if gender == 1 else 0  # Huawei gender index: female=0, male=1
    age_idx = 4 if age <= 39 else 5 if age <= 59 else 6
    # H5 getFullAgeIndexByWeight() maps all adults to the last BODY_WEIGHTS column.
    body_weight = round((height / 100) ** 2 * _HUAWEI_BODY_WEIGHTS[gender_idx][11], 1)
    if area.endswith("_arm"):
        base = body_weight * _HUAWEI_UPPER_MUSCLE[gender_idx][age_idx] - .18
        base = (round(base * .85 + 1e-9, 1), round(base * 1.15 + 1e-9, 1))
    elif area.endswith("_leg"):
        base = body_weight * _HUAWEI_LOWER_MUSCLE[gender_idx][age_idx] - .495
        base = (round(base * .85 + 1e-9, 1), round(base * 1.15 + 1e-9, 1))
    else:
        trunk_age_idx = 0 if age <= 39 else 1 if age <= 49 else 2
        base = body_weight * _HUAWEI_TRUNK_MUSCLE[gender_idx][trunk_age_idx] - .4583
        coeff = _HUAWEI_TRUNK_COEFFICIENT[gender_idx][trunk_age_idx]
        base = round(base * coeff[0] + 1e-9, 1), round(base * coeff[1] + 1e-9, 1)
    return base


def _body_fat_distribution(record):
    required = ("fat_trunk_kg", "fat_left_arm_kg", "fat_right_arm_kg", "fat_left_leg_kg", "fat_right_leg_kg")
    values = [record.get(key) for key in required]
    if any(value is None for value in values):
        return {
            "available": False,
            "metric": "trunk_appendicular_fat_mass_ratio",
            "value": None,
            "trunk_fat_kg": None,
            "appendicular_fat_kg": None,
            "reference": "Chinese adult DXA (Xiao et al., 2016), Table 7",
            "note": "需要完整五段脂肪质量；当前只展示区域比值，不映射为分位或等级。",
        }
    trunk, left_arm, right_arm, left_leg, right_leg = values
    appendicular = left_arm + right_arm + left_leg + right_leg
    ratio = trunk / appendicular if trunk >= 0 and appendicular > 0 else None
    return {
        "available": ratio is not None,
        "metric": "trunk_appendicular_fat_mass_ratio",
        "value": ratio,
        "trunk_fat_kg": trunk,
        "appendicular_fat_kg": appendicular,
        "reference": "Chinese adult DXA (Xiao et al., 2016), Table 7",
        "note": "躯干脂肪量÷双臂与双腿脂肪量之和。DXA研究人群参考不能直接视为BIA华为设备的等级阈值；跨设备一致性未验证，因此不显示百分位或高低分类。",
    }


def _segments(record):
    categories = {"fat": [], "muscle": []}
    if record["scale_electrode_type"] != 2:
        return {"has_segmental": False, **categories}
    weight = record.get("weight_kg")
    gender, age = record.get("gender"), record.get("age")
    for kind, total_field in (("fat", "fat_mass_kg"), ("muscle", "skeletal_muscle_kg")):
        parts = categories[kind]
        total = record[total_field]
        for area, label in SEGMENT_LABELS.items():
            kg = record[f"{kind}_{area}_kg"]
            share = kg * 100 / total if kg is not None and total else None
            estimated_segment_mass = (weight * _SEGMENT_BODY_MASS_FRACTIONS[area]
                                      if weight is not None and weight > 0 else None)
            segment_rate = (kg * 100 / estimated_segment_mass
                            if kg is not None and estimated_segment_mass else None)
            low = high = None
            if kind == "muscle":
                limits = _huawei_muscle_limits(record, area)
                if limits is not None and estimated_segment_mass:
                    low_kg, high_kg = limits
                    low, high = (bound * 100 / estimated_segment_mass for bound in limits)
                    # Huawei H5 grades the one-decimal segment mass against its
                    # one-decimal kg limits; estimated segment rate is display-only.
                    status = _band(round(kg, 1) if kg is not None else None, low_kg, high_kg)
                else:
                    status = UNCLASSIFIED
            else:
                band = _HUAWEI_FAT_RATE_BANDS[area.rsplit("_", 1)[-1]]
                if gender in (0, 1) and age is not None and age >= 18 and estimated_segment_mass:
                    low, high = band[0 if gender == 0 else 1]
                    status = _band(segment_rate, low, high)
                else:
                    status = UNCLASSIFIED
            parts.append({
                "key": area, "label": label, "mass_kg": kg, "percent": share,
                "segment_rate_pct": segment_rate,
                "estimated_segment_mass_kg": estimated_segment_mass,
                "reference_low_kg": (low * estimated_segment_mass / 100
                                     if kind == "muscle" and low is not None else None),
                "reference_high_kg": (high * estimated_segment_mass / 100
                                      if kind == "muscle" and high is not None else None),
                "reference_low_rate_pct": low, "reference_high_rate_pct": high,
                "status_label": status[0], "status_tone": status[1],
                "display_jin": float(_decimal(kg * 2, ".1")) if kg is not None else None,
            })

    fat_total = record["fat_mass_kg"]
    fat_total_jin = _decimal(fat_total * 2, ".1", ROUND_CEILING) if fat_total is not None else None
    fat_parts = categories["fat"]
    if fat_total_jin is not None and all(part["display_jin"] is not None for part in fat_parts):
        trunk = next(part for part in fat_parts if part["key"] == "trunk")
        # Reconcile small scale/display discrepancies at the trunk while preserving the raw region.
        trunk_balance = fat_total_jin - sum(_decimal(part["display_jin"], ".1")
                                            for part in fat_parts if part is not trunk)
        if trunk_balance >= 0 and abs(trunk_balance - _decimal(trunk["display_jin"], ".1")) <= Decimal(".5"):
            trunk["display_jin"] = float(trunk_balance)
    return {
        "has_segmental": any(part["mass_kg"] is not None for group in categories.values() for part in group),
        "fat_total_display_jin": float(fat_total_jin) if fat_total_jin is not None else None,
        **categories,
    }


# Display reference estimates by adult age band. The 30–39 male baseline comes
# from the design sample. Muscle mass is scaled for the recorded height.
PEER_BASELINES = {
    1: ((22.6, 17.8, 5.7, 31.8, 8.0), (23.2, 18.7, 6.9, 31.5, 7.9),
        (23.6, 20.0, 7.6, 31.1, 7.8), (23.8, 21.3, 8.2, 30.4, 7.6),
        (23.5, 23.0, 8.6, 28.9, 7.3)),
    0: ((21.5, 25.0, 4.2, 22.0, 6.5), (22.0, 26.3, 4.9, 21.8, 6.4),
        (22.7, 27.6, 5.7, 21.4, 6.3), (23.2, 29.2, 6.6, 20.9, 6.2),
        (23.4, 30.6, 7.5, 19.9, 6.0)),
}


def _peer_position(value, thresholds):
    if value is None:
        return None
    for index, (low, high) in enumerate(zip(thresholds, thresholds[1:])):
        if value <= high:
            return max(0, (index + (value - low) / (high - low)) / 3)
    return 1


def _peer_comparison(record):
    gender, age, height = (record[key] for key in ("gender", "age", "height_cm"))
    if gender not in (0, 1, 2) or age is None or age < 18:
        return []
    male = gender == 1
    band = min(4, max(0, age // 10 - 2))
    bmi, fat, visceral, muscle, smi = PEER_BASELINES[int(male)][band]
    height_factor = (height / (176 if male else 164)) ** 2 if height is not None else None
    muscle_bounds = (15, 26, 34, 44) if male else (10, 17, 25, 33)
    fields = [
        ("bmi", "BMI", "", bmi, (10, 18.5, 24, 38)),
        ("body_fat_pct", "脂肪率", "%", fat, (2, 10, 20, 42) if male else (8, 20, 30, 52)),
        ("visceral_fat", "内脏脂肪等级", "级", visceral, (0, 3, 9, 18)),
        ("skeletal_muscle_kg", "骨骼肌量", "kg", muscle * height_factor if height_factor else None,
         tuple(bound * (height_factor or 1) for bound in muscle_bounds)),
        ("smi", "四肢骨骼肌指数", "kg/m²", smi, (4, 7, 9.5, 12) if male else (3, 5.7, 7.8, 10)),
    ]
    return [
        {
            "key": key, "label": label, "unit": unit, "current": record[key], "average": average,
            "thresholds": [round(value, 3) for value in limits],
            "current_position": _peer_position(record[key], limits),
            "average_position": _peer_position(average, limits),
        }
        for key, label, unit, average, limits in fields
    ] if any(record[key] is not None for key, *_ in fields) else []


def _history_page(con, before, limit):
    where = "WHERE start_ms < ?" if before is not None else ""
    params = (before,) if before is not None else ()
    rows = [dict(row) for row in con.execute(
        f"SELECT * FROM body_composition {where} ORDER BY start_ms DESC LIMIT ?",
        (*params, limit + 1),
    )]
    return {
        "history": rows[:limit],
        "history_before": rows[limit - 1]["start_ms"] if len(rows) > limit else None,
    }


def get_body_composition_history(db_path, before, limit=60):
    limit = max(1, min(limit, 120))
    if Path(db_path).is_file():
        with closing(open_health_db(db_path, readonly=True)) as con:
            if _has_table(con):
                return _history_page(con, before, limit)
    return {"history": [], "history_before": None}


def get_body_composition_detail(db_path, start_ms=None, limit=60):
    limit = max(1, min(limit, 120))
    base = {"metric": "body_composition", "title": "身体测量数据"}
    empty = {**base, "empty": True, "history": [], "total_count": 0}
    if not Path(db_path).is_file():
        return empty
    with closing(open_health_db(db_path, readonly=True)) as con:
        if not _has_table(con):
            return empty
        row = con.execute("SELECT * FROM body_composition ORDER BY start_ms DESC LIMIT 1").fetchone() \
            if start_ms is None else con.execute(
                "SELECT * FROM body_composition WHERE start_ms = ?", (start_ms,)
            ).fetchone()
        if row is None:
            if start_ms is not None:
                raise KeyError(start_ms)
            return empty
        selected = row["start_ms"]
        previous = con.execute(
            "SELECT * FROM body_composition WHERE start_ms < ? ORDER BY start_ms DESC LIMIT 1", (selected,)
        ).fetchone()
        newer = con.execute(
            "SELECT start_ms FROM body_composition WHERE start_ms > ? ORDER BY start_ms LIMIT 1", (selected,)
        ).fetchone()
        total = con.execute("SELECT COUNT(*) FROM body_composition").fetchone()[0]
        history_page = _history_page(con, None, limit)
        trend = history_page["history"]
        if selected < trend[-1]["start_ms"]:
            trend = _history_page(con, selected + 1, limit)["history"]

    record = _derive(row)
    prev = _derive(previous) if previous else None
    ffm_delta = _difference(record["ffm_kg"], prev["ffm_kg"]) if prev else None
    metrics = _metrics(record, ffm_delta)
    return {
        **base, **history_page, "empty": False, "record": record,
        "previous": {
            "start_ms": prev["start_ms"], "ts_iso": prev["ts_iso"], "weight_kg": prev["weight_kg"],
            "ffm_kg": prev["ffm_kg"], "weight_delta_kg": _difference(record["weight_kg"], prev["weight_kg"]),
            "ffm_delta_kg": ffm_delta,
        } if prev else None,
        "next_start_ms": newer["start_ms"] if newer else None,
        "advice": _advice(metrics), "metrics": metrics, "composition": _composition(record),
        "segments": _segments(record), "peer_comparison": _peer_comparison(record),
        "body_fat_distribution": _body_fat_distribution(record),
        "trend_history": trend, "total_count": total,
    }


# ---------------------------------------------------------------------------
# Huawei-style body detail projection.
#
# The vanilla v1.1.1 dashboard renders body measurements as a single "身体测量数据"
# page. The Huawei Health look (horizontal metric tabs, four-band gauge + needle,
# segmented history, body type/shape illustrations) consumes a different payload
# shape: cards / series / reference / classification / segments.  Rather than
# re-implement the queries, project the existing detail payload into that shape.
# ---------------------------------------------------------------------------

# Official four-band reference ranges. (label, low, high, tone)
HUAWEI_REFERENCE_BANDS = {
    "bmi": (
        ("偏低", None, 18.4, "low"), ("标准", 18.5, 23.9, "ok"),
        ("超重", 24.0, 27.9, "high"), ("肥胖", 28.0, None, "very"),
    ),
    "body_fat_rate": (
        ("偏低", None, 9.9, "low"), ("标准", 10.0, 20.0, "ok"),
        ("偏高", 20.1, 25.0, "high"), ("过高", 25.1, None, "very"),
    ),
    "skeletal_muscle_mass_kg": (
        ("偏低", None, 26.75, "low"), ("标准", 26.8, 36.3, "ok"),
        ("较多", 36.35, None, "high"),
    ),
    "visceral_fat_level": (
        ("标准(健康)", None, 4.9, "ok"), ("标准(临界)", 5.0, 9.9, "ok"),
        ("偏高", 10.0, 14.9, "high"), ("过高", 15.0, None, "very"),
    ),
    "asmi": (
        ("偏低", None, 7.0, "low"), ("标准", 7.1, 8.6, "ok"),
        ("较高", 8.7, None, "high"),
    ),
    "waist_hip_ratio": (
        ("正常", None, 0.89, "ok"), ("偏高", 0.90, None, "high"),
    ),
    "basal_metabolism_kcal": (
        ("偏低", None, 1653.9, "low"), ("标准", 1654.0, 1858.0, "ok"),
        ("较高", 1858.1, None, "high"),
    ),
    "moisture_rate": (
        ("偏低", None, 47.1, "low"), ("标准", 47.2, 70.0, "ok"),
        ("偏高", 70.1, None, "high"),
    ),
    "bone_salt_kg": (
        ("偏低", None, 2.545, "low"), ("标准", 2.55, 3.05, "ok"),
        ("较多", 3.055, None, "high"),
    ),
    "protein_rate": (
        ("偏低", None, 18.5, "low"), ("标准", 18.6, 24.9, "ok"),
        ("较高", 25.0, None, "high"),
    ),
    "fat_free_mass_kg": (
        ("偏低", None, 49.35, "low"), ("标准", 49.4, 66.5, "ok"),
        ("较多", 66.55, None, "high"),
    ),
    "heart_rate_bpm": (
        ("偏低", None, 54, "low"), ("正常", 55, 85, "ok"),
        ("偏高", 86, 100, "high"), ("过高", 101, None, "very"),
    ),
}

# v1.1.1 metric key -> Huawei projection key
_HUAWEI_KEY_MAP = {
    "bmi": "bmi",
    "body_fat_pct": "body_fat_rate",
    "skeletal_muscle_kg": "skeletal_muscle_mass_kg",
    "visceral_fat": "visceral_fat_level",
    "smi": "asmi",
    "whr": "waist_hip_ratio",
    "bmr_kcal": "basal_metabolism_kcal",
    "water_pct": "moisture_rate",
    "bone_salt_kg": "bone_salt_kg",
    "protein_pct": "protein_rate",
    "ffm_kg": "fat_free_mass_kg",
    "body_age": "body_age",
    "heart_rate": "heart_rate_bpm",
    "body_type": "body_type",
    "body_shape": "body_shape",
    "weight_kg": "weight_kg",
    "height_cm": "height_cm",
}

# Keys that use the raw weight-derived trend history (kg -> same key)
_HUAWEI_TREND_KEYS = {
    "weight_kg": "weight_kg",
    "height_cm": "height_cm",
    "bmi": "bmi",
    "body_fat_pct": "body_fat_rate",
    "body_fat_mass_kg": "body_fat_mass_kg",
    "muscle_mass_kg": "muscle_mass_kg",
    "skeletal_muscle_kg": "skeletal_muscle_mass_kg",
    "visceral_fat": "visceral_fat_level",
    "smi": "asmi",
    "whr": "waist_hip_ratio",
    "bmr_kcal": "basal_metabolism_kcal",
    "water_pct": "moisture_rate",
    "water_mass_kg": "moisture_kg",
    "bone_salt_kg": "bone_salt_kg",
    "protein_pct": "protein_rate",
    "protein_mass_kg": "protein_mass_kg",
    "ffm_kg": "fat_free_mass_kg",
    "body_age": "body_age",
    "heart_rate": "heart_rate_bpm",
    "body_score": "body_score",
}


def _huawei_reference(key, value):
    bands = HUAWEI_REFERENCE_BANDS.get(key)
    if not bands or value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    status = None
    for label, lo, hi, tone in bands:
        if (lo is None or v >= lo) and (hi is None or v <= hi):
            status = {"label": label, "tone": tone}
            break
    return {
        "bands": [
            {"label": label, "lo": lo, "hi": hi, "tone": tone}
            for label, lo, hi, tone in bands
        ],
        "status": status,
    }


def get_body_huawei_detail(db_path, start_ms=None, limit=60):
    """Project the v1.1.1 body detail payload into Huawei-style dashboard shape."""
    detail = get_body_composition_detail(db_path, start_ms, limit)
    if detail.get("empty"):
        return detail

    record = detail["record"]
    metrics = {m["key"]: m for m in detail.get("metrics", [])}

    cards = []
    for src_key, dst_key in _HUAWEI_KEY_MAP.items():
        metric = metrics.get(src_key)
        if not metric:
            continue
        value = metric.get("display_value", metric.get("value"))
        cards.append({
            "key": dst_key, "label": metric["label"], "value": value,
            "unit": metric.get("unit", ""), "digits": metric.get("digits", 1),
            "status_label": metric.get("status_label"), "status_tone": metric.get("status_tone"),
        })

    # Extra derived fields the Huawei page shows that _metrics omits as cards.
    def add_card(key, label, value, unit="", digits=2):
        if value is not None:
            cards.append({"key": key, "label": label, "value": value, "unit": unit, "digits": digits})

    add_card("weight_kg", "体重", record.get("weight_kg"), "kg", 2)
    add_card("height_cm", "身高", record.get("height_cm"), "cm", 1)
    add_card("body_fat_mass_kg", "脂肪量", record.get("fat_mass_kg"), "kg", 2)
    add_card("muscle_mass_kg", "肌肉量", record.get("muscle_mass_kg"), "kg", 2)
    add_card("moisture_kg", "水分量", record.get("water_mass_kg"), "kg", 2)
    add_card("protein_mass_kg", "蛋白质量", record.get("protein_mass_kg"), "kg", 2)
    add_card("body_score", "身体得分", record.get("body_score"), "分", 0)

    # Trend series: newest-first history from v1.1.1 -> oldest-first points with date.
    # Per-metric dialogs need a real history for each card, not just the three
    # series used by the original trend block.  Derive the same fields the
    # selected-weigh-in payload uses, then expose one oldest-first series per key.
    trend = [_derive(row) for row in reversed(detail.get("trend_history", []))]
    series = {}
    for src_key, dst_key in _HUAWEI_TREND_KEYS.items():
        pts = [
            {"date": row.get("date"), "value": row.get(src_key)}
            for row in trend if row.get(src_key) is not None
        ]
        if pts:
            series[dst_key] = pts

    reference = {}
    card_values = {c["key"]: c["value"] for c in cards}
    for key in HUAWEI_REFERENCE_BANDS:
        ref = _huawei_reference(key, card_values.get(key))
        if ref:
            reference[key] = ref

    # The ported Huawei front-end reads cls.body_type.label / cls.body_shape.label.
    # Keep the numeric code too, mirroring the fork backend's classification shape.
    def _cls(raw, table):
        if raw is None:
            return None
        return {"code": raw, "label": table.get(raw, "")}
    classification = {
        "body_type": _cls(record.get("body_type"), BODY_TYPES),
        "body_shape": _cls(record.get("body_shape"), BODY_SHAPES),
    }

    segments = detail.get("segments", {})

    return {
        **{k: v for k, v in detail.items() if k in (
            "metric", "title", "empty", "total_count", "previous", "next_start_ms",
            "history", "history_before",
        )},
        "empty": False,
        "cards": cards,
        "series": series,
        "reference": reference,
        "classification": classification,
        "segments": {
            "has_segmental": segments.get("has_segmental", False),
            "fat": segments.get("fat", []),
            "muscle": segments.get("muscle", []),
        },
        "latest_record": record,
        "body_fat_distribution": detail.get("body_fat_distribution"),
        "record": record,
    }
