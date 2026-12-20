"""Offline, backed-up compaction of encrypted review records."""

import hashlib
import os
import re
import shutil
from pathlib import Path
from uuid import uuid4

from simplifi.errors import SimplifiError
from simplifi.journal_store import JournalStore
from simplifi.review_models import Review
from simplifi.reviews import execution_outcomes, load_review, replace_encrypted, review_summary
from simplifi.transaction_rules import digest, load_encrypted, save_encrypted
from simplifi.views.classify import transaction_date


def _reference(confirmation):
    if not isinstance(confirmation, str) or not re.fullmatch(r"[0-9a-f]{64}", confirmation):
        raise SimplifiError("Invalid relationship plan digest")
    return f"plans/{confirmation[:32]}.dpapi"


def archive_plan(directory, plan, confirmation, review):
    """Called under the review lock. Verify the stored copy before publishing its reference."""
    reference = _reference(confirmation)
    if (plan.get("review_id"), plan.get("dataset_id"), plan.get("kind")) != (
        review.id,
        review.current.dataset_id,
        "transaction-relationship-plan",
    ) or digest(plan) != confirmation:
        raise SimplifiError("Embedded relationship plan identity or digest differs")
    path = Path(directory) / reference
    if not path.exists():
        path.parent.mkdir(exist_ok=True)
        replace_encrypted(path, plan)
    if digest(load_encrypted(path)) != confirmation:
        raise SimplifiError("Archived relationship plan digest differs")
    return reference


def _file_digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.digest()


def _historical_additions(directory, review):
    """Prove which rows first entered a rolling review before its date floor."""
    if review.context.get("rolling", {}).get("version") != 1:
        raise SimplifiError("Trimming requires a rolling review")
    history = review.history
    known_floors = {review.current.downloaded_at: review.current.start.isoformat()}
    # A rotation moves the previous sync log into a digest-bound encrypted snapshot.
    marker = next((h for h in reversed(history) if h.get("kind") == "retirement"), None)
    if marker:
        key = marker["archive_digest"]
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            raise SimplifiError("Invalid retirement reference")
        snapshot = load_encrypted(directory / "retired" / (key[:16] + ".dpapi"))
        if (
            digest(snapshot) != key
            or snapshot.get("id") != review.id
            or (snapshot["current"]["dataset_id"] != review.current.dataset_id)
        ):
            raise SimplifiError("Retirement archive verification failed")
        known_floors[snapshot["current"]["downloaded_at"]] = snapshot["current"]["start"]
        history = snapshot["history"] + history

    first_seen = review.context["added_originals"]
    floor = review.current.start.isoformat()
    candidates = set()
    for entry in history:
        if entry.get("kind") != "sync" or not entry.get("modified_after"):
            continue
        # Only infer a legacy window when its timestamp matches the snapshot.
        start = entry.get("window_start") or known_floors.get(entry["started_at"])
        if not start:
            continue
        for tid in entry["added_ids"]:
            day = transaction_date(first_seen.get(tid, {}))
            if day and day < min(start, floor):
                candidates.add(tid)

    protected = set(review.replacements) | set(review.replacements.values())
    protected.update(execution_outcomes(review))
    protected.update(review.context["rolling"]["reviewed_ids"])
    for key in ("import_issues", "sync_issues"):
        protected.update(i.get("transaction_id") for i in review.context.get(key, []))
    for offset in review.context.get("reimbursement_offsets", []):
        protected.update((offset["credit_id"], offset["expense_id"]))
    for d in review.decisions:
        protected.update(d.transaction_ids)
        protected.update(d.offsets.values())
    evidence = {h.get("finding_id") for h in history if h.get("kind") == "evidence"}
    for f in review.findings:
        if f.id in evidence or "analysis" not in f.evidence or "archive_id" in f.evidence:
            protected.update(f.transaction_ids)
    rows = {str(t["id"]): t for t in review.current.transactions}
    removable = {
        tid
        for tid in candidates - protected
        if tid in rows
        and rows[tid] == first_seen[tid]
        and not rows[tid].get("isDeleted")
        and rows[tid].get("state") != "PENDING"
        and (
            rows[tid].get("state") == "CLEARED"
            or not str(rows[tid].get("source", "")).endswith("PENDING")
        )
    }
    # Preserve both sides when a transfer crosses the window boundary.
    for tid, row in rows.items():
        other = str((row.get("transfer") or {}).get("id"))
        if other in rows and not {tid, other} <= removable:
            removable.difference_update((tid, other))
    return removable


