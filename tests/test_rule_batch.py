"""Disconnected batch creation tests, including register read budgets and recovery."""

import json
from copy import deepcopy
from threading import Barrier
from unittest.mock import Mock
from uuid import UUID

import pytest

from simplifi.client import Client
from simplifi.errors import ReadOnlyViolation, SimplifiError
from simplifi.journal_store import JournalStore
from simplifi.rule_creation import (
    BatchCreationJournal,
    RuleCreationBatch,
    execute_rule_creation,
    inspect_rule_creation,
    prepare_rule_creation,
)
from simplifi.rules_cli import main
from simplifi.transaction_rules import PREVIEW_PATH, load_encrypted


def rule(name):
    return {
        "payeeSourceCondition": {
            "payeeType": "STATEMENT",
            "payeeMatchingCriteria": [{"payeeMatchingOperator": "EQUALS", "payeeName": name}],
        },
        "coaTargetCondition": {"type": "CATEGORY", "id": "food"},
        "accountSourceCondition": {"accountSourceType": "SPECIFIC", "accountSourceIds": ["bank"]},
    }


class Server:
    dataset_id = "sample"

    def __init__(self, root):
        self.path = root / "batch.dpapi"
        self.journal = root / "journal"
        self.register = [
            {"id": "one", "accountId": "bank", "amount": -4, "cpData": {"payee": "Cafe 0"}}
        ]
        self.rules = {"seed": {"id": "seed", **rule("Seed")}}
        self.category_rows = [{"id": "food", "name": "Meals"}]
        self.account_rows = [{"id": "bank"}, {"id": "another"}]
        self.calls = []
        self.writes = []
        self.previews = {}
        self.delta = None
        self.after = None
        self.before = None

    def transactions(self, **query):
        self.calls.append(query)
        rows = self.register if not query or self.delta is None else self.delta
        return deepcopy(rows)

    def accounts(self):
        return deepcopy(self.account_rows)

    def categories(self):
        return deepcopy(self.category_rows)

    def transaction_rules(self):
        return deepcopy(list(self.rules.values()))

    def request(self, client, method, path, payload):
        assert client is self and method == "POST"
        assert payload["applyToExistingTransactions"] is False
        if path == PREVIEW_PATH:
            name = payload["payeeSourceCondition"]["payeeMatchingCriteria"][0]["payeeName"]
            return {"transactions": deepcopy(self.previews.get(name, []))}
        assert path == "/transaction-rules"
        i = len(self.writes)
        state = JournalStore(self.journal).read()
        assert state.steps[i].status == "dispatched"
        assert (self.journal / f"backup-{i:08d}.dpapi").is_file()
        self.writes.append(payload["clientId"])
        if self.before:
            self.before(i)
        # Insert immediately after the seed, changing the previous creation's neighbor.
        key = f"created-{i}"
        row = {
            **deepcopy(payload),
            "id": key,
            "prevTransactionRuleId": "seed",
            "clientId": str(UUID(payload["clientId"])).upper(),
        }
        old = self.rules["seed"].get("nextTransactionRuleId")
        if old:
            self.rules[old].update(prevTransactionRuleId=key, dbVersion=i)
            row["nextTransactionRuleId"] = old
        self.rules["seed"].update(nextTransactionRuleId=key, dbVersion=i)
        self.rules[key] = row
        if self.after:
            self.after(i)
        return {"resource": deepcopy(row)}

    def prepare(self, n=3, strict=False):
        self.info = prepare_rule_creation(
            self, [rule(f"Cafe {i}") for i in range(n)], plan_path=self.path, strict=strict
        )
        return self.info

    def execute(self):
        return execute_rule_creation(
            self, self.path, confirmation=self.info["confirmation"], journal_dir=self.journal
        )


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "requests.sessions.Session.request", Mock(side_effect=AssertionError("Live API disabled"))
    )
    api = Server(tmp_path)
    monkeypatch.setattr("simplifi.rule_creation._request", api.request)
    return api


@pytest.mark.parametrize(("strict", "full_count"), [(False, 2), (True, 7)])
def test_six_rules_share_register_and_verify_chain(server, strict, full_count):
    info = server.prepare(6, strict)
    assert info == inspect_rule_creation(server.path)
    assert len(info["operations"]) == 6 and info["final_full_audit"]
    assert info["verification"] == ("strict" if strict else "incremental")
    assert server.execute()["complete"]
    assert server.calls.count({}) == full_count
    cursor = load_encrypted(server.path)["modified_after"]
    assert all(q == {"modified_after": cursor} for q in server.calls if q)
    assert server.calls[-1] == {}
    assert server.execute()["complete"] and len(set(server.writes)) == len(server.writes) == 6
    assert all(
        "transaction_baseline" not in load_encrypted(p) for p in server.journal.glob("*.dpapi")
    )


