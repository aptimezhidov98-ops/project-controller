"""Repository identity shared by manual drafts and local CI checkpoints."""

import re

REPORT_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")


def is_report_repository(value: object) -> bool:
    return (isinstance(value, str) and len(value) <= 128 and bool(REPORT_REPOSITORY.fullmatch(value))
            and value.split("/")[1] not in (".", ".."))
