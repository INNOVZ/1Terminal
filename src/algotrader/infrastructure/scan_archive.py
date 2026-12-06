"""Local immutable directories; publish only complete, checksummed records."""
from __future__ import annotations

import errno
import filecmp
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO
from uuid import UUID

from algotrader.domain.scan_observations import (
    SCHEMA_VERSION,
    ScanReceipt,
    ScanRecord,
    decode_value,
    iter_canonical_json,
)


class ArchiveConflict(ValueError):
    pass


class ArchiveIntegrityError(ValueError):
    pass


def canonical_bytes(value: Any) -> bytes:
    return "".join(iter_canonical_json(value)).encode("utf-8")


def write_canonical_stream(stream: BinaryIO, value: Any, *, chunk_target: int = 65536) -> tuple[str, int]:
    """Stream canonical JSON directly to disk in bounded chunks, periodically yielding the GIL."""
    hasher = hashlib.sha256()
    total_bytes = 0
    buf: list[str] = []
    buf_len = 0
    flushes = 0
    for piece in iter_canonical_json(value):
        buf.append(piece)
        buf_len += len(piece)
        if buf_len >= chunk_target:
            chunk = "".join(buf).encode("utf-8")
            stream.write(chunk)
            hasher.update(chunk)
            total_bytes += len(chunk)
            buf.clear()
            buf_len = 0
            flushes += 1
            if flushes % 4 == 0:
                time.sleep(0)
    if buf:
        chunk = "".join(buf).encode("utf-8")
        stream.write(chunk)
        hasher.update(chunk)
        total_bytes += len(chunk)
        buf.clear()
    return hasher.hexdigest(), total_bytes