@pytest.mark.parametrize(
    "fault",
    ["category", "account", "preview", "baseline", "dataset", "digest", "delta", "duplicate_delta"],
)
def test_batch_preflight_all_before_first_post(server, fault):
    server.prepare()
    if fault == "category":
        server.category_rows[0]["name"] = "updated"
    elif fault == "account":
        server.account_rows.pop()
    elif fault == "preview":
        server.previews["Cafe 2"] = [{"id": "one"}]
    elif fault == "baseline":
        server.rules["seed"]["memoTarget"] = "other"
    elif fault == "dataset":
        server.dataset_id = "other"
    elif fault == "digest":
        server.info["confirmation"] = "x" * 64
    elif fault == "delta":
        server.delta = [{"id": "new", "amount": -1}]
    else:
        server.delta = server.register * 2
    with pytest.raises(SimplifiError):
        server.execute()
    assert not server.writes


@pytest.mark.parametrize(
    ("strict", "hidden", "count"), [(False, False, 1), (True, True, 1), (False, True, 3)]
)
def test_audit_failure_never_acknowledges_or_replays(server, strict, hidden, count):
    server.prepare(strict=strict)

    def drift(i):
        server.register[0]["amount"] = 4
        if hidden:
            server.delta = []

    server.after = drift
    for _ in range(2):
        with pytest.raises(SimplifiError, match="transaction audit|Transaction delta"):
            server.execute()
    status = JournalStore(server.journal).status()
    assert not status["complete"] and status["states"][count - 1] == "dispatched"
    assert len(server.writes) == count


def test_unreported_deletion_caught_by_final_audit(server):
    server.prepare()
    server.after = lambda i: server.register.clear()
    with pytest.raises(SimplifiError, match="Full transaction audit"):
        server.execute()
    assert not JournalStore(server.journal).status()["complete"]


@pytest.mark.parametrize("fault", ["no_response", "lost_response", "receipt", "before_dispatch"])
def test_batch_interruptions(server, monkeypatch, fault):
    server.prepare()

    def fail(i):
        if i == 1:
            raise OSError("stop")

    if fault == "no_response":
        server.before = fail
    elif fault == "lost_response":
        server.after = fail
    else:
        checkpoint = BatchCreationJournal.checkpoint

        def interrupt(self, state):
            if state.sequence == (3 if fault == "receipt" else 2):
                raise OSError("stop")
            return checkpoint(self, state)

        monkeypatch.setattr(BatchCreationJournal, "checkpoint", interrupt)
    with pytest.raises(OSError):
        server.execute()
    server.before = server.after = None
    if fault == "no_response":
        with pytest.raises(SimplifiError, match="missing"):
            server.execute()
        assert len(server.writes) == 2
    else:
        if fault != "lost_response":
            monkeypatch.setattr(BatchCreationJournal, "checkpoint", checkpoint)
        assert server.execute()["complete"]
        assert len(server.writes) == len(set(server.writes)) == 3


@pytest.mark.parametrize(
    "fault",
    [
        "changed_earlier",
        "unrelated",
        "reordered",
        "extra",
        "action",
        "identity",
        "historical",
        "preview",
    ],
)
def test_batch_stops_at_first_discrepancy(server, fault):
    server.prepare()

    def change(i):
        if fault == "preview" and i == 0:
            server.previews["Cafe 1"] = [{"id": "one"}]
        if i != 1:
            return
        rows = server.rules
        if fault == "changed_earlier":
            rows["created-0"]["memoTarget"] = "changed"
        elif fault == "unrelated":
            rows["seed"]["payeeTarget"] = "changed"
        elif fault == "reordered":
            rows["seed"]["nextTransactionRuleId"] = "created-0"
        elif fault == "extra":
            rows["extra"] = {"id": "extra"}
        elif fault == "action":
            rows["created-1"]["coaTargetCondition"]["id"] = "wrong"
        elif fault == "identity":
            rows["created-1"]["clientId"] = server.writes[0]
        elif fault == "historical":
            rows["created-1"]["applyToExistingTransactions"] = True

    server.after = change
    for _ in range(2):
        with pytest.raises(SimplifiError):
            server.execute()
    assert len(server.writes) == (1 if fault == "preview" else 2)


@pytest.mark.parametrize(
    "fault", ["duplicate", "contains", "existing", "preview", "backfill", "empty"]
)
def test_conflicts_stop_planning(server, fault):
    changes = [rule("Sample"), rule("Another")]
    if fault == "duplicate":
        changes[1] = deepcopy(changes[0])
    elif fault == "contains":
        changes[1]["payeeSourceCondition"]["payeeMatchingCriteria"] = [
            {"payeeMatchingOperator": "CONTAINS", "payeeName": "samp"}
        ]
    elif fault == "existing":
        changes[1] = rule("SEED")
    elif fault == "preview":
        server.previews = {"Sample": [{"id": "same"}], "Another": [{"id": "same"}]}
    elif fault == "backfill":
        changes[1]["applyToExistingTransactions"] = True
    else:
        changes = []
    with pytest.raises(ReadOnlyViolation):
        prepare_rule_creation(server, changes, plan_path=server.path)
    assert not server.path.exists() and not server.writes


def test_disjoint_accounts_and_amounts(server):
    changes = [rule("Sample") for _ in range(3)]
    changes[0]["accountSourceCondition"]["accountSourceIds"] = ["another"]
    changes[1]["amountSourceCondition"] = {"amountMatchingOperator": "EQUALS", "amount1": -10}
    changes[2]["amountSourceCondition"] = {"amountMatchingOperator": "GREATER_THAN", "amount1": -10}
    assert len(prepare_rule_creation(server, changes, plan_path=server.path)["operations"]) == 3


def test_batch_mode_and_identity_bound(server):
    server.prepare()
    wire = load_encrypted(server.path)
    wire["operations"][1]["payload"]["clientId"] = wire["operations"][0]["payload"]["clientId"]
    with pytest.raises(ReadOnlyViolation):
        RuleCreationBatch.model_validate(wire)
    wire = load_encrypted(server.path)
    wire["verification"] = "strict"
    from simplifi.transaction_rules import save_encrypted

    different = server.path.with_name("different.dpapi")
    save_encrypted(different, wire)
    with pytest.raises(ReadOnlyViolation, match="confirmation"):
        execute_rule_creation(
            server, different, confirmation=server.info["confirmation"], journal_dir=server.journal
        )
    assert not server.writes


def test_cli_batch_plan_and_review(server, monkeypatch, capsys):
    import io

    monkeypatch.setattr("simplifi.rules_cli.Client", lambda **kwargs: server)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps([rule("One"), rule("Two")])))
    main(["create-plan", "--strict", "--stdin", "--plan", str(server.path)])
    plan = json.loads(capsys.readouterr().out)
    assert plan["verification"] == "strict"
    main(["create-review", "--plan", str(server.path)])
    assert json.loads(capsys.readouterr().out) == plan
    main(
        [
            "create-execute",
            "--plan",
            str(server.path),
            "--confirm",
            plan["confirmation"],
            "--journal",
            str(server.journal),
        ]
    )
    assert json.loads(capsys.readouterr().out)["complete"]


def test_previews_parallel_and_ordered(server, monkeypatch):
    from simplifi.rule_creation import _previews

    client = Client(dataset_id="test", token_store=Mock())
    barrier = Barrier(3, timeout=5)

    def request(client, method, path, payload):
        assert method == "POST" and path == PREVIEW_PATH
        barrier.wait()
        return {"transactions": [], "number": payload["n"]}

    monkeypatch.setattr("simplifi.rule_creation._request", request)
    assert [p["number"] for p in _previews(client, [{"n": i} for i in range(3)])] == [0, 1, 2]


def test_delta_during_preparation_and_duplicate_register_stop(server):
    server.delta = [{"id": "one", "isDeleted": True}]
    with pytest.raises(SimplifiError, match="Transaction delta"):
        server.prepare()
    server.register *= 2
    with pytest.raises(SimplifiError, match="Duplicate transaction"):
        server.prepare()
    assert not server.path.exists() and not server.writes


def test_inferred_and_statement_overlap_from_register(server):
    inferred = rule("Other")
    inferred["payeeSourceCondition"]["payeeType"] = "INFERRED"
    server.rules["other"] = {"id": "other", **inferred}
    server.register[0]["cpData"]["inferredPayee"] = "Other"
    with pytest.raises(ReadOnlyViolation, match="overlaps an existing"):
        server.prepare()
    assert not server.path.exists()


def test_batch_lock_and_checkpoint_gap(server):
    server.prepare()
    with JournalStore(server.journal).locked(), pytest.raises(SimplifiError, match="lock"):
        server.execute()
    assert not server.writes
    assert server.execute()["complete"]
    (server.journal / "checkpoint-00000002.dpapi").unlink()
    with pytest.raises(SimplifiError, match="gap"):
        server.execute()
    assert len(server.writes) == 3


def test_recovery_after_last_post_before_final_audit(server, monkeypatch):
    server.prepare()
    original = server.transactions

    def interrupt(**kwargs):
        if not kwargs and len(server.writes) == 3:
            raise OSError("audit interrupted")
        return original(**kwargs)

    monkeypatch.setattr(server, "transactions", interrupt)
    with pytest.raises(OSError):
        server.execute()
    assert JournalStore(server.journal).status()["states"] == ["verified", "verified", "dispatched"]
    monkeypatch.setattr(server, "transactions", original)
    server.calls.clear()
    assert server.execute()["complete"]
    assert server.calls == [{}] and len(server.writes) == 3


def test_resume_rejects_modified_verified_rule(server):
    server.prepare()
    assert server.execute()["complete"]
    server.rules["created-0"]["memoTarget"] = "changed"
    with pytest.raises(SimplifiError, match="outside"):
        server.execute()
    assert len(server.writes) == 3
