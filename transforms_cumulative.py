"""
Phase 3: Transform functions for result -> cummulative_result_history migration
Includes robust degree/degree_class mapping with aliases and debug logging
"""

import re
from decimal import Decimal, InvalidOperation
from sqlalchemy import text

# Global cache for mappings
_cache = {
    "legacy_id_to_matric": None,
    "matric_to_saas_pk": None,
    "degree_by_key": None,
    "degclass_by_key": None
}


def _execute_query(conn, query):
    """Execute query using SQLAlchemy connection and return results"""
    result = conn.execute(text(query))
    return result.fetchall()


def _load_legacy_map(src_conn):
    """Load legacy alumni.id -> matric_no mapping"""
    if _cache["legacy_id_to_matric"] is not None:
        return
    
    print("[CACHE] Loading legacy alumni.id -> matric_no mapping...")
    results = _execute_query(src_conn, "SELECT id, matric_no FROM legacy_alumni")
    _cache["legacy_id_to_matric"] = {row[0]: row[1] for row in results}
    print(f"[CACHE] Loaded {len(_cache['legacy_id_to_matric'])} legacy alumni mappings")


def _load_saas_map(dst_conn):
    """Load matricnumber -> digitized_alumni.pk mapping"""
    if _cache["matric_to_saas_pk"] is not None:
        return
    
    print("[CACHE] Loading matricnumber -> digitized_alumni.pk mapping...")
    results = _execute_query(dst_conn, "SELECT matricnumber, pk FROM digitized_alumni WHERE institutionid = 82")
    _cache["matric_to_saas_pk"] = {row[0]: row[1] for row in results}
    print(f"[CACHE] Loaded {len(_cache['matric_to_saas_pk'])} SaaS alumni mappings")


def _load_degree_cache(dst_conn):
    """Load degrees from SaaS with normalized keys and aliases"""
    if _cache["degree_by_key"] is not None:
        return
    
    print("[CACHE] Loading degree mappings from SaaS...")
    results = _execute_query(dst_conn, "SELECT pk, name FROM degrees WHERE institutionid = 82")
    
    mapping = {}
    for pk, name in results:
        key = _degree_key(name)
        mapping[key] = pk
        print(f"[CACHE] Degree: '{name}' -> key: '{key}' -> pk: {pk}")
    
    # Add common aliases
    aliases = {
        "bsc": mapping.get("bsc"),
        "bachelor of science": mapping.get("bsc"),
        "b.sc": mapping.get("bsc"),
        "b.sc.": mapping.get("bsc"),
        "bsced": mapping.get("bed"),  # Map B.Sc(Ed.) to B.Ed
        "bsced.": mapping.get("bed"),
        "msc": mapping.get("msc"),
        "master of science": mapping.get("msc"),
        "m.sc": mapping.get("msc"),
        "m.sc.": mapping.get("msc"),
        "phd": mapping.get("phd"),
        "ph.d": mapping.get("phd"),
        "ph.d.": mapping.get("phd"),
        "doctor of philosophy": mapping.get("phd"),
        "ba": mapping.get("ba"),
        "bachelor of arts": mapping.get("ba"),
        "b.a": mapping.get("ba"),
        "b.a.": mapping.get("ba"),
        "ma": mapping.get("ma"),
        "master of arts": mapping.get("ma"),
        "m.a": mapping.get("ma"),
        "m.a.": mapping.get("ma"),
    }
    
    for alias, pk in aliases.items():
        if pk is not None and alias not in mapping:
            mapping[alias] = pk
    
    _cache["degree_by_key"] = mapping
    print(f"[CACHE] Loaded {len(mapping)} degree mappings (including aliases)")


def _load_degclass_cache(dst_conn):
    """Load degree_classes from SaaS with normalized keys and aliases"""
    if _cache["degclass_by_key"] is not None:
        return
    
    print("[CACHE] Loading degree class mappings from SaaS...")
    results = _execute_query(dst_conn, "SELECT pk, name FROM degree_classes WHERE institutionid = 82")
    
    mapping = {}
    for pk, name in results:
        key = _degclass_key(name)
        mapping[key] = pk
        print(f"[CACHE] Degree Class: '{name}' -> key: '{key}' -> pk: {pk}")
    
    # Add common aliases (already normalized)
    aliases = {
        "first class honours": mapping.get("firstclass"),
        "first class honors": mapping.get("firstclass"),
        "second class upper division": mapping.get("secondclassupper"),
        "second class lower division": mapping.get("secondclasslower"),
    }
    
    for alias, pk in aliases.items():
        if pk is not None and alias not in mapping:
            mapping[alias] = pk
    
    _cache["degclass_by_key"] = mapping
    print(f"[CACHE] Loaded {len(mapping)} degree class mappings (including aliases)")


def _degree_key(s):
    """Normalize degree name for matching"""
    if not s:
        return ""
    # Remove punctuation, lowercase, remove extra spaces
    key = re.sub(r'[^\w\s]', '', s.lower()).strip()
    key = re.sub(r'\s+', '', key)  # Remove all spaces
    return key


