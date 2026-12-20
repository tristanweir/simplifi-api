"""Synthetic, disconnected review rotation and reconciliation coverage."""

import json
from datetime import date
from unittest.mock import Mock

import pytest

from simplifi.errors import SimplifiError
from simplifi.review_cli import main
from simplifi.review_management import confirm_records, unresolved_findings
from simplifi.review_models import Decision, Finding, Review, Snapshot
from simplifi.review_sync import sync_review
from simplifi.reviews import create_review, load_review, replace_encrypted
from simplifi.rolling import start_rolling, window_start
from simplifi.transaction_rules import digest, load_encrypted

STAMP = "2025-12-31T12:00:00+00:00"


def row(tid, day, category="old", **overrides):
    return {
        "id": tid,
        "accountId": "bank",
        "type": "CASH_FLOW",
        "payee": "Example",
        "amount": -9,
        "postedOn": day,
        "coa": {"id": category, "type": "CATEGORY"},
        **overrides,
    }


def archive(directory, year=2025, dataset="sample"):
    rows = [
        row("paid" + str(year), f"{year}-01-03"),
        row("open" + str(year), f"{year}-02-12"),
        row("implicit" + str(year), f"{year}-02-21"),
        row("recent" + str(year), f"{year}-12-12", payee="Sample"),
    ]
    snapshot = Snapshot(
        dataset_id=dataset,
        downloaded_at=STAMP,
        start=date(year, 1, 1),
        end=date(year, 12, 31),
        transactions=rows,
        accounts=[{"id": "bank", "type": "BANK"}],
        categories=[{"id": "old", "name": "Food"}, {"id": "new", "name": "Other"}],
    )
    review = Review(
        id="source" + str(year),
        original=snapshot,
        current=snapshot,
        findings=[
            Finding(
                id="f",
                number=8,
                title="Check",
                rationale="Why",
                transaction_ids=[t["id"] for t in rows[:3]],
            )
        ],
        decisions=[
            Decision(
                id="confirm", finding_id="f", transaction_ids=[rows[0]["id"]], action="confirm"
            ),
            Decision(
                id="wait",
                finding_id="f",
                transaction_ids=[rows[1]["id"]],
                action="unresolved",
                note="Wait",
            ),
        ],
        context={
            "sync_cursor": STAMP,
            "analysis_preferences": {"account_owners": {"bank": "Person"}},
            "private_account_context": {"note": "private"},
            "escrow_budgeting": {"note": "test"},
        },
    )
    create_review(directory, review)
    return review


@pytest.fixture
def active(tmp_path, monkeypatch):
    source = tmp_path / "source"
    dest = tmp_path / "active"
    review = archive(source)
    start_rolling(dest, [source])
    client = Mock(dataset_id="sample")
    client.accounts.return_value = review.current.accounts
    client.categories.return_value = review.current.categories
    client.transactions.return_value = []
    monkeypatch.setattr("simplifi.review_sync.now", lambda: "2026-01-15T00:00:00+00:00")
    return dest, client


def test_offline_migration_keeps_archives_preferences_and_backlog(tmp_path, monkeypatch, capsys):
    sources = [tmp_path / "first", tmp_path / "second"]
    for year, path in enumerate(sources, 2024):
        archive(path, year)
    before = {p: p.read_bytes() for source in sources for p in source.glob("*.dpapi")}
    monkeypatch.setattr("simplifi.review_cli.Client", Mock(side_effect=AssertionError))
    dest = tmp_path / "active"
    main(
        [
            "--timings",
            "rolling-init",
            "--review",
            str(dest),
            "--source",
            str(sources[1]),
            "--source",
            str(sources[0]),
        ]
    )
    out = capsys.readouterr()
    assert json.loads(out.err)["load_count"] == 2
    assert "Person" not in out.err and "Person" not in out.out
    assert json.loads(out.out)["rolling"]["archived_entries"] == 2
    current = load_review(dest)
    assert current.current.start == date(2025, 11, 1)
    assert current.context["analysis_preferences"]["account_owners"] == {"bank": "Person"}
    assert current.context["escrow_budgeting"]["note"] == "test"
    assert current.context["private_account_context"]["note"] == "private"
    assert {d.action for d in current.decisions} == {"unresolved"}
    assert {d.note for d in current.decisions} == {"Wait"}
    assert len({f.number for f in current.findings}) == 2
    main(["unresolved", "--review", str(dest), "--include-archived"])
    result = json.loads(capsys.readouterr().out)
    assert {x["transaction_id"] for x in result["archived"]} == {"implicit2024", "implicit2025"}
    assert len(result["active"]) == 2
    assert all(p.read_bytes() == b for p, b in before.items())
    with pytest.raises(SimplifiError):
        start_rolling(dest, sources)


