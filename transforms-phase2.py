# transforms-phase2.py
# Phase 2: legacy public.result_history -> SaaS public.alumnusresult
#
# Adds alumnusid via matric_no mapping:
#   legacy result_history.alumni -> legacy alumni.id -> matric_no -> digitized_alumni.pk
# Also maps level/grade/session/semester/course and cleans fields.

import re
from decimal import Decimal, InvalidOperation
from sqlalchemy import text

_cache = None
_map_cache = {
    "legacy_id_to_matric": None,   # { legacy alumni.id -> matric_no }
    "matric_to_saas_pk": None      # { matric_no -> digitized_alumni.pk }
}

def _norm(s: str) -> str:
    if s is None:
        return ""
    s = str(s).strip()
    s = re.sub(r"^[\"']+|[\"']+$", "", s)
    s = s.replace("_", " ")
    s = re.sub(r"^\s+", "", s)
    s = re.sub(r"\s+", " ", s)
    return s.lower()

def _norm_code(s: str) -> str:
    if s is None:
        return ""
    s = str(s).strip().lower().replace("_", " ")
    return re.sub(r"\s+", " ", s)

def _load_dimensions(dst_conn, tenant_id: int):
    global _cache
    if _cache is not None:
        return
    _cache = {
        "session": {},
        "semester": {},
        "course_by_code": {},
        "course_by_name": {},
    }
    # sessions
    for sid, sname in dst_conn.execute(
        text("SELECT pk, sessionname FROM public.session WHERE institutionid=:i"),
        {"i": tenant_id},
    ):
        _cache["session"][_norm(sname)] = int(sid)

    # semesters (with aliases)
    for semid, sname in dst_conn.execute(
        text("SELECT pk, name FROM public.semester WHERE institutionid=:i"),
        {"i": tenant_id},
    ):
        n = _norm(sname)
        _cache["semester"][n] = int(semid)
        if "first" in n or "1st" in n:
            _cache["semester"]["first semester"] = int(semid)
            _cache["semester"]["1st semester"] = int(semid)
        if "second" in n or "2nd" in n:
            _cache["semester"]["second semester"] = int(semid)
            _cache["semester"]["2nd semester"] = int(semid)

    # courses (use pk, not id)
    for pk, code, name, unit_txt in dst_conn.execute(
        text("SELECT pk, code, name, unit::text FROM public.course WHERE institutionid=:i"),
        {"i": tenant_id},
    ):
        rec = {"pk": int(pk), "name": name or "", "unit": (unit_txt or "").strip()}
        if code:
            _cache["course_by_code"][_norm_code(code)] = rec
        if name:
            _cache["course_by_name"][_norm(name)] = rec

def _load_legacy_map(src_conn):
    if _map_cache["legacy_id_to_matric"] is not None:
        return
    mapping = {}
    for lid, m in src_conn.execute(text("""
        SELECT id, matric_no
        FROM public.alumni
        WHERE matric_no IS NOT NULL AND btrim(matric_no) <> ''
    """)):
        mapping[int(lid)] = (m or "").strip()
    _map_cache["legacy_id_to_matric"] = mapping

def _load_saas_map(dst_conn, tenant_id: int):
    if _map_cache["matric_to_saas_pk"] is not None:
        return
    mapping = {}
    for pk, m in dst_conn.execute(text("""
        SELECT pk, matricnumber
        FROM public.digitized_alumni
        WHERE institutionid=:i
    """), {"i": tenant_id}):
        mapping[(m or "").strip()] = int(pk)
    _map_cache["matric_to_saas_pk"] = mapping

def _map_level(level_value):
    if not level_value:
        return 100
    s = str(level_value).strip().upper()
    m = re.search(r"LEVEL\s+(\d+)", s)
    if m:
        return int(m.group(1)) * 100
    m2 = re.search(r"(\d{3})", s)
    if m2:
        try:
            val = int(m2.group(1))
            return val if val % 100 == 0 else 100
        except ValueError:
            pass
    return 100

def _map_grade(grade_value):
    g = (str(grade_value).strip().upper() if grade_value is not None else "")
    mapping = {
        "EX":"A","EXCELLENT":"A","VG":"A","VERY GOOD":"A",
        "G":"B","GOOD":"B","S":"C","SATISFACTORY":"C",
        "P":"D","PASS":"D","F":"F","FAIL":"F","E":"E",
        "D":"D","C":"C","B":"B","A":"A","-":"F","":"F"
    }
    return mapping.get(g, "F")

