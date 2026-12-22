"""Read-only quota registration contract for wake delivery and reporting."""

import json
from pathlib import Path

QUOTA_RETIREMENTS = "quota-retired-registrations.json"
QUOTA_RETIREMENT_INITIALIZED = "quota-retirements.initialized"


def read_quota_retirements(data_dir):
    """Read the reader-safe registry, or return None for a legacy room."""
    directory = Path(data_dir)
    try:
        (directory / QUOTA_RETIREMENT_INITIALIZED).stat()
    except FileNotFoundError:
        return None
    records = json.loads((directory / QUOTA_RETIREMENTS).read_text(encoding="utf-8"))
    if not isinstance(records, dict) or any(
        not identity or not isinstance(record, dict) or record.keys() != {"retired", "epoch"}
        or type(record["retired"]) is not bool or type(record["epoch"]) is not int
        for identity, record in records.items()
    ):
        raise ValueError("Invalid quota retirement state")
    return records
