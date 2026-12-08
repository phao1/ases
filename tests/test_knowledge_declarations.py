import hashlib
import json
import tracemalloc

import pytest

from ases import tokens
from ases.bench.schema import Task
from ases.core import index_cache, orchestrator
from ases.core.blackboard import Blackboard
from ases.core.experts import ask_region
from ases.core.handoff import HandoffRecorder, read_events
from ases.core.messages import Claim
from ases.gateway.client import FakeClient
from ases.knowledge import Address, resolve
from ases.knowledge.graph import build
from ases.knowledge.spans import SourceReader

_OPENAPI = """\
---
openapi: 3.0.3
info:
  title: Purchase service
  description: >-
    Search and retrieve purchase orders.
paths:
  '/orders/{id}':
    parameters:
    - in: path
      name: id
      schema:
        type: string
    get:
      operationId: getOrder
      responses:
        '200':
          description: OK
    patch:
      responses: {}
components:
  schemas:
    Order:
      type: object
      required:
        - id
      properties:
        id:
          type: string
...
"""
_SQL = """\
CREATE TABLE billing.purchase_orders (
    order_key bigint PRIMARY KEY,
    price_cents numeric(12, 2) DEFAULT 0
);
CREATE TABLE billing.log (at timestamp);
CREATE MATERIALIZED VIEW billing.order_totals AS
    SELECT order_key, price_cents FROM billing.purchase_orders;
CREATE UNIQUE INDEX order_key_idx ON billing.purchase_orders(order_key);
ALTER TABLE billing.purchase_orders ADD COLUMN region_code text;
ALTER TABLE billing.purchase_orders
    ALTER COLUMN price_cents SET DEFAULT 9,
    DROP COLUMN region_code;
"""
_LOG = (
    b"2026-12-08T10:00:00Z INFO order accepted request_id=first12 cents=125\r\n"
    b"2026-12-08T10:00:01Z WARN order accepted request_id=other25 cents=900\r\n"
    b"2026-12-08T10:00:02Z ERROR overdue payment account=51\r\n"
)


@pytest.fixture
def repository(tmp_path):
    files = {
        "interfaces/openapi.yaml": _OPENAPI,
        "interfaces/sw.json": json.dumps({"swagger": "2.0", "paths": {"/orders": {"post": {"description": "Create"}}},
                                          "definitions": {"Order/Item": {"type": "object"}}}),
        "interfaces/fallback.yaml": _OPENAPI.replace("required:\n        - id", "required: [id, name]"),
        "interfaces/contracts.proto": (
            'syntax = "proto3";\n// message Phantom {}\nmessage Order {\n'
            '  message Line { string id = 1; }\n}\nservice OrderService {\n'
            '  rpc Get (Order) returns (Order) { option (remark) = "{; not rpc }"; }\n'
            '  rpc Put (Order) returns (Order);\n}\n'
        ),
        "database/ddl.sql": _SQL,
        "orders.py": (
            'def find():\n    return """SELECT price_cents FROM billing.purchase_orders '
            'JOIN billing.log ON true"""\n'
            'ROUTE = f"/orders/{order_id}"\nLOG = "logs/events.txt"\n'
        ),
        "rpc.py": "from service import contracts_pb2_grpc\n",
        "unrelated.py": 'WORDS = "purchase_orders"\nWRONG_QUERY = "SELECT * FROM purchase_orders_archive"\n',
        "guide.md": (
            "# Purchase orders\nRun \x60SELECT * FROM purchase_orders\x60. "
            "See api:interfaces/openapi.yaml#GET /orders/{id}.\n"
            "Open \x60log:logs/events.txt#template/1\x60 and \x60log:logs/events.txt#L2-L3\x60.\n"
        ),
    }
    for name, source in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8", newline="\n")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs/events.txt").write_bytes(_LOG)
    return tmp_path


@pytest.mark.parametrize("value", [
    "api:interfaces/openapi.yaml#GET /orders/{id}",
    "api:x%23y.json#schema/Order%2FItem",
    "api:interfaces/contracts.proto#OrderService.Get",
    "table:database/ddl.sql#billing.purchase_orders.price_cents",
    "table:a.sql#literal%2Ename.col",
    "log:logs/events.txt#L2-L3",
    "log:logs/events.txt#template/1",
    "log:logs/events.txt#summary",
])
def test_new_addresses_round_trip(value):
    assert str(Address.parse(value)) == value


