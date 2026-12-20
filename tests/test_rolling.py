"""Synthetic, disconnected review rotation and reconciliation coverage."""

import json
from datetime import date
from unittest.mock import Mock

import pytest

from simplifi.errors import SimplifiError, SimplifiHTTPError
from simplifi.review_cli import main
from simplifi.review_compaction import compact_review
from simplifi.review_management import confirm_records, refresh_transactions, unresolved_findings
from simplifi.review_models import Decision, Finding, Review, Snapshot
from simplifi.review_sync import sync_review
from simplifi.reviews import create_review, load_review, replace_encrypted
from simplifi.rolling import start_rolling, window_start
from simplifi.transaction_rules import digest, load_encrypted, save_encrypted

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


def _seed_pending(directory, *pending):
    review = load_review(directory)
    review.current.transactions.extend(pending)
    review.context["added_originals"].update({t["id"]: t.copy() for t in pending})
    review.findings[0].transaction_ids.extend(t["id"] for t in pending)
    replace_encrypted(directory / "review.dpapi", review.to_wire())


def _pending(tid="stale", **overrides):
    values = {"state": "PENDING", "source": "QCS_REFRESH_BANK_PENDING", **overrides}
    return row(tid, "2026-01-01", **values)


def _day_two(monkeypatch):
    monkeypatch.setattr("simplifi.review_sync.now", lambda: "2026-01-16T00:00:00+00:00")


@pytest.mark.parametrize("status", [400, 404])
def test_retire_only_after_independent_pending_checks(active, monkeypatch, status):
    directory, client = active
    _seed_pending(directory, _pending(), _pending("other", source="USER_OWNED_BANK_PENDING"))
    posted = row("recent2025", "2025-12-12", state="CLEARED")
    client.transaction.side_effect = SimplifiHTTPError(status, "", "")
    first = sync_review(client, directory)
    assert first["missing"] == 2 and first["pending_retired"] == 0
    assert sync_review(client, directory)["pending_retired"] == 0
    assert client.transaction.call_count == 2
    client.transactions.assert_called_with(
        date_on_after="2025-12-01", modified_after="2026-01-15T00:00:00+00:00"
    )
    _day_two(monkeypatch)
    # One pending row is back in the register despite the exact lookup failure.
    client.transactions.side_effect = [
        [],
        [posted, _pending("other", source="USER_OWNED_BANK_PENDING"), row("outside", "2024-01-01")],
    ]
    client.transaction.side_effect = [
        SimplifiHTTPError(status, "", ""),
        SimplifiHTTPError(status, "", ""),
        posted,
    ]
    result = sync_review(client, directory)
    assert result["pending_retired"] == 1 and result["missing"] == 0
    client.transactions.assert_called_with(date_on_after="2026-01-01")
    review = load_review(directory)
    assert {t["id"] for t in review.current.transactions} == {"other", "recent2025", "open2025"}
    assert "stale" not in review.context["added_originals"]
    assert review.findings[0].transaction_ids == ["open2025", "other"]
    assert [d.transaction_ids for d in review.decisions] == [["open2025"], ["other"]]
    key = review.context["pending_retirements"][0]["archive_digest"]
    backup = load_encrypted(directory / "retired" / (key[:16] + ".dpapi"))
    assert digest(backup) == key and "stale" in backup["context"]["added_originals"]
    client.transactions.side_effect = None
    client.transaction.reset_mock()
    assert sync_review(client, directory)["pending_retired"] == 0
    client.transaction.assert_not_called()


