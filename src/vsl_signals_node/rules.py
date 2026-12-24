"""Reads the rules a business wrote, and checks one request against them.

Four kinds of value can appear in a rule:
    request.x   what the model asked for. Never trusted.
    fact.x      looked up by the action's own code.
    caller.x    who is asking, from the application's sign-in.
    happened.x  what the other system shows after the action. A rule that uses
                one is checked afterwards, and says what a right result is.
"""
from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from vsl_core.catalog.loader import load_drift_classes

from .actions import Action

SOURCES = ("request", "fact", "caller", "happened")
NUMBERS = {"number", "whole number"}
KINDS = {*NUMBERS, "text", "yes/no"}
SECONDS = {"minute": 60, "hour": 3600, "day": 86400, "week": 604800}
OPERATORS = ("==", "!=", "<=", ">=", "<", ">", "in")
_PATH = re.compile(r"^(request|fact|caller|happened)\.([A-Za-z_]\w*)$")
_CONDITION = re.compile(r"^\s*(\S+)\s+(==|!=|<=|>=|<|>|in)\s+(.+?)\s*$")
_TIME = re.compile(r"^(\d+) (minute|hour|day|week)s?$")

RULE_KEYS = {"id", "action", "say", "why", "otherwise", "prevents", "require",
             "add_up", "for_each", "within", "never_more_than"}
TOP_KEYS = {"business", "if_a_fact_is_missing", "rule", "hold", "people", "job", "handover", "not_answered", "example"}


class RuleProblem(ValueError):
    """The rules cannot be used. `problems` says why, one line each."""

    def __init__(self, problems: Iterable[str]):
        self.problems = list(problems)
        super().__init__("The rules cannot be used:\n" + "\n".join(f"  - {p}" for p in self.problems))


class Missing(Exception):
    """A value a rule needs is missing, or is the wrong kind."""


