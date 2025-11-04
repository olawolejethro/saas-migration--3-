"""
Phase 1 Fix: Update only firstname for digitized_alumni
Maps via matric_no to find existing records and updates firstname
"""

def transform_firstname_update(row, ctx):
    """
    Update only the firstname field
    - Validates firstname is not empty
    - Keeps matricnumber for matching
    - Removes legacy id
    """
    
    # Remove legacy id (not needed in SaaS)
    legacy_id = row.pop("id", None)
    
    # Get and validate firstname
    firstname = (row.get("firstname") or row.get("first_name") or "").strip()
    if not firstname:
        raise ValueError(f"Alumni {legacy_id}: firstname is required but missing")
    
    row["firstname"] = firstname
    
    # Keep only matricnumber (for matching) and firstname (for update)
    # Remove any other fields that might have been included
    keys_to_keep = {"firstname", "matricnumber"}
    keys_to_remove = [k for k in row.keys() if k not in keys_to_keep]
    for k in keys_to_remove:
        row.pop(k, None)
    
    return row