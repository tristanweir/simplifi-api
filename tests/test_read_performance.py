"""Read fan-out and serial scoped writes with synthetic data only."""

from copy import deepcopy
from threading import Barrier, Lock, get_ident
from unittest.mock import Mock

import pytest

from simplifi.client import Client, read_snapshot, read_transactions
from simplifi.errors import SimplifiError
from simplifi.review_metrics import timings
from simplifi.review_models import Decision, Finding, Review, Snapshot
from simplifi.reviews import create_review
from simplifi.transaction_plans import (
    execute_transaction_plan,
    prepare_transaction_plan,
    transaction_plan_status,
)


def synthetic_client():
    store = Mock()
    store.load.return_value = None
    client = Client(dataset_id="sample", token_store=store)
    client.auth = Mock()
    client.auth.ensure_access_token.return_value = "before"
    return client


def test_parallel_gets_isolated_bounded_and_ordered(monkeypatch):
    client = synthetic_client()
    barrier = Barrier(4, timeout=5)
    workers = {}
    lock = Lock()

    def rotate():
        client.auth.ensure_access_token.return_value = "after"
        return "after"

    def request(session, method, url, **kwargs):
        assert method == "GET"
        with lock:
            assert workers.setdefault(get_ident(), session) is session
        if kwargs["headers"]["Authorization"] == "Bearer before":
            barrier.wait()
            return Mock(status_code=401)
        return Mock(status_code=200, content=b"{}", json=lambda: {"id": url.split("/")[-1]})

    client.auth.refresh_access_token.side_effect = rotate
    monkeypatch.setattr("simplifi.client.SecureSession.request", request)
    ids = [str(i) for i in range(18)]
    with timings() as stats:
        assert [t["id"] for t in read_transactions(client, ids)] == ids
    assert stats["api_count"] == 18
    assert len(set(workers.values())) == 4
    client.auth.refresh_access_token.assert_called_once()


def test_parallel_snapshot_and_injected_session(monkeypatch):
    client = synthetic_client()
    barrier = Barrier(3, timeout=5)

    def request(session, method, url, **kwargs):
        assert method == "GET"
        barrier.wait()
        if url.endswith("/transactions"):
            assert kwargs["params"]["modifiedAfter"] == "cursor"
        return Mock(status_code=200, content=b"{}", json=lambda: [url.split("/")[-1]])

    monkeypatch.setattr("simplifi.client.SecureSession.request", request)
    with timings() as stats:
        assert read_snapshot(client, {"modified_after": "cursor"}) == [
            ["transactions"],
            ["categories"],
            ["accounts"],
        ]
    assert stats["page_count"] == 3
    injected = Client(session=Mock(), token_store=Mock(), dataset_id="sample")
    injected.transaction = Mock(side_effect=lambda tid: tid)
    assert read_transactions(injected, ["b", "a"]) == ["b", "a"]


@pytest.mark.parametrize("drift", [None, "earlier", "next"])
def test_batch_linear_requests_and_drift(tmp_path, monkeypatch, drift):
    ids = [f"t{i}" for i in range(10)]
    store = {
        tid: {
            "id": tid,
            "accountId": "a",
            "amount": -7,
            "payee": "Example",
            "postedOn": "2025-01-01",
            "type": "CASH_FLOW",
            "coa": {"type": "CATEGORY", "id": "old"},
        }
        for tid in ids
    }
    snap = Snapshot(
        dataset_id="sample",
        start="2025-01-01",
        end="2025-01-31",
        downloaded_at="2025-01-31",
        transactions=list(store.values()),
        categories=[{"id": "new", "name": "Example"}],
    )
    review = Review(
        id="r",
        original=snap,
        current=snap,
        findings=[
            Finding(id="f", number=1, title="Check", rationale="Synthetic", transaction_ids=ids)
        ],
        decisions=[
            Decision(
                id="d", finding_id="f", transaction_ids=ids, action="category", category_id="new"
            )
        ],
    )
    directory = tmp_path / "review"
    create_review(directory, review)
    client = Mock(dataset_id="sample")
    client.transaction.side_effect = lambda tid: deepcopy(store[tid])
    client.categories.return_value = snap.categories
    client.auth.ensure_access_token.return_value = "synthetic"
    path = tmp_path / "plan.dpapi"
    info = prepare_transaction_plan(client, directory, plan_path=path)
    calls = []

    def send(session, method, url, **kwargs):
        assert method == "PUT"
        row = kwargs["json"]
        calls.append(row["id"])
        store[row["id"]] = deepcopy(row)
        if drift == "earlier" and len(calls) == 2:
            store["t0"]["amount"] = 77
        if drift == "next" and len(calls) == 1:
            store["t1"]["amount"] = 77
        return Mock(status_code=200)

    monkeypatch.setattr("simplifi.category_update.SingleCategorySession.request", send)

    def execute():
        execute_transaction_plan(
            client,
            path,
            confirmation=info["confirmation"],
            review_dir=directory,
            journal_dir=tmp_path / "j",
        )

    if drift:
        with pytest.raises(SimplifiError):
            execute()
        assert calls == (["t0"] if drift == "next" else ids)
        assert not transaction_plan_status(tmp_path / "j")["complete"]
        with pytest.raises(SimplifiError):
            execute()
        assert len(calls) == len(set(calls))
    else:
        execute()
        assert client.transaction.call_count == 6 * len(ids)
        assert calls == ids
        execute()
        assert calls == ids