def validated_id(value: str) -> str:
    if str(UUID(value)) != value:
        raise ValueError("archive ID must be a canonical UUID")
    return value


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class LocalScanArchive:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.last_prune_stats: dict[str, int] = {}

    def _write(self, target: Path, payload: Any) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=target.parent))
        try:
            payload_path = staging / "payload.json"
            with payload_path.open("xb") as stream:
                digest, total_bytes = write_canonical_stream(stream, payload)
                stream.flush()
                os.fsync(stream.fileno())
            manifest = json.dumps(
                {"schema_version": SCHEMA_VERSION, "sha256": digest, "bytes": total_bytes},
                sort_keys=True,
            ).encode()
            manifest_path = staging / "manifest.json"
            with manifest_path.open("xb") as stream:
                stream.write(manifest)
                stream.flush()
                os.fsync(stream.fileno())
            _sync_directory(staging)
            try:
                # An existing complete (nonempty) directory cannot be replaced by rename.
                os.rename(staging, target)
            except OSError as exc:
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
                self._read(target)
                existing_manifest = json.loads((target / "manifest.json").read_bytes())
                if (
                    existing_manifest.get("sha256") != digest
                    or existing_manifest.get("bytes") != total_bytes
                    or not filecmp.cmp(target / "payload.json", payload_path, shallow=False)
                ):
                    raise ArchiveConflict("archive ID already contains different content") from exc
            _sync_directory(target.parent)
        finally:
            if staging.exists():
                shutil.rmtree(staging)

    def _read(self, target: Path) -> Any:
        try:
            manifest = json.loads((target / "manifest.json").read_bytes())
            data = (target / "payload.json").read_bytes()
            if manifest["schema_version"] != SCHEMA_VERSION:
                raise ArchiveIntegrityError("unsupported archive schema")
            if manifest["bytes"] != len(data) or manifest["sha256"] != hashlib.sha256(data).hexdigest():
                raise ArchiveIntegrityError("archive checksum mismatch")
            return decode_value(json.loads(data))
        except (ValueError, KeyError, TypeError, OSError) as exc:
            raise ArchiveIntegrityError(f"invalid archive: {target.name}") from exc

    def write_scan(self, record: ScanRecord) -> ScanReceipt:
        validated_id(record.scan_id)
        if record.schema_version != SCHEMA_VERSION:
            raise ValueError("unsupported scan schema")
        self._write(self.root / "scans" / record.scan_id, record)
        return ScanReceipt(record.scan_id, "saved")

    def read_scan(self, scan_id: str) -> ScanRecord:
        result = self._read(self.root / "scans" / validated_id(scan_id))
        if not isinstance(result, ScanRecord) or result.scan_id != scan_id or result.schema_version != SCHEMA_VERSION:
            raise ArchiveIntegrityError("invalid scan record")
        return result

    def write_pbu_handoff_frame(self, scan_id: str, frame: dict[str, Any]) -> None:
        scan = self.root / "scans" / validated_id(scan_id)
        if not (scan / "manifest.json").is_file():
            raise ArchiveIntegrityError("PBU handoff requires a saved scan")
        if frame.get("scan_id") != scan_id or len(canonical_bytes(frame)) > 128 * 1024:
            raise ValueError("invalid PBU handoff frame")
        self._write(scan / "pbu-handoff", frame)

    def read_pbu_handoff_frame(self, scan_id: str) -> dict[str, Any] | None:
        target = self.root / "scans" / validated_id(scan_id) / "pbu-handoff"
        if not target.exists():
            return None
        if (target / "payload.json").stat().st_size > 128 * 1024:
            raise ArchiveIntegrityError("PBU handoff frame exceeds its size cap")
        frame = self._read(target)
        if not isinstance(frame, dict) or frame.get("scan_id") != scan_id:
            raise ArchiveIntegrityError("invalid PBU handoff frame")
        return frame

    def write_pbu_derivatives_frame(self, scan_id: str, frame: dict[str, Any]) -> None:
        scan = self.root / "scans" / validated_id(scan_id)
        if not (scan / "pbu-handoff" / "manifest.json").is_file():
            raise ArchiveIntegrityError("PBU derivatives require a saved handoff frame")
        if frame.get("scan_id") != scan_id or len(canonical_bytes(frame)) > 32 * 1024:
            raise ValueError("invalid PBU derivatives frame")
        self._write(scan / "pbu-derivatives", frame)

    def read_pbu_derivatives_frame(self, scan_id: str) -> dict[str, Any] | None:
        path = self.root / "scans" / validated_id(scan_id) / "pbu-derivatives"
        if not path.exists():
            return None
        if (path / "payload.json").stat().st_size > 32 * 1024:
            raise ArchiveIntegrityError("PBU derivatives frame exceeds its size cap")
        frame = self._read(path)
        if not isinstance(frame, dict) or frame.get("scan_id") != scan_id:
            raise ArchiveIntegrityError("invalid PBU derivatives frame")
        return frame

    def scan_ids(self) -> tuple[str, ...]:
        directory = self.root / "scans"
        if not directory.exists():
            return ()
        result = []
        for path in directory.iterdir():
            try:
                validated_id(path.name)
            except ValueError:
                continue
            if (path / "manifest.json").is_file():
                result.append(path.name)
        return tuple(sorted(result))

    def prune_scans(
        self,
        *,
        max_age_days: int = 5,
        max_scans: int = 15,
        max_bytes: int = 2_684_354_560,
        now: datetime | None = None,
        preserve_scan_ids: set[str] | frozenset[str] = frozenset(),
        exclude_pinned_from_count: bool = False,
    ) -> tuple[str, ...]:
        """Prune old or excess scan archives using age, count, and byte safety caps."""
        directory = self.root / "scans"
        if not directory.exists():
            return ()
        reference_now = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff_ts = (reference_now - timedelta(days=max_age_days)).timestamp()
        staging_cutoff_ts = (reference_now - timedelta(hours=1)).timestamp()

        entries: list[tuple[float, str, Path, int]] = []
        for path in directory.iterdir():
            if path.name.startswith(".staging-"):
                try:
                    if path.is_dir() and path.stat().st_mtime < staging_cutoff_ts:
                        shutil.rmtree(path, ignore_errors=True)
                except OSError:
                    pass
                continue
            try:
                validated_id(path.name)
            except ValueError:
                continue
            manifest_path = path / "manifest.json"
            if not manifest_path.is_file():
                continue
            try:
                mtime = manifest_path.stat().st_mtime
                manifest = json.loads(manifest_path.read_bytes())
                size_bytes = int(manifest.get("bytes", 0))
                handoff_path = path / "pbu-handoff" / "payload.json"
                if handoff_path.is_file():
                    size_bytes += handoff_path.stat().st_size
            except (OSError, ValueError, TypeError):
                try:
                    mtime = path.stat().st_mtime
                    size_bytes = sum(
                        child.stat().st_size for child in path.rglob("*") if child.is_file()
                    )
                except OSError:
                    continue
            entries.append((mtime, path.name, path, max(0, size_bytes)))

        entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        pruned: list[str] = []
        protected_count = 0
        protected_bytes = 0
        unpinned_count = 0
        unpinned_bytes = 0
        # Account for protected pinned evidence separately so pinned active-episode
        # origins never silently starve or misreport the rolling unpinned budget.
        for _mtime, scan_id, _path, size_bytes in entries:
            if scan_id in preserve_scan_ids:
                protected_count += 1
                protected_bytes += size_bytes

        unpinned_count_budget = (
            max_scans if exclude_pinned_from_count else max(0, max_scans - protected_count)
        )
        unpinned_byte_budget = max(0, max_bytes - protected_bytes)
        for mtime, scan_id, path, size_bytes in entries:
            if scan_id in preserve_scan_ids:
                continue
            too_old = mtime < cutoff_ts
            too_many = unpinned_count >= unpinned_count_budget
            too_large = (unpinned_bytes + size_bytes) > unpinned_byte_budget
            if too_old or too_many or too_large:
                shutil.rmtree(path, ignore_errors=True)
                pruned.append(scan_id)
            else:
                unpinned_count += 1
                unpinned_bytes += size_bytes

        self.last_prune_stats = {
            "protected_count": protected_count,
            "protected_bytes": protected_bytes,
            "unpinned_count": unpinned_count,
            "unpinned_bytes": unpinned_bytes,
            "total_kept_count": protected_count + unpinned_count,
            "total_kept_bytes": protected_bytes + unpinned_bytes,
            "unpinned_count_budget": unpinned_count_budget,
            "unpinned_byte_budget": unpinned_byte_budget,
            "max_bytes": max_bytes,
            "pruned_count": len(pruned),
        }
        return tuple(pruned)

    def _outcome_directory(self, scan_id: str, horizon: int, symbol: str) -> Path:
        validated_id(scan_id)
        if horizon not in (24, 48) or re.fullmatch(r"[A-Z0-9_]{1,80}", symbol) is None:
            raise ValueError("invalid outcome horizon or symbol")
        return self.root / "outcomes" / scan_id / str(horizon) / symbol

    def write_outcome(self, scan_id: str, horizon: int, symbol: str, attempt_id: str, payload: dict[str, Any]) -> None:
        self._write(self._outcome_directory(scan_id, horizon, symbol) / validated_id(attempt_id), payload)

    def outcome_attempts(self, scan_id: str, horizon: int, symbol: str) -> tuple[dict[str, Any], ...]:
        directory = self._outcome_directory(scan_id, horizon, symbol)
        if not directory.exists():
            return ()
        records = []
        for path in directory.iterdir():
            if path.name.startswith(".staging-"):
                continue
            validated_id(path.name)
            payload = self._read(path)
            if not isinstance(payload, dict) or payload.get("attempt_id") != path.name:
                raise ArchiveIntegrityError("invalid outcome attempt")
            records.append(payload)
        return tuple(sorted(records, key=lambda item: (item["observed_at"], item["attempt_id"])))

    def write_summary(self, scan_id: str, horizon: int, summary_id: str, payload: dict[str, Any]) -> None:
        directory = self._outcome_directory(scan_id, horizon, "_SUMMARIES")
        self._write(directory / validated_id(summary_id), payload)
