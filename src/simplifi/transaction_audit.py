"""Offline evidence only. No client, plan creation, or persisted match decisions."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from simplifi.errors import SimplifiError
from simplifi.reconciliation import (
    amount,
    currency_of,
    investment_activity,
    ownership,
    payment_targets,
    points_to,
)
from simplifi.review_models import Review
from simplifi.review_preferences import normalize, preferences_for
from simplifi.views.classify import transaction_date, transaction_payee


@dataclass(frozen=True)
class _Entry:
    row: dict
    account: str
    value: Decimal
    day: date
    currency: str | None

    @property
    def pending(self):
        return self.row.get("state") == "PENDING"

    @property
    def statement(self):
        cp = self.row.get("cpData") or {}
        return normalize(cp.get("payee") or transaction_payee(self.row))

    @property
    def key(self):
        return self.account, self.currency, self.value, self.statement


def _entry(row, accounts):
    if not row.get("accountId"):
        return None
    try:
        return _Entry(
            row,
            str(row["accountId"]),
            amount(row),
            date.fromisoformat(transaction_date(row)),
            currency_of(row, accounts),
        )
    except (ValueError, TypeError, InvalidOperation):
        return None


def _eligible(entry, accounts, end):
    row = entry.row
    return (
        row.get("type") == "CASH_FLOW"
        and not row.get("split")
        and not row.get("splits")
        and not investment_activity(row, accounts)
        and entry.day <= end
        and row.get("source") != "SCHEDULED_TRANSACTION_SKIPPED"
        and not (entry.pending and row.get("source") == "SCHEDULED_TRANSACTION")
    )


def _link(row):
    return str((row.get("transfer") or {}).get("id") or "")


def _transfers(active, absent, emit):
    for tid, entry in active.items():
        other = _link(entry.row)
        if not other:
            if (entry.row.get("coa") or {}).get("type") == "ACCOUNT":
                emit("missing_transfer_reference", [tid])
            continue
        peer = active.get(other)
        if not peer:
            emit(
                "broken_transfer" if other in absent else "unverified_transfer",
                [tid, other],
                reason="counterpart unavailable"
                if other in absent
                else "counterpart outside usable cache",
            )
            continue
        if _link(peer.row) == tid and other < tid:
            continue
        problems = []
        if entry.account == peer.account or not (
            points_to(entry.row, peer.row) and points_to(peer.row, entry.row)
        ):
            problems.append("account or reciprocal reference")
        if not entry.value or entry.value != -peer.value:
            problems.append("amount or sign")
        if entry.currency and peer.currency and entry.currency != peer.currency:
            problems.append("currency")
        if problems:
            emit("broken_transfer", sorted({tid, other}), reason=", ".join(problems))


def _posted_checks(active, pending, days, emit):
    by_source, by_charge, by_pending = defaultdict(list), defaultdict(list), defaultdict(list)
    possible_posts = defaultdict(list)
    for tid, entry in active.items():
        if entry.pending or not entry.value:
            continue
        cp = entry.row.get("cpData") or {}
        if cp.get("id"):
            by_source[entry.account, str(cp["id"])].append(tid)
        if cp.get("cpPendingId"):
            by_pending[entry.account, str(cp["cpPendingId"])].append(tid)
        if entry.statement and entry.statement != "(unknown)":
            by_charge[entry.key, entry.day].append(tid)
            if not cp.get("cpPendingId"):
                possible_posts[entry.key].append(tid)

    seen = set()
    for groups, basis in ((by_source, "same_source_id"), (by_charge, "same_day_amount_statement")):
        for ids in groups.values():
            if len(ids) > 1 and tuple(ids) not in seen:
                emit("possible_duplicate", sorted(ids), basis=basis)
                seen.add(tuple(ids))

    for tid, entry in pending.items():
        cp_id = (entry.row.get("cpData") or {}).get("id")
        refs = {tid}
        if cp_id:
            refs.add(str(cp_id))
        matches = {p for ref in refs for p in by_pending.get((entry.account, ref), [])}
        basis = "pending_reference"
        if not matches and cp_id:
            matches = set(by_source.get((entry.account, str(cp_id)), []))
            basis = "same_source_id"
        if not matches and entry.value:
            basis = "amount_statement_window"
            matches = {
                p
                for p in possible_posts.get(entry.key, ())
                if abs((active[p].day - entry.day).days) <= days
            }
        if matches:
            emit(
                "pending_to_posted",
                [tid, *sorted(matches)],
                basis=basis,
                amount_changed=any(active[p].value != entry.value for p in matches),
            )


def _coverage(bank, wallet, transfer):
    result = {}
    for label, field in (
        ("reports", "isExcludedFromReports"),
        ("spending_plan", "isExcludedFromF2S"),
    ):
        a, b = (r.get(field, False) for r in (bank, wallet))
        if type(a) is not bool or type(b) is not bool:
            status = "unknown"
        elif transfer:
            status = "both_excluded" if a and b else "transfer_included"
        elif a:
            status = "both_excluded" if b else "wallet_only"
        else:
            status = "bank_only" if b else "double_counted"
        result[label] = status
    return result


def _payments(active, prefs, days, emit):
    wallets = {c.payment_account_id for c in prefs.payment_channels}
    if not wallets:
        return
    by_amount = defaultdict(list)
    for tid, e in active.items():
        if e.account in wallets and e.value:
            by_amount[e.account, abs(e.value)].append(tid)

    candidates, reverse = defaultdict(set), defaultdict(set)
    for tid, bank in active.items():
        if not bank.value:
            continue
        targets = payment_targets(bank.row, prefs)
        if not targets:
            continue
        allowed = {w for w in targets if ownership(bank.account, w, prefs) != "different"}
        if not allowed:
            emit("owner_mismatch", [tid], wallet_accounts=sorted(targets))
            continue
        for account in allowed:
            for wid in by_amount.get((account, abs(bank.value)), []):
                wallet = active[wid]
                if bank.value > 0 and wallet.value > 0:
                    continue
                if abs((wallet.day - bank.day).days) > days:
                    continue
                if bank.currency and wallet.currency and bank.currency != wallet.currency:
                    continue
                candidates[tid].add(wid)
                reverse[wid].add(tid)
        if tid not in candidates:
            emit("missing_wallet_counterpart", [tid], wallet_accounts=sorted(allowed))

    for tid, matches in candidates.items():
        bank = active[tid]
        competitors = set().union(*(reverse[w] for w in matches)) - {tid}
        if len(matches) > 1 or competitors:
            emit(
                "ambiguous_payment",
                [tid, *sorted(matches), *sorted(competitors)],
                wallet_ids=sorted(matches),
                competing_bank_ids=sorted(competitors),
            )
            continue
        wid = next(iter(matches))
        wallet = active[wid]
        transfer = bank.value == -wallet.value
        linked = transfer and points_to(bank.row, wallet.row) and points_to(wallet.row, bank.row)
        warnings = []
        if bank.pending or wallet.pending:
            warnings.append("pending")
        if not bank.currency or not wallet.currency:
            warnings.append("currency_unverified")
        if ownership(bank.account, wallet.account, prefs) == "unverified":
            warnings.append("ownership_unverified")
        if not linked and (_link(bank.row) or _link(wallet.row)):
            warnings.append("conflicting_link")
        if transfer and not linked:
            warnings.append("unverified_transfer")
        if not transfer and (wallet.row.get("coa") or {}).get("type") in {
            "ACCOUNT",
            "BALANCE_ADJUSTMENT",
            "TRANSFER",
        }:
            warnings.append("check_wallet_category")
        coverage = _coverage(bank.row, wallet.row, transfer)
        expected = "both_excluded" if transfer else "wallet_only"
        if any(value != expected for value in coverage.values()):
            warnings.append("check_exclusions")
        emit(
            "payment_transfer" if transfer else "bank_funded_payment",
            [tid, wid],
            days=(wallet.day - bank.day).days,
            linked=linked,
            warnings=warnings,
            **coverage,
        )

    # An ordinary wallet purchase may have used an existing balance.
    for wid, wallet in active.items():
        if wallet.account not in wallets or wid in reverse:
            continue
        coa = wallet.row.get("coa") or {}
        if coa.get("type") == "ACCOUNT" and any(
            c.payment_account_id == wallet.account and str(coa.get("id")) in c.bank_account_ids
            for c in prefs.payment_channels
        ):
            emit("missing_bank_counterpart", [wid])


def audit_transactions(review: Review, *, days=7, previous=None, selected=None):
    """Compare with the pre-sync cache, or first-seen evidence for an offline audit."""
    if type(days) is not int or not 0 <= days <= 366:
        raise SimplifiError("Date window must be between 0 and 366 days")
    prefs = preferences_for(review)
    result = {
        "automatic_action": False,
        "payment_channels": len(prefs.payment_channels),
        "scope": "changes" if selected is not None else "cache",
        "days": days,
        "findings": [],
        "transactions": {},
    }
    if selected is not None and not selected:
        return result
    accounts = {str(a["id"]): a for a in review.current.accounts}
    rows = {str(t["id"]): t for t in review.current.transactions}
    if previous is None:
        previous = {str(t["id"]): t for t in review.original.transactions}
        previous.update(review.context.get("added_originals", {}))
    missing = {i["transaction_id"] for i in review.context.get("sync_issues", [])}
    # Rotation archives closed rows. Only compare complete offline snapshots for
    # holes in the cache, never a delta response or a pre-rotation ID list.
    gaps = previous.keys() - rows.keys() - review.replacements.keys() if selected is None else set()
    absent = missing | gaps | {k for k, t in rows.items() if t.get("isDeleted")}
    evidence, findings = result["transactions"], result["findings"]

    def emit(kind, ids, **detail):
        if selected is not None and selected.isdisjoint(ids):
            return
        findings.append({"kind": kind, "transaction_ids": ids, **detail})
        for key in ids:
            if key in evidence:
                continue
            t = (previous.get(key) if key in absent else None) or rows.get(key)
            if not t:
                continue
            account = str(t.get("accountId"))
            defaults = accounts.get(account, {})
            evidence[key] = {
                "date": transaction_date(t),
                "payee": transaction_payee(t),
                "amount": str(t.get("amount")),
                "account_id": account,
                "currency": currency_of(t, accounts),
                "owner": prefs.account_owners.get(account),
                "state": t.get("state"),
                "unavailable": key in absent,
                "reports_excluded": t.get("isExcludedFromReports", False),
                "spending_excluded": t.get("isExcludedFromF2S", False),
                "account_reports_excluded": defaults.get("isExcludedFromReports"),
                "account_budgets_excluded": defaults.get("isExcludedFromBudgets"),
            }

    for tid in sorted(gaps):
        emit("cache_gap", [tid])
    active, cash, pending = {}, {}, {}
    for tid, row in rows.items():
        if tid in review.replacements:
            continue
        old = previous.get(tid)
        before = (
            _entry(old, accounts)
            if old and (selected is None or tid in selected or tid in absent)
            else None
        )
        if tid in absent:
            if before and before.pending and _eligible(before, accounts, review.current.end):
                pending[tid] = before
            emit("missing_transaction" if tid in missing else "deleted_transaction", [tid])
            continue
        entry = _entry(row, accounts)
        if not entry:
            emit("incomplete_record", [tid])
            continue
        active[tid] = entry
        if before and not old.get("isDeleted"):
            if before.pending and not entry.pending:
                emit(
                    "pending_to_posted",
                    [tid],
                    basis="same_id",
                    previous_amount=str(before.value),
                    amount_changed=before.value != entry.value,
                )
            elif before.value != entry.value:
                emit("amount_changed", [tid], previous_amount=str(before.value))
            if _link(old) and _link(old) != _link(row):
                emit(
                    "transfer_link_changed" if _link(row) else "transfer_link_removed",
                    [tid, _link(old)],
                    current_counterpart=_link(row) or None,
                )
        if not _eligible(entry, accounts, review.current.end):
            continue
        cash[tid] = entry
        if entry.pending:
            pending[tid] = entry
        cp = row.get("cpData") or {}
        if cp.get("amount") is not None and (
            not cp.get("currency") or cp["currency"] == entry.currency
        ):
            try:
                original = amount(cp)
            except (ValueError, TypeError, InvalidOperation):
                emit("invalid_statement_amount", [tid])
            else:
                if original != entry.value:
                    emit("statement_amount_mismatch", [tid], statement_amount=str(original))
    _transfers(active, absent, emit)
    _posted_checks(cash, pending, days, emit)
    _payments(cash, prefs, days, emit)
    return result
