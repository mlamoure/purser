"""Every event Purser emits is declared, key by key (#979).

``purser.event_registry`` classifies each payload key of each event type: a
single amount (withheld with ``amount``), a payee name or private text
(withheld with ``payee`` or ``description``), or kept on purpose (and a
decimal only with a written reason). These tests make that list complete:

- the set of emitted types is read from the SOURCE, not from what a test
  happens to emit: every ``events.emit``/``events.emit_once`` call is found
  and its type resolved (a literal, a module constant, or a parameter
  resolved through every call of its function); an emitted type missing
  from the registry, a registered type nothing emits, and a type the scan
  cannot resolve each fail;
- a payload written as a dict literal has its top-level keys checked against
  its type's declaration here, statically;
- every payload any test emits is checked at emission (``events.STRICT``,
  which ``tests/conftest.py`` turns on): an undeclared key, or a decimal
  under a key not declared an amount or a reasoned kept decimal, fails the
  emitting test;
- ``GET /events``' withholding declaration is derived from the registry, and
  the MCP Events catalog's types are registered types.
"""

import ast
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from purser import event_catalog, event_registry, events

ROOT = Path(__file__).resolve().parents[1] / "purser"
EMITTERS = {"emit", "emit_once"}


@dataclass(frozen=True)
class Site:
    path: Path
    line: int
    call: ast.Call
    type_expr: ast.expr

    def where(self) -> str:
        return f"{self.path.relative_to(ROOT.parent)}:{self.line}"


def _modules() -> dict[Path, ast.Module]:
    return {p: ast.parse(p.read_text(), str(p)) for p in sorted(ROOT.rglob("*.py"))}


def _func_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _sites(modules: dict[Path, ast.Module]) -> Iterator[Site]:
    """Every call that emits an event: ``events.emit``/``emit_once`` with a
    ``type_`` keyword, and a local helper named ``emit`` called with the type
    first (``feed.health``'s)."""
    for path, tree in modules.items():
        if path == ROOT / "events.py":
            continue  # the emitter itself: emit_once passes its own type_ on
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _func_name(node) not in EMITTERS:
                continue
            keywords = {k.arg: k.value for k in node.keywords}
            if "type_" in keywords:
                yield Site(path, node.lineno, node, keywords["type_"])
            elif isinstance(node.func, ast.Name) and node.args:
                yield Site(path, node.lineno, node, node.args[0])


class Unresolved(Exception):
    pass


def _module_constant(tree: ast.Module, name: str) -> str | None:
    for node in tree.body:
        targets = (
            node.targets
            if isinstance(node, ast.Assign)
            else [node.target]
            if isinstance(node, ast.AnnAssign)
            else []
        )
        value = getattr(node, "value", None)
        named = any(isinstance(t, ast.Name) and t.id == name for t in targets)
        if named and isinstance(value, ast.Constant) and isinstance(value.value, str):
            return value.value
    return None


def _imported_constant(modules: dict[Path, ast.Module], tree: ast.Module, name: str) -> str | None:
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("purser"):
            for alias in node.names:
                if (alias.asname or alias.name) == name:
                    rel = Path(*node.module.split("."))
                    for candidate in (ROOT.parent / f"{rel}.py", ROOT.parent / rel / "__init__.py"):
                        if candidate in modules:
                            return _module_constant(modules[candidate], alias.name)
    return None


