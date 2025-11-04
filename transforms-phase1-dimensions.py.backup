"""
Transform functions for legacy_alumni -> digitized_alumni migration
Maps legacy data to SaaS dimensions (faculty, department, etc.)
"""

# Global cache for dimension mappings
_cache = {
    "faculty_map": None,
    "department_map": None,
    "program_map": None,
    "validator_map": None,
    "enroller_map": None
}


def _load_faculty_cache(dst_conn):
    """Load faculty mappings from SaaS DB"""
    if _cache["faculty_map"] is not None:
        return
    
    print("[CACHE] Loading faculty mappings...")
    with dst_conn.cursor() as cur:
        cur.execute("""
            SELECT pk, name 
            FROM faculty 
            WHERE institutionid = 82
        """)
        rows = cur.fetchall()
    
    # Create mapping: normalize names for matching
    mapping = {}
    for pk, name in rows:
        # Store with original name
        mapping[name.lower().strip()] = pk
        print(f"[CACHE] Faculty: '{name}' -> pk={pk}")
    
    _cache["faculty_map"] = mapping
    print(f"[CACHE] Loaded {len(mapping)} faculty mappings\n")


def _load_department_cache(dst_conn):
    """Load department mappings from SaaS DB"""
    if _cache["department_map"] is not None:
        return
    
    print("[CACHE] Loading department mappings...")
    with dst_conn.cursor() as cur:
        cur.execute("""
            SELECT pk, name, facultyid
            FROM department
        """)
        rows = cur.fetchall()
    
    # Create mapping: (name, facultyid) -> pk
    mapping = {}
    name_only_map = {}
    
    for pk, name, facultyid in rows:
        key = (name.lower().strip(), facultyid)
        mapping[key] = pk
        
        # Also store by name only (fallback)
        name_key = name.lower().strip()
        if name_key not in name_only_map:
            name_only_map[name_key] = pk
        
        print(f"[CACHE] Department: '{name}' (faculty={facultyid}) -> pk={pk}")
    
    _cache["department_map"] = {"by_faculty": mapping, "by_name": name_only_map}
    print(f"[CACHE] Loaded {len(mapping)} department mappings\n")


def _normalize_name(name):
    """Normalize names for matching"""
    if not name:
        return ""
    return name.lower().strip()


def _map_faculty(legacy_faculty, dst_conn):
    """Map legacy faculty name to SaaS faculty PK"""
    _load_faculty_cache(dst_conn)
    
    if not legacy_faculty:
        return None
    
    faculty_key = _normalize_name(legacy_faculty)
    faculty_pk = _cache["faculty_map"].get(faculty_key)
    
    if faculty_pk:
        print(f"[MAP] Faculty '{legacy_faculty}' -> pk={faculty_pk}")
    else:
        print(f"[WARN] Faculty '{legacy_faculty}' not found in SaaS DB")
    
    return faculty_pk


def _map_department(legacy_department, faculty_pk, dst_conn):
    """Map legacy department name to SaaS department PK"""
    _load_department_cache(dst_conn)
    
    if not legacy_department:
        return None
    
    dept_key = _normalize_name(legacy_department)
    
    # Try to match by department name and faculty
    if faculty_pk:
        key = (dept_key, faculty_pk)
        dept_pk = _cache["department_map"]["by_faculty"].get(key)
        
        if dept_pk:
            print(f"[MAP] Department '{legacy_department}' (faculty={faculty_pk}) -> pk={dept_pk}")
            return dept_pk
    
    # Fallback: match by department name only
    dept_pk = _cache["department_map"]["by_name"].get(dept_key)
    
    if dept_pk:
        print(f"[MAP] Department '{legacy_department}' (name only) -> pk={dept_pk}")
    else:
        print(f"[WARN] Department '{legacy_department}' not found in SaaS DB")
    
    return dept_pk


def transform_alumni_with_dimensions(row, ctx):
    """
    Transform legacy_alumni row to digitized_alumni format
    Maps dimensions (faculty, department) to SaaS IDs
    """
    dst_conn = ctx.get("dst_conn")
    if dst_conn is None:
        raise RuntimeError("dst_conn missing; cannot compute dimension mappings")
    
    legacy_id = row.get("id")
    print(f"\n{'='*60}")
    print(f"[TRANSFORM] Processing alumni: {legacy_id}")
    print(f"{'='*60}")
    
    # Get legacy values
    legacy_faculty = row.get("faculty", "").strip()
    legacy_department = row.get("department", "").strip()
    
    print(f"[DATA] Legacy faculty: '{legacy_faculty}'")
    print(f"[DATA] Legacy department: '{legacy_department}'")
    
    # Map faculty
    faculty_pk = _map_faculty(legacy_faculty, dst_conn)
    if faculty_pk:
        row["facultyid"] = faculty_pk
    
    # Map department (needs faculty context)
    department_pk = _map_department(legacy_department, faculty_pk, dst_conn)
    if department_pk:
        row["departmentid"] = department_pk
    
    # Transform gender (MALE -> Male, FEMALE -> Female)
    if row.get('gender'):
        gender_map = {
            'MALE': 'Male',
            'FEMALE': 'Female',
            'male': 'Male',
            'female': 'Female'
        }
        row['gender'] = gender_map.get(row['gender'], row['gender'])
        print(f"[DATA] Gender: {row['gender']}")
    
    # Set title based on gender
    if row.get('gender') == 'Male':
        row['title'] = 'Mr'
    elif row.get('gender') == 'Female':
        row['title'] = 'Mrs'
    else:
        row['title'] = 'Mr'  # default
    
    print(f"[DATA] Title: {row['title']}")
    
    # Set default values for unmapped dimensions
    if "enrollerid" not in row or row["enrollerid"] is None:
        row["enrollerid"] = None
    
    if "validatorid" not in row or row["validatorid"] is None:
        row["validatorid"] = None
    
    if "programid" not in row or row["programid"] is None:
        row["programid"] = None
    
    # Handle dates
    if row.get("dateofbirth"):
        print(f"[DATA] Date of birth: {row.get('dateofbirth')}")
    
    if row.get("registrationdate"):
        print(f"[DATA] Registration date: {row.get('registrationdate')}")
    
    # Validate required fields
    matric_no = row.get("matricnumber", "").strip()
    first_name = row.get("firstname", "").strip()
    surname = row.get("surname", "").strip()
    
    if not matric_no:
        raise ValueError(f"Alumni {legacy_id}: matricnumber is required but missing")
    
    if not first_name:
        raise ValueError(f"Alumni {legacy_id}: firstname is required but missing")
    
    if not surname:
        raise ValueError(f"Alumni {legacy_id}: surname is required but missing")
    
    # Remove columns that don't exist in digitized_alumni
    columns_to_remove = ["id", "faculty", "department", "program"]
    for col in columns_to_remove:
        if col in row:
            del row[col]
    
    print(f"[RESULT] facultyid={row.get('facultyid')}, departmentid={row.get('departmentid')}")
    print(f"{'='*60}\n")
    
    return row
