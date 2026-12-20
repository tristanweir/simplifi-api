"""Future-only rule creation with stable client identity and no uncertain replay."""

import copy
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, model_validator

from simplifi.client import Client, read_snapshot
from simplifi.errors import ReadOnlyViolation, SimplifiError
from simplifi.journal_store import JournalStore
from simplifi.reviews import resolve_category
from simplifi.rule_conflicts import check_conflicts
from simplifi.rule_plan_models import OperationState, StrictModel
from simplifi.rule_plans import _rules
from simplifi.transaction_rules import (
    EDITABLE,
    PREVIEW_PATH,
    _request,
    digest,
    load_encrypted,
    rule_payload,
    save_encrypted,
)

CONDITIONS = {
    "payeeSourceCondition",
    "amountSourceCondition",
    "coaSourceConditions",
    "accountSourceCondition",
    "usageSourceType",
}


def creation_payload(changes, *, client_id):
    if (
        not isinstance(changes, dict)
        or not changes
        or not changes.keys() <= EDITABLE
        or not isinstance(client_id, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", client_id)
    ):
        raise ReadOnlyViolation("Creation requires editable rule fields and a stable client ID")
    # Reuse field validation, then remove the validation-only identity before transport.
    payload = rule_payload({"id": client_id}, changes)
    payload.pop("id")
    payload["clientId"] = client_id
    return payload


class CreateRuleOperation(StrictModel):
    action: Literal["create"] = "create"
    payload: dict
    preview: dict

    @model_validator(mode="after")
    def bound(self):
        changes = {
            k: v
            for k, v in self.payload.items()
            if k not in {"clientId", "applyToExistingTransactions"}
        }
        if self.payload.get(
            "applyToExistingTransactions"
        ) is not False or self.payload != creation_payload(
            changes, client_id=self.payload.get("clientId")
        ):
            raise ValueError("Invalid creation payload")
        if not isinstance(self.preview.get("transactions"), list):
            raise TypeError("Rule preview missing")
        return self


class _CreationBase(StrictModel):
    dataset_id: str = Field(min_length=1)
    baseline: dict[str, dict]
    transaction_baseline: dict[str, dict]
    categories: list[dict]
    account_ids: list[str]


class RuleCreationPlan(_CreationBase):
    version: Literal[1] = 1
    kind: Literal["rule-creation-plan"] = "rule-creation-plan"
    operations: list[CreateRuleOperation] = Field(min_length=1, max_length=1)


class RuleCreationBatch(_CreationBase):
    version: Literal[2] = 2
    kind: Literal["rule-creation-batch"] = "rule-creation-batch"
    verification: Literal["incremental", "strict"]
    modified_after: str
    operations: list[CreateRuleOperation] = Field(min_length=1)

    @model_validator(mode="after")
    def consistent(self):
        cursor = datetime.fromisoformat(self.modified_after.replace("Z", "+00:00"))
        if cursor.tzinfo is None or cursor > datetime.now(timezone.utc):
            raise ValueError("Invalid transaction audit cursor")
        for records in (self.baseline, self.transaction_baseline):
            if any(str(row.get("id")) != key for key, row in records.items()):
                raise ValueError("Invalid baseline identity")
        payloads = [op.payload for op in self.operations]
        _validate_batch(payloads, self.baseline, self.categories, self.account_ids)
        check_conflicts(
            payloads,
            self.baseline,
            self.transaction_baseline,
            [op.preview for op in self.operations],
        )
        return self


def _preview(client, payload):
    result = _request(client, "POST", PREVIEW_PATH, payload)
    if not isinstance(result, dict) or not isinstance(result.get("transactions"), list):
        raise SimplifiError("Unsupported creation preview response")
    return result


def _transactions(client):
    return _index_transactions(client.transactions())


def _index_transactions(rows):
    if not isinstance(rows, list) or any(not isinstance(t, dict) or not t.get("id") for t in rows):
        raise SimplifiError("Invalid transaction audit response")
    records = {str(t["id"]): copy.deepcopy(t) for t in rows}
    if len(records) != len(rows):
        raise SimplifiError("Duplicate transaction IDs")
    return records


def _validate_references(payload, categories, accounts):
    for field in ("coaTargetCondition", "businessCoaTargetCondition"):
        coa = payload.get(field)
        if coa:
            if coa.get("type") != "CATEGORY":
                raise ReadOnlyViolation("Rule creation only supports category targets")
            resolve_category(categories, category_id=str(coa.get("id")))
    source = payload.get("accountSourceCondition")
    if source:
        if source.get("accountSourceType") not in {"PERSONAL", "BUSINESS", "SPECIFIC"}:
            raise ReadOnlyViolation("Unknown account match type")
        if source["accountSourceType"] == "SPECIFIC":
            ids = source.get("accountSourceIds")
            if (
                not isinstance(ids, list)
                or not ids
                or len(ids) != len(set(ids))
                or not set(ids) <= accounts
            ):
                raise ReadOnlyViolation("Specific rule accounts must exist")


def _duplicate(payload, rules):
    return any(
        not r.get("isDeleted") and all(r.get(k) == payload.get(k) for k in CONDITIONS)
        for r in rules.values()
    )


def _validate_batch(payloads, rules, categories, account_ids):
    seen = [r.get("clientId") for r in rules.values() if r.get("clientId")]
    for index, payload in enumerate(payloads, 1):
        _validate_references(payload, categories, set(account_ids))
        if any(_same_client_id(payload["clientId"], other) for other in seen):
            raise ReadOnlyViolation("Duplicate rule client identity")
        seen.append(payload["clientId"])
        if _duplicate(payload, rules) or any(
            all(p.get(k) == payload.get(k) for k in CONDITIONS) for p in payloads[: index - 1]
        ):
            raise ReadOnlyViolation(f"Rule {index} has the same conditions as another rule")


def _previews(client, payloads):
    # Each preview has its own scoped request session. Injected clients stay serial.
    if type(client) is Client and client._parallel_reads and len(payloads) > 1:
        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(lambda p: _preview(client, p), payloads))
    return [_preview(client, p) for p in payloads]


