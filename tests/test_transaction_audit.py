"""Disconnected regression tests for the read-only transaction audit."""

import json
from copy import deepcopy
from unittest.mock import Mock

import pytest

from simplifi.errors import SimplifiError
from simplifi.reconciliation import reconcile_transaction
from simplifi.review_cli import main
from simplifi.reviews import create_review
from simplifi.transaction_audit import audit_transactions
from tests.test_analysis_workflow import review, row


def payment_review(*others):
    bank = row("funding", "-19.20", payee="Renamed")
    bank["cpData"]["memo"] = "ACH  PAY   APP"
    result = review([bank, *others])
    result.context["analysis_preferences"] = {
        "payment_channels": [
            {
                "bank_account_ids": ["a1", "a2"],
                "payment_account_id": "wallet",
                "statement_contains": "pay app",
            }
        ],
        "account_owners": {"a1": "One", "a2": "Two", "wallet": "one"},
    }
    return result


def wallet(tid="purchase", **updates):
    return {**row(tid, -19.2, "wallet", payee="Synthetic Cafe"), **updates}


def findings(r, **kwargs):
    return audit_transactions(r, **kwargs)["findings"]


@pytest.mark.parametrize(
    ("bank", "app", "status"),
    [
        (True, False, "wallet_only"),
        (False, True, "bank_only"),
        (True, True, "both_excluded"),
        (False, False, "double_counted"),
    ],
)
def test_payment_coverage_separates_reports_and_spending_without_edits(bank, app, status):
    r = payment_review(wallet(isExcludedFromReports=app))
    r.current.transactions[0].update(isExcludedFromReports=bank, isExcludedFromF2S=True)
    before = deepcopy(r.to_wire())
    report = audit_transactions(r)
    (match,) = report["findings"]
    assert match["kind"] == "bank_funded_payment" and not match["linked"]
    assert match["reports"] == status and match["spending_plan"] == "wallet_only"
    assert ("check_exclusions" in match["warnings"]) == (status != "wallet_only")
    assert report["transactions"]["funding"]["amount"] == "-19.20"
    assert not report["automatic_action"] and r.to_wire() == before


def test_owner_mismatch_never_competes_for_a_wallet_payment():
    r = payment_review(wallet())
    r.current.transactions.append(dict(r.current.transactions[0], id="other", accountId="a2"))
    results = findings(r)
    assert {f["kind"] for f in results} == {"owner_mismatch", "bank_funded_payment"}
    assert [f["transaction_ids"] for f in results if f["kind"] == "bank_funded_payment"] == [
        ["funding", "purchase"]
    ]
    assert not reconcile_transaction(r, "other")["edges"]


def test_ambiguity_in_both_directions_even_when_only_wallet_changed():
    r = payment_review(wallet(), wallet("another", postedOn="2027-01-08"))
    r.current.transactions.append(dict(r.current.transactions[0], id="second"))
    matches = findings(r, selected={"another"})
    assert len(matches) == 2
    for f in matches:
        assert f["kind"] == "ambiguous_payment"
        assert f["wallet_ids"] == ["another", "purchase"]
        assert set(f["competing_bank_ids"]) == {"funding", "second"} - {f["transaction_ids"][0]}
        assert "reports" not in f


@pytest.mark.parametrize(
    "override",
    [
        {"amount": -19.21},
        {"postedOn": "2027-01-13"},
        {"isDeleted": True},
        {"split": True},
        {"type": "INVESTMENT"},
        {"source": "SCHEDULED_TRANSACTION_SKIPPED"},
    ],
)
def test_matching_rejects_ineligible_wallet_rows(override):
    assert "missing_wallet_counterpart" in {
        f["kind"] for f in findings(payment_review(wallet(**override)))
    }


def test_currency_and_source_guards_and_unverified_context():
    r = payment_review(wallet(state="PENDING"))
    acc = next(a for a in r.current.accounts if a["id"] == "wallet")
    acc["currency"] = "EUR"
    assert findings(r)[0]["kind"] == "missing_wallet_counterpart"
    acc.pop("currency")
    r.context["analysis_preferences"]["account_owners"].clear()
    assert {"currency_unverified", "ownership_unverified", "pending"} <= set(
        findings(r)[0]["warnings"]
    )
    r.current.transactions[0].update(payee="Pay App", cpData={})
    assert not findings(r)


