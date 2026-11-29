"""Read successful voice transcripts by their original message and part position."""

from .ledger import encode


def transcript(row):
    if row and row["status"] == "ok":
        return row.get("transcript") or ""
    return ""


def media_row(ledger, record_id, index):
    return ledger.get("inbound_media", encode([record_id, index]))
