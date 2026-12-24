"""Check a rules file and the actions it governs, before anything runs.

    signals-check rules.toml agent.py

agent.py must have ACTIONS: a list, or a function that takes nothing and
returns one. It is imported, so keep anything that starts work under
`if __name__ == "__main__":`. None of its actions are run.

The business's own [[example]]s are tried against the rules, with the facts
written in each example instead of your systems.
"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from .actions import Action
from .node import Node
from .rules import NUMBERS, Rule, RuleProblem, load_rules

ANSWERS = {"done": "allowed", "refused": "refused", "waiting": "ask a person", "held": "on hold"}
EXAMPLE_KEYS = {"say", "action", "request", "fact", "caller", "expect", "earlier"}


@dataclass(frozen=True)
class Report:
    problems: tuple[str, ...]           # must be put right
    confirm: tuple[str, ...]            # for a person to look at
    meaning: tuple[str, ...]            # each rule, in words and as the computer reads it
    examples: tuple[str, ...]           # the examples that came out as the business said

    @property
    def ready(self) -> bool:
        return not self.problems


def check(rules: str | Path | Mapping[str, Any], actions: Iterable[Action]) -> Report:
    """Everything wrong, and everything a person should confirm. Runs none of the actions."""
    actions, open_questions = list(actions), []
    try:
        data = dict(rules) if isinstance(rules, Mapping) else tomllib.loads(Path(rules).read_text(encoding="utf-8"), parse_float=Decimal)
        asked = data.get("not_answered")
        if isinstance(asked, list) and all(isinstance(q, str) and q.strip() for q in asked):
            data.pop("not_answered")            # so everything else can still be checked
            open_questions = [f"The business has not answered: {q}" for q in asked]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            Node("check", rules=data, actions=actions, state=folder, who_is=lambda proof: None, durable=False)
        book = load_rules(data, actions)
    except RuleProblem as error:
        return Report((*open_questions, *error.problems), (), (), ())
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        return Report((f"The file could not be read: {error}",), (), (), ())
    confirm = list(book.warnings)
    for a in actions:
        if not a.risky:
            confirm.append(f"{a.name} is marked as changing nothing. Is that true?")
        elif a.happened is None and not a.hands_over_to:
            confirm.append(f"{a.name}: nothing checks what really happened, so its own reply is believed")
        confirm += [f"{a.name}: {k} can be part of a number, like 2.5. If that makes no sense, make it a \"whole number\""
                    for k, kind in a.args.items() if kind == "number" and a.risky]
        if a.risky and any(r.add_up for r in book.before(a.name)):
            confirm.append(f"{a.name}: its limits count only what this agent does. If staff or other programs do it too, "
                           "look their total up as a fact and add a rule on it")
        if a.safe_to_retry:
            confirm.append(f"{a.name} may be repeated after a crash. Does the other system do each request ID only once?")
    confirm += _no_lowest(book.rules, actions)
    problems, worked, said_no = open_questions, [], set()
    listed = data.get("example", [])
    for i, example in enumerate(listed, 1):
        name = example.get("say") if isinstance(example, Mapping) and example.get("say") else f"Example {i}"
        wrong, got, broke = _try(data, actions, example)
        problems += [f"{name}: {w}" for w in wrong]
        said_no |= set(broke)
        if not wrong:
            worked.append(f"{name}: {got}")
    if not listed:
        confirm.append("There are no [[example]]s, so nobody has shown that the rules do what the business meant")
    else:
        confirm += [f"No example breaks {r.id} ({r.say})" for r in book.rules if not r.afterwards and r.id not in said_no]
    return Report(tuple(problems), tuple(dict.fromkeys(confirm)), tuple(_words(r) for r in book.rules), tuple(worked))


def _no_lowest(rules: Iterable[Rule], actions: list[Action]) -> list[str]:
    """Numbers with a highest value and no lowest. A limit that adds up already refuses 0 and less."""
    out = []
    for a in actions:
        mine = [r for r in rules if r.action == a.name and not r.afterwards]
        for name in (f"request.{k}" for k, kind in a.args.items() if kind in NUMBERS):
            tests = {op for r in mine if (c := r.condition) for op in
                     ([c.op] if c.left == name else [{"<": ">", "<=": ">=", ">": "<", ">=": "<="}.get(c.op, c.op)] if c.right == name else [])}
            if tests & {"<", "<="} and not tests & {">", ">=", "==", "in"} and not any(r.add_up == name for r in mine):
                out.append(f"{a.name}: {name} has a highest value but no lowest, so it could be less than 0")
    return out


def _try(data: Mapping[str, Any], actions: list[Action], example: Any) -> tuple[list[str], str, tuple[str, ...]]:
    """What is wrong with this example, what the rules answered, and the rules it broke."""
    if not isinstance(example, Mapping):
        return ["write it under [[example]]"], "", ()
    action = next((a for a in actions if a.name == example.get("action")), None)
    wrong = [f"{k!r} is not something we know. Is it misspelt?" for k in example if k not in EXAMPLE_KEYS]
    if action is None:
        wrong.append(f"there is no action called {example.get('action')!r}")
    if example.get("expect") not in ANSWERS.values():
        wrong.append("expect must be one of " + ", ".join(f'"{x}"' for x in ANSWERS.values()))
    earlier = example.get("earlier", [])
    if not isinstance(earlier, list) or not all(isinstance(e, Mapping) and set(e) <= {"request", "fact", "caller"} for e in earlier):
        wrong.append("earlier must be a list like [{request = {...}, fact = {...}}]")
    if wrong:
        return wrong, "", ()
    steps = [{k: e.get(k, example.get(k, {})) for k in ("request", "fact", "caller")} for e in [*earlier, example]]
    for step in steps:
        if not all(isinstance(v, Mapping) for v in step.values()):
            return ["request, fact and caller must look like {name = value}"], "", ()
        wrong += [f"{action.name} has no fact.{k}" for k in step["fact"] if k not in action.fact_names]
        wrong += [f"{action.name} has no request.{k}" for k in step["request"] if k not in action.args]
    if wrong:
        return list(dict.fromkeys(wrong)), "", ()
    now: dict[str, Any] = {}
    pretend = [replace(a, run=lambda call: None, happened=None, hands_over_to=None, facts=lambda args, caller: dict(now["fact"]))
               for a in actions]
    only_rules = {k: v for k, v in data.items() if k not in ("example", "job", "handover")}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        node = Node("check", rules=only_rules, actions=pretend, state=folder, who_is=lambda proof: None, durable=False)
        for n, step in enumerate(steps, 1):
            now.update(step)
            out = node.ask(action.name, dict(step["request"]), caller=dict(step["caller"]))
            if out.status == "invalid":
                return [f"the request makes no sense: {out.reason}"], "", ()
            if n < len(steps) and out.status != "done":
                return [f"earlier request {n} was not allowed: {out.reason}"], "", ()
        got = ANSWERS.get(out.status, out.status)
        broke = tuple(r.id for r in node.rules.before(action.name) if r.say in out.reason)
    if got != example["expect"]:
        return [f"the business expects \"{example['expect']}\", but the rules say \"{got}\"" + (f" ({out.reason})" if out.reason else "")], got, broke
    return [], got, broke


def _words(r: Rule) -> str:
    if r.condition:
        c = r.condition
        right = c.right if c.right_is_path else f'"{c.right}"' if isinstance(c.right, str) else c.right
        meaning = f"{c.left} {c.op} {right}"
    else:
        what = "number of times" if r.add_up == "times" else f"total {r.add_up}"
        each = "for everyone together" if r.for_each == "everyone" else f"for each {r.for_each}"
        meaning = f"{what}, {each}, {'in all' if not r.within else f'in any {_time(r.within)}'}, at most {r.most}"
    then = "checked afterwards" if r.afterwards else f"otherwise {r.otherwise}"
    return f"{r.id} {r.action}: {r.say}\n      = {meaning}; {then}"


def _time(seconds: int) -> str:
    for size, name in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds % size == 0:
            n = seconds // size
            return f"{n:g} {name}{'' if n == 1 else 's'}"
    return f"{seconds:g} seconds"


def actions_in(file: str | Path) -> list[Action]:
    """The ACTIONS in a developer's file."""
    path = Path(file).resolve()
    sys.path.insert(0, str(path.parent))        # so it can import the files beside it
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise ValueError(f"{path.name} is not a Python file")
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    found = getattr(module, "ACTIONS", None)
    found = found() if callable(found) else found
    if not isinstance(found, (list, tuple)) or not all(isinstance(a, Action) for a in found):
        raise ValueError(f"{path.name} has no ACTIONS: a list of Action, or a function that returns one")
    return list(found)


def main(args: list[str] | None = None) -> int:
    args = sys.argv[1:] if args is None else args
    if len(args) != 2 or args[0].startswith("-"):
        print(__doc__)
        return 2
    try:
        report = check(args[0], actions_in(args[1]))
    except Exception as error:                  # their code, so anything can come out of it
        print(f"NOT READY\n  {type(error).__name__}: {error}")
        return 1
    for title, lines in (("What the rules say. The business should read this", report.meaning),
                         ("Examples that came out as the business said", report.examples),
                         ("For a person to confirm", report.confirm), ("NOT READY. Put these right", report.problems)):
        if lines:
            print(f"{title}:")
            for line in lines:
                print(f"  - {line}")
            print()
    if report.ready:
        print("READY. Nothing was run: the actions themselves still need a test")
    print("Only the business answers a question or changes a rule or an example. If you are a coding agent, see AGENTS.md")
    return 0 if report.ready else 1


if __name__ == "__main__":
    sys.exit(main())