def prepare_rule_batch(client, changes, *, plan_path, strict=False):
    if (
        not client.dataset_id
        or not isinstance(changes, list)
        or not changes
        or type(strict) is not bool
    ):
        raise ReadOnlyViolation("Batch creation requires a dataset and a nonempty list of changes")
    payloads = [creation_payload(item, client_id=uuid4().hex) for item in changes]
    baseline = _rules(client)
    if any(_duplicate(p, baseline) for p in payloads):
        raise ReadOnlyViolation("An existing rule has the same conditions; review it instead")
    # Overlap the baseline start to absorb timestamp rounding. Never move this
    # cursor forward during the batch or constrain it to a rolling date range.
    cursor = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    rows, categories, accounts = read_snapshot(client, {})
    account_ids = sorted(str(a["id"]) for a in accounts if not a.get("isDeleted"))
    _validate_batch(payloads, baseline, categories, account_ids)
    transactions = _index_transactions(rows)
    previews = _previews(client, payloads)
    plan = RuleCreationBatch(
        dataset_id=client.dataset_id,
        baseline=baseline,
        transaction_baseline=transactions,
        categories=categories,
        account_ids=account_ids,
        modified_after=cursor,
        verification="strict" if strict else "incremental",
        operations=[
            CreateRuleOperation(payload=p, preview=v)
            for p, v in zip(payloads, previews, strict=True)
        ],
    )
    _audit_transactions(client, plan, full=False)
    if _rules(client) != baseline:
        raise SimplifiError("Rules changed during preparation")
    wire = plan.to_wire()
    save_encrypted(Path(plan_path), wire)
    return _inspection(plan, digest(wire))


def prepare_rule_creation(client, changes, *, plan_path, strict=False):
    if type(strict) is not bool:
        raise ReadOnlyViolation("Strict mode must be a boolean")
    if isinstance(changes, list) or strict:
        return prepare_rule_batch(
            client,
            changes if isinstance(changes, list) else [changes],
            plan_path=plan_path,
            strict=strict,
        )
    if not client.dataset_id:
        raise ReadOnlyViolation("Resolve a dataset before creating a rule plan")
    payload = creation_payload(changes, client_id=uuid4().hex)
    baseline = _rules(client)
    if _duplicate(payload, baseline):
        raise ReadOnlyViolation("An existing rule has the same conditions; review it instead")
    categories = client.categories()
    account_ids = sorted(str(a["id"]) for a in client.accounts() if not a.get("isDeleted"))
    _validate_references(payload, categories, set(account_ids))
    transaction_baseline = _transactions(client)
    preview = _preview(client, payload)
    if _rules(client) != baseline or _transactions(client) != transaction_baseline:
        raise SimplifiError("Rules or transactions changed during preparation")
    plan = RuleCreationPlan(
        dataset_id=client.dataset_id,
        baseline=baseline,
        transaction_baseline=transaction_baseline,
        categories=categories,
        account_ids=account_ids,
        operations=[CreateRuleOperation(payload=payload, preview=preview)],
    )
    save_encrypted(Path(plan_path), plan.to_wire())
    return inspect_rule_creation(plan_path)


def _load(path):
    wire = load_encrypted(Path(path))
    if (
        not isinstance(wire, dict)
        or type(wire.get("version")) is not int
        or wire["version"] not in (1, 2)
    ):
        raise ReadOnlyViolation("Invalid creation plan")
    model = RuleCreationBatch if wire.get("version") == 2 else RuleCreationPlan
    try:
        return model.model_validate(wire)
    except (ValueError, TypeError, AttributeError, KeyError, ArithmeticError):
        raise ReadOnlyViolation("Invalid creation plan; details suppressed") from None