def test_reject_mixed_or_overlapping_sources(tmp_path):
    archive(tmp_path / "a")
    archive(tmp_path / "b", 2024, "other")
    for second in ("b", "a"):
        with pytest.raises(SimplifiError):
            start_rolling(tmp_path / "out", [tmp_path / "a", tmp_path / second])
    assert not (tmp_path / "out").exists()


def test_delta_only_analyzes_changed_and_new(active, monkeypatch):
    directory, client = active
    client.transactions.return_value = [row("fresh", "2026-01-04", "new")]
    result = sync_review(client, directory)
    client.transactions.assert_called_once_with(modified_after=STAMP)
    assert result["analyzed_candidates"] == 1
    r = load_review(directory)
    assert r.current.start == date(2025, 12, 1)
    assert r.findings[-1].transaction_ids == ["fresh"]
    assert r.findings[-1].evidence["category_id"] == "old"
    assert r.findings[-1].number > 8
    assert r.current.transactions[-1]["coa"]["id"] == "new"
    monkeypatch.setattr("simplifi.review_sync.analyze", Mock(side_effect=AssertionError))
    assert sync_review(client, directory)["analyzed_candidates"] == 0
    assert load_review(directory).findings == r.findings


def test_late_arrivals_and_future_activation(active, monkeypatch):
    directory, client = active
    client.transactions.return_value = [
        row("late", "2024-07-01", "new"),
        row("future", "2026-02-06", "new"),
    ]
    sync_review(client, directory)
    tids = {t for f in load_review(directory).findings for t in f.transaction_ids}
    assert "late" in tids and "future" not in tids
    client.transactions.return_value = []
    monkeypatch.setattr("simplifi.review_sync.now", lambda: "2026-02-07T00:00:00+00:00")
    sync_review(client, directory)
    assert "future" in {t for f in load_review(directory).findings for t in f.transaction_ids}


def test_long_gap_short_window_rotation_and_evidence(active, monkeypatch):
    directory, client = active
    monkeypatch.setattr("simplifi.review_sync.now", lambda: "2026-08-22T00:00:00+00:00")
    client.transactions.return_value = [row("gap", "2026-03-14", "new")]
    sync_review(client, directory, days=10)
    r = load_review(directory)
    assert r.current.start == date(2025, 12, 31)
    assert r.context["rolling"]["days"] == 10
    assert {t["id"] for t in r.current.transactions} == {"open2025", "gap"}
    assert len(unresolved_findings(directory)) == 2
    archive = next((directory / "retired").glob("*.dpapi"))
    assert digest(load_encrypted(archive)) == r.history[0]["archive_digest"]
    client.transactions.return_value = []
    sync_review(client, directory)
    assert load_review(directory).current.start == date(2026, 8, 13)
    confirm_records(directory, 8, ["open2025"], note="done")
    sync_review(client, directory)
    r = load_review(directory)
    assert [t["id"] for t in r.current.transactions] == ["gap"]
    assert r.findings[0].number > 8
    assert "gap" in r.context["added_originals"]
    assert "open2025" not in r.context["added_originals"]


def test_widening_requires_backfill_and_no_manual_gaps(active):
    directory, client = active
    with pytest.raises(SimplifiError):
        sync_review(client, directory, modified_after="2026-01-13T00:00:00Z")
    client.transactions.assert_not_called()
    client.transactions.return_value = load_review(directory).current.transactions
    assert not sync_review(client, directory, days=120)["delta"]
    client.transactions.assert_called_once_with(date_on_after="2025-09-18")


def test_no_rotation_on_failure(active, monkeypatch):
    directory, client = active
    before = (directory / "review.dpapi").read_bytes()
    client.dataset_id = "other"
    with pytest.raises(SimplifiError):
        sync_review(client, directory)
    client.dataset_id = "sample"
    monkeypatch.setattr("simplifi.review_sync.now", lambda: "2026-05-01T00:00:00+00:00")
    monkeypatch.setattr("simplifi.rolling.save_encrypted", Mock(side_effect=OSError))
    with pytest.raises(OSError):
        sync_review(client, directory)
    assert before == (directory / "review.dpapi").read_bytes()


