"""Typed, explicitly approved transaction plans and conservative resumable execution."""

from __future__ import annotations

from pathlib import Path

from simplifi.category_update import (
    EXCLUSION_FIELDS,
    edit_fields,
    field_matches,
    transaction_edit_payload,
    update_category,
    update_transaction_fields,
    update_transfer_classification,
    verify_correction,
)
from simplifi.client import read_transactions
from simplifi.errors import ReadOnlyViolation, SimplifiError
from simplifi.journal_store import JournalStore
from simplifi.review_models import (
    Decision,
    Review,
    TransactionOperation,
    TransactionPlan,
    TransactionReceipt,
)
from simplifi.reviews import (
    load_review,
    now,
    replace_encrypted,
    resolve_category,
    supersede_decisions,
)
from simplifi.rule_plan_models import OperationState
from simplifi.transaction_rules import digest, load_encrypted, save_encrypted


def _load(path):
    try:
        return TransactionPlan.model_validate(load_encrypted(Path(path)))
    except (ValueError, TypeError, KeyError):
        raise ReadOnlyViolation("Invalid encrypted transaction plan; details suppressed") from None


def prepare_transaction_plan(client, review_dir, *, plan_path, decision_ids=None):
    review = load_review(review_dir)
    if not client.dataset_id or review.current.dataset_id != client.dataset_id:
        raise ReadOnlyViolation("Dataset differs from review")
    actions = {"category", "transfer", "exclusions", "text", "confirm"}
    selected = [
        d
        for d in review.decisions
        if d.action in actions and (decision_ids is None or d.id in decision_ids)
    ]
    if decision_ids is not None and (
        not decision_ids
        or len(decision_ids) != len(set(decision_ids))
        or set(decision_ids) != {d.id for d in selected}
    ):
        raise ReadOnlyViolation("Select unique executable decisions")
    if not selected:
        raise ReadOnlyViolation("No transaction changes or confirmations selected")
    categories = client.categories()
    requests = {}
    for d in selected:
        for old_id in d.transaction_ids:
            tid = review.replacements.get(old_id, old_id)
            category_id = d.exceptions.get(old_id, d.category_id)
            target = resolve_category(categories, category_id=category_id) if category_id else None
            request = {
                "action": d.action,
                "category": target,
                "incoming": d.incoming,
                "exclusions": d.exclusions,
                "text_changes": d.text_changes,
            }
            previous = requests.get(tid)
            if previous and any(previous[k] != v for k, v in request.items()):
                raise ReadOnlyViolation("Conflicting decisions for an overlapping transaction")
            if previous:
                previous["decision_ids"].append(d.id)
            else:
                requests[tid] = {**request, "decision_ids": [d.id]}
    operations = []
    cached = {str(t["id"]): t for t in review.current.transactions}
    for (tid, request), original in zip(
        requests.items(), read_transactions(client, requests), strict=True
    ):
        if request["action"] == "confirm" and original != cached.get(tid):
            raise SimplifiError("Confirmation changed since review; refresh and review it again")
        operations.append(
            TransactionOperation(
                **request,
                transaction_id=tid,
                original=original,
                payload=transaction_edit_payload(
                    original,
                    category=request["category"],
                    incoming=request["incoming"],
                    exclusions=request["exclusions"],
                    text_changes=request["text_changes"],
                )
                if request["action"] != "confirm"
                else None,
            )
        )
    # Reject drift during preparation as well as during execution.
    if categories != client.categories() or any(
        current != op.original
        for op, current in zip(operations, read_transactions(client, requests), strict=True)
    ):
        raise SimplifiError("Selected data changed during preparation")
    plan = TransactionPlan(
        review_id=review.id, dataset_id=client.dataset_id, decisions=selected, operations=operations
    )
    save_encrypted(Path(plan_path), plan.to_wire())
    return inspect_transaction_plan(plan_path)


def inspect_transaction_plan(plan_path):
    plan = _load(plan_path)
    return {
        "confirmation": digest(plan.to_wire()),
        "dataset_id": plan.dataset_id,
        "operations": [
            {
                "transaction_id": op.transaction_id,
                "action": op.action,
                "before": op.original.get("coa"),
                "after": op.payload["coa"] if op.payload else op.original.get("coa"),
                "amount": op.original.get("amount"),
                "account_id": op.original.get("accountId"),
                "payee": op.original.get("payee"),
                "posted_on": op.original.get("postedOn"),
                "after_amount": op.payload.get("amount")
                if op.payload
                else op.original.get("amount"),
                "exclusions": {
                    k: {"before": op.original.get(k, False), "after": v}
                    for k, v in op.exclusions.items()
                },
                "before_exclusions": {
                    k: op.original.get(k, False) for k in sorted(EXCLUSION_FIELDS)
                },
                "after_exclusions": {
                    k: (op.payload or op.original).get(k, False) for k in sorted(EXCLUSION_FIELDS)
                },
                "text_changes": {
                    k: {"before": op.original.get(k), "after": v}
                    for k, v in op.text_changes.items()
                },
                "already_correct": _already_correct(op),
            }
            for op in plan.operations
        ],
    }


