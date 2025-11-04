"""
Transform for legacy_result_history -> alumnusresult
Fixed to use legacy_alumni table
"""
import re
from decimal import Decimal, InvalidOperation
from sqlalchemy import text

_cache = None
_map_cache = {
    "legacy_id_to_matric": None,
    "matric_to_saas_pk": None
}

def _norm(s: str) -> str:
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
        text("SELECT pk, sessionname FROM session WHERE institutionid=:i"),
        {"i": tenant_id}
    ):
        _cache["session"][_norm(sname)] = int(sid)

    # semesters
    for semid, sname in dst_conn.execute(
        text("SELECT pk, name FROM semester WHERE institutionid=:i"),
        {"i": tenant_id}
    ):
        n = _norm(sname)
        _cache["semester"][n] = int(semid)
        if "first" in n or "1st" in n:
            _cache["semester"]["first semester"] = int(semid)
        if "second" in n or "2nd" in n:
            _cache["semester"]["second semester"] = int(semid)

    # courses
    for pk, code, name, unit_txt in dst_conn.execute(
        text("SELECT pk, code, name, unit::text FROM course WHERE institutionid=:i"),
        {"i": tenant_id}
    ):
        rec = {"pk": int(pk), "name": name or "", "unit": (unit_txt or "").strip()}
        if code:
            _cache["course_by_code"][_norm(code)] = rec
        if name:
            _cache["course_by_name"][_norm(name)] = rec

def _load_legacy_map(dst_conn):
    """Load from legacy_alumni (not alumni) since we're in same DB"""
    if _map_cache["legacy_id_to_matric"] is not None:
        return
    mapping = {}
    for lid, m in dst_conn.execute(text("""
        SELECT id, matric_no
        FROM legacy_alumni
        WHERE matric_no IS NOT NULL AND btrim(matric_no) <> ''
    """)):
        mapping[int(lid)] = (m or "").strip()
    _map_cache["legacy_id_to_matric"] = mapping
    print(f"[CACHE] Loaded {len(mapping)} legacy alumni mappings")

def _load_saas_map(dst_conn, tenant_id: int):
    if _map_cache["matric_to_saas_pk"] is not None:
        return
    mapping = {}
    for pk, m in dst_conn.execute(text("""
        SELECT pk, matricnumber
        FROM digitized_alumni
        WHERE institutionid=:i
    """), {"i": tenant_id}):
        mapping[(m or "").strip()] = int(pk)
    _map_cache["matric_to_saas_pk"] = mapping
    print(f"[CACHE] Loaded {len(mapping)} digitized alumni mappings")

def _map_level(level_value):
    if not level_value:
        return 100
    s = str(level_value).strip().upper()
    m = re.search(r"(\d{3})", s)
    if m:
        return int(m.group(1))
    return 100

def _map_grade(grade_value):
    g = (str(grade_value).strip().upper() if grade_value else "")
    mapping = {
        "EX":"A","EXCELLENT":"A","VG":"A","VERY GOOD":"A",
        "G":"B","GOOD":"B","S":"C","SATISFACTORY":"C",
        "P":"D","PASS":"D","F":"F","FAIL":"F","E":"E",
        "D":"D","C":"C","B":"B","A":"A"
    }
    return mapping.get(g, "F")

def _lookup_course(row, dst_conn, tenant_id):
    if _cache is None:
        _load_dimensions(dst_conn, tenant_id)
    
    code = row.get("course_code")
    name = row.get("coursename")
    unit_in = row.get("courseunit")

    if code:
        rec = _cache["course_by_code"].get(_norm(code))
        if rec:
            return rec["pk"], rec["name"], rec["unit"]

    if name:
        rec = _cache["course_by_name"].get(_norm(name))
        if rec:
            return rec["pk"], rec["name"], rec["unit"]

    return None, (name or code or "Unknown"), (unit_in or "0")

def transform_result_history_phase2(row, ctx):
    tenant_id = 82
    dst_conn = ctx.get("dst_conn")

    if not dst_conn:
        raise RuntimeError("dst_conn required")

    # Load caches
    _load_dimensions(dst_conn, tenant_id)
    _load_legacy_map(dst_conn)
    _load_saas_map(dst_conn, tenant_id)

    # MAP ALUMNUS ID
    legacy_alumni_id = row.get("alumni")
    if not legacy_alumni_id:
        return None
    
    matric = _map_cache["legacy_id_to_matric"].get(int(legacy_alumni_id), "")
    saas_pk = _map_cache["matric_to_saas_pk"].get(matric)
    
    if not saas_pk:
        print(f"[WARN] No alumnusid for legacy alumni {legacy_alumni_id} (matric={matric})")
        return None
    
    row["alumnusid"] = int(saas_pk)

    # MAP LEVEL & GRADE
    row["levelofstudy"] = _map_level(row.get("level_of_study"))
    row["overridelevelofstudy"] = row["levelofstudy"]
    row["resultgrade"] = _map_grade(row.get("grade"))

    # MAP SESSION
    session_name = _norm(row.get("session", ""))
    if session_name:
        sid = _cache["session"].get(session_name)
        if sid:
            row["sessionid"] = sid

    # MAP SEMESTER
    sem_name = _norm(row.get("semester_type", ""))
    if sem_name:
        semid = _cache["semester"].get(sem_name)
        if semid:
            row["semesterid"] = semid
            row["overridesemesterid"] = semid

    # MAP COURSE
    if not row.get("coursename"):
        row["coursename"] = row.get("course") or row.get("course_code") or "Unknown"
    
    courseid, final_name, final_unit = _lookup_course({
        "course_code": row.get("course_code"),
        "coursename": row.get("coursename"),
        "courseunit": row.get("course_unit")
    }, dst_conn, tenant_id)
    
    row["coursename"] = final_name
    row["courseunit"] = str(final_unit)
    row["courseid"] = courseid

    # WEIGHTED GRADE POINT
    try:
        row["weightedgradepoint"] = Decimal(str(row.get("point", 0)))
    except:
        row["weightedgradepoint"] = Decimal("0")

    # DEFAULTS
    row["gradesystem"] = "4 points"
    row["issupplementary"] = bool(row.get("supplementary"))
    row["institutionid"] = tenant_id
    row["studentcategoryid"] = 108
    row["isextrasemester"] = False

    # CLEANUP
    for k in ["id", "alumni", "course", "course_code", "course_unit", "point", 
              "grade", "session", "semester_type", "level_of_study"]:
        row.pop(k, None)

    return row
