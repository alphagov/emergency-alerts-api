def validate_bulk_area_input(area_names, type_name):
    """
    Returns error message, or None, depending on whether list of area names provided is valid or not.
    """

    # If no area_names posted
    if not area_names:
        return "missing_data"

    # If duplicate area names posted, return the first duplicate value
    seen_area_names = set()
    duplicate_area_name = None

    for area_name in area_names:
        if area_name in seen_area_names:
            duplicate_area_name = area_name
            break
        seen_area_names.add(area_name)

    if duplicate_area_name is not None:
        return f"duplicate_{duplicate_area_name}"

    # We can't add more than 25 areas at a time for bulk input
    if len(area_names) > 25:
        return "exceeds_limit"

    return None