@pytest.mark.parametrize("failure", ["no-control", "unreadable", "wrong-id", "server", "archive"])
def test_pending_cleanup_fails_closed(active, monkeypatch, failure):
    directory, client = active
    _seed_pending(directory, _pending(source="SCHEDULED_TRANSACTION_PENDING"))
    miss = SimplifiHTTPError(400, "", "")
    client.transaction.side_effect = miss
    sync_review(client, directory)
    before = (directory / "review.dpapi").read_bytes()
    _day_two(monkeypatch)
    posted = row("recent2025", "2025-12-12", state="CLEARED")
    client.transactions.side_effect = [[], [] if failure == "no-control" else [posted]]
    client.transaction.side_effect = [
        miss,
        {
            "unreadable": miss,
            "wrong-id": row("wrong", "2026-01-01"),
            "server": SimplifiHTTPError(503, "", ""),
        }.get(failure, posted),
    ]
    if failure in ("no-control", "unreadable"):
        assert sync_review(client, directory)["missing"] == 1
        assert "stale" in load_review(directory).context["added_originals"]
    else:
        if failure == "archive":
            monkeypatch.setattr("simplifi.rolling.load_encrypted", lambda path: {})
        with pytest.raises(SimplifiError):
            sync_review(client, directory)
        assert (directory / "review.dpapi").read_bytes() == before


def test_pending_refresh_and_protections(active, monkeypatch):
    directory, client = active
    _seed_pending(
        directory,
        _pending(),
        _pending("young", postedOn="2026-01-03"),
        _pending("cleared", state="CLEARED"),
        _pending("unknown", source="SCHEDULED_TRANSACTION"),
        _pending("linked", transfer={"id": "linked-peer"}),
        _pending("split", split=[{}]),
        _pending("invest", investmentTxnType="BUY"),
        _pending("hold"),
        _pending("offset"),
        _pending("confirmed"),
    )
    review = load_review(directory)
    review.decisions[0].transaction_ids.append("hold")
    review.context["reimbursement_offsets"] = [{"credit_id": "offset", "expense_id": "recent2025"}]
    review.history.append({"kind": "execution", "outcomes": {"confirmed": "changed"}})
    replace_encrypted(directory / "review.dpapi", review.to_wire())
    client.transaction.side_effect = SimplifiHTTPError(404, "", "")
    assert sync_review(client, directory)["missing"] == 1
    client.transaction.assert_called_once_with("stale")
    _day_two(monkeypatch)
    client.transaction.side_effect = None
    client.transaction.return_value = _pending(state="CLEARED")
    result = sync_review(client, directory)
    assert result["pending_retired"] == result["missing"] == 0
    assert result["changed"] == 1
    assert (
        next(t for t in load_review(directory).current.transactions if t["id"] == "stale")["state"]
        == "CLEARED"
    )


def test_exact_refresh_resets_pending_absence(active, monkeypatch):
    directory, client = active
    _seed_pending(directory, _pending())
    miss = SimplifiHTTPError(404, "", "")
    client.transaction.side_effect = [miss, _pending(), miss]
    sync_review(client, directory)
    refresh_transactions(client, directory, ["stale"])
    assert not load_review(directory).context["sync_issues"]
    _day_two(monkeypatch)
    client.transactions.reset_mock()
    assert sync_review(client, directory)["pending_retired"] == 0
    assert client.transactions.call_count == 1
    assert load_review(directory).context["sync_issues"][0]["pending_since"] == "2026-01-16"


def test_pending_batch_limit_and_full_audit(active, monkeypatch):
    directory, client = active
    _seed_pending(directory, *(_pending(str(i)) for i in range(41)))
    client.transaction.side_effect = SimplifiHTTPError(404, "", "")
    assert sync_review(client, directory)["missing"] == 40
    assert sync_review(client, directory)["missing"] == 41
    assert client.transaction.call_count == 41
    _day_two(monkeypatch)
    posted = row("recent2025", "2025-12-12", state="CLEARED")
    client.transactions.return_value = [posted, row("open2025", "2025-02-12", "new")]

    def lookup(tid):
        if tid == "recent2025":
            return posted
        raise SimplifiHTTPError(404, "", "")

    client.transaction.side_effect = lookup
    client.transactions.reset_mock()
    result = sync_review(client, directory, full=True)
    assert result["pending_retired"] == 41 and result["missing"] == 0
    client.transactions.assert_called_once_with(date_on_after="2025-12-01")