def _resolve(
    modules: dict[Path, ast.Module], path: Path, expr: ast.expr, call: ast.AST, depth: int = 0
) -> set[str]:
    """The event type names ``expr`` (inside ``call``, in ``path``) can be."""
    tree = modules[path]
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return {expr.value}
    if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
        for candidate, other in modules.items():
            if candidate.stem == expr.value.id:
                found = _module_constant(other, expr.attr)
                if found is not None:
                    return {found}
        raise Unresolved(ast.unparse(expr))
    if not isinstance(expr, ast.Name):
        raise Unresolved(ast.unparse(expr))
    found = _module_constant(tree, expr.id) or _imported_constant(modules, tree, expr.id)
    if found is not None:
        return {found}
    # A parameter of the enclosing function: every call of that function, in
    # any module, and the parameter's default.
    parents = _parents(tree)
    node: ast.AST | None = call
    while node is not None and not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        node = parents.get(node)
    if node is None or depth > 3:
        raise Unresolved(ast.unparse(expr))
    func = node
    params = [*func.args.posonlyargs, *func.args.args]
    names = [a.arg for a in params]
    kwonly = [a.arg for a in func.args.kwonlyargs]
    if expr.id not in names and expr.id not in kwonly:
        raise Unresolved(ast.unparse(expr))
    out: set[str] = set()
    defaults = dict(
        zip(names[len(names) - len(func.args.defaults) :], func.args.defaults, strict=True)
    )
    defaults |= {
        a.arg: d for a, d in zip(func.args.kwonlyargs, func.args.kw_defaults, strict=True) if d
    }
    if expr.id in defaults:
        out |= _resolve(modules, path, defaults[expr.id], func, depth + 1)
    position = names.index(expr.id) if expr.id in names else None
    if position is not None and names and names[0] in ("self", "cls"):
        position -= 1
    # A helper nested in another function is called only from there; a
    # module-level function from anywhere but the emitter itself.
    enclosing = parents.get(func)
    while enclosing is not None and not isinstance(
        enclosing, ast.FunctionDef | ast.AsyncFunctionDef | ast.Module
    ):
        enclosing = parents.get(enclosing)
    scopes = (
        [(path, enclosing)]
        if isinstance(enclosing, ast.FunctionDef | ast.AsyncFunctionDef)
        else [(p, m) for p, m in modules.items() if p != ROOT / "events.py"]
    )
    nested = isinstance(enclosing, ast.FunctionDef | ast.AsyncFunctionDef)
    for other_path, other in scopes:
        for caller in ast.walk(other):
            if caller is call or not isinstance(caller, ast.Call):
                continue
            if _func_name(caller) != func.name:
                continue
            if nested and not isinstance(caller.func, ast.Name):
                continue  # ``events.emit`` inside the helper is not a call of it
            given = {k.arg: k.value for k in caller.keywords}
            if expr.id in given:
                out |= _resolve(modules, other_path, given[expr.id], caller, depth + 1)
            elif position is not None and len(caller.args) > position:
                out |= _resolve(modules, other_path, caller.args[position], caller, depth + 1)
    if not out:
        raise Unresolved(ast.unparse(expr))
    return out


def _emitted() -> tuple[dict[str, list[Site]], list[str]]:
    modules = _modules()
    by_type: dict[str, list[Site]] = {}
    unresolved: list[str] = []
    for site in _sites(modules):
        try:
            names = _resolve(modules, site.path, site.type_expr, site.call)
        except Unresolved as exc:
            unresolved.append(f"{site.where()}: {exc}")
            continue
        for name in names:
            by_type.setdefault(name, []).append(site)
    return by_type, unresolved


def test_the_scan_finds_the_emitters() -> None:
    """The scan itself: it reaches literals, module constants, imported
    constants and parameters (``matching``'s ``event_type``, ``feed.health``'s
    local ``emit``), so a floor of known types is found."""
    by_type, unresolved = _emitted()
    assert not unresolved, unresolved
    for name in (
        "transaction.posted",  # a literal
        "transaction.split_backing_added",  # a module constant
        "budget.threshold",  # a module constant used by emit_once
        "transfer.confirmed",  # a parameter's default
        "transfer.auto_linked",  # a parameter, given by a caller in another module
        "feed.auth_required",  # a local helper's first argument
    ):
        assert name in by_type, name
    assert len(by_type) >= 50, sorted(by_type)


def test_no_module_renames_the_emitters() -> None:
    """The scan finds calls by the emitters' names, so no module may reach
    them under another name: ``from purser.events import emit as fire``, or
    ``fire = events.emit``. (``events.emit`` through an aliased module is
    still a call named ``emit``, which the scan sees.)"""
    renamed = []
    for path, tree in _modules().items():
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "purser.events":
                renamed += [
                    f"{path.relative_to(ROOT.parent)}:{node.lineno} {a.name} as {a.asname}"
                    for a in node.names
                    if a.name in EMITTERS and a.asname not in (None, a.name)
                ]
            if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
                value = node.value
                name = (
                    value.attr
                    if isinstance(value, ast.Attribute)
                    else value.id
                    if isinstance(value, ast.Name)
                    else None
                )
                if name in EMITTERS:
                    renamed.append(f"{path.relative_to(ROOT.parent)}:{node.lineno} = {name}")
    assert not renamed, f"an emitter under another name hides its calls from the scan: {renamed}"


def test_every_emitted_type_is_registered_and_every_registered_type_emitted() -> None:
    by_type, unresolved = _emitted()
    assert not unresolved, unresolved
    missing = {name: [s.where() for s in sites] for name, sites in by_type.items()}
    missing = {k: v for k, v in missing.items() if k not in event_registry.REGISTRY}
    assert not missing, f"emitted but not in purser/event_registry.py: {missing}"
    stale = sorted(set(event_registry.REGISTRY) - set(by_type))
    assert not stale, f"registered but emitted nowhere: {stale}"


