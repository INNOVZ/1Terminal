"""Private, bounded storage for already-observed Scout replay inputs."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tempfile
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from algotrader.domain.models import Candle, DerivativesSnapshot, Instrument, Quote
from algotrader.domain.scan_observations import RecordedCall, encode_value

SCOUT_SLOT_COUNT = 7 * 24 * 4
MAX_RAW_BYTES = 4 * 1024 * 1024
MAX_COMPRESSED_BYTES = 1280 * 1024
SCHEMA = "atlas-scout-h1-evidence-v1"
CAPTURE_KEY = "_h1_evidence"
CANDLE_COLUMNS = (
    "opened_at", "closed_at", "open", "high", "low", "close", "volume",
    "quote_volume", "taker_buy_volume", "taker_buy_quote_volume", "closed",
)


def scout_slot(when: datetime) -> int:
    return (int(when.timestamp()) // 900) % SCOUT_SLOT_COUNT


def _encode(value: Any) -> Any:
    if isinstance(value, Candle):
        return [getattr(value, column) for column in CANDLE_COLUMNS]
    if isinstance(value, (DerivativesSnapshot, Instrument, Quote, RecordedCall)):
        return encode_value(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"unsupported Scout evidence value: {type(value).__name__}")


def write_scout_evidence(
    directory: Path, when: datetime, scan_id: str, evidence: dict[str, Any],
) -> dict[str, Any]:
    payload = {
        "schema": SCHEMA,
        "scheduled_at": when.isoformat(),
        "scan_id": scan_id,
        "publication_enabled": False,
        "candle_columns": CANDLE_COLUMNS,
        "evidence": evidence,
    }
    raw = json.dumps(payload, separators=(",", ":"), default=_encode, allow_nan=False).encode()
    if len(raw) > MAX_RAW_BYTES:
        raise ValueError("Scout evidence exceeds raw size limit")
    data = gzip.compress(raw, compresslevel=4, mtime=0)
    if len(data) > MAX_COMPRESSED_BYTES:
        raise ValueError("Scout evidence exceeds compressed size limit")

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    filename = f"{scout_slot(when):03d}.json.gz"
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            os.replace(temp, directory / filename)
        finally:
            temp.unlink(missing_ok=True)
    return {
        "schema": SCHEMA, "status": "saved", "filename": filename,
        "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
    }


def read_scout_evidence(directory: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    """Bind the sidecar to its specific receipt, including after ring rollover."""
    metadata = receipt.get("h1_evidence", {})
    if metadata.get("schema") != SCHEMA or metadata.get("status") != "saved":
        raise ValueError("Scout evidence unavailable")
    when = datetime.fromisoformat(receipt["scheduled_at"])
    filename = f"{scout_slot(when):03d}.json.gz"
    if metadata.get("filename") != filename:
        raise ValueError("Scout evidence slot mismatch")
    with (directory / filename).open("rb") as stream:
        data = stream.read(MAX_COMPRESSED_BYTES + 1)
    if (len(data) > MAX_COMPRESSED_BYTES or len(data) != metadata.get("bytes")
            or hashlib.sha256(data).hexdigest() != metadata.get("sha256")):
        raise ValueError("Scout evidence checksum mismatch")
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        raw = stream.read(MAX_RAW_BYTES + 1)
    if len(raw) > MAX_RAW_BYTES:
        raise ValueError("Scout evidence exceeds raw size limit")
    payload: dict[str, Any] = json.loads(raw)
    if (payload.get("schema") != SCHEMA or payload.get("scheduled_at") != receipt["scheduled_at"]
            or payload.get("scan_id") != receipt["scan_id"]):
        raise ValueError("Scout evidence identity mismatch")
    return payload