def test_cashout_requires_reciprocal_exact_opposite_sides_to_be_linked():
    r = payment_review(wallet())
    bank, app = r.current.transactions
    bank["amount"] = 19.2
    for a, b in ((app, bank), (bank, app)):
        a.update(
            transfer={"id": b["id"]},
            coa={"type": "ACCOUNT", "id": b["accountId"]},
            isExcludedFromReports=True,
            isExcludedFromF2S=True,
        )
    (match,) = findings(r)
    assert match["kind"] == "payment_transfer" and match["linked"] and not match["warnings"]
    app["isExcludedFromReports"] = False
    assert findings(r)[0]["reports"] == "transfer_included"
    bank["amount"] = -19.2
    broken, funded = findings(r)
    assert broken["kind"] == "broken_transfer" and "sign" in broken["reason"]
    assert not funded["linked"] and "conflicting_link" in funded["warnings"]
    r.context["sync_issues"] = [{"transaction_id": "funding"}]
    assert {f["kind"] for f in findings(r)} == {
        "missing_transaction",
        "broken_transfer",
        "missing_bank_counterpart",
    }
    assert not reconcile_transaction(r, "purchase")["edges"]


def test_duplicates_keep_distinct_ids_and_avoid_other_dates_accounts_and_refunds():
    r = review(
        [
            row("first"),
            row("second", "-10.00"),
            row("credit", 10),
            row("other", account="a2"),
            row("later", day="2027-01-07"),
            row("investment", payee="Unrelated"),
        ]
    )
    r.current.transactions[-1]["type"] = "INVESTMENT"
    (duplicate,) = findings(r)
    assert duplicate["transaction_ids"] == ["first", "second"]
    assert duplicate["basis"] == "same_day_amount_statement"
    r.current.transactions[4]["cpData"]["id"] = "bank-first"
    assert any(
        f.get("basis") == "same_source_id" and f["transaction_ids"] == ["first", "later"]
        for f in findings(r)
    )
    assert not findings(r, selected={"credit"})


def test_pending_replacement_prefers_provider_reference_and_keeps_uncertainty():
    pending = dict(row("pending"), state="PENDING")
    post = row("post", -13, day="2027-01-12")
    r = review([pending, post, row("candidate"), row("other", day="2027-01-06")])
    assert findings(r, days=0)[0]["transaction_ids"] == ["pending", "candidate"]
    assert findings(r)[0]["transaction_ids"] == ["pending", "candidate", "other"]
    r.current.transactions[1]["cpData"]["cpPendingId"] = "bank-pending"
    (result,) = findings(r)
    assert result["transaction_ids"] == ["pending", "post"] and result["amount_changed"]
    assert result["basis"] == "pending_reference" and not r.replacements
    with pytest.raises(SimplifiError):
        audit_transactions(r, days=-1)


def test_source_id_connects_pending_after_adjustment_without_claiming_another_reference():
    r = review([dict(row("hold"), state="PENDING"), row("final", -13), row("unrelated")])
    r.current.transactions[2]["cpData"]["cpPendingId"] = "another-hold"
    assert not findings(r)
    r.current.transactions[1]["cpData"]["id"] = "bank-hold"
    (event,) = findings(r)
    assert event["basis"] == "same_source_id" and event["amount_changed"]
    assert event["transaction_ids"] == ["hold", "final"]


def test_offline_cache_gap_excludes_verified_replacements():
    r = review([row("original"), row("gone"), row("replacement")])
    r = r.model_copy(
        update={"current": r.current.model_copy(update={"transactions": [row("replacement")]})}
    )
    r.replacements["original"] = "replacement"
    assert findings(r) == [{"kind": "cache_gap", "transaction_ids": ["gone"]}]


def test_partial_tombstone_retains_pending_evidence_without_guessing():
    original = dict(row("old"), state="PENDING")
    r = review([{"id": "old", "isDeleted": True}, row("post")])
    report = audit_transactions(r, previous={"old": original})
    assert {f["kind"] for f in report["findings"]} == {"deleted_transaction", "pending_to_posted"}
    assert report["transactions"]["old"]["amount"] == "-10"
    assert report["transactions"]["old"]["unavailable"]


def test_transfer_outside_cache_is_unknown_and_missing_backlink_is_broken():
    a = dict(row("out"), transfer={"id": "in"}, coa={"type": "ACCOUNT", "id": "a2"})
    r = review([a])
    assert findings(r)[0]["kind"] == "unverified_transfer"
    r.current.transactions.append(row("in", 10, "a2"))
    assert findings(r)[0]["kind"] == "broken_transfer"


def test_offline_cli_preserves_review_and_checks_signed_statement_amount(
    tmp_path, monkeypatch, capsys
):
    r = review([row("txn", 18)])
    r.current.transactions[0]["cpData"]["amount"] = "-18.00"
    directory = tmp_path / "review"
    create_review(directory, r)
    before = (directory / "review.dpapi").read_bytes()
    monkeypatch.setattr("simplifi.review_cli.Client", Mock(side_effect=AssertionError))
    main(["audit", "--review", str(directory), "--days", "3"])
    result = json.loads(capsys.readouterr().out)
    assert result["scope"] == "cache" and result["days"] == 3
    assert result["findings"] == [
        {
            "kind": "statement_amount_mismatch",
            "transaction_ids": ["txn"],
            "statement_amount": "-18.00",
        }
    ]
    assert (directory / "review.dpapi").read_bytes() == before