def test_delta_only_analyzes_changed_and_new(active, monkeypatch):
    directory, client = active
    client.transactions.return_value = [row("fresh", "2026-01-04", "new")]
    result = sync_review(client, directory)
    client.transactions.assert_called_once_with(date_on_after="2025-12-01", modified_after=STAMP)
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


def test_rolling_excludes_old_arrivals_and_backfills_future_when_due(active, monkeypatch):
    directory, client = active
    client.transactions.return_value = [
        row("late", "2024-07-01", "new"),
        row("future", "2026-02-06", "new"),
    ]
    result = sync_review(client, directory)
    assert result["ignored_outside_window"] == 2
    assert result["added"] == result["analyzed_candidates"] == 0
    r = load_review(directory)
    assert not ({"late", "future"} & {str(t["id"]) for t in r.current.transactions})
    assert not ({"late", "future"} & r.context["added_originals"].keys())
    assert r.context["rolling"]["next_due"] == "2026-02-06"
    monkeypatch.setattr("simplifi.review_sync.now", lambda: "2026-02-07T00:00:00+00:00")
    result = sync_review(client, directory)
    assert result["date_backfill"] and not result["delta"]
    client.transactions.assert_called_with(date_on_after="2026-01-01")
    assert "next_due" not in load_review(directory).context["rolling"]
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


def test_historical_rewrites_do_not_flood_review_or_peer_groups(active):
    directory, client = active
    old = [
        row(f"historical-{i}", "2023-06-12", "new", payee="Sample", modifiedAt=STAMP)
        for i in range(1500)
    ]
    client.transactions.return_value = [
        *old,
        row("start", "2025-12-01", payee="Sample"),
        row("end", "2026-01-15", payee="Sample"),
        row("bank-date", "2026-01-01", "new", cpData={"txnOn": "2025-11-30"}),
    ]
    summary = sync_review(client, directory)
    r = load_review(directory)
    assert summary["received"] == 1503 and summary["ignored_outside_window"] == 1501
    assert summary["added"] == summary["analyzed_candidates"] == 2
    assert summary["summary"]["transactions"] == 4
    assert "historical-" not in json.dumps(r.to_wire())
    assert "bank-date" not in json.dumps(r.to_wire())
    assert len(r.findings) == 1
    client.transactions.return_value = old
    result = sync_review(client, directory)
    assert result["analyzed_candidates"] == result["added"] == 0
    assert load_review(directory).findings == r.findings


def test_cached_old_changes_and_tombstones_still_reconcile(active):
    directory, client = active
    client.transactions.return_value = [
        row("open2025", "2025-02-12", "new"),
        {"id": "recent2025", "isDeleted": True},
        {"id": "never-cached", "isDeleted": True},
    ]
    result = sync_review(client, directory)
    assert result["changed"] == 2 and result["analyzed_candidates"] == 0
    r = load_review(directory)
    rows = {t["id"]: t for t in r.current.transactions}
    assert rows["recent2025"]["isDeleted"] and "never-cached" not in rows
    assert rows["open2025"]["coa"]["id"] == "new"
    assert r.context["added_originals"]["open2025"]["coa"]["id"] == "old"
    assert len(r.findings) == 1 and unresolved_findings(directory)[0]["number"] == 8


def test_full_refresh_checks_older_carried_records_by_id(active):
    directory, client = active
    client.transactions.return_value = [
        row("recent2025", "2025-12-12", payee="Sample"),
        row("unrelated", "2023-01-01"),
    ]
    client.transaction.return_value = row("open2025", "2025-02-12", "new")
    result = sync_review(client, directory, full=True)
    client.transactions.assert_called_once_with(date_on_after="2025-12-01")
    client.transaction.assert_called_once_with("open2025")
    assert result["added"] == 0 and result["changed"] == 1