def test_ambiguous_and_other_account_do_not_suggest(active):
    directory, client = active
    r = load_review(directory)
    next(iter(r.context["rolling"]["merchant_categories"].values())).append("new")
    replace_encrypted(directory / "review.dpapi", r.to_wire())
    client.transactions.return_value = [
        row("new", "2026-01-10", "new"),
        row("other", "2026-01-10", "new", accountId="elsewhere"),
    ]
    sync_review(client, directory)
    assert len(load_review(directory).findings) == 1


def test_calendar_policy_and_validation():
    assert window_start(date(2024, 3, 1)) == date(2024, 2, 1)
    assert window_start(date(2024, 3, 1), 2) == date(2024, 2, 29)
    for days in (0, -1, False, 999999999):
        with pytest.raises(SimplifiError):
            window_start(date(2026, 1, 1), days)


def test_override_can_return_to_calendar_and_reject_future_cursor(active):
    directory, client = active
    sync_review(client, directory, days=4)
    client.transactions.return_value = load_review(directory).current.transactions
    sync_review(client, directory, calendar=True)
    client.transactions.assert_called_with(date_on_after="2025-12-01")
    r = load_review(directory)
    assert r.context["rolling"]["days"] is None
    r.context["sync_cursor"] = "2029-04-01T00:00:00Z"
    replace_encrypted(directory / "review.dpapi", r.to_wire())
    client.transactions.reset_mock()
    with pytest.raises(SimplifiError):
        sync_review(client, directory)
    client.transactions.assert_not_called()


def test_archived_replacements_and_offsets_survive_rotation(tmp_path, monkeypatch):
    source = tmp_path / "source"
    directory = tmp_path / "active"
    r = archive(source)
    wire = r.to_wire()
    wire["current"]["transactions"][1]["id"] = "new-id"
    wire["replacements"] = {"open2025": "new-id"}
    wire["context"]["reimbursement_offsets"] = [
        {"credit_id": "paid2025", "expense_id": "implicit2025", "amount_difference": "0.00"}
    ]
    wire["context"]["sync_issues"] = [{"transaction_id": "recent2025", "reason": "Investigate"}]
    replace_encrypted(source / "review.dpapi", wire)
    start_rolling(directory, [source])
    client = Mock(dataset_id="sample")
    client.categories.return_value = r.current.categories
    client.accounts.return_value = r.current.accounts
    client.transactions.return_value = []
    monkeypatch.setattr("simplifi.review_sync.now", lambda: "2026-05-01T00:00:00+00:00")
    sync_review(client, directory)
    restored = load_review(directory)
    assert restored.replacements == {"open2025": "new-id"}
    assert "open2025" in restored.context["added_originals"]
    assert restored.context["used_reimbursement_expense_ids"] == ["implicit2025"]
    assert {t["id"] for t in restored.current.transactions} == {
        "paid2025",
        "new-id",
        "implicit2025",
        "recent2025",
    }


def test_new_uncategorized_item_and_changed_row_do_not_reopen_unchanged_peers(active):
    directory, client = active
    client.transactions.return_value = [
        row("unassigned", "2026-01-07", payee="Unseen", coa={"type": "UNCATEGORIZED", "id": "0"}),
        row("peer", "2026-01-07", "new", payee="Sample"),
    ]
    sync_review(client, directory)
    r = load_review(directory)
    new = {
        f.evidence.get("analysis"): f.transaction_ids
        for f in r.findings
        if "analysis" in f.evidence
    }
    assert new == {"mixed": ["peer"], "uncategorized": ["unassigned"]}
    assert all(d.action == "unresolved" for d in r.decisions)
    client.transactions.return_value = [row("recent2025", "2025-12-12", payee="Sample", amount=-12)]
    assert sync_review(client, directory)["changed"] == 1
    assert next(
        f for f in load_review(directory).findings if f.evidence.get("analysis") == "mixed"
    ).transaction_ids == ["peer", "recent2025"]


def test_source_pending_change_is_never_reauthorized(tmp_path):
    src = tmp_path / "fixed"
    dest = tmp_path / "rolling"
    wire = archive(src).to_wire()
    wire["decisions"].append(
        {
            "id": "pending",
            "finding_id": "f",
            "transaction_ids": ["implicit2025"],
            "action": "category",
            "category_id": "new",
            "note": "pending",
        }
    )
    wire["history"].append({"kind": "execution", "outcomes": {"implicit2025": "changed"}})
    replace_encrypted(src / "review.dpapi", wire)
    start_rolling(dest, [src])
    r = load_review(dest)
    assert all(d.action == "unresolved" for d in r.decisions)
    assert any("implicit2025" in d.transaction_ids and "journal" in d.note for d in r.decisions)
