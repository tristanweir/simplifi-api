"""Offline review diagnostics. Never return secrets, transaction data or paths."""

import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from simplifi.auth import ACCESS_TOKEN_SKEW_SECONDS, _parse_iso
from simplifi.errors import SimplifiError
from simplifi.journal_store import JournalStore
from simplifi.reviews import load_review
from simplifi.token_store import TokenStore
from simplifi.transaction_rules import digest, load_encrypted

_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, SimplifiError)


def auth_status():
    try:
        tokens = TokenStore().load()
        if not tokens:
            return "missing"
        now = datetime.now(timezone.utc)
        access = _parse_iso(tokens.access_token_expires_at)
        refresh = _parse_iso(tokens.refresh_token_expires_at)
        if (
            tokens.access_token
            and access
            and access > now + timedelta(seconds=ACCESS_TOKEN_SKEW_SECONDS)
        ):
            return "current"
        if tokens.refresh_token and (
            not tokens.refresh_token_expires_at or (refresh and refresh > now)
        ):
            return "refresh_required"
        return "expired_or_unknown"
    except _ERRORS:
        return "unreadable"


def _journal_problem(directory, projected):
    state = JournalStore(directory).read()
    if not state:
        return "missing_checkpoints"
    review_plan = False
    backups = set(directory.glob("backup-*.dpapi"))
    for index, step in enumerate(state.steps):
        backup = directory / f"backup-{index:08d}.dpapi"
        if backup in backups:
            backups.remove(backup)
            record = load_encrypted(backup)
            operation = record["operation"]
            review_plan |= "transaction_id" in operation or "originals" in operation
            if record.get("plan_digest") != state.plan_digest:
                return "backup_mismatch"
        elif step.status != "pending":
            return "missing_backup"
    if backups:
        return "orphan_backup"
    if any(step.status == "dispatched" for step in state.steps):
        return "uncertain_dispatch"
    if any(step.status == "pending" for step in state.steps):
        return "incomplete"
    if review_plan and projected is not None and state.plan_digest not in projected:
        return "unprojected_execution"
    return None


def check_journals(directory, journals=(), *, review=None):
    projected = (
        {h.get("plan_digest") for h in review.history if h.get("kind") == "execution"}
        if review
        else None
    )
    root = Path(directory)
    dirs = {Path(j).resolve() for j in journals}
    for pattern in ("checkpoint-*.dpapi", "backup-????????.dpapi"):
        dirs.update(p.parent.resolve() for p in root.rglob(pattern))
    issues = Counter()
    for path in dirs:
        try:
            problem = _journal_problem(path, projected)
        except _ERRORS:
            problem = "unreadable_journal"
        if problem:
            issues[problem] += 1
    return {"checked": len(dirs), "issues": dict(issues)}


def _archive_valid(directory, review, key, folder):
    if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{64}", key):
        return False
    filename = key[: 16 if folder == "retired" else 32] + ".dpapi"
    try:
        saved = load_encrypted(directory / folder / filename)
        if digest(saved) != key:
            return False
        if folder == "retired":
            return (
                saved["id"] == review.id
                and saved["current"]["dataset_id"] == review.current.dataset_id
            )
        return saved["review_id"] == review.id and saved["dataset_id"] == review.current.dataset_id
    except _ERRORS:
        return False


def _cache_issues(directory, review):
    counts = Counter()
    originals = {str(t["id"]) for t in review.original.transactions} | set(
        review.context.get("added_originals", {})
    )
    current = {str(t["id"]) for t in review.current.transactions}
    counts["missing_originals"] = len(current - originals - set(review.replacements.values()))
    active = {f.id for f in review.findings}
    counts["orphan_findings"] = sum(
        review.replacements.get(tid, tid) not in current
        for f in review.findings
        for tid in f.transaction_ids
    )
    counts["orphan_evidence"] = sum(
        h.get("kind") == "evidence" and h.get("finding_id") not in active for h in review.history
    )
    counts["missing_records"] = len(review.context.get("sync_issues", []))
    counts["import_gaps"] = len(review.context.get("import_issues", []))
    if review.current.start > review.current.end:
        counts["invalid_window"] += 1
    cursor = review.context.get("sync_cursor")
    if cursor:
        stamp = _parse_iso(cursor)
        if not stamp or stamp > datetime.now(timezone.utc):
            counts["invalid_cursor"] += 1
    refs = set()
    for h in [*review.history, *review.context.get("pending_retirements", [])]:
        if "archive_digest" in h:
            refs.add(("retired", h["archive_digest"]))
        if "relationship_plan_ref" in h:
            key = h.get("plan_digest", "")
            if h["relationship_plan_ref"] != f"plans/{key[:32]}.dpapi":
                counts["invalid_reference"] += 1
            refs.add(("plans", key))
    for folder, key in refs:
        if not _archive_valid(directory, review, key, folder):
            counts["invalid_archive"] += 1
    return dict(+counts)


def health(directory, *, journals=()):
    directory = Path(directory)
    auth = auth_status()
    review = None
    try:
        review = load_review(directory)
        issues = _cache_issues(directory, review)
    except _ERRORS:
        issues = {"invalid_review": 1}
    journal = check_journals(directory, journals, review=review)
    return {
        "ok": not issues and not journal["issues"] and auth in {"current", "refresh_required"},
        "auth_cache": auth,
        "cache_issues": issues,
        "journals": journal,
        "live_changes": False,
    }