def number(value: Any) -> Decimal | None:
    """The value as an exact number, or None if it isn't a real one."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    exact = value if isinstance(value, Decimal) else Decimal(str(value))
    return exact if exact.is_finite() else None


def seconds(text: Any) -> int | None:
    found = _TIME.match(text) if isinstance(text, str) else None
    return int(found[1]) * SECONDS[found[2]] if found and int(found[1]) > 0 else None


def value_of(term: Any, values: Mapping[str, Mapping[str, Any]]) -> Any:
    found = _PATH.match(term) if isinstance(term, str) else None
    if not found:
        return term
    value = values[found[1]].get(found[2])
    if value is None:
        raise Missing(term)
    return value


def same(a: Any, b: Any) -> bool:
    x, y = number(a), number(b)
    if x is not None and y is not None:
        return x == y
    if type(a) is not type(b):
        raise Missing(f"{a!r} and {b!r} cannot be compared")
    return a == b


@dataclass(frozen=True)
class Condition:
    left: str
    op: str
    right: Any              # a path, or a plain value
    right_is_path: bool

    def holds(self, values: Mapping[str, Mapping[str, Any]]) -> bool:
        left = value_of(self.left, values)
        right = value_of(self.right, values) if self.right_is_path else self.right
        if self.op == "in":
            if not isinstance(right, (list, tuple)):
                raise Missing(f"{self.right} is not a list")
            # Different kinds of value are simply not the same item.
            return any(type(left) is type(i) and left == i or
                       (number(left) is not None and number(left) == number(i)) for i in right)
        if self.op == "==":
            return same(left, right)
        if self.op == "!=":
            return not same(left, right)
        a, b = number(left), number(right)
        if a is None or b is None:
            raise Missing(f"{self.left} is not a number")
        return {"<=": a <= b, ">=": a >= b, "<": a < b, ">": a > b}[self.op]


@dataclass(frozen=True)
class Rule:
    id: str
    action: str
    say: str
    otherwise: str                      # "refuse" or "ask a person"
    why: str = ""
    prevents: tuple[str, ...] = ()
    condition: Condition | None = None  # either this...
    add_up: str | None = None           # ...or a limit: request.x, or "times"
    for_each: str = "everyone"
    within: int | None = None           # seconds; None means for ever
    most: Any = None

    @property
    def afterwards(self) -> bool:
        """Is this about what happened, rather than what may happen?"""
        c = self.condition
        return c is not None and (c.left.startswith("happened.") or
                                  c.right_is_path and c.right.startswith("happened."))

    def key(self, values: Mapping[str, Mapping[str, Any]]) -> Any:
        return "everyone" if self.for_each == "everyone" else value_of(self.for_each, values)

    def size(self, values: Mapping[str, Mapping[str, Any]]) -> Decimal:
        if self.add_up == "times":
            return Decimal(1)
        size = number(value_of(self.add_up, values))
        if size is None:
            raise Missing(f"{self.add_up} is not a number")
        return size

    def passes(self, values, used: Callable[["Rule", Any], Decimal]) -> bool:
        """Is this request within the rule, given everything already under way?"""
        if self.condition:
            return self.condition.holds(values)
        size = self.size(values)
        if size <= 0:
            return False                # a negative amount would make room for more
        most = number(value_of(self.most, values))
        if most is None:
            raise Missing(f"{self.most} is not a number")
        return used(self, self.key(values)) + size <= most


@dataclass(frozen=True)
class Hold:
    after: int
    within: int | None
    applies_to: str                     # "agent" or caller.x. For outer rules, "field" (say) or caller.x
    wrong_result: str | None = "agent"  # who is held if something else happened. None: the agent's own hold is enough


@dataclass(frozen=True)
class Rulebook:
    business: str
    rules: tuple[Rule, ...]
    if_missing: str
    hold: Hold | None
    can_approve: tuple[str, ...]
    can_release: tuple[str, ...]
    fingerprint: str
    warnings: tuple[str, ...]
    must_do: tuple[str, ...] = ()       # actions a job must have done before it is finished
    accept_from: tuple[str, ...] = ()   # agents that may hand us a case
    level: str = ""                     # empty for an agent's own rules, or what wraps it: "field:shop"
    members: tuple[str, ...] = ()       # for outer rules: the agents inside. "worker-*" is allowed

    def before(self, action: str) -> list[Rule]:
        return [r for r in self.rules if r.action == action and not r.afterwards]

    def after(self, action: str) -> list[Rule]:
        return [r for r in self.rules if r.action == action and r.afterwards]

    def same_as(self, action: str) -> dict[str, str]:
        """Where the business says a result must equal the request: {"request.amount": "amount"}."""
        pairs = {}
        for rule in self.after(action):
            c = rule.condition
            if c.op == "==" and c.right_is_path:
                for ours, theirs in ((c.left, c.right), (c.right, c.left)):
                    if ours.startswith("request.") and theirs.startswith("happened."):
                        pairs[ours] = theirs.split(".")[1]
        return pairs


def load_rules(source: str | Path | Mapping[str, Any], actions: Iterable[Action], *, level: str = "",
               members: tuple[str, ...] = ()) -> Rulebook:
    """Read a rules file and check it. Raises RuleProblem listing every fault.

    `level` is for whatever wraps agents, such as "field:shop". Its rules are
    checked on top of each agent's own, so they can only add to them.
    """
    if isinstance(source, Mapping):
        data = dict(source)
    else:
        try:
            data = tomllib.loads(Path(source).read_text(encoding="utf-8"), parse_float=Decimal)
        except tomllib.TOMLDecodeError as error:
            raise RuleProblem([f"The file could not be read: {error}"]) from error
    book = _Reader(data, {a.name: a for a in actions}, level.split(":")[0]).read()
    if not level:
        return book
    return replace(book, level=level, members=tuple(members),
                   rules=tuple(replace(r, id=f"{level}/{r.id}") for r in book.rules))


class _Reader:
    def __init__(self, data: dict[str, Any], actions: dict[str, Action], outer: str = ""):
        self.data, self.actions, self.outer = data, actions, outer
        self.stop: list[str] = []
        self.warn: list[str] = []

    def read(self) -> Rulebook:
        data = self.data
        self.unknown(data, TOP_KEYS, "The file")
        business = data.get("business")
        if not isinstance(business, str) or not business.strip():
            self.stop.append("business is not filled in")
        self.stop += [f"The business has not answered: {q}" for q in self.names(data, "not_answered", "The file:")]
        if_missing = data.get("if_a_fact_is_missing", "ask a person")
        self.choice(if_missing, "if_a_fact_is_missing")
        if if_missing == "refuse":
            self.warn.append("if_a_fact_is_missing is refuse, so genuine requests are lost when a system is down")

        listed = data.get("rule", [])
        rules = []
        if not isinstance(listed, list):
            self.stop.append("Write each rule under [[rule]], with two brackets")
            listed = []
        for i, raw in enumerate(listed):
            rule = self.rule(raw, i)
            if rule:
                rules.append(rule)
        ids = [r.id for r in rules]
        self.stop += [f"Two rules are called {i}" for i in sorted({i for i in ids if ids.count(i) > 1})]
        if not self.outer:                          # outer rules only add, so they need not cover everything
            self.coverage(rules)

        hold = self.hold(data.get("hold"))
        job = data.get("job", {})
        if not isinstance(job, Mapping):
            self.stop.append("Write the job under [job]")
            job = {}
        self.unknown(job, {"must_do"}, "[job]")
        must_do = self.names(job, "must_do", "[job]")
        self.stop += [f"[job] must_do: there is no action called {a!r}" for a in must_do if a not in self.actions]
        handover = data.get("handover", {})
        if not isinstance(handover, Mapping):
            self.stop.append("Write handovers under [handover]")
            handover = {}
        self.unknown(handover, set() if self.outer else {"accept_from"}, "[handover]")
        accept_from = self.names(handover, "accept_from", "[handover]")
        people = data.get("people", {})
        if not isinstance(people, Mapping):
            self.stop.append("Write people under [people]")
            people = {}
        self.unknown(people, {"approve", "release"}, "[people]")
        approve, release = self.names(people, "approve"), self.names(people, "release")
        if not approve and (if_missing == "ask a person" or any(r.otherwise == "ask a person" for r in rules)):
            self.stop.append("Some requests go to a person, but nobody is listed under [people] approve")
        elif not approve and any(a.happened is not None for a in self.actions.values()):
            self.stop.append("Nobody is listed under [people] approve, so a wrong or unclear result could never be settled")
        if not release:
            self.stop.append("Nobody is listed under [people] release, so a hold could never be lifted")
        if self.stop:
            raise RuleProblem(self.stop)
        text = json.dumps({k: v for k, v in data.items() if k not in ("example", "not_answered")}, sort_keys=True, default=str)
        return Rulebook(business, tuple(rules), if_missing, hold, approve, release,
                        hashlib.sha256(text.encode()).hexdigest(), tuple(self.warn), must_do, accept_from)

    # -- pieces ---------------------------------------------------------

    def unknown(self, data: Mapping[str, Any], known: set[str], where: str) -> None:
        self.stop += [f"{where}: {k!r} is not something we know. Is it misspelt?" for k in data if k not in known]

    def choice(self, value: Any, where: str) -> None:
        if value not in ("refuse", "ask a person"):
            self.stop.append(f'{where} must be "refuse" or "ask a person"')

    def names(self, people: Mapping[str, Any], key: str, where: str = "[people]") -> tuple[str, ...]:
        value = people.get(key, [])
        if not isinstance(value, list) or not all(isinstance(n, str) and n.strip() for n in value):
            self.stop.append(f"{where} {key} must be a list of names")
            return ()
        return tuple(value)

    def path(self, term: Any, action: Action, where: str, allowed=SOURCES) -> bool:
        found = _PATH.match(term) if isinstance(term, str) else None
        if not found or found[1] not in allowed:
            self.stop.append(f"{where}: {term!r} must start with " + " or ".join(f"{s}." for s in allowed))
            return False
        source, name = found.groups()
        known = {"request": action.args, "fact": action.fact_names, "happened": action.happened_names}.get(source)
        if known is not None and name not in known:
            self.stop.append(f"{where}: {action.name} has no {term}. It has: {', '.join(known) or 'none'}")
            return False
        return True

    def rule(self, raw: Any, i: int) -> Rule | None:
        if not isinstance(raw, Mapping):
            self.stop.append(f"Rule {i + 1} is not written as a rule")
            return None
        name = raw.get("id") if isinstance(raw.get("id"), str) and raw.get("id") else f"Rule {i + 1}"
        before = len(self.stop)
        self.unknown(raw, RULE_KEYS, name)
        for k in ("id", "say"):
            if not isinstance(raw.get(k), str) or not raw[k].strip():
                self.stop.append(f"{name}: {k} is not filled in")
        action = self.actions.get(raw.get("action")) if isinstance(raw.get("action"), str) else None
        if action is None:
            self.stop.append(f"{name}: there is no action called {raw.get('action')!r}")
            return None
        otherwise = raw.get("otherwise", "refuse")
        self.choice(otherwise, f"{name}: otherwise")
        prevents = self.prevents(raw.get("prevents", []), name, otherwise)

        condition = None
        limit_keys = {"add_up", "for_each", "within", "never_more_than"} & set(raw)
        if ("require" in raw) == bool(limit_keys):
            self.stop.append(f"{name}: write either require, or add_up with never_more_than")
        elif "require" in raw:
            condition = self.condition(raw["require"], action, name)
        else:
            self.limit(raw, action, name)
        if len(self.stop) > before:
            return None
        within = raw.get("within")
        rule = Rule(raw["id"], action.name, raw["say"], otherwise, str(raw.get("why", "")), prevents, condition,
                    raw.get("add_up"), raw.get("for_each", "everyone"),
                    seconds(within) if within else None, raw.get("never_more_than"))
        if rule.afterwards and "otherwise" in raw:
            self.stop.append(f"{name}: otherwise has no use here. This is checked after the action, "
                             "and a wrong result always leads to a hold")
            return None
        return rule

    def condition(self, text: Any, action: Action, name: str) -> Condition | None:
        found = _CONDITION.match(text) if isinstance(text, str) else None
        if not found:
            self.stop.append(f'{name}: require should look like "fact.days <= 30". Use one of {" ".join(OPERATORS)}')
            return None
        left, op, right = found.groups()
        ok = self.path(left, action, name)
        is_path = right.split(".")[0] in SOURCES
        if is_path:
            ok = self.path(right, action, name) and ok
        else:
            try:
                parsed = tomllib.loads(f"v = {right}", parse_float=Decimal)
                if set(parsed) != {"v"}:
                    raise ValueError
                right = parsed["v"]
            except (tomllib.TOMLDecodeError, ValueError):
                self.stop.append(f'{name}: {right} is not a value. Put words in quotes, like \'fact.status == "open"\'')
                return None
            if op == "in" and not isinstance(right, list):
                self.stop.append(f"{name}: in needs a list, like [1, 2]")
            if op in ("<", ">", "<=", ">=") and number(right) is None:
                self.stop.append(f"{name}: {op} needs a number")
        if ok and is_path and left.startswith("request.") and str(right).startswith("request."):
            self.stop.append(f"{name}: compares the request with itself. Compare it with a fact or a set value")
        return Condition(left, op, right, is_path)

    def limit(self, raw: Mapping[str, Any], action: Action, name: str) -> None:
        add_up, each, most = raw.get("add_up"), raw.get("for_each", "everyone"), raw.get("never_more_than")
        if add_up != "times" and self.path(add_up, action, name, ("request",)):
            if action.args[add_up.split(".")[1]] not in NUMBERS:
                self.stop.append(f"{name}: {add_up} is not a number")
        if each != "everyone":
            # Keyed on the request, "A1" and "a1" would each get a fresh limit.
            self.path(each, action, f"{name}: for_each", ("fact", "caller"))
        if number(most) is None:
            self.path(most, action, f"{name}: never_more_than", ("fact", "caller"))
        elif number(most) <= 0:
            self.stop.append(f"{name}: never_more_than must be more than 0")
        if "within" in raw and seconds(raw["within"]) is None:
            self.stop.append(f'{name}: within should look like "1 day" or "2 hours"')

    def prevents(self, codes: Any, name: str, otherwise: str) -> tuple[str, ...]:
        if not isinstance(codes, list):
            self.stop.append(f"{name}: prevents must be a list of drift classes")
            return ()
        catalog = load_drift_classes()
        for code in codes:
            if code not in catalog:
                self.stop.append(f"{name}: {code!r} is not in the VSL drift catalog")
            elif otherwise == "refuse" and "SO-1 is contraindicated" in str(catalog[code].contraindications):
                self.stop.append(f"{name}: refusing makes {code} ({catalog[code].name}) worse. Use \"ask a person\"")
        return tuple(codes)

    def coverage(self, rules: list[Rule]) -> None:
        for action in self.actions.values():
            mine = [r for r in rules if r.action == action.name and not r.afterwards]
            if callable(action.happened) and not self.stop and not any(
                    r.action == action.name and r.afterwards for r in rules):
                self.stop.append(f"{action.name}: we can look up what happened, but no rule says what is right. "
                                 'Add one, like require = "happened.x == request.x"')
            if action.risky and not mine and not self.stop:
                self.stop.append(f"{action.name} is risky and has no rule that is checked before it")
            used = set()
            for r in mine:
                terms = [r.add_up] if r.condition is None else [r.condition.left, r.condition.right]
                used |= {t for t in terms if isinstance(t, str)}
            if action.risky and mine:
                self.warn += [f"No rule looks at request.{a} in {action.name}. That is fine only if it is just used to look up facts"
                              for a in action.args if f"request.{a}" not in used]

    def hold(self, raw: Any) -> Hold | None:
        if raw is None:
            self.warn.append("There is no [hold], so the agent keeps going however often it is refused")
            return None
        if not isinstance(raw, Mapping):
            self.stop.append("Write the hold under [hold]")
            return None
        self.unknown(raw, {"after_refusals", "within", "applies_to", "wrong_result_holds"}, "[hold]")
        after, applies = raw.get("after_refusals"), raw.get("applies_to")
        whole = self.outer or "agent"
        wrong = raw.get("wrong_result_holds", None if self.outer else "agent")
        if isinstance(after, bool) or not isinstance(after, int) or after < 1:
            self.stop.append("[hold] after_refusals must be 1 or more, or everyone starts on hold")
        if "within" in raw and seconds(raw["within"]) is None:
            self.stop.append('[hold] within should look like "1 day". Leave it out if refusals never expire')
        for key, who in (("applies_to", applies), ("wrong_result_holds", wrong)):
            found = _PATH.match(who) if isinstance(who, str) else None
            if who != whole and not (found and found[1] == "caller") and not (who is None and key != "applies_to"):
                self.stop.append(f'[hold] {key} must be "{whole}" or something about the caller, like "caller.id"')
        if applies == whole:
            self.warn.append(f"[hold] applies_to is {whole}, so one person can stop it for everyone")
        return Hold(after, seconds(raw.get("within")), applies, wrong)