@pytest.mark.parametrize("damage", [None, "digest", "staging"])
def test_trim_only_proven_spillover_and_verify_backup(active, monkeypatch, damage):
    directory, client = active
    wire = load_review(directory).to_wire()
    olddate = "2024-03-04"
    extra = [
        row("noise", olddate),
        row("retained", olddate),
        row("pending", olddate, state="PENDING"),
        row("linked", olddate, transfer={"id": "recent2025"}),
        row("blocked", olddate),
        row("manual", olddate),
        row("changed", olddate),
        row("evidence", olddate),
    ]
    wire["current"]["transactions"].extend(extra)
    wire["context"]["added_originals"].update({t["id"]: dict(t) for t in extra})
    wire["context"]["sync_issues"] = [{"transaction_id": "blocked", "reason": "missing"}]
    wire["context"]["added_originals"]["changed"]["amount"] = -1
    wire["history"].append(
        {
            "kind": "sync",
            "modified_after": "2025-12-10T00:00:00Z",
            "started_at": STAMP,
            "added_ids": [t["id"] for t in extra],
        }
    )
    archived = digest(wire)
    path = directory / "retired" / (archived[:16] + ".dpapi")
    save_encrypted(path, wire if damage != "digest" else {})
    wire["history"] = [
        {"kind": "retirement", "archive_digest": archived},
        {"kind": "evidence", "finding_id": "doc", "note": "checked"},
    ]
    for number, (fid, tids) in enumerate(
        [
            ("group", ["recent2025", "noise", "retained"]),
            ("doc", ["evidence"]),
            ("special", ["manual"]),
            ("automatic", ["noise"]),
        ],
        9,
    ):
        wire["findings"].append(
            {
                "id": fid,
                "number": number,
                "title": "Example",
                "rationale": "Example",
                "transaction_ids": tids,
                "evidence": {}
                if fid == "special"
                else {"analysis": "mixed", "reference_transaction_ids": tids},
            }
        )
    wire["decisions"].append(
        {
            "id": "hold",
            "finding_id": "group",
            "transaction_ids": ["retained"],
            "action": "unresolved",
        }
    )
    replace_encrypted(directory / "review.dpapi", wire)
    before = (directory / "review.dpapi").read_bytes()
    initial = load_review(directory)
    if damage == "staging":
        monkeypatch.setattr(
            "simplifi.review_compaction.save_encrypted",
            lambda path, value: save_encrypted(path, {**value, "decisions": []}),
        )
    if damage:
        with pytest.raises(SimplifiError):
            compact_review(directory, trim_rolling=True)
        assert before == (directory / "review.dpapi").read_bytes()
        return
    result = compact_review(directory, trim_rolling=True)
    assert result["trimmed_transactions"] == 1
    assert next(directory.glob("precompact-*.dpapi")).read_bytes() == before
    after = load_review(directory)
    assert after.decisions == initial.decisions and after.history == initial.history
    assert "noise" not in json.dumps(after.to_wire())
    assert after.context["rolling"]["number_floor"] == 12
    assert after.findings[1].transaction_ids == ["recent2025", "retained"]
    assert compact_review(directory, trim_rolling=True)["backup"] is None
    client.transactions.assert_not_called()


def _history(directory, *, corrected=True):
    review = load_review(directory)
    rows = [
        row("example-a", "2025-11-05", payee="Store", cpData={"payee": "Example Store"}),
        row("example-b", "2025-12-05", payee="Store", cpData={"payee": "Example Store"}),
    ]
    ids = [t["id"] for t in rows]
    review.current.transactions.extend(rows)
    review.context["added_originals"].update({t["id"]: t for t in rows})
    review.findings.append(
        Finding(id="merchant", number=50, title="Review", rationale="Sample", transaction_ids=ids)
    )
    review.decisions.append(
        Decision(
            id="choice",
            finding_id="merchant",
            transaction_ids=ids,
            action="category" if corrected else "confirm",
            category_id="old" if corrected else None,
        )
    )
    if corrected:
        review.history.append({"kind": "execution", "outcomes": dict.fromkeys(ids, "changed")})
    replace_encrypted(directory / "review.dpapi", review.to_wire())


