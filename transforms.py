"""
Transform functions for legacy_alumni -> digitized_alumni migration
"""
from sqlalchemy import text

_cache = {"faculty_map": None, "department_map": None, "program_map": None}


def _load_faculty_cache(dst_conn):
    if _cache["faculty_map"] is not None:
        return
    
    print("[CACHE] Loading faculty mappings...")
    result = dst_conn.execute(text("SELECT pk, name FROM faculty WHERE institutionid = 82"))
    
    mapping = {}
    for pk, name in result:
        mapping[name.lower().strip()] = pk
        print(f"[CACHE] Faculty: '{name}' -> pk={pk}")
    
    _cache["faculty_map"] = mapping
    print(f"[CACHE] Loaded {len(mapping)} faculties\n")


def _load_department_cache(dst_conn):
    if _cache["department_map"] is not None:
        return
    
    print("[CACHE] Loading department mappings...")
    result = dst_conn.execute(text("SELECT pk, name, facultyid FROM department"))
    
    mapping = {}
    name_map = {}
    
    for pk, name, fid in result:
        key = (name.lower().strip(), fid)
        mapping[key] = pk
        name_map[name.lower().strip()] = pk
    
    _cache["department_map"] = {"by_faculty": mapping, "by_name": name_map}
    print(f"[CACHE] Loaded {len(mapping)} departments\n")


def _load_program_cache(dst_conn):
    if _cache["program_map"] is not None:
        return
    
    print("[CACHE] Loading program mappings...")
    result = dst_conn.execute(text("SELECT pk, name FROM program"))
    
    mapping = {}
    for pk, name in result:
        mapping[name.lower().strip()] = pk
    
    _cache["program_map"] = mapping
    print(f"[CACHE] Loaded {len(mapping)} programs\n")


def transform_alumni_with_dimensions(row, ctx):
    dst_conn = ctx.get("dst_conn")
    
    print(f"\n{'='*60}")
    print(f"[TRANSFORM] Alumni ID: {row.get('id')}")
    
    # FIX GENDER
    if row.get("gender"):
        orig = row["gender"]
        gmap = {'MALE': 'Male', 'FEMALE': 'Female', 'male': 'Male', 'female': 'Female'}
        row["gender"] = gmap.get(orig, 'Male')
        print(f"[FIX] Gender: {orig} -> {row['gender']}")
    
    # SET TITLE
    row["title"] = "Mrs" if row.get("gender") == 'Female' else "Mr"
    print(f"[FIX] Title: {row['title']}")
    
    # MAP FACULTY
    fac = row.get("faculty", "").strip()
    if fac:
        _load_faculty_cache(dst_conn)
        fac_pk = _cache["faculty_map"].get(fac.lower().strip())
        if fac_pk:
            row["facultyid"] = fac_pk
            print(f"[MAP] Faculty '{fac}' -> {fac_pk}")
    
    # MAP DEPARTMENT
    dept = row.get("department", "").strip()
    if dept and row.get("facultyid"):
        _load_department_cache(dst_conn)
        key = (dept.lower().strip(), row["facultyid"])
        dept_pk = _cache["department_map"]["by_faculty"].get(key)
        if not dept_pk:
            dept_pk = _cache["department_map"]["by_name"].get(dept.lower().strip())
        if dept_pk:
            row["departmentid"] = dept_pk
            print(f"[MAP] Department '{dept}' -> {dept_pk}")
    
    # MAP PROGRAM
    prog = row.get("program", "").strip()
    if prog:
        _load_program_cache(dst_conn)
        prog_pk = _cache["program_map"].get(prog.lower().strip())
        if prog_pk:
            row["programid"] = prog_pk
            print(f"[MAP] Program '{prog}' -> {prog_pk}")
        else:
            print(f"[WARN] Program '{prog}' not found")
    
    # CLEANUP
    for col in ["id", "faculty", "department", "program"]:
        row.pop(col, None)
    
    print(f"[RESULT] FacultyID={row.get('facultyid')}, DeptID={row.get('departmentid')}, ProgramID={row.get('programid')}")
    print(f"{'='*60}\n")
    
    return row