def test_literal_payload_keys_are_declared() -> None:
    """A payload written as a dict literal: its own keys (not those a
    ``**spread`` adds, which strict emission checks) are declared for every
    type the call can emit."""
    modules = _modules()
    undeclared = []
    for site in _sites(modules):
        payload = next((k.value for k in site.call.keywords if k.arg == "payload"), None)
        if payload is None and isinstance(site.call.func, ast.Name) and len(site.call.args) > 1:
            payload = site.call.args[1]
        if not isinstance(payload, ast.Dict):
            continue
        keys = [k.value for k in payload.keys if isinstance(k, ast.Constant)]
        for name in _resolve(modules, site.path, site.type_expr, site.call):
            declared = event_registry.REGISTRY.get(name)
            if declared is None:
                continue  # the test above names it
            top = {p.split(".")[0].split("[")[0] for p in declared.paths()}
            undeclared += [f"{site.where()} {name}.{k}" for k in keys if k not in top]
    assert not undeclared, undeclared


def test_each_key_has_one_class_and_kept_decimals_say_why() -> None:
    problems = []
    for event_type in event_registry.REGISTRY.values():
        seen: dict[str, str] = {}
        for cls, paths in event_type.classes().items():
            for path in paths:
                if path in seen:
                    problems.append(f"{event_type.name}.{path}: {seen[path]} and {cls}")
                seen[path] = cls
        problems += [
            f"{event_type.name}.{k}: no reason"
            for k, why in event_type.kept_decimals.items()
            if not why
        ]
    assert not problems, problems


def test_a_key_is_an_amount_everywhere_or_nowhere() -> None:
    """``GET /events`` withholds by key path across types, so a path that is
    one type's amount and another's kept decimal would be dropped from both:
    the registry must not say it is kept."""
    amounts = {p for t in event_registry.REGISTRY.values() for p in t.amounts}
    clashes = {
        f"{t.name}.{p}"
        for t in event_registry.REGISTRY.values()
        for p in t.kept_decimals
        if p in amounts
    }
    assert not clashes, clashes


def test_get_events_withholds_what_the_registry_declares() -> None:
    from purser.api.webhooks import EVENTS_EMITS

    assert set(EVENTS_EMITS.amount) == {
        f"[].payload.{p}" for t in event_registry.REGISTRY.values() for p in t.amounts
    }
    assert set(EVENTS_EMITS.description) == {
        f"[].payload.{p}" for t in event_registry.REGISTRY.values() for p in t.text
    }
    assert EVENTS_EMITS.payee


def test_catalog_types_are_registered_and_agree() -> None:
    """Every MCP Events catalog type is an emitted, registered type; a key
    its projection carries under the stored payload's own name is classified
    alike (an amount there is an amount here)."""
    for catalog_type in event_catalog.CATALOG:
        declared = event_registry.REGISTRY.get(catalog_type.name)
        assert declared is not None, catalog_type.name
        for key in catalog_type.amounts:
            if key in declared.paths():
                assert key in declared.amounts, (catalog_type.name, key)
        for key in catalog_type.kept:
            if key in declared.paths():
                assert key not in declared.amounts, (catalog_type.name, key)


