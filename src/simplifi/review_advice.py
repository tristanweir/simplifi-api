"""Local category evidence and conservative, future-only rule proposals."""

from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from itertools import pairwise

from simplifi.reconciliation import amount, investment_activity
from simplifi.review_preferences import normalize, preferences_for
from simplifi.rule_preview import _other_conditions
from simplifi.transaction_rules import digest
from simplifi.views.classify import transaction_date, transaction_payee


def statement(row):
    return str((row.get("cpData") or {}).get("payee") or "").strip()


def _features(row):
    day = transaction_date(row)
    name = normalize(transaction_payee(row))
    if not day or not row.get("accountId") or name in {"", "(unknown)"}:
        return None
    try:
        value = amount(row)
        date.fromisoformat(day)
    except (ValueError, InvalidOperation):
        return None
    if not value:
        return None
    return {
        "account": str(row["accountId"]),
        "merchant": name,
        "statement": statement(row),
        "date": day,
        "amount": str(value),
    }


def remember(examples, row, category, corrected):
    features = _features(row)
    if not features or row.get("state") == "PENDING":
        return
    key = digest(str(row["id"]))
    prior = examples.get(key, {})
    examples[key] = {
        **features,
        "category": category,
        "corrected": corrected
        or (prior.get("category") == category and prior.get("corrected", False)),
    }


def _cadence(days, target):
    dates = sorted({date.fromisoformat(s) for s in days} | {date.fromisoformat(target)})
    if len(dates) < 3:
        return None
    gaps = [(b - a).days for a, b in pairwise(dates)]
    for name, lo, hi in (("weekly", 6, 8), ("fortnightly", 13, 15), ("monthly", 26, 33)):
        if all(lo <= g <= hi for g in gaps):
            return name
    return None


def _payment_channel(prefs, account, description):
    return any(
        account == channel.payment_account_id
        or (
            account in channel.bank_account_ids
            and normalize(channel.statement_contains) in normalize(description)
        )
        for channel in prefs.payment_channels
    )


def advice(review, selected):
    """Use independent decisions only. Conflicting evidence means abstain."""
    from simplifi.reviews import ordinary

    prefs = preferences_for(review)
    accounts = {str(a["id"]): a for a in review.current.accounts}
    policy = review.context["rolling"]
    categories = {
        str(c["id"]): c["name"]
        for c in review.current.categories
        if not c.get("isDeleted") and not c.get("isNotUserAssignable")
    }
    groups = defaultdict(list)
    for key, x in policy.get("examples", {}).items():
        groups[(x["account"], x["merchant"])].append((key, x))
    result = {}
    for row in review.current.transactions:
        tid = str(row["id"])
        if (
            (selected is not None and tid not in selected)
            or not ordinary(row)
            or investment_activity(row, accounts)
        ):
            continue
        f = _features(row)
        if (
            not f
            or any(c.matches_scope(row) for c in prefs.conventions)
            or _payment_channel(prefs, f["account"], f["statement"])
        ):
            continue
        key = (f["account"], f["merchant"])
        legacy = set(policy["merchant_categories"].get(digest(list(key)), []))
        prior = [
            x
            for k, x in groups[key]
            if k != digest(tid) and (Decimal(x["amount"]) > 0) == (Decimal(f["amount"]) > 0)
        ]
        basis = ["account", "payee", "direction"]
        matches = prior
        if prior:
            desc = [
                x
                for x in prior
                if f["statement"] and normalize(x["statement"]) == normalize(f["statement"])
            ]
            exact = [x for x in prior if Decimal(x["amount"]) == Decimal(f["amount"])]
            if desc and exact:
                matches = [x for x in desc if x in exact]
                basis += ["statement", "amount"]
            elif desc or exact:
                matches = desc or exact
                basis.append("statement" if desc else "amount")
            targets = {x["category"] for x in matches}
            if len(legacy | {x["category"] for x in prior}) > 1 and (
                len({x["date"] for x in matches}) < 2 or not (desc or exact)
            ):
                continue
        elif not groups[key]:
            targets = legacy
            basis = ["account", "payee"]
        else:
            continue
        if len(targets) != 1:
            continue
        target = next(iter(targets))
        if target not in categories or str(row["coa"].get("id")) == target:
            continue
        cadence = _cadence([x["date"] for x in matches], f["date"])
        strong = len({x["date"] for x in matches}) >= 2 and (
            "statement" in basis or "amount" in basis or cadence
        )
        result[tid] = {
            "category_id": target,
            "category": categories[target],
            "confidence": "high" if strong else "review",
            "matched_on": basis,
            "examples": len(matches),
            "cadence": cadence,
        }
    return result


def _overlap(rule, rows):
    # Even when past amounts differ, future amounts may satisfy an existing rule.
    # Unknown predicates are held for review, never interpreted as disjoint.
    return any(_other_conditions(rule, t) is not False for t in rows)