def _trim(review, removed):
    wire = review.to_wire()
    wire["current"]["transactions"] = [
        t for t in wire["current"]["transactions"] if str(t["id"]) not in removed
    ]
    for tid in removed:
        del wire["context"]["added_originals"][tid]
    policy = wire["context"]["rolling"]
    for finding in wire["findings"]:
        policy["number_floor"] = max(policy["number_floor"], finding["number"])
        finding["transaction_ids"] = [t for t in finding["transaction_ids"] if t not in removed]
        evidence = finding["evidence"]
        if "reference_transaction_ids" in evidence:
            evidence["reference_transaction_ids"] = [
                t for t in evidence["reference_transaction_ids"] if t not in removed
            ]
    wire["findings"] = [f for f in wire["findings"] if f["transaction_ids"]]
    return Review.model_validate(wire)


def compact_review(directory, *, trim_rolling=False):
    directory = Path(directory)
    source = directory / "review.dpapi"
    with JournalStore(directory / "execution").locked(), JournalStore(directory).locked():
        review = load_review(directory)
        before = source.stat().st_size
        embedded = sum("relationship_plan" in entry for entry in review.history)
        removed = _historical_additions(directory, review) if trim_rolling else set()
        backup = None
        if embedded or removed:
            backup = directory / f"precompact-{uuid4().hex[:16]}.dpapi"
            with source.open("rb") as incoming, backup.open("xb") as outgoing:
                shutil.copyfileobj(incoming, outgoing)
                outgoing.flush()
                os.fsync(outgoing.fileno())
            if _file_digest(source) != _file_digest(backup):
                raise SimplifiError("Encrypted review backup differs")

        history = []
        verified = set()
        for entry in review.history:
            if "relationship_plan" in entry or "relationship_plan_ref" in entry:
                confirmation = entry.get("plan_digest")
                reference = _reference(confirmation)
                if entry.get("relationship_plan_ref", reference) != reference:
                    raise SimplifiError("Unexpected relationship plan reference")
                entry = entry.copy()
                if "relationship_plan" in entry:
                    archive_plan(directory, entry.pop("relationship_plan"), confirmation, review)
                    entry["relationship_plan_ref"] = reference
                elif confirmation not in verified:
                    archived = load_encrypted(directory / reference)
                    if (archived.get("review_id"), archived.get("dataset_id")) != (
                        review.id,
                        review.current.dataset_id,
                    ) or digest(archived) != confirmation:
                        raise SimplifiError(
                            "Referenced relationship plan identity or digest differs"
                        )
                verified.add(confirmation)
            history.append(entry)

        if embedded or removed:
            expected = review.model_copy(update={"history": history})
            if removed:
                expected = _trim(expected, removed)
            staged = directory / f".compact-{uuid4().hex}.dpapi"
            try:
                save_encrypted(staged, expected.to_wire())
                actual = Review.model_validate(load_encrypted(staged))
                if (
                    actual != expected
                    or actual.decisions != review.decisions
                    or actual.original != review.original
                    or (not removed and actual.findings != review.findings)
                    or execution_outcomes(actual) != execution_outcomes(review)
                    or review_summary(actual) != review_summary(expected)
                ):
                    raise SimplifiError("Compacted review verification failed")
                os.replace(staged, source)
                review = actual
            finally:
                staged.unlink(missing_ok=True)
        return {
            "before_bytes": before,
            "after_bytes": source.stat().st_size,
            "backup": str(backup) if backup else None,
            "compacted": embedded,
            "trimmed_transactions": len(removed),
            "verified_plans": len(verified),
            "summary": review_summary(review),
        }