def inspect_rule_creation(path):
    plan = _load(path)
    return _inspection(plan, digest(plan.to_wire()))


def _inspection(plan, confirmation):
    from simplifi.rule_preview import preview_warnings

    info = {"confirmation": confirmation, "dataset_id": plan.dataset_id, "apply_to_existing": False}
    operations = [
        {"payload": op.payload, "preview": op.preview, "warnings": preview_warnings(op.payload)}
        for op in plan.operations
    ]
    if isinstance(plan, RuleCreationBatch):
        return {
            **info,
            "verification": plan.verification,
            "operations": operations,
            "transaction_count": len(plan.transaction_baseline),
            "final_full_audit": True,
        }
    return {**info, **operations[0]}


def _same_client_id(expected, actual):
    if not isinstance(expected, str) or not isinstance(actual, str):
        return False
    if expected == actual:
        return True
    # Quicken serializes UUID identities with uppercase letters and hyphens.
    # Other client identity formats still require exact equality.
    try:
        return UUID(expected) == UUID(actual)
    except ValueError:
        return False


def _verify_created(op, result):
    if (
        not isinstance(result, dict)
        or not result.get("id")
        or result.get("isDeleted")
        or not _same_client_id(op.payload["clientId"], result.get("clientId"))
        or any(result.get(k) != op.payload.get(k) for k in EDITABLE)
        or (
            result.get("applyToExistingTransactions") is not False
            and result.get("applyToExistingTransactions") is not None
        )
    ):
        raise SimplifiError("Created rule differs or cannot be identified safely; no retry")


def _verify_insertion(baseline, op, current):
    added = set(current) - set(baseline)
    if len(added) != 1 or set(baseline) - set(current):
        raise SimplifiError("Creation missing, ambiguous, or unrelated rules removed; no retry")
    tid = next(iter(added))
    created = current[tid]
    _verify_created(op, created)
    previous, following = created.get("prevTransactionRuleId"), created.get("nextTransactionRuleId")
    if previous is not None and previous == following:
        raise SimplifiError("Invalid insertion neighbors")
    # Only an insertion at the original adjacency is permitted, never arbitrary reordering.
    if previous is not None and (
        previous not in baseline or baseline[previous].get("nextTransactionRuleId") != following
    ):
        raise SimplifiError("Unexpected rule ordering change")
    if following is not None and (
        following not in baseline or baseline[following].get("prevTransactionRuleId") != previous
    ):
        raise SimplifiError("Unexpected rule ordering change")
    for rid, before in baseline.items():
        expected = copy.deepcopy(before)
        if rid == previous:
            expected["nextTransactionRuleId"] = tid
        if rid == following:
            expected["prevTransactionRuleId"] = tid
        actual = current[rid]
        ignored = {"modifiedAt", "dbVersion"} if expected != before else set()
        if {k: v for k, v in actual.items() if k not in ignored} != {
            k: v for k, v in expected.items() if k not in ignored
        }:
            raise SimplifiError("Unrelated rule changed during creation")
    return created


class RuleCreationJournal(JournalStore):
    def verify_result(self, operation, result):
        _verify_created(operation, result)


def execute_rule_creation(client, path, *, confirmation, journal_dir):
    plan = _load(path)
    if digest(plan.to_wire()) != confirmation or plan.dataset_id != client.dataset_id:
        raise ReadOnlyViolation("Creation confirmation or dataset differs")
    if isinstance(plan, RuleCreationBatch):
        return _execute_batch(client, plan, confirmation, journal_dir)
    journal = RuleCreationJournal(journal_dir)
    with journal.locked():
        state = journal.start(plan, confirmation)
        op = plan.operations[0]
        current = _rules(client)
        if _transactions(client) != plan.transaction_baseline:
            raise SimplifiError("Transactions changed; future-only creation cannot be verified")
        if state.steps[0].status == OperationState.PENDING:
            if current != plan.baseline or _duplicate(op.payload, current):
                raise SimplifiError("Rule baseline changed")
            categories = client.categories()
            if categories != plan.categories:
                raise SimplifiError("Categories changed")
            accounts = {str(a["id"]) for a in client.accounts() if not a.get("isDeleted")}
            _validate_references(op.payload, categories, accounts)
            if digest(_preview(client, op.payload)) != digest(op.preview):
                raise SimplifiError("Creation preview changed")
            if (
                _rules(client) != plan.baseline
                or _transactions(client) != plan.transaction_baseline
            ):
                raise SimplifiError("Rules or transactions changed immediately before creation")
            journal.save_backup(0, op, confirmation)
            state = journal.checkpoint(state.replace_step(0, OperationState.DISPATCHED))
            _request(client, "POST", "/transaction-rules", op.payload)
            current = _rules(client)
        result = _verify_insertion(plan.baseline, op, current)
        if _transactions(client) != plan.transaction_baseline:
            raise SimplifiError("Transactions changed during future-only creation; no retry")
        if state.steps[0].status == OperationState.DISPATCHED:
            journal.checkpoint(state.replace_step(0, OperationState.VERIFIED, result))
        elif state.steps[0].result != result:
            raise SimplifiError("Previously verified rule changed")
    return journal.status()


