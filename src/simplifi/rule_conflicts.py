"""Conservative local conflict checks for proposed future-only rule batches."""

from itertools import combinations

from simplifi.errors import ReadOnlyViolation
from simplifi.rule_preview import _other_conditions, amount_matches, decimal_amount


def _accounts(rule):
    source = rule.get("accountSourceCondition") or {}
    if source.get("accountSourceType") == "SPECIFIC":
        return set(source.get("accountSourceIds", []))
    return None


def _amount_bounds(rule):
    condition = rule.get("amountSourceCondition") or {}
    op = condition.get("amountMatchingOperator")
    if op in {None, "ANY_AMOUNT"}:
        return None, None, False, False
    start = decimal_amount(condition["amount1"])
    if op == "EQUALS":
        return start, start, False, False
    if op == "BETWEEN":
        end = decimal_amount(condition["amount2"])
        if end < start:
            raise ReadOnlyViolation("Invalid amount interval")
        return start, end, False, False
    if op == "GREATER_THAN":
        return start, None, True, False
    if op == "LESS_THAN":
        return None, start, False, True
    raise ReadOnlyViolation("Unknown rule amount condition")


def _disjoint(left, right):
    a, b = _accounts(left), _accounts(right)
    if a and b and a.isdisjoint(b):
        return True
    for first, second in ((left, right), (right, left)):
        _, hi, _, exclude_hi = _amount_bounds(first)
        lo, _, exclude_lo, _ = _amount_bounds(second)
        if (
            hi is not None
            and lo is not None
            and (hi < lo or hi == lo and (exclude_hi or exclude_lo))
        ):
            return True
    return False


def _payees_overlap(left, right):
    a, b = (rule.get("payeeSourceCondition") for rule in (left, right))
    if not a or not b:
        return True
    if a.get("payeeType") != b.get("payeeType"):
        return False  # Cross-field overlaps need evidence from transactions.
    for x in a["payeeMatchingCriteria"]:
        for y in b["payeeMatchingCriteria"]:
            u, v = x["payeeName"].strip().casefold(), y["payeeName"].strip().casefold()
            if (
                u == v
                or (x["payeeMatchingOperator"] == "CONTAINS" and u in v)
                or (y["payeeMatchingOperator"] == "CONTAINS" and v in u)
            ):
                return True
    return False


def _matches(rule, row):
    condition = rule.get("amountSourceCondition")
    return _other_conditions(rule, row) is True and (
        not condition or amount_matches(condition, row.get("amount"))
    )


def check_conflicts(payloads, existing, transactions, previews):
    """Refuse known overlaps. A preview is only a sample, never proof of disjointness."""
    samples = []
    for payload, preview in zip(payloads, previews, strict=True):
        _amount_bounds(payload)
        if any(not isinstance(t, dict) or not t.get("id") for t in preview["transactions"]):
            raise ReadOnlyViolation("Creation preview has no usable transaction identity")
        hits = {str(t["id"]) for t in preview["transactions"]}
        hits.update(
            k for k, t in transactions.items() if not t.get("isDeleted") and _matches(payload, t)
        )
        samples.append(hits)
    for i, j in combinations(range(len(payloads)), 2):
        a, b = payloads[i], payloads[j]
        if samples[i] & samples[j] or (not _disjoint(a, b) and _payees_overlap(a, b)):
            raise ReadOnlyViolation(f"Proposed rules {i + 1} and {j + 1} overlap")
    for index, (payload, hits) in enumerate(zip(payloads, samples, strict=True), 1):
        for rule in existing.values():
            if rule.get("isDeleted") or _disjoint(payload, rule):
                continue
            if _payees_overlap(payload, rule) or any(
                k in transactions and _matches(rule, transactions[k]) for k in hits
            ):
                raise ReadOnlyViolation(f"Proposed rule {index} overlaps an existing rule")
