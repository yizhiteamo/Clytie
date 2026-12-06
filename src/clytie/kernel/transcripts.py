"""Look up inbound media and read successful voice transcripts."""

from .ledger import encode


def transcript(row):
    if row and row["status"] == "ok":
        return row.get("transcript") or ""
    return ""


def media_row(ledger, record_id, index, sub_index=-1):
    return ledger.get("inbound_media", encode([record_id, index, sub_index]))