def _audit_transactions(client, plan, *, full):
    if full:
        if _transactions(client) != plan.transaction_baseline:
            raise SimplifiError("Full transaction audit failed; inspect before resuming")
    else:
        changes = _index_transactions(client.transactions(modified_after=plan.modified_after))
        if any(plan.transaction_baseline.get(tid) != row for tid, row in changes.items()):
            raise SimplifiError("Transaction delta differs from baseline; inspect before resuming")


def _receipt(before, op, after):
    created = _verify_insertion(before, op, after)
    # Later insertions may legitimately update an earlier rule's pointers and
    # version metadata. Keep only the affected neighbors, never another register.
    neighbors = {
        k: after[k]
        for k in (created.get("prevTransactionRuleId"), created.get("nextTransactionRuleId"))
        if k is not None
    }
    return {"created": created, "neighbors": neighbors}


class BatchCreationJournal(JournalStore):
    def verify_result(self, operation, result):
        if not isinstance(result, dict) or not isinstance(result.get("neighbors"), dict):
            raise SimplifiError("Invalid creation receipt")
        _verify_created(operation, result.get("created"))


def _verified_prefix(plan, state):
    expected = plan.baseline
    for step, op in zip(state.steps, plan.operations, strict=True):
        if step.status != OperationState.VERIFIED:
            break
        record = step.result["created"]
        after = {**expected, **step.result["neighbors"], record["id"]: record}
        if _receipt(expected, op, after) != step.result:
            raise SimplifiError("Invalid verified rule ordering in checkpoint")
        expected = after
    return expected


def _require_rules(client, expected):
    if _rules(client) != expected:
        raise SimplifiError("Rules changed outside this creation batch; stop before continuing")


def _preflight(client, plan, pending):
    if type(client) is Client and client._parallel_reads:
        categories, rows = client._parallel(
            [lambda api: api.categories(), lambda api: api.accounts()]
        )
    else:
        categories, rows = client.categories(), client.accounts()
    accounts = sorted(str(a["id"]) for a in rows if not a.get("isDeleted"))
    if categories != plan.categories or accounts != plan.account_ids:
        raise SimplifiError("Categories or accounts changed during rule creation")
    previews = _previews(client, [op.payload for op in pending])
    if any(
        digest(actual) != digest(op.preview) for actual, op in zip(previews, pending, strict=True)
    ):
        raise SimplifiError("Creation preview changed; review the remaining rules")


def _execute_batch(client, plan, confirmation, journal_dir):
    journal = BatchCreationJournal(journal_dir)
    with journal.locked():
        state = journal.start(plan, confirmation)
        expected = _verified_prefix(plan, state)
        # Any resumed dispatch gets a full audit before more writes. Its POST
        # cannot be repeated, even if the server shows no evidence of it.
        if any(s.status != OperationState.PENDING for s in state.steps):
            _audit_transactions(client, plan, full=True)
            for i, step in enumerate(state.steps):
                if step.status == OperationState.DISPATCHED:
                    current = _rules(client)
                    receipt = _receipt(expected, plan.operations[i], current)
                    state = journal.checkpoint(
                        state.replace_step(i, OperationState.VERIFIED, receipt)
                    )
                    expected = current
                    break
        _require_rules(client, expected)
        remaining = [i for i, s in enumerate(state.steps) if s.status == OperationState.PENDING]
        for position, i in enumerate(remaining):
            op = plan.operations[i]
            # Validate the entire suffix before its first POST, then recheck
            # each rule immediately before its own dispatch.
            pending = [plan.operations[j] for j in remaining] if position == 0 else [op]
            _preflight(client, plan, pending)
            _audit_transactions(client, plan, full=False)
            _require_rules(client, expected)
            journal.save_backup(i, op, confirmation)
            state = journal.checkpoint(state.replace_step(i, OperationState.DISPATCHED))
            _request(client, "POST", "/transaction-rules", op.payload)
            current = _rules(client)
            receipt = _receipt(expected, op, current)
            # The final checkpoint doubles as the durable full-audit barrier.
            full = plan.verification == "strict" or i == len(plan.operations) - 1
            _audit_transactions(client, plan, full=full)
            _require_rules(client, current)
            state = journal.checkpoint(state.replace_step(i, OperationState.VERIFIED, receipt))
            expected = current
        return journal.status()
