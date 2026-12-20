"""Offline handoff from immutable annual reviews to an independent working set."""

import itertools
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from simplifi.errors import SimplifiError
from simplifi.reconciliation import investment_activity
from simplifi.review_advice import remember
from simplifi.review_management import REFRESH_NOTE
from simplifi.review_models import Review, Snapshot
from simplifi.review_preferences import ReviewPreferences, normalize, preferences_for
from simplifi.reviews import (
    create_review,
    execution_outcomes,
    load_review,
    ordinary,
    review_summary,
)
from simplifi.transaction_rules import digest, load_encrypted, save_encrypted
from simplifi.views.classify import transaction_date, transaction_payee

_PENDING_SOURCES = {
    "QCS_REFRESH_BANK_PENDING",
    "USER_OWNED_BANK_PENDING",
    "SCHEDULED_TRANSACTION_PENDING",
}


def bank_pending(row):
    return row.get("state") == "PENDING" and row.get("source") in _PENDING_SOURCES


def pending_candidates(review):
    """Only disposable pending copies, never posted records or user decisions."""
    accounts = {str(a["id"]): a for a in review.current.accounts}
    eligible = {
        str(t["id"])
        for t in review.current.transactions
        if bank_pending(t)
        and ordinary(t)
        and not t.get("splits")
        and not investment_activity(t, accounts)
        and transaction_date(t)
    }
    if not eligible:
        return eligible
    protected = set(review.replacements) | set(review.replacements.values())
    protected.update(execution_outcomes(review))
    protected.update(review.context["rolling"]["reviewed_ids"])
    protected.update(i.get("transaction_id") for i in review.context.get("import_issues", []))
    protected.update(
        o[k]
        for o in review.context.get("reimbursement_offsets", [])
        for k in ("credit_id", "expense_id")
    )
    protected.update(str((t.get("transfer") or {}).get("id")) for t in review.current.transactions)
    for d in review.decisions:
        if d.action != "unresolved" or d.note != REFRESH_NOTE:
            protected.update(d.transaction_ids)
        protected.update(d.offsets.values())
    return eligible - protected


def window_start(day, days=None):
    if days is None:
        return (day.replace(day=1) - timedelta(days=1)).replace(day=1)
    if type(days) is not int or days <= 0 or days > day.toordinal():
        raise SimplifiError("Use a positive lookback in days")
    return day - timedelta(days=days - 1)


def _preferences(reviews):
    # Explicit settings override legacy hints. Never infer account ownership from amounts.
    merged = ReviewPreferences().to_wire()
    conventions = {}
    for review in reviews:
        prefs = preferences_for(review).to_wire()
        for key in ("account_owners", "payee_aliases", "statement_aliases"):
            for name, value in prefs[key].items():
                if name in merged[key] and merged[key][name] != value:
                    raise SimplifiError("Conflicting preferences in source reviews")
                merged[key][name] = value
        for item in prefs["conventions"]:
            if conventions.setdefault(item["id"], item) != item:
                raise SimplifiError("Conflicting convention IDs in source reviews")
        for item in prefs["payment_channels"]:
            if item not in merged["payment_channels"]:
                merged["payment_channels"].append(item)
    merged["conventions"] = list(conventions.values())
    return ReviewPreferences.model_validate(merged).to_wire()


def learn_categories(review, policy):
    """Only exact, unambiguous account/payee matches can generate suggestions."""
    known = policy["merchant_categories"]
    examples = policy.setdefault("examples", {})
    accounts = {str(a["id"]): a for a in review.current.accounts}
    outcomes = execution_outcomes(review)
    current = {str(t["id"]): t for t in review.current.transactions}
    blocked = {
        i.get("transaction_id")
        for k in ("sync_issues", "import_issues")
        for i in review.context.get(k, [])
    }
    blocked.update(
        review.replacements.get(t, t)
        for d in review.decisions
        if d.action == "unresolved"
        for t in d.transaction_ids
    )
    for tid in blocked:
        prior = examples.pop(digest(tid), None)
        if prior:
            known.pop(digest([prior["account"], prior["merchant"]]), None)
    for d in review.decisions:
        if d.action not in {"confirm", "category"}:
            continue
        for source in d.transaction_ids:
            tid = review.replacements.get(source, source)
            row = current.get(tid)
            if (
                not row
                or tid in blocked
                or source in blocked
                or not ordinary(row)
                or investment_activity(row, accounts)
                or row.get("state") == "PENDING"
            ):
                continue
            coa = row["coa"]
            if coa["type"] != "CATEGORY" or not coa.get("id") or not row.get("accountId"):
                continue
            category = str(coa["id"])
            if d.action == "category" and (
                tid not in outcomes or d.exceptions.get(source, d.category_id) != category
            ):
                continue
            name = normalize(transaction_payee(row))
            if not name or name == "(unknown)":
                continue
            key = digest([str(row["accountId"]), name])
            remember(
                examples, row, category, d.action == "category" and outcomes.get(tid) == "changed"
            )
            values = known.setdefault(key, [])
            if category not in values:
                values.append(category)