def rule_suggestions(review, client):
    from simplifi.reviews import ordinary

    prefs = preferences_for(review)
    accounts = {str(a["id"]): a for a in review.current.accounts}
    categories = {
        str(c["id"]): c["name"]
        for c in review.current.categories
        if not c.get("isDeleted") and not c.get("isNotUserAssignable")
    }
    grouped = defaultdict(list)
    for x in review.context["rolling"].get("examples", {}).values():
        if x["statement"]:
            grouped[(x["account"], x["statement"].casefold())].append(x)
    active = defaultdict(list)
    for row in review.current.transactions:
        if not row.get("isDeleted") and statement(row):
            active[(str(row.get("accountId")), statement(row).casefold())].append(row)
    blocked = {
        i.get("transaction_id")
        for kind in ("sync_issues", "import_issues")
        for i in review.context.get(kind, [])
    }
    proposals = []
    held = []
    rules = None
    for (account, desc), examples in sorted(grouped.items()):
        corrections = [x for x in examples if x["corrected"]]
        if len({x["date"] for x in corrections}) < 2:
            continue
        example = corrections[0]
        target = example["category"]
        if (
            target not in categories
            or account not in accounts
            or _payment_channel(prefs, account, desc)
            or any(
                c.matches_scope({"accountId": account, "payee": example["merchant"]})
                for c in prefs.conventions
            )
        ):
            continue
        rows = active[(account, desc)]
        item = {
            "statement": example["statement"],
            "account_id": account,
            "category": categories[target],
            "corrections": len(corrections),
            "active_matches": len(rows),
        }
        if any(
            x["category"] != target
            or x["merchant"] != example["merchant"]
            or (Decimal(x["amount"]) > 0) != (Decimal(example["amount"]) > 0)
            for x in examples
        ) or any(
            not ordinary(t)
            or str(t["id"]) in blocked
            or t.get("state") == "PENDING"
            or investment_activity(t, accounts)
            or str(t["coa"].get("id")) != target
            or (amount(t) > 0) != (Decimal(example["amount"]) > 0)
            or any(c.matches_scope(t) for c in prefs.conventions)
            for t in rows
        ):
            held.append({**item, "reason": "mixed_history_or_convention"})
            continue
        if rules is None:
            rules = [r for r in client.transaction_rules() if not r.get("isDeleted")]
        samples = rows or [{"accountId": account, "cpData": {"payee": example["statement"]}}]
        overlaps = [r for r in rules if _overlap(r, samples)]
        if overlaps:
            same = all(
                str((r.get("coaTargetCondition") or {}).get("id")) == target for r in overlaps
            )
            held.append(
                {
                    **item,
                    "reason": "existing_rule" if same else "possible_conflict",
                    "overlaps": len(overlaps),
                }
            )
            continue
        proposals.append(
            {
                **item,
                "future_only": True,
                "changes": {
                    "payeeSourceCondition": {
                        "payeeType": "STATEMENT",
                        "payeeMatchingCriteria": [
                            {"payeeMatchingOperator": "EQUALS", "payeeName": example["statement"]}
                        ],
                    },
                    "accountSourceCondition": {
                        "accountSourceType": "SPECIFIC",
                        "accountSourceIds": [account],
                    },
                    "coaTargetCondition": {"id": target, "type": "CATEGORY"},
                },
            }
        )
    return {
        "suggestions": proposals,
        "held": held,
        "rules_checked": None if rules is None else len(rules),
    }


def review_report(review, client, added, changed, due):
    """Group new activity by transaction, retaining stable finding numbers."""
    from simplifi.reviews import category_name, ordinary
    from simplifi.rolling import _open

    current = {str(t["id"]): t for t in review.current.transactions}
    categories = {str(c["id"]): c["name"] for c in review.current.categories}
    outstanding = defaultdict(list)
    for finding, tid, _ in _open(review):
        outstanding[review.replacements.get(tid, tid)].append(finding.number)
    selected = set(added) | set(changed) | set(due)
    proposals = advice(review, selected)
    accounts = {str(a["id"]): a for a in review.current.accounts}
    blocked = {
        i.get("transaction_id")
        for kind in ("sync_issues", "import_issues")
        for i in review.context.get(kind, [])
    }
    prefs = preferences_for(review)
    entries = []
    for tid in sorted(selected):
        row = current.get(tid)
        if not row or row.get("isDeleted"):
            continue
        day = transaction_date(row)
        if not review.current.start.isoformat() <= day <= review.current.end.isoformat():
            continue
        entry = {
            "transaction_id": tid,
            "date": day,
            "payee": transaction_payee(row),
            "amount": str(amount(row)),
            "category": category_name(row, categories),
            "activity": "new" if tid in added else "changed" if tid in changed else "due",
            "finding_numbers": sorted(outstanding.get(tid, [])),
            "pending": row.get("state") == "PENDING",
            "reports_excluded": bool(row.get("isExcludedFromReports")),
            "spending_excluded": bool(row.get("isExcludedFromF2S")),
        }
        if (
            entry["finding_numbers"]
            and tid not in blocked
            and ordinary(row)
            and not investment_activity(row, accounts)
        ):
            applicable = [c for c in prefs.conventions if c.matches_scope(row)]
            targets = {c.category_ids[0] for c in applicable if len(c.category_ids) == 1}
            if (
                applicable
                and all(len(c.category_ids) == 1 for c in applicable)
                and len(targets) == 1
            ):
                target = next(iter(targets))
                if target in categories and target != str((row.get("coa") or {}).get("id")):
                    entry["suggestion"] = {
                        "category_id": target,
                        "category": categories[target],
                        "matched_on": ["explicit convention"],
                        "confidence": "high",
                    }
            elif tid in proposals:
                entry["suggestion"] = proposals[tid]
        entries.append(entry)
    entries.sort(key=lambda e: e["date"], reverse=True)
    return {
        "activity": entries,
        "proposed_corrections": sum("suggestion" in e for e in entries),
        "outstanding": {
            "transactions": len(outstanding),
            "findings": sorted({n for ns in outstanding.values() for n in ns}),
            "sync_issues": len(review.context.get("sync_issues", [])),
            "import_gaps": len(review.context.get("import_issues", [])),
        },
        "rules": rule_suggestions(review, client),
    }