def test_combined_cli_shows_deduplicated_advice_and_timings(active, monkeypatch, capsys):
    directory, client = active
    _history(directory)
    fresh = row(
        "fresh",
        "2026-01-05",
        "new",
        payee="Store",
        amount="-9.00",
        cpData={"payee": "Example Store"},
    )
    client.transactions.return_value = [fresh]
    monkeypatch.setattr("simplifi.review_cli.Client", lambda **kwargs: client)
    main(["review", "--review", str(directory)])
    result = json.loads(capsys.readouterr().out)
    assert result["added"] == result["proposed_corrections"] == len(result["activity"]) == 1
    item = result["activity"][0]
    assert item["activity"] == "new" and item["category"] == "Other"
    assert item["suggestion"] == {
        "category_id": "old",
        "category": "Food",
        "examples": 2,
        "confidence": "high",
        "cadence": "monthly",
        "matched_on": ["account", "payee", "direction", "statement", "amount"],
    }
    assert set(item["finding_numbers"]) <= set(result["outstanding"]["findings"])
    assert result["rules"]["held"][0]["reason"] == "mixed_history_or_convention"
    assert result["timings"]["total_ms"] > 0 and not result["live_changes"]
    assert load_review(directory).current.transactions[-1] == fresh
    client.transaction_rules.assert_not_called()
    assert not any(
        call[0].startswith(("write", "update", "create")) for call in client.method_calls
    )


def test_audit_compares_each_delta_with_immediate_prior_cache(active):
    directory, client = active
    client.transactions.return_value = [
        row("new", "2026-01-04", state="PENDING"),
        row("posted", "2026-01-06", amount=-12),
    ]
    assert not sync_review(client, directory, report=True)["audit"]["findings"]
    client.transactions.return_value = [row("new", "2026-01-06", state="CLEARED", amount=-12)]
    result = sync_review(client, directory, report=True)
    assert result["delta"] and result["audit"]["scope"] == "changes"
    transition, duplicate = result["audit"]["findings"]
    assert transition["kind"] == "pending_to_posted" and transition["amount_changed"]
    assert duplicate["kind"] == "possible_duplicate"
    assert duplicate["transaction_ids"] == ["new", "posted"]
    client.transactions.return_value = [row("new", "2026-01-06", state="CLEARED", amount=-11)]
    (changed,) = sync_review(client, directory)["audit"]["findings"]
    assert changed["kind"] == "amount_changed" and changed["previous_amount"] == "-12"
    client.transactions.return_value = []
    assert not sync_review(client, directory, report=True)["audit"]["findings"]
    client.transaction.assert_not_called()
    assert client.transactions.call_count == 4
    assert not any(
        call[0].startswith(("write", "update", "create")) for call in client.method_calls
    )


def _rule(account="bank", target="old", operator="CONTAINS"):
    return {
        "id": "test",
        "payeeSourceCondition": {
            "payeeType": "STATEMENT",
            "payeeMatchingCriteria": [{"payeeMatchingOperator": operator, "payeeName": "STORE"}],
        },
        "accountSourceCondition": {"accountSourceType": "SPECIFIC", "accountSourceIds": [account]},
        "coaTargetCondition": {"type": "CATEGORY", "id": target},
    }


