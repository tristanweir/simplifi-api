"""Read-only sync and offline reanalysis of existing encrypted reviews."""

from datetime import date, datetime, timedelta
from decimal import InvalidOperation
from pathlib import Path

from simplifi.client import read_snapshot, read_transactions
from simplifi.errors import SimplifiError, SimplifiHTTPError
from simplifi.journal_store import JournalStore
from simplifi.reconciliation import amount
from simplifi.review_advice import advice, review_report
from simplifi.review_health import check_journals
from simplifi.review_management import refreshed_wire
from simplifi.review_models import Review
from simplifi.review_preferences import ReviewPreferences, preferences_for
from simplifi.reviews import (
    analyze,
    execution_outcomes,
    load_review,
    now,
    replace_encrypted,
    review_summary,
)
from simplifi.rolling import advance, bank_pending, pending_candidates, seed_history, window_start
from simplifi.transaction_audit import audit_transactions
from simplifi.views.classify import transaction_date


def _analysis_inputs(snapshot):
    return (
        {str(a["id"]): a.get("type") for a in snapshot.accounts},
        {str(c["id"]): (c.get("name"), c.get("isDeleted")) for c in snapshot.categories},
    )


def _validate_transaction(transaction):
    if transaction.get("isDeleted") is not None and type(transaction["isDeleted"]) is not bool:
        raise SimplifiError("Unknown deletion state in sync")
    if not transaction.get("isDeleted"):
        try:
            date.fromisoformat(transaction_date(transaction))
            amount(transaction)
        except (TypeError, ValueError, InvalidOperation):
            raise SimplifiError("Sync contains an invalid transaction date or amount") from None


def _analyzed(review, *, selected=None):
    preferences = preferences_for(review)
    dispositions = {
        (d.finding_id, review.replacements.get(tid, tid)): d.action
        for d in review.decisions
        for tid in d.transaction_ids
    }
    resolved = set(execution_outcomes(review))
    resolved.update(
        tid for (_, tid), action in dispositions.items() if action in {"confirm", "dismiss"}
    )
    resolved.difference_update(
        tid for (_, tid), action in dispositions.items() if action == "unresolved"
    )
    rolling = review.context.get("rolling", {})
    resolved.update(rolling.get("reviewed_ids", []))
    findings = analyze(
        review.current,
        existing=review.findings,
        preferences=preferences,
        resolved_ids=resolved,
        selected_ids=selected,
        merchant_categories=rolling.get("merchant_categories"),
        recommendations=advice(review, selected) if rolling else None,
        number_floor=rolling.get("number_floor", 0),
    )
    entry = {"kind": "analysis", "recorded_at": now(), "finding_count": len(findings)}
    return Review.model_validate(
        {
            **vars(review),
            "findings": findings,
            "history": [*review.history, entry],
            "context": {**review.context, "analysis_at": now()},
        }
    )


def reanalyze_review(directory):
    with JournalStore(Path(directory) / "execution").locked(), JournalStore(directory).locked():
        review = _analyzed(load_review(directory))
        replace_encrypted(Path(directory) / "review.dpapi", review.to_wire())
    return review_summary(review)


def set_review_preferences(directory, value):
    preferences = ReviewPreferences.model_validate(value)
    with JournalStore(Path(directory) / "execution").locked(), JournalStore(directory).locked():
        review = load_review(directory)
        accounts = {str(a["id"]) for a in review.current.accounts}
        accounts.update(
            str(t["accountId"]) for t in review.current.transactions if t.get("accountId")
        )
        categories = {str(c["id"]) for c in review.current.categories}
        selected = set(preferences.account_owners)
        for convention in preferences.conventions:
            selected.update(convention.account_ids)
            if not set(convention.category_ids) <= categories:
                raise SimplifiError("Convention references an unknown category")
        for channel in preferences.payment_channels:
            selected.update(channel.bank_account_ids)
            selected.add(channel.payment_account_id)
        if not selected <= accounts:
            raise SimplifiError("Analysis preferences reference unknown accounts")
        wire = review.to_wire()
        wire["context"]["analysis_preferences"] = preferences.to_wire()
        wire["history"].append(
            {
                "kind": "analysis_preferences",
                "recorded_at": now(),
                "preferences": preferences.to_wire(),
            }
        )
        replace_encrypted(Path(directory) / "review.dpapi", Review.model_validate(wire).to_wire())
    return {"saved": True, "live_changes": False, "reanalyze_required": True}