def _to_decimal_or_none(val):
    if val is None:
        return None
    s = str(val).strip()
    if s == "":
        return None
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None

def _lookup_session_id(session_text):
    return _cache["session"].get(_norm(session_text)) if session_text else None

def _lookup_semester_id(semester_text):
    return _cache["semester"].get(_norm(semester_text)) if semester_text else None

def _lookup_course(row):
    code = row.get("course_code")
    name = row.get("coursename")
    unit_in = row.get("courseunit")

    if code:
        rec = _cache["course_by_code"].get(_norm_code(code))
        if rec:
            final_name = name.strip() if (name and str(name).strip()) else rec["name"]
            final_unit = (str(unit_in).strip() if unit_in not in (None, "") else rec["unit"])
            return rec["pk"], final_name, final_unit

    if name:
        rec = _cache["course_by_name"].get(_norm(name))
        if rec:
            final_name = rec["name"]
            final_unit = (str(unit_in).strip() if unit_in not in (None, "") else rec["unit"])
            return rec["pk"], final_name, final_unit

    final_name = (str(name).strip() if name else (code or "Unknown Course"))
    final_unit = (str(unit_in).strip() if unit_in not in (None, "") else "0")
    return None, final_name, final_unit

def transform_result_history_phase2(row, ctx):
    tenant_id = ctx.get("tenant_id") or ctx.get("institution_id") or 82
    dst_conn = ctx.get("dst_conn")
    src_conn = ctx.get("src_conn")

    if not dst_conn or not src_conn:
        raise RuntimeError("Phase2: both dst_conn and src_conn are required (for alumnusid mapping & dimensions).")

    # Load caches
    _load_dimensions(dst_conn, int(tenant_id))
    _load_legacy_map(src_conn)
    _load_saas_map(dst_conn, int(tenant_id))

    # === alumnusid via matric_no mapping ===
    legacy_alumni_id = row.get("alumni")
    if legacy_alumni_id is None:
        raise ValueError("Phase2: legacy 'alumni' (FK to src.alumni.id) is required to compute alumnusid")

    matric = _map_cache["legacy_id_to_matric"].get(int(legacy_alumni_id), "")
    saas_pk = _map_cache["matric_to_saas_pk"].get(matric)

    if not saas_pk:
        # Fail fast so we don’t write bad rows; shows which legacy record failed
        raise ValueError(f"Phase2: Could not resolve alumnusid for legacy alumni {legacy_alumni_id} (matric='{matric}')")

    row["alumnusid"] = int(saas_pk)

    # === level & grade ===
    row["levelofstudy"] = _map_level(row.get("level_of_study"))
    row["overridelevelofstudy"] = row["levelofstudy"]
    row["resultgrade"] = _map_grade(row.get("grade"))

    # === session / semester ===
    sid = _lookup_session_id(row.get("session"))
    if sid:
        row["sessionid"] = sid
    semid = _lookup_semester_id(row.get("semester_type"))
    if semid:
        row["semesterid"] = semid
        row["overridesemesterid"] = semid

    # === course mapping ===
    if not row.get("coursename"):
        row["coursename"] = row.get("course") or row.get("course_code") or "Unknown Course"

    cu = row.get("course_unit")
    row["courseunit"] = (str(cu).strip() if cu is not None else "")
    courseid, final_name, final_unit = _lookup_course({
        "course_code": row.get("course_code"),
        "coursename": row.get("coursename"),
        "courseunit": row.get("courseunit"),
    })
    row["coursename"] = final_name
    row["courseunit"] = final_unit
    row["courseid"] = courseid  # may be None if not found

    # === weighted grade point ===
    row["weightedgradepoint"] = _to_decimal_or_none(row.get("point"))

    # === defaults & flags ===
    row["gradesystem"] = row.get("gradesystem") or "4 points"
    row["issupplementary"] = bool(row.get("supplementary")) if row.get("supplementary") is not None else False
    row["actor"] = row.get("actor") or "migration"
    row["is_deleted"] = row.get("is_deleted") or 0
    row["institutionid"] = int(tenant_id)
    row["studentcategoryid"] = row.get("studentcategoryid") or 108
    row["isextrasemester"] = bool(row.get("isextrasemester")) if row.get("isextrasemester") is not None else False

    # === cleanup legacy fields so PK auto-generates ===
    for k in [
        "id", "alumni", "course", "course_code", "course_unit",
        "point", "grade", "session", "semester_type", "level_of_study",
        "new_course_code", "course_code2", "course_number",
        "semester_mode", "student_type", "specialization",
    ]:
        if k in row:
            del row[k]

    return row