@pytest.mark.parametrize(
    ("rules", "reason"),
    [
        ([_rule()], "existing_rule"),
        ([_rule(target="new")], "possible_conflict"),
        ([_rule(operator="UNKNOWN")], "existing_rule"),
        ([_rule(account="second"), dict(_rule(), isDeleted=True)], None),
    ],
)
def test_future_rule_checks_history_and_existing_scope(active, rules, reason):
    from simplifi.rule_creation import creation_payload

    directory, client = active
    _history(directory)
    client.transaction_rules.return_value = rules
    result = sync_review(client, directory, report=True)
    client.transaction_rules.assert_called_once_with()
    if reason:
        assert not result["rules"]["suggestions"] and result["rules"]["held"][0]["reason"] == reason
    else:
        item = result["rules"]["suggestions"][0]
        assert item["corrections"] == 2 and item["future_only"]
        payload = creation_payload(item["changes"], client_id="example-id")
        assert payload["applyToExistingTransactions"] is False
        assert payload["accountSourceCondition"]["accountSourceIds"] == ["bank"]
        assert (
            payload["payeeSourceCondition"]["payeeMatchingCriteria"][0]["payeeMatchingOperator"]
            == "EQUALS"
        )
    client.transactions.return_value = []
    again = sync_review(client, directory, report=True)
    assert again["rules"] == result["rules"] and not again["activity"]


def test_unverified_no_training_and_rule_read_failure_atomic(active):
    directory, client = active
    _history(directory)
    review = load_review(directory)
    client.transaction_rules.side_effect = SimplifiHTTPError(503, "", "")
    before = (directory / "review.dpapi").read_bytes()
    with pytest.raises(SimplifiHTTPError):
        sync_review(client, directory, report=True)
    assert (directory / "review.dpapi").read_bytes() == before
    review.history.pop()
    replace_encrypted(directory / "review.dpapi", review.to_wire())
    assert not sync_review(client, directory, report=True)["rules"]["suggestions"]
    assert client.transaction_rules.call_count == 1


def test_category_decisions_do_not_cross_direction_or_account(active):
    directory, client = active
    _history(directory, corrected=False)
    client.transactions.return_value = [
        row("refund", "2026-01-05", "new", payee="Store", amount=9),
        row("second", "2026-01-05", "new", payee="Store", accountId="second"),
    ]
    result = sync_review(client, directory, report=True)
    assert result["proposed_corrections"] == 0
    client.transaction_rules.assert_not_called()


def test_seed_history_rejects_wrong_archive(active):
    directory, client = active
    review = load_review(directory)
    review.context["rolling"].pop("examples")
    replace_encrypted(directory / "review.dpapi", review.to_wire())
    source = directory.parent / "source"
    sync_review(client, directory, report=True, sources=[source])
    assert len(load_review(directory).context["rolling"]["examples"]) == 1
    wire = load_review(source).to_wire()
    wire["context"]["changed"] = True
    replace_encrypted(source / "review.dpapi", wire)
    with pytest.raises(SimplifiError, match="handoff"):
        sync_review(client, directory, report=True, sources=[source])


def test_health_journal_blocks_before_sync(active, monkeypatch):
    from simplifi.review_health import health

    directory, client = active
    monkeypatch.setattr("simplifi.review_health.auth_status", lambda: "current")
    assert health(directory)["ok"]
    journal = directory / "local-journal"
    confirmation = digest("mock")
    step = {"status": "dispatched", "result": None}
    save_encrypted(
        journal / "checkpoint-00000000.dpapi",
        {
            "version": 1,
            "previous": None,
            "plan_digest": confirmation,
            "sequence": 0,
            "steps": [step],
        },
    )
    assert health(directory)["journals"]["issues"] == {"missing_backup": 1}
    save_encrypted(
        journal / "backup-00000000.dpapi",
        {"operation": {"transaction_id": "one"}, "plan_digest": confirmation},
    )
    assert health(directory)["journals"]["issues"] == {"uncertain_dispatch": 1}
    with pytest.raises(SimplifiError, match="health"):
        sync_review(client, directory, report=True)
    client.transactions.assert_not_called()
    (journal / "checkpoint-00000000.dpapi").write_bytes(b"bad")
    assert health(directory)["journals"]["issues"] == {"unreadable_journal": 1}