class TransactionJournal(JournalStore):
    def verify_result(self, operation, result):
        if result is None:
            raise SimplifiError("Verified transaction result missing")
        _verify(operation, result)


def _fields(op):
    return edit_fields(
        category=op.category,
        incoming=op.incoming,
        exclusions=op.exclusions,
        text_changes=op.text_changes,
    )


def _already_correct(op):
    return bool(op.payload) and all(field_matches(op.original, op.payload, k) for k in _fields(op))


def _verify(op, current):
    if op.action == "confirm":
        if current != op.original:
            raise SimplifiError("Confirmed transaction changed")
    else:
        verify_correction(op.original, op.payload, current, allowed_changes=_fields(op))


def _reconcile(client, plan, state, journal):
    updated = state
    # Preflight every selected record before acknowledging or dispatching writes.
    rows = read_transactions(client, [op.transaction_id for op in plan.operations])
    for index, (op, step, current) in enumerate(
        zip(plan.operations, state.steps, rows, strict=True)
    ):
        if step.status == OperationState.PENDING:
            if current != op.original:
                raise SimplifiError("Selected transaction changed; prepare a new plan")
        else:
            _verify(op, current)
            if step.status == OperationState.VERIFIED:
                if current != step.result:
                    raise SimplifiError("Previously verified transaction changed")
            else:
                updated = updated.replace_step(index, OperationState.VERIFIED, current)
    return journal.checkpoint(updated) if updated is not state else state


def _project(review_dir, plan, state, confirmation):
    """Rebuild local current state from durable receipts, never by repeating writes."""
    with JournalStore(review_dir).locked():
        review = load_review(review_dir)
        _validate_review(plan, review)
        if any(
            h.get("plan_digest") == confirmation and h.get("kind") == "execution"
            for h in review.history
        ):
            return
        results = {op.transaction_id: step.result for op, step in zip(plan.operations, state.steps)}
        old = {str(t["id"]) for t in review.current.transactions}
        if not results.keys() <= old:
            raise SimplifiError("Review is missing planned transaction IDs")
        wire = review.to_wire()
        wire["current"]["transactions"] = [
            results.get(str(t["id"]), t) for t in review.current.transactions
        ]
        categories = {str(c["id"]): c for c in review.current.categories}
        categories.update(
            {str(op.category["id"]): op.category for op in plan.operations if op.category}
        )
        wire["current"]["categories"] = list(categories.values())
        wire["context"]["last_verified_at"] = now()
        outcomes = {}
        for op in plan.operations:
            if op.action == "confirm":
                outcome = "confirmed"
            elif _already_correct(op):
                outcome = "already_correct"
            else:
                outcome = "changed"
            outcomes[op.transaction_id] = outcome
        wire["history"].append(
            {
                "kind": "execution",
                "plan_digest": confirmation,
                "verified_at": now(),
                "outcomes": outcomes,
                "results": results,
            }
        )
        replace_encrypted(Path(review_dir) / "review.dpapi", Review.model_validate(wire).to_wire())


def _validate_review(plan, review):
    if review.id != plan.review_id or review.current.dataset_id != plan.dataset_id:
        raise ReadOnlyViolation("Plan belongs to a different review")
    # Do not write against edited decisions even if the old plan remains valid.
    decisions = {d.id: d.to_wire() for d in review.decisions}
    if any(decisions.get(d.id) != d.to_wire() for d in plan.decisions):
        raise ReadOnlyViolation("Approved decisions changed")


def execute_transaction_plan(client, plan_path, *, confirmation, journal_dir, review_dir):
    plan = _load(plan_path)
    if digest(plan.to_wire()) != confirmation or plan.dataset_id != client.dataset_id:
        raise ReadOnlyViolation("Confirmation or dataset differs from the transaction plan")
    journal = TransactionJournal(journal_dir)
    with journal.locked(), JournalStore(Path(review_dir) / "execution").locked():
        _validate_review(plan, load_review(review_dir))
        state = journal.start(plan, confirmation)
        categories = client.categories()
        for op in plan.operations:
            if (
                op.category
                and resolve_category(categories, category_id=str(op.category["id"])) != op.category
            ):
                raise SimplifiError("Target category changed; prepare a new plan")
        state = _reconcile(client, plan, state, journal)
        for index, op in enumerate(plan.operations):
            if state.steps[index].status == OperationState.VERIFIED:
                continue
            journal.save_backup(index, op, confirmation)
            state = journal.checkpoint(state.replace_step(index, OperationState.DISPATCHED))
            if op.action == "category" and not op.exclusions and not op.text_changes:
                verified = update_category(
                    client,
                    op.original,
                    op.category,
                    backup_path=Path(journal_dir) / f"write-{index:08d}.dpapi",
                )
            elif op.action == "transfer" and not op.exclusions and not op.text_changes:
                verified = update_transfer_classification(
                    client,
                    op.original,
                    incoming=op.incoming,
                    backup_path=Path(journal_dir) / f"write-{index:08d}.dpapi",
                )
            elif op.action != "confirm":
                verified = update_transaction_fields(
                    client,
                    op.original,
                    category=op.category,
                    incoming=op.incoming,
                    exclusions=op.exclusions,
                    **({"text_changes": op.text_changes} if op.text_changes else {}),
                    backup_path=Path(journal_dir) / f"write-{index:08d}.dpapi",
                )
            else:
                verified = client.transaction(op.transaction_id)
            # Scoped writers already read back the exact record. A missing receipt
            # still requires an independent read, never a second dispatch.
            if verified is None:
                verified = client.transaction(op.transaction_id)
            _verify(op, verified)
            if index == len(plan.operations) - 1:
                # Leave the final step dispatched until the entire batch reconciles.
                state = _reconcile(client, plan, state, journal)
            else:
                state = journal.checkpoint(
                    state.replace_step(index, OperationState.VERIFIED, verified)
                )
        _project(review_dir, plan, state, confirmation)
    return journal.status()