def _check_absent(client, review, observed, cached, results, issues, *, full, end):
    """Full audits check every absent ID. Deltas only probe aging pending copies."""
    policy = review.context.get("rolling")
    candidates = pending_candidates(review) if policy else set()
    eligible = {
        k
        for k in candidates
        if end - date.fromisoformat(transaction_date(cached[k])) >= timedelta(days=14)
    }
    missing = {tid for tid in cached.keys() - observed.keys() if not cached[tid].get("isDeleted")}
    today = end.isoformat()
    checked = {
        k: v
        for k, v in (policy or {}).get("pending_checked", {}).items()
        if k in eligible and k in missing
    }
    if full:
        targets = sorted(missing)
    else:
        # Bound daily work and give the least recently checked IDs priority.
        targets = sorted(
            (
                k
                for k in missing & eligible
                if checked.get(k) != today and not issues.get(k, {}).get("keep_pending")
            ),
            key=lambda k: (checked.get(k, ""), k),
        )[:40]
    repeated = set()
    if not targets:
        return checked, repeated
    for tid, row in zip(
        targets, read_transactions(client, targets, allow_missing=True), strict=True
    ):
        if tid in eligible:
            checked[tid] = today
        if isinstance(row, SimplifiHTTPError):
            issue = issues.setdefault(
                tid,
                {
                    "transaction_id": tid,
                    "reason": (
                        "Pending record unavailable by ID; awaiting register verification"
                        if tid in eligible
                        else "Record missing from snapshot and exact lookup; investigate without guessing replacement"
                    ),
                },
            )
            if policy and bank_pending(cached[tid]):
                if tid not in candidates:
                    # A full refresh can invalidate an explicit disposition. Do not
                    # let that turn a protected item into a disposable one later.
                    issue["keep_pending"] = True
                elif (
                    tid in eligible
                    and not issue.get("keep_pending")
                    and issue.setdefault("pending_since", today) < today
                ):
                    repeated.add(tid)
            continue
        if str(row.get("id")) != tid:
            raise SimplifiError("Sync lookup returned a different ID")
        _validate_transaction(row)
        results[tid] = row
        issues.pop(tid, None)
    return checked, repeated


def _confirm_absence(client, repeated, cached, observed, params, results, issues):
    """Corroborate exact misses without feeding an expanded register into sync."""
    floor = min(transaction_date(cached[k]) for k in repeated)
    register = observed
    if "modified_after" in params or params["date_on_after"] > floor:
        rows = client.transactions(date_on_after=floor)
        register = {str(t["id"]): t for t in rows}
        if len(register) != len(rows):
            raise SimplifiError("Duplicate IDs in pending verification")
    for tid in repeated & register.keys():
        _validate_transaction(register[tid])
        results[tid] = register[tid]
        issues.pop(tid, None)
    absent = repeated - register.keys()
    if not absent:
        return set()
    # HTTP 400 alone can indicate a broken endpoint. Verify a known posted ID.
    control = next(
        (
            k
            for k, t in register.items()
            if k in cached and t.get("state") == "CLEARED" and not t.get("isDeleted")
        ),
        None,
    )
    if not control:
        return set()
    row = read_transactions(client, [control], allow_missing=True)[0]
    if isinstance(row, SimplifiHTTPError) or row.get("isDeleted"):
        return set()
    if str(row.get("id")) != control:
        raise SimplifiError("Pending verification returned a different ID")
    _validate_transaction(row)
    if row.get("state") != "CLEARED" or row.get("accountId") != register[control].get("accountId"):
        return set()
    return absent