def test_health_reports_only_aggregate_evidence(active, monkeypatch, capsys):
    directory, _ = active
    review = load_review(directory)
    review.history.extend(
        [
            {"kind": "evidence", "finding_id": "absent", "note": "private"},
            {"kind": "retirement", "archive_digest": digest("absent")},
        ]
    )
    review.current.transactions.append(row("orphan", "2026-01-01"))
    review.context["sync_cursor"] = "2099-01-01T00:00:00Z"
    replace_encrypted(directory / "review.dpapi", review.to_wire())
    monkeypatch.setattr("simplifi.review_health.TokenStore", lambda: Mock(load=lambda: None))
    monkeypatch.setattr("simplifi.review_cli.Client", Mock(side_effect=AssertionError))
    main(["health", "--review", str(directory)])
    text = capsys.readouterr().out
    info = json.loads(text)
    assert not info["ok"] and info["auth_cache"] == "missing"
    assert "private" not in text and str(directory) not in text
    assert info["cache_issues"] == {
        "invalid_archive": 1,
        "orphan_evidence": 1,
        "missing_originals": 1,
        "invalid_cursor": 1,
    }


@pytest.mark.parametrize(
    ("access", "refresh", "expected"),
    [
        ("2099", "2020", "current"),
        ("2020", "2099", "refresh_required"),
        ("2020", "2020", "expired_or_unknown"),
    ],
)
def test_health_no_network_auth_status(monkeypatch, access, refresh, expected):
    from simplifi.review_health import auth_status

    model = Mock(
        access_token_expires_at=access + "-01-01T00:00:00Z",
        refresh_token_expires_at=refresh + "-01-01T00:00:00Z",
    )
    monkeypatch.setattr("simplifi.review_health.TokenStore", lambda: Mock(load=lambda: model))
    assert auth_status() == expected


def test_mixed_history_requires_two_consistent_examples(active):
    from simplifi.review_advice import advice
    from simplifi.rolling import learn_categories

    directory, _ = active
    _history(directory, corrected=False)
    review = load_review(directory)
    policy = review.context["rolling"]
    learn_categories(review, policy)
    sample = row("item", "2026-01-05", "new", payee="Store", cpData={"payee": "Example Store"})
    review.current.transactions.append(sample)
    alternative = {
        **policy["examples"][digest("example-a")],
        "category": "new",
        "amount": "-5",
        "statement": "Other",
    }
    policy["examples"][digest("other")] = alternative
    assert advice(review, {"item"})["item"]["category_id"] == "old"
    sample["amount"] = -5
    assert not advice(review, {"item"})
    sample["amount"] = -9
    policy["examples"].pop(digest("example-b"))
    assert not advice(review, {"item"})


def test_unanimous_convention_overrides_history_and_rules(active):
    directory, client = active
    _history(directory)
    review = load_review(directory)
    review.context["analysis_preferences"]["conventions"] = [
        {"id": "testing", "payee_contains": "Store", "category_ids": ["new"], "note": "example"}
    ]
    replace_encrypted(directory / "review.dpapi", review.to_wire())
    client.transactions.return_value = [row("fresh", "2026-01-05", "old", payee="Store")]
    result = sync_review(client, directory, report=True)
    assert result["activity"][0]["suggestion"]["category_id"] == "new"
    client.transaction_rules.assert_not_called()


def test_verified_but_unprojected_journal_is_flagged(active):
    from simplifi.review_health import check_journals

    directory, _ = active
    review = load_review(directory)
    journal = directory.parent / "external"
    confirmation = digest("example")
    step = {"status": "verified", "result": {}}
    save_encrypted(
        journal / "checkpoint-00000000.dpapi",
        {
            "version": 1,
            "previous": None,
            "plan_digest": confirmation,
            "sequence": 0,
            "steps": [step],
        },
    )
    save_encrypted(
        journal / "backup-00000000.dpapi",
        {"operation": {"transaction_id": "one"}, "plan_digest": confirmation},
    )
    assert check_journals(directory, [journal], review=review)["issues"] == {
        "unprojected_execution": 1
    }
    review.history.append({"kind": "execution", "plan_digest": confirmation})
    assert not check_journals(directory, [journal], review=review)["issues"]