def test_declarations_fallback_references_and_tree(repository):
    graph = build(repository)
    units = {path: [unit.address for unit in entries] for path, entries in graph.units.items()}
    api = "api:interfaces/openapi.yaml"
    assert units["interfaces/openapi.yaml"] == [f"{api}#GET /orders/{{id}}", f"{api}#PATCH /orders/{{id}}",
                                               f"{api}#schema/Order"]
    assert units["interfaces/sw.json"] == ["api:interfaces/sw.json#POST /orders",
                                           "api:interfaces/sw.json#schema/Order%2FItem"]
    assert units["interfaces/fallback.yaml"] == ["interfaces/fallback.yaml"]
    assert "8|   '/orders/{id}':" in resolve(repository, "interfaces/fallback.yaml")
    proto = "api:interfaces/contracts.proto"
    assert units["interfaces/contracts.proto"] == [
        f"{proto}#message/Order", f"{proto}#message/Order.Line", f"{proto}#OrderService.Get", f"{proto}#OrderService.Put",
    ]
    assert "15|       operationId: getOrder" in resolve(repository, f"{api}#GET /orders/{{id}}")
    assert "patch:" not in resolve(repository, f"{api}#GET /orders/{{id}}")
    assert "Order/Item" in resolve(repository, "api:interfaces/sw.json#schema/Order%2FItem")
    assert "not rpc" in resolve(repository, f"{proto}#OrderService.Get")
    assert "string id = 1" in resolve(repository, f"{proto}#message/Order.Line")

    table = "table:database/ddl.sql#billing"
    assert {f"{table}.purchase_orders", f"{table}.purchase_orders.price_cents", f"{table}.order_totals",
            f"{table}.order_key_idx", f"{table}.purchase_orders.region_code"} <= set(units["database/ddl.sql"])
    history = resolve(repository, f"{table}.purchase_orders")
    assert history.index("CREATE TABLE") < history.index("ADD COLUMN") < history.index("ALTER COLUMN")
    assert "CREATE MATERIALIZED" not in history
    column = resolve(repository, f"{table}.purchase_orders.price_cents")
    assert "numeric(12, 2) DEFAULT 0" in column and "ALTER COLUMN price_cents SET DEFAULT 9" in column
    assert "order_key" not in column
    assert graph.edges["orders.py"] == {"database/ddl.sql": 1, "interfaces/openapi.yaml": 1, "logs/events.txt": 1}
    assert graph.edges["rpc.py"] == {"interfaces/contracts.proto": 1}
    assert graph.edges["guide.md"] == {"database/ddl.sql": 1, "interfaces/openapi.yaml": 1, "logs/events.txt": 2,
                                       "orders.py": 1}
    assert "unrelated.py" not in graph.edges
    idx = orchestrator.build_index(repository, llm=None, run_id="types", window=10_000, profile="knowledge")
    assert {"interface definitions", "database definitions", "log"} <= set(idx.knowledge.graph.kinds.values())
    for label in ("interface definitions", "database definitions", "log"):
        assert label in idx.repo_map
    assert set(orchestrator.build_index(repository, llm=None, run_id="types", window=10_000).graph.files) == {
        "orders.py", "rpc.py", "unrelated.py",
    }


def test_logs_are_virtual_and_deliver_exact_raw_lines(repository):
    graph = build(repository)
    [summary] = graph.units["logs/events.txt"]
    assert summary.address == "log:logs/events.txt#summary"
    template = resolve(repository, "log:logs/events.txt#template/1")
    assert "2 lines, first L1, last L2, levels INFO, WARN" in template
    assert "request_id=<id> cents=<n>" in template and "first12" not in template
    assert graph.hashes["logs/events.txt"] == hashlib.sha256(_LOG).hexdigest()
    assert "3| 2026-12-08T10:00:02Z ERROR" in resolve(repository, "log:logs/events.txt#L3-L3")
    assert "outside" in resolve(repository, "log:logs/events.txt#L4-L10")
    assert "No source" in resolve(repository, "log:logs/events.txt#template/3")


def test_log_indexing_and_paging_bound_memory_on_one_long_line(tmp_path):
    path = tmp_path / "large.log"
    with path.open("wb") as stream:
        stream.write(b"first line\n")
        for _ in range(128):
            stream.write(b"x" * 65_536)
        stream.write(b"\nlast line\n")
    tracemalloc.start()
    try:
        graph = build(tmp_path)
        first = resolve(tmp_path, "log:large.log#L2-L3", max_tokens=85)
        last = resolve(tmp_path, "log:large.log#L3-L3", max_tokens=85)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 2_000_000
    assert graph.files["large.log"] < 150
    assert "2| xxx" in first and "Next page" in first and tokens.estimate(first) <= 85
    assert "3| last line" in last