class TestStrictEmission:
    """What emission refuses (``events.emit`` reading the registry). Each
    test clears the violations it provoked, which the conftest check would
    otherwise report."""

    @pytest.fixture(autouse=True)
    def _provoked(self) -> Iterator[None]:
        yield
        events.VIOLATIONS.clear()

    def test_strict_refuses_an_unregistered_type(self) -> None:
        assert events.STRICT  # tests/conftest.py
        with pytest.raises(event_registry.UnregisteredEvent, match=r"no\.such"):
            events.emit(None, type_="no.such", payload={})  # type: ignore[arg-type]
        assert any("no.such" in v for v in events.VIOLATIONS)

    def test_strict_refuses_an_undeclared_key(self) -> None:
        assert events.STRICT  # tests/conftest.py
        with pytest.raises(event_registry.UndeclaredPayload, match="probe_amount"):
            events.emit(
                None,  # type: ignore[arg-type]
                type_="transfer.unlinked",
                payload={"transaction_id": str(uuid.uuid4()), "probe_amount": "12.34"},
            )

    @pytest.mark.parametrize(
        ("type_", "payload"),
        [
            ("position.updated", {"symbol": "912345678", "quantity_held": "3"}),
            ("award.updated", {"symbol": "7203", "net_quantity": "10"}),
            ("holding.unpriced", {"symbol": "0700", "quantity": "5"}),
            ("price.stale", {"symbol": "912345678", "stale_days": 4}),
            ("price.fetch_failed", {"symbol": "912345678", "status": 404}),
            ("holdings.captured", {"symbols": ["7203", "ACME"], "skipped_symbols": ["0700"]}),
        ],
    )
    def test_a_digit_only_symbol_is_declared(self, type_: str, payload: dict[str, object]) -> None:
        """A fund number or a numeric ticker is digits only (#1222): every
        symbol key is declared a kept decimal with that reason, so emission
        accepts it and a token without admin scope receives it."""
        declared = event_registry.declared(type_)
        assert declared.problems(payload) == []
        symbols = {p for p in declared.kept_decimals if "symbol" in p}
        assert symbols and all(declared.kept_decimals[p] == event_registry.SYMBOL for p in symbols)

    def test_strict_refuses_a_decimal_under_a_plain_kept_key(self) -> None:
        with pytest.raises(event_registry.UndeclaredPayload, match="seq"):
            events.emit(
                None,  # type: ignore[arg-type]
                type_="transaction.split_backing_added",
                payload={"seq": "611.17"},
            )

    def test_a_decimal_is_still_classified_by_its_declaration(self) -> None:
        """What a decimal is follows its declaration as before: an amount is
        withheld under ``withhold=amount``, a kept decimal carries its reason,
        and a key outside the declaration is refused whatever it holds."""
        declared = event_registry.declared("account.starting_balance_set")
        assert "amount" in declared.amounts and "bank_balance" in declared.kept_decimals
        assert "[].payload.amount" in event_registry.event_paths("amounts")
        assert "[].payload.bank_balance" not in event_registry.event_paths("amounts")
        assert declared.problems({"amount": "611.17", "bank_balance": "1200.00"}) == []
        with pytest.raises(event_registry.UndeclaredPayload, match="probe"):
            events.emit(
                None,  # type: ignore[arg-type]
                type_="account.starting_balance_set",
                payload={"amount": "611.17", "probe": "611.17"},
            )

    def test_nested_keys_are_checked_by_path(self) -> None:
        with pytest.raises(event_registry.UndeclaredPayload, match=r"pairs\[\]\.probe"):
            events.emit(
                None,  # type: ignore[arg-type]
                type_="feed.sign_changed",
                payload={"pairs": [{"was": "1.00", "probe": "2.00"}]},
            )

    def test_outside_tests_nothing_undeclared_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A running instance never fails a write over an event: an
        unregistered type and an undeclared key are recorded (and logged
        once); tests/test_event_registry_runtime.py shows what a token gets."""
        added: list[object] = []

        class Session:
            def add(self, row: object) -> None:
                added.append(row)

        monkeypatch.setattr(events, "STRICT", False)
        events.emit(Session(), type_="transfer.unlinked", payload={"probe_amount": "1.00"})  # type: ignore[arg-type]
        events.emit(Session(), type_="no.such", payload={"probe_amount": "1.00"})  # type: ignore[arg-type]
        assert len(added) == 2 and not events.VIOLATIONS

    def test_a_running_instance_logs_a_misdeclared_decimal_as_served(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A decimal under a key declared plainly kept is logged as what it
        is: the key is declared, so a token without admin scope still gets
        it; only an undeclared key is logged as left out (#1222)."""
        added: list[object] = []
        logged: list[tuple[str, list[str]]] = []

        class Session:
            def add(self, row: object) -> None:
                added.append(row)

        monkeypatch.setattr(events, "STRICT", False)
        monkeypatch.setattr(events, "_LOGGED", set())
        monkeypatch.setattr(
            events.log, "error", lambda msg, **kw: logged.append((msg, kw["problems"]))
        )
        payload = {"seq": "611.17", "probe": "x"}
        events.emit(Session(), type_="transaction.split_backing_added", payload=payload)  # type: ignore[arg-type]
        assert len(added) == 1
        by_message = {msg: problems for msg, problems in logged}
        (left_out,) = [p for m, p in by_message.items() if "left out" in m]
        (served,) = [p for m, p in by_message.items() if "served as declared" in m]
        assert len(left_out) == 1 and "'probe'" in left_out[0]
        assert len(served) == 1 and "'seq'" in served[0]
        kept, dropped = event_registry.declared_only("transaction.split_backing_added", payload)
        assert kept == {"seq": "611.17"} and dropped == ["probe"]


class TestDeclaredOnly:
    """What GET /events gives a token without admin scope."""

    def test_an_unregistered_type_keeps_nothing(self) -> None:
        kept, dropped = event_registry.declared_only("no.such", {"a": "1.00", "b": {"c": 1}})
        assert kept == {} and dropped == ["a", "b.c"]

    def test_undeclared_keys_go_at_any_depth_and_declared_ones_stay(self) -> None:
        payload = {
            "account": "assets.checking",
            "probe": "12.34",
            "pairs": [{"was": "1.00", "probe": "2.00"}],
            "count": 1,
        }
        kept, dropped = event_registry.declared_only("feed.sign_changed", payload)
        assert kept == {"account": "assets.checking", "pairs": [{"was": "1.00"}], "count": 1}
        assert dropped == ["pairs[].probe", "probe"]

    def test_a_declared_payload_is_unchanged(self) -> None:
        payload = {"path": "assets.x", "batches": [], "rows": ["r"], "balance_change": "1.00"}
        assert event_registry.declared_only("account.retired_rows_purged", payload) == (
            payload,
            [],
        )