def transaction_plan_status(journal_dir):
    return TransactionJournal(journal_dir).status()


def inspect_transaction_receipt(receipt_path):
    receipt = TransactionReceipt.model_validate(load_encrypted(Path(receipt_path)))
    _verify(receipt.operation, receipt.result)
    return {
        "confirmation": digest(receipt.to_wire()),
        "dataset_id": receipt.dataset_id,
        "review_id": receipt.review_id,
        "operation": receipt.operation.to_wire(),
        "verified_at": receipt.verified_at,
        "result": receipt.result,
    }


def import_transaction_receipt(client, review_dir, receipt_path, *, confirmation, finding_number):
    """Validate a typed receipt against current live reads; never send a write."""
    receipt = TransactionReceipt.model_validate(load_encrypted(Path(receipt_path)))
    if digest(receipt.to_wire()) != confirmation or receipt.dataset_id != client.dataset_id:
        raise ReadOnlyViolation("Receipt confirmation or dataset differs")
    op = receipt.operation
    _verify(op, receipt.result)
    with JournalStore(Path(review_dir) / "execution").locked(), JournalStore(review_dir).locked():
        review = load_review(review_dir)
        if receipt.review_id != review.id or receipt.dataset_id != review.current.dataset_id:
            raise ReadOnlyViolation("Receipt belongs to a different review")
        findings = [f for f in review.findings if f.number == finding_number]
        if len(findings) != 1:
            raise SimplifiError("Unknown finding number")
        f = findings[0]
        ids = [
            tid
            for tid in f.transaction_ids
            if review.replacements.get(tid, tid) == op.transaction_id
        ]
        if len(ids) != 1:
            raise ReadOnlyViolation("Receipt transaction does not belong to finding")
        current = client.transaction(op.transaction_id)
        if current != receipt.result:
            raise SimplifiError("Live record differs from receipt; investigate before importing")
        if any(h.get("receipt_digest") == confirmation for h in review.history):
            return {"imported": False, "already_imported": True}
        cached = next(
            (t for t in review.current.transactions if str(t["id"]) == op.transaction_id), None
        )
        if cached != op.original:
            raise SimplifiError("Receipt original differs from review evidence")
        wire = review.to_wire()
        wire["current"]["transactions"] = [
            current if str(t["id"]) == op.transaction_id else t for t in review.current.transactions
        ]
        if op.category:
            wire["current"]["categories"] = [
                c for c in review.current.categories if str(c["id"]) != str(op.category["id"])
            ] + [op.category]
        confirmation_decision = Decision(
            id="receipt-" + confirmation,
            finding_id=f.id,
            transaction_ids=ids,
            action="confirm",
            note="Scoped receipt verified against live API read; no write performed by import.",
        )
        wire["decisions"] = [
            d.to_wire() for d in supersede_decisions(review.decisions, [confirmation_decision])
        ]
        outcome = (
            "confirmed"
            if op.action == "confirm"
            else ("already_correct" if _already_correct(op) else "changed")
        )
        wire["history"].append(
            {
                "kind": "execution",
                "receipt_digest": confirmation,
                "verified_at": now(),
                "receipt": receipt.to_wire(),
                "outcomes": {op.transaction_id: outcome},
                "results": {op.transaction_id: current},
            }
        )
        issues = wire["context"].get("import_issues", [])
        resolved = [
            i
            for i in issues
            if i.get("finding") == finding_number and i.get("transaction_id") == ids[0]
        ]
        wire["context"]["import_issues"] = [i for i in issues if i not in resolved]
        wire["context"].setdefault("resolved_import_issues", []).extend(
            [
                {**i, "resolution": "Verified typed receipt", "receipt_digest": confirmation}
                for i in resolved
            ]
        )
        replace_encrypted(Path(review_dir) / "review.dpapi", Review.model_validate(wire).to_wire())
    return {"imported": True, "transaction_id": op.transaction_id}