def _degclass_key(s):
    """Normalize degree class name for matching"""
    if not s:
        return ""
    
    # Convert to lowercase first
    s = s.lower()
    
    # Convert ordinal numbers to words BEFORE removing other characters
    s = re.sub(r'\b1st\b', 'first', s)
    s = re.sub(r'\b2nd\b', 'second', s)
    s = re.sub(r'\b3rd\b', 'third', s)
    s = re.sub(r'\b4th\b', 'fourth', s)
    
    # Remove punctuation and extra spaces
    key = re.sub(r'[^\w\s]', '', s).strip()
    key = re.sub(r'\s+', '', key)  # Remove all spaces
    return key


def _to_numeric(val):
    """Convert to numeric (float/Decimal) or None"""
    if val is None or val == "":
        return None
    try:
        return float(Decimal(str(val)))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _to_int_units(val):
    """Convert to integer or None"""
    if val is None or val == "":
        return None
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return None


def transform_result_to_cumulative(row, ctx):
    """
    Transform legacy result row to cummulative_result_history
    - Resolves alumnid via legacy->matric->saas chain
    - Maps degree/degree_class with robust normalization
    - Handles numeric fields properly
    """
    src_conn = ctx.get("src_conn")
    dst_conn = ctx.get("dst_conn")
    if src_conn is None or dst_conn is None:
        raise RuntimeError("Phase 3: src_conn/dst_conn missing; cannot compute alumnid/degree mappings")

    # Load caches once
    _load_legacy_map(src_conn)
    _load_saas_map(dst_conn)
    _load_degree_cache(dst_conn)
    _load_degclass_cache(dst_conn)

    print(f"\n{'='*60}")
    print(f"[DEBUG] Processing result for alumni {row.get('resultalumni')}")
    print(f"{'='*60}")

    # ============================================================
    # 1. Resolve alumnid
    # ============================================================
    legacy_alumni_id = row.get("resultalumni")
    if legacy_alumni_id is None:
        raise ValueError("Phase 3: resultalumni is required to compute alumnid")

    matric_no = (_cache["legacy_id_to_matric"] or {}).get(int(legacy_alumni_id), "")
    alumnid = (_cache["matric_to_saas_pk"] or {}).get(matric_no)
    
    print(f"[DEBUG] Alumni mapping: legacy_id={legacy_alumni_id} -> matric='{matric_no}' -> saas_pk={alumnid}")
    
    if not alumnid:
        raise ValueError(f"Phase 3: Could not resolve alumnid for legacy {legacy_alumni_id} (matric='{matric_no}')")
    row["alumnid"] = alumnid

    # ============================================================
    # 2. Numeric fields
    # ============================================================
    row["tottalunit"] = _to_int_units(row.get("tota_units_offerred"))
    row["weightedgradepointaverage"] = _to_numeric(row.get("wgpa"))
    row["cummulativegradepointaverage"] = _to_numeric(row.get("cgpa"))
    
    print(f"[DEBUG] Numeric fields: tottalunit={row['tottalunit']}, wgpa={row['weightedgradepointaverage']}, cgpa={row['cummulativegradepointaverage']}")

    # ============================================================
    # 3. Degree mapping - ENHANCED DEBUG
    # ============================================================
    legacy_degree = (row.get("degree") or "").strip()
    deg_key = _degree_key(legacy_degree)
    
    print(f"[DEBUG] Degree mapping attempt:")
    print(f"  - Raw legacy degree: '{legacy_degree}'")
    print(f"  - Normalized key: '{deg_key}'")
    
    degreeid = (_cache["degree_by_key"] or {}).get(deg_key)
    row["degreeid"] = degreeid
    row["overridedegreeid"] = degreeid

    if degreeid:
        print(f"  ✓ SUCCESS: Mapped to degreeid={degreeid}")
    else:
        print(f"  ✗ FAILED: No mapping found for key '{deg_key}'")
        print(f"  Available mappings: {_cache['degree_by_key']}")

    # ============================================================
    # 4. Degree class mapping - ENHANCED DEBUG
    # ============================================================
    legacy_degclass = (row.get("degree_class") or "").strip()
    dckey = _degclass_key(legacy_degclass)
    
    print(f"[DEBUG] Degree class mapping attempt:")
    print(f"  - Raw legacy degree_class: '{legacy_degclass}'")
    print(f"  - Normalized key: '{dckey}'")
    
    degreeclassid = (_cache['degclass_by_key'] or {}).get(dckey)
    row["degreeclassid"] = degreeclassid
    row["overridedegreeclassid"] = degreeclassid

    if degreeclassid:
        print(f"  ✓ SUCCESS: Mapped to degreeclassid={degreeclassid}")
    else:
        print(f"  ✗ FAILED: No mapping found for key '{dckey}'")
        print(f"  Available mappings: {_cache['degclass_by_key']}")

    # ============================================================
    # 5. Helper fields for QA
    # ============================================================
    row["legacy_resultalumni_id"] = int(legacy_alumni_id)

    # ============================================================
    # 6. Cleanup legacy columns
    # ============================================================
    for k in ["id", "resultalumni", "tota_units_offerred", "wgpa", "cgpa", "degree", "degree_class"]:
        if k in row:
            del row[k]

    print(f"[DEBUG] Final row values: degreeid={row.get('degreeid')}, degreeclassid={row.get('degreeclassid')}")
    print(f"{'='*60}\n")

    return row