def seed_history(review, sources):
    """Opt-in upgrade for pre-existing rolling reviews using their exact sources."""
    policy = review.context["rolling"]
    archives = {a["review_id"]: a["digest"] for a in policy["archives"]}
    for path in sources:
        source = load_review(path)
        if source.current.dataset_id != review.current.dataset_id or archives.get(
            source.id
        ) != digest(source.to_wire()):
            raise SimplifiError("Learning source differs from the original handoff")
        learn_categories(source, policy)


def _dispositions(review):
    return {(d.finding_id, tid): d for d in review.decisions for tid in d.transaction_ids}


def _matches_decision(d, source, row):
    if not row or row.get("isDeleted"):
        return False
    if d.action == "category" and (
        (row.get("coa") or {}).get("type") != "CATEGORY"
        or str(row["coa"].get("id")) != d.exceptions.get(source, d.category_id)
    ):
        return False
    if d.action == "transfer" and (
        row.get("coa") != {"type": "BALANCE_ADJUSTMENT", "id": "2"}
        or (row["amount"] > 0) != d.incoming
    ):
        return False
    return all(row.get(k, False) is v for k, v in d.exclusions.items()) and all(
        row.get(k) == v for k, v in d.text_changes.items()
    )


def _open(review):
    decisions = _dispositions(review)
    rows = {str(t["id"]): t for t in review.current.transactions}
    outcomes = execution_outcomes(review)
    for finding in review.findings:
        for tid in finding.transaction_ids:
            d = decisions.get((finding.id, tid))
            mapped = review.replacements.get(tid, tid)
            if (
                d is None
                or d.action == "unresolved"
                or (
                    d.action not in {"confirm", "dismiss"}
                    and (mapped not in outcomes or not _matches_decision(d, tid, rows.get(mapped)))
                )
            ):
                yield finding, tid, d