def test_new_addresses_verify_against_delivered_source_and_refresh(repository, tmp_path):
    state = tmp_path / ".ases"
    options = {"run_id": "addresses", "window": 10_000, "profile": "knowledge"}
    idx = index_cache.load_or_build(repository, state, **options)
    addresses = ["api:interfaces/openapi.yaml#GET /orders/{id}", "table:database/ddl.sql#billing.purchase_orders",
                 "log:logs/events.txt#L2-L2", "log:logs/events.txt#template/1"]

    def action(action, **args):
        return json.dumps({"action": action, "args": args})

    client = FakeClient(replies=[
        *(action("read", address=value) for value in addresses),
        action("board", op="note", text="Purchase order evidence", addresses=addresses),
        action("board", op="verify", id="c000001", reason="Read the four addressed sources"),
        action("answer", value=1),
    ])
    recorder = HandoffRecorder(state / "handoff.jsonl", "addresses")
    outcome = orchestrator.solve_qa(Task("a", "T2", 0, 0, "Find the orders"), repository, idx, llm=client,
                                    run_id="addresses", window=10_000, state_dir=state, protocol="v2",
                                    recorder=recorder)
    assert outcome.answer == 1
    [entry] = json.loads((state / "board/addresses.json").read_text(encoding="utf-8"))["entries"]
    assert entry["status"] == "verified"
    assert entry["address_hashes"][addresses[2]] == hashlib.sha256(_LOG.splitlines(keepends=True)[1]).hexdigest()
    loaded = {str(address) for event in read_events(recorder.path) for address in event.addresses}
    assert {"logs/events.txt:2-2", addresses[3]} <= loaded

    region = next(region for region in idx.regions if "logs/events.txt" in region.files)
    expert = FakeClient(replies=['{"answer":"observed","evidence":["log:logs/events.txt#template/1"]}'])
    ask_region(idx, repository, region.id, "Summarize the logs", llm=expert, run_id="addresses", window=10_000)
    text = expert.calls[0]["messages"][1]["content"]
    assert "template/1" in text and "first12" not in text

    board = Blackboard()
    reader = SourceReader(repository, idx.graph)
    line = board.add(Claim("line", "Observe the original line", [addresses[2]], "high", "read"),
                     reader, author="test", step=1)
    pattern = board.add(Claim("pattern", "Observe the template count", [addresses[3]], "high", "read"),
                        reader, author="test", step=1)
    path = repository / "logs/events.txt"
    path.write_bytes(_LOG + _LOG[:_LOG.index(b"\n") + 1])
    updated = index_cache.load_or_build(repository, state, **options)
    assert updated.knowledge.graph.hashes["logs/events.txt"] != idx.knowledge.graph.hashes["logs/events.txt"]
    assert "3 lines, first L1, last L4" in resolve(repository, addresses[3])
    board.invalidate({"logs/events.txt"}, SourceReader(repository, updated.graph), step=2)
    assert board.entries[line.id].status == "proposed"
    assert board.entries[pattern.id].status == "stale"


def test_expert_reports_only_delivered_lines_from_a_large_log_request(tmp_path):
    (tmp_path / "service.log").write_text("INFO handled shipment\n" * 700, encoding="utf-8", newline="\n")
    idx = orchestrator.build_index(tmp_path, llm=None, run_id="log-expert", window=10_000, profile="knowledge")
    requested = "log:service.log#L1-L700"
    first_line = "log:service.log#L1-L1"
    first = {"kind": "request", "claims": [], "requests": [requested]}
    second = {"kind": "finding", "requests": [], "claims": [
        {"id": "all", "text": "Claims the whole log", "addresses": [requested], "basis": "read", "confidence": "high"},
        {"id": "first", "text": "Saw the first line", "addresses": [first_line], "basis": "read", "confidence": "high"},
    ]}
    client = FakeClient(replies=[json.dumps(first), json.dumps(second)])
    result = ask_region(idx, tmp_path, idx.regions[0].id, "Inspect the shipment logs.", llm=client,
                        run_id="log-expert", window=5_000, protocol="v2")
    assert result.message.coverage.seen[0] == "log:service.log#summary"
    assert first_line in result.message.coverage.seen and requested in result.message.requests
    assert requested not in result.message.coverage.seen
    assert [claim.basis for claim in result.message.claims] == ["inferred", "read"]
