"""Consumer-driven event contract tests (case study section 10: contract tests).

* every event type in the catalogue has a JSON Schema
* producers: every emit() call site sends all required fields and nothing undeclared
* consumers: every field a handler reads with d["x"] is required by the schema; d.get("x") is declared
* topology: every Service Bus subscription has a handler, and every handler has a subscription
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from shcommon.events import EVENT_TOPICS

ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "events" / "schemas"
TOPOLOGY = json.loads((ROOT / "events" / "topology.json").read_text())
SOURCES = sorted([*ROOT.glob("services/*/app/main.py"), ROOT / "agents" / "orchestrator" / "main.py"])
SUBSCRIPTION = {"doctor_staff": "doctor-staff"}


def schema(event_type: str) -> dict:
    return json.loads((SCHEMAS / f"{event_type}.v1.json").read_text())


def data_spec(event_type: str) -> tuple[set, set]:
    d = schema(event_type)["properties"]["data"]
    return set(d["required"]), set(d["properties"])


def _dict_keys(node: ast.AST, helpers: dict[str, set]) -> set | None:
    if isinstance(node, ast.Dict):
        keys = {k.value for k in node.keys if isinstance(k, ast.Constant)}
        for k, v in zip(node.keys, node.values):
            if k is None:  # **spread
                inner = _dict_keys(v, helpers)
                keys |= inner or set()
        return keys
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in helpers:
        return helpers[node.func.id] | {kw.arg for kw in node.keywords if kw.arg}
    return None


def _helper_returns(tree: ast.Module) -> dict[str, set]:
    """Functions like _event_data(a, **extra) that return a dict literal."""
    out = {}
    for fn in tree.body:
        if isinstance(fn, ast.FunctionDef):
            for st in ast.walk(fn):
                if isinstance(st, ast.Return) and isinstance(st.value, ast.Dict):
                    out[fn.name] = _dict_keys(st.value, {}) or set()
    return out


def producer_sites():
    for src in SOURCES:
        tree = ast.parse(src.read_text(encoding="utf-8"))
        helpers = _helper_returns(tree)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "emit"
                    and len(node.args) >= 3 and isinstance(node.args[1], ast.Constant)):
                yield src.relative_to(ROOT).as_posix(), node.lineno, node.args[1].value, _dict_keys(node.args[2], helpers)


def consumer_handlers():
    for src in SOURCES:
        tree = ast.parse(src.read_text(encoding="utf-8"))
        svc = src.parent.parent.name if src.parent.name == "app" else "orchestrator"
        for fn in tree.body:
            if not isinstance(fn, ast.FunctionDef):
                continue
            for dec in fn.decorator_list:
                if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr == "on"
                        and isinstance(dec.args[0], ast.Constant)):
                    yield src.relative_to(ROOT).as_posix(), SUBSCRIPTION.get(svc, svc), dec.args[0].value, fn


def _reads(fn: ast.FunctionDef) -> tuple[set, set]:
    """Fields read from the event data: variables assigned from env["data"] (usually `d`)."""
    data_vars = {"data"}
    for st in ast.walk(fn):
        if (isinstance(st, ast.Assign) and isinstance(st.value, ast.Subscript)
                and isinstance(st.value.slice, ast.Constant) and st.value.slice.value == "data"):
            data_vars |= {t.id for t in st.targets if isinstance(t, ast.Name)}
    strict, optional = set(), set()
    for st in ast.walk(fn):
        if (isinstance(st, ast.Subscript) and isinstance(st.value, ast.Name) and st.value.id in data_vars
                and isinstance(st.slice, ast.Constant) and isinstance(st.ctx, ast.Load)):
            strict.add(st.slice.value)
        if (isinstance(st, ast.Call) and isinstance(st.func, ast.Attribute) and st.func.attr == "get"
                and isinstance(st.func.value, ast.Name) and st.func.value.id in data_vars
                and st.args and isinstance(st.args[0], ast.Constant)):
            optional.add(st.args[0].value)
    return strict, optional


PRODUCERS = list(producer_sites())
CONSUMERS = list(consumer_handlers())


def test_every_catalogue_event_has_a_schema():
    missing = [e for e in EVENT_TOPICS if not (SCHEMAS / f"{e}.v1.json").exists()]
    assert not missing


def test_every_event_type_has_a_producer():
    produced = {p[2] for p in PRODUCERS}
    assert set(EVENT_TOPICS) - produced == set()


@pytest.mark.parametrize("site", PRODUCERS, ids=[f"{p[2]}@{p[0]}:{p[1]}" for p in PRODUCERS])
def test_producer_matches_schema(site):
    path, line, event_type, keys = site
    assert keys is not None, f"{path}:{line} emit() data is not a literal dict; cannot verify"
    required, declared = data_spec(event_type)
    assert required <= keys, f"{path}:{line} {event_type} misses required {sorted(required - keys)}"
    assert keys <= declared, f"{path}:{line} {event_type} sends undeclared {sorted(keys - declared)}"


@pytest.mark.parametrize("handler", CONSUMERS, ids=[f"{c[1]}:{c[2]}" for c in CONSUMERS])
def test_consumer_reads_only_contract_fields(handler):
    path, _sub, event_type, fn = handler
    required, declared = data_spec(event_type)
    strict, optional = _reads(fn)
    assert strict <= required, (f"{path}:{fn.lineno} {fn.name} indexes {sorted(strict - required)} which "
                                f"{event_type} does not guarantee; use .get() or make it required")
    assert optional <= declared, f"{path}:{fn.lineno} {fn.name} reads undeclared {sorted(optional - declared)}"


def test_topology_matches_handlers():
    handled: dict[str, set] = {}
    for _path, sub, event_type, _fn in CONSUMERS:
        handled.setdefault(EVENT_TOPICS[event_type], set()).add(sub)
    declared = {t: set(s) for t, s in TOPOLOGY["topics"].items()}
    assert set(declared) == set(EVENT_TOPICS.values())
    for topic in declared:
        assert declared[topic] == handled.get(topic, set()), (
            f"{topic}: subscriptions without a handler {sorted(declared[topic] - handled.get(topic, set()))}, "
            f"handlers without a subscription {sorted(handled.get(topic, set()) - declared[topic])}")


def test_schemas_forbid_personal_data_fields():
    banned = {"name", "full_name", "first_name", "last_name", "phone", "email", "address", "dob", "value", "notes"}
    for f in SCHEMAS.glob("*.json"):
        props = set(json.loads(f.read_text())["properties"]["data"]["properties"])
        assert not props & banned, f"{f.name} carries personal or clinical fields {props & banned}"


def test_schemas_are_up_to_date():
    import importlib.util

    spec = importlib.util.spec_from_file_location("build_schemas", ROOT / "events" / "build_schemas.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for et in mod.EVENTS:
        assert schema(et) == json.loads(json.dumps(mod.schema(et))), f"{et}: run python events/build_schemas.py"