def start_rolling(directory, sources, *, days=None):
    """Build once, offline. No journal, executable approval or client is inherited."""
    directory = Path(directory)
    if directory.exists() and any(directory.iterdir()):
        raise SimplifiError("Use an empty destination for the rolling review")
    if not sources:
        raise SimplifiError("Select at least one source review")
    archives = sorted((load_review(p) for p in sources), key=lambda r: r.current.start)
    newest = archives[-1].current
    if any("rolling" in r.context or r.current.dataset_id != newest.dataset_id for r in archives):
        raise SimplifiError("Use fixed reviews from one dataset")
    if len({r.id for r in archives}) != len(archives):
        raise SimplifiError("Duplicate archive identity")
    if any(a.current.end >= b.current.start for a, b in itertools.pairwise(archives)):
        raise SimplifiError("Source review periods overlap")
    cursor = archives[-1].context.get("sync_cursor") or newest.downloaded_at
    stamp = datetime.fromisoformat(cursor.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise SimplifiError("Source timestamp needs a timezone")
    end = min(stamp.date(), newest.end)
    start = window_start(end, days)
    if end < newest.start:
        raise SimplifiError("Source has no elapsed review period")

    rolling = {
        "version": 1,
        "days": days,
        "archives": [],
        "merchant_categories": {},
        "backlog": [],
        "number_floor": max((f.number for r in archives for f in r.findings), default=0),
    }
    rolling["reviewed_ids"] = []
    context = {
        "rolling": rolling,
        "analysis_preferences": _preferences(archives),
        "sync_issues": [],
        "import_issues": [],
        "added_originals": {},
        "reimbursement_offsets": [],
    }
    # A later window extending beyond source coverage needs a date-based backfill.
    if (
        newest.start <= start
        and newest.end >= stamp.date()
        and archives[-1].context.get("sync_cursor")
    ):
        context["sync_cursor"] = cursor
    current, findings, decisions, history, replacements = {}, [], [], [], {}
    for review in archives:
        rolling["archives"].append(
            {
                "review_id": review.id,
                "start": review.current.start.isoformat(),
                "end": review.current.end.isoformat(),
                "digest": digest(review.to_wire()),
            }
        )
        for key in ("private_account_context", "escrow_budgeting"):
            if key in review.context:
                context[key] = review.context[key]
        learn_categories(review, rolling)
        rows = {str(t["id"]): t for t in review.current.transactions}
        originals = {
            **review.context.get("added_originals", {}),
            **{str(t["id"]): t for t in review.original.transactions},
        }
        keep = set()
        for tid, t in rows.items():
            day = transaction_date(t) or ""
            if start.isoformat() <= day <= end.isoformat():
                keep.add(tid)
            elif day > end.isoformat() and not t.get("isDeleted"):
                rolling["next_due"] = min(rolling.get("next_due", day), day)
        keep.update(
            tid
            for tid, t in rows.items()
            if bank_pending(t) or t.get("source") == "QCS_REFRESH_BANK_PENDING"
        )
        keep.update(i["transaction_id"] for i in review.context.get("sync_issues", []))
        keep.update(i.get("transaction_id") for i in review.context.get("import_issues", []))
        for offset in review.context.get("reimbursement_offsets", []):
            keep.update([offset["credit_id"], offset["expense_id"]])
            context["reimbursement_offsets"].append(offset)
        pending = list(_open(review))
        closed = set(execution_outcomes(review))
        closed.update(
            review.replacements.get(t, t)
            for d in review.decisions
            if d.action in {"dismiss", "confirm"}
            for t in d.transaction_ids
        )
        closed.difference_update(review.replacements.get(t, t) for _, t, _ in pending)
        rolling["reviewed_ids"].extend(sorted(closed & keep))
        keep.update(review.replacements.get(tid, tid) for _, tid, d in pending if d)
        remap, numbers, grouped, notes = {}, {}, {}, {}
        for f, tid, d in pending:
            mapped = review.replacements.get(tid, tid)
            if mapped not in keep and tid not in keep:
                rolling["backlog"].append(
                    {"review_id": review.id, "number": f.number, "transaction_id": tid}
                )
                continue
            keep.add(mapped)
            if f.id not in grouped:
                number = f.number
                if review is not archives[-1]:
                    rolling["number_floor"] += 1
                    number = rolling["number_floor"]
                numbers[f.number] = number
                remap[f.id] = digest([review.id, f.id])
                grouped[f.id] = dict(
                    f.to_wire(),
                    id=remap[f.id],
                    number=number,
                    transaction_ids=[],
                    evidence={**f.evidence, "archive_id": review.id, "archive_number": f.number},
                )
            grouped[f.id]["transaction_ids"].append(tid)
            if d:
                note = (
                    d.note
                    if d.action == "unresolved"
                    else (
                        "Unverified archived decision. Inspect the original journal before replanning. "
                        + d.note
                    )
                )
                notes.setdefault((f.id, note), []).append(tid)
        findings.extend(grouped.values())
        for (fid, note), tids in notes.items():
            decisions.append(
                {
                    "id": uuid4().hex,
                    "finding_id": remap[fid],
                    "transaction_ids": tids,
                    "action": "unresolved",
                    "note": note,
                }
            )
        for h in review.history:
            if h.get("kind") == "evidence" and h.get("finding_id") in remap:
                history.append({**h, "finding_id": remap[h["finding_id"]]})
        for key in ("sync_issues", "import_issues"):
            for issue in review.context.get(key, []):
                copy = dict(issue)
                if "finding" in copy:
                    copy["finding"] = numbers.get(copy["finding"], copy["finding"])
                context[key].append(copy)
        if current.keys() & (keep & rows.keys()):
            raise SimplifiError("Duplicate active record across archives")
        current.update({tid: row for tid, row in rows.items() if tid in keep})
        for old, new in review.replacements.items():
            if new in keep:
                replacements[old] = new
                keep.add(old)
        context["added_originals"].update({tid: t for tid, t in originals.items() if tid in keep})
    context["used_reimbursement_expense_ids"] = sorted(
        {o["expense_id"] for o in context["reimbursement_offsets"]}
    )
    empty = Snapshot(
        dataset_id=newest.dataset_id,
        start=start,
        end=end,
        downloaded_at=cursor,
        transactions=[],
        categories=newest.categories,
        accounts=newest.accounts,
    )
    active = Review(
        id=uuid4().hex,
        original=empty,
        current=empty.model_copy(update={"transactions": list(current.values())}),
        findings=findings,
        decisions=decisions,
        history=history,
        context=context,
        replacements=replacements,
    )
    # The empty immutable snapshot is a manifest. Each retained row has separate
    # first-seen evidence, including rows whose ID changed after a verified edit.
    missing = current.keys() - context["added_originals"].keys() - set(replacements.values())
    if missing:
        raise SimplifiError("Active transaction is missing original evidence")
    create_review(directory, active)
    return review_summary(active)


def advance(review, directory, start, end, selected, *, retired_pending=frozenset()):
    """Retire only closed rows. Preserve a complete encrypted recovery point first."""
    rolling = review.context["rolling"]
    if rolling["version"] != 1:
        raise SimplifiError("Unsupported rolling review version")
    learn_categories(review, rolling)
    keep = set(selected)
    keep.update(review.replacements.get(tid, tid) for _, tid, _ in _open(review))
    for key in ("import_issues", "sync_issues"):
        for i in review.context.get(key, []):
            tid = i.get("transaction_id")
            keep.add(review.replacements.get(tid, tid))
    for o in review.context.get("reimbursement_offsets", []):
        keep.update([o["credit_id"], o["expense_id"]])
    for d in review.decisions:
        keep.update(d.offsets.values())
    for t in review.current.transactions:
        if (
            (transaction_date(t) or "") >= start.isoformat()
            or bank_pending(t)
            or t.get("source") == "QCS_REFRESH_BANK_PENDING"
        ):
            keep.add(str(t["id"]))
    # A linked counterpart can legitimately be older than the rolling window.
    pairs = [
        (str(t["id"]), str(t["transfer"]["id"]))
        for t in review.current.transactions
        if (t.get("transfer") or {}).get("id")
    ]
    # Keep whole decision groups for any active member, including in-flight plans.
    while True:
        count = len(keep)
        for a, b in pairs:
            if a in keep or b in keep:
                keep.update((a, b))
        for d in review.decisions:
            members = {review.replacements.get(t, t) for t in d.transaction_ids}
            if members & keep:
                keep.update(members)
        if len(keep) == count:
            break
    keep.difference_update(retired_pending)
    rows = [t for t in review.current.transactions if str(t["id"]) in keep]
    if len(rows) == len(review.current.transactions):
        return
    wire = review.to_wire()
    key = digest(wire)
    archive = Path(directory) / "retired" / (key[:16] + ".dpapi")
    if not archive.exists():
        save_encrypted(archive, wire)
    if digest(load_encrypted(archive)) != key:
        raise SimplifiError("Retirement archive verification failed")
    if retired_pending:
        review.context["sync_issues"] = [
            i for i in review.context["sync_issues"] if i["transaction_id"] not in retired_pending
        ]
        review.context.setdefault("pending_retirements", []).append(
            {
                "archive_digest": key,
                "recorded_at": review.current.downloaded_at,
                "count": len(retired_pending),
                "reason": "Repeated failed exact reads and register absence with positive control.",
            }
        )
        # A refresh can create one automatic note for multiple missing rows.
        for d in review.decisions:
            if retired_pending.intersection(d.transaction_ids):
                if d.action != "unresolved" or d.note != REFRESH_NOTE:
                    raise SimplifiError("Pending retirement would discard a decision")
                d.transaction_ids[:] = [
                    tid for tid in d.transaction_ids if tid not in retired_pending
                ]
        review.decisions[:] = [d for d in review.decisions if d.transaction_ids]
    review.current.transactions[:] = rows
    for old, new in list(review.replacements.items()):
        if new in keep:
            keep.add(old)
        else:
            del review.replacements[old]
    seen = review.context["added_originals"]
    review.context["added_originals"] = {tid: t for tid, t in seen.items() if tid in keep}
    rolling["reviewed_ids"] = sorted(set(rolling["reviewed_ids"]) & keep)
    rolling["number_floor"] = max([rolling["number_floor"]] + [f.number for f in review.findings])
    for f in review.findings:
        f.transaction_ids[:] = [tid for tid in f.transaction_ids if tid in keep]
        if retired_pending and "reference_transaction_ids" in f.evidence:
            f.evidence["reference_transaction_ids"] = [
                tid for tid in f.evidence["reference_transaction_ids"] if tid not in retired_pending
            ]
    review.findings[:] = [f for f in review.findings if f.transaction_ids]
    review.decisions[:] = [d for d in review.decisions if set(d.transaction_ids) <= keep]
    # Only active evidence and the latest outcome of each retained row are needed.
    outcomes = {tid: v for tid, v in execution_outcomes(review).items() if tid in keep}
    active = {f.id for f in review.findings}
    retained = []
    for h in review.history:
        if h.get("kind") == "evidence" and h.get("finding_id") in active:
            retained.append(h)
        elif h.get("plan_digest") or h.get("receipt_digest"):
            retained.append(
                {
                    k: v
                    for k, v in h.items()
                    if k
                    in {
                        "kind",
                        "plan_digest",
                        "receipt_digest",
                        "relationship_plan_ref",
                        "verified_at",
                    }
                }
            )
    review.history[:] = retained
    review.history.append({"kind": "retirement", "archive_digest": key, "through": end.isoformat()})
    if outcomes:
        review.history.append({"kind": "execution", "outcomes": outcomes})