def sync_review(
    client,
    directory,
    *,
    modified_after=None,
    full=False,
    days=None,
    calendar=False,
    report=False,
    journals=(),
    sources=(),
):
    if calendar and days is not None:
        raise SimplifiError("Choose days or calendar lookback, not both")
    if full and modified_after is not None:
        raise SimplifiError("Full sync and modified-after cannot be combined")
    if modified_after is not None:
        if not isinstance(modified_after, str):
            raise SimplifiError("Modified-after must be an ISO timestamp with timezone")
        try:
            stamp = datetime.fromisoformat(modified_after.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ValueError("Timezone required")
        except (TypeError, ValueError):
            raise SimplifiError("Modified-after must be an ISO timestamp with timezone") from None
    with JournalStore(Path(directory) / "execution").locked(), JournalStore(directory).locked():
        review = load_review(directory)
        if client.dataset_id != review.current.dataset_id:
            raise SimplifiError("Dataset differs from review")
        rolling = review.context.get("rolling")
        if report:
            if not rolling:
                raise SimplifiError("Combined reviews require a rolling review")
            if check_journals(directory, journals, review=review)["issues"]:
                raise SimplifiError("Check interrupted executions with health before syncing")
            if sources:
                review = review.model_copy(deep=True)
                seed_history(review, sources)
        if (days is not None or calendar) and rolling is None:
            raise SimplifiError("Lookback applies only to a rolling review")
        cursor = review.context.get("sync_cursor")
        if cursor is None:
            # Older full syncs recorded their start before fetching any pages.
            cursor = next(
                (
                    h["started_at"]
                    for h in reversed(review.history)
                    if h.get("kind") == "sync" and h.get("modified_after") is None
                ),
                None,
            )
        if modified_after is None and not full:
            modified_after = cursor
        started = now()
        start, end = review.current.start, review.current.end
        if rolling is not None:
            if modified_after and modified_after != cursor:
                raise SimplifiError("Use the saved rolling cursor or a full sync")
            end = datetime.fromisoformat(started.replace("Z", "+00:00")).date()
            if cursor:
                saved = datetime.fromisoformat(cursor.replace("Z", "+00:00"))
                if saved.tzinfo is None or saved > datetime.fromisoformat(
                    started.replace("Z", "+00:00")
                ):
                    raise SimplifiError("Invalid or future rolling sync timestamp")
            if end < review.current.end:
                raise SimplifiError("Clock predates the working review")
            lookback = days if calendar or days is not None else rolling["days"]
            start = window_start(end, lookback)
            # A long pause must never create a gap, even for a short lookback.
            start = min(start, review.current.end)
            if start < review.current.start:
                modified_after = None
        cached = {str(t["id"]): t for t in review.current.transactions}
        # Fixed reviews still need the unbounded change feed for moved records.
        # Rolling reviews constrain both modification time and transaction date.
        first, last = start.isoformat(), end.isoformat()
        params = {"date_on_after": first} if rolling is not None or not modified_after else {}
        next_due = rolling.get("next_due") if rolling is not None else None
        if modified_after and (not next_due or next_due > last):
            params["modified_after"] = modified_after
        else:
            # A previously observed future row can become due without a modification.
            # Read this window once without the cursor, retaining normal delta absence rules.
            next_due = None
        rows, categories, accounts = read_snapshot(client, params)
        observed = {str(t["id"]): t for t in rows}
        if len(observed) != len(rows):
            raise SimplifiError("Duplicate transaction IDs in sync")
        results, added = {}, {}
        outside = 0
        for tid, t in observed.items():
            _validate_transaction(t)
            if tid in review.replacements and not t.get("isDeleted"):
                raise SimplifiError(
                    "A previously replaced ID reappeared; investigate before syncing"
                )
            day = transaction_date(t)
            if tid in cached:
                # Always reconcile returned tombstones and known rows, even if moved.
                results[tid] = t
            elif not t.get("isDeleted"):
                if first <= day <= last:
                    added[tid] = t
                elif rolling is not None:
                    outside += 1
                    if day > last and (next_due is None or day < next_due):
                        next_due = day
        issues = {i["transaction_id"]: i.copy() for i in review.context.get("sync_issues", [])}
        for tid, row in observed.items():
            if tid in cached or tid in added or row.get("isDeleted"):
                issues.pop(tid, None)
        checked, repeated = _check_absent(
            client, review, observed, cached, results, issues, full=modified_after is None, end=end
        )
        retired = (
            _confirm_absence(client, repeated, cached, observed, params, results, issues)
            if repeated
            else set()
        )
        newly_missing = issues.keys()
        if rolling is not None:
            newly_missing = newly_missing - {
                i["transaction_id"] for i in review.context.get("sync_issues", [])
            }
        wire, changed = refreshed_wire(review, results, invalidated=newly_missing)
        wire["current"].update(start=start, end=end)
        if rolling is not None:
            policy = wire["context"]["rolling"]
            if calendar or days is not None:
                policy["days"] = days
            if next_due:
                policy["next_due"] = next_due
            else:
                policy.pop("next_due", None)
        wire["current"]["transactions"].extend(added.values())
        wire["current"]["categories"] = categories
        wire["current"]["accounts"] = accounts
        wire["current"]["downloaded_at"] = started
        first_seen = wire["context"].setdefault("added_originals", {})
        original_ids = {str(t["id"]) for t in review.original.transactions}
        for tid, t in added.items():
            if tid not in original_ids:
                first_seen.setdefault(tid, t)
        original_categories = {str(c["id"]) for c in review.original.categories}
        for c in wire["current"]["categories"]:
            if str(c["id"]) not in original_categories:
                wire["context"].setdefault("added_categories", {}).setdefault(str(c["id"]), c)
        # A manually narrowed delta cannot establish coverage across a gap.
        if modified_after is None or (
            cursor
            and datetime.fromisoformat(modified_after.replace("Z", "+00:00"))
            <= datetime.fromisoformat(cursor.replace("Z", "+00:00"))
        ):
            wire["context"]["sync_cursor"] = started
        wire["context"]["sync_issues"] = list(issues.values())
        wire["history"].append(
            {
                "kind": "sync",
                "window_start": first,
                "started_at": started,
                "modified_after": modified_after,
                "added_ids": sorted(added),
                "changed_ids": sorted(changed),
                "issues": list(issues.values()),
            }
        )
        updated = Review.model_validate(wire)
        selected = None
        due = set()
        if rolling is not None:
            due = {
                tid
                for tid, t in cached.items()
                if review.current.end.isoformat() < (transaction_date(t) or "") <= end.isoformat()
            }
            candidates = (set(added) | set(changed) | due) - issues.keys()
            # A new counterpart or another refreshed record may now protect a pending row.
            if retired:
                retired.intersection_update(pending_candidates(updated))
            policy = updated.context["rolling"]
            policy["pending_checked"] = {
                tid: day for tid, day in checked.items() if tid not in retired
            }
            advance(updated, directory, start, end, candidates, retired_pending=retired)
            in_window = {
                str(t["id"])
                for t in updated.current.transactions
                if not t.get("isDeleted") and first <= (transaction_date(t) or "") <= last
            }
            selected = candidates & in_window
            # Balance changes are common and do not affect classification.
            if _analysis_inputs(updated.current) != _analysis_inputs(review.current):
                selected = in_window - issues.keys()
        if selected is None or selected:
            updated = _analyzed(updated, selected=selected)
        else:
            updated = Review.model_validate(vars(updated))
        details = review_report(updated, client, added, changed, due) if report else {}
        details["audit"] = audit_transactions(
            updated,
            previous=cached,
            selected=set(added) | changed | set(newly_missing) | due,
        )
        replace_encrypted(Path(directory) / "review.dpapi", updated.to_wire())
    return {
        **details,
        **(
            {
                "analyzed_candidates": len(selected),
                "received": len(rows),
                "pending_retired": len(retired),
                "ignored_outside_window": outside,
                "date_backfill": bool(modified_after and "modified_after" not in params),
            }
            if rolling is not None
            else {}
        ),
        "added": len(added),
        "changed": len(changed),
        "missing": len(updated.context["sync_issues"]),
        "delta": "modified_after" in params,
        "summary": review_summary(updated),
        "live_changes": False,
        "coverage_warning": (
            "A rolling sync can miss changes outside the window. Use refresh for specific IDs or --full for a cached-record audit."
            if rolling is not None
            else "Delta absence cannot establish deletion; periodically run a full sync."
        )
        if modified_after
        else None,
    }
