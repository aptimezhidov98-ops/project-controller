"""Pure task profile predicates shared by plan readers and authors."""

CHANGE_SET_MODE = "python_regular_change_set_v1"
COMPILED_CHANGE_SET_MODE = "python_regular_compiled_change_set_v1"


def is_change_set_mode(value: object) -> bool:
    """Recognize task profiles, independently of the manifest transport."""
    return value in (CHANGE_SET_MODE, COMPILED_CHANGE_SET_MODE)


def supports_criteria_review(value: object) -> bool:
    """Only the current change-set profiles support per-criterion review."""
    return is_change_set_mode(value)
