"""Signals Node: the only way from what a model asks to something happening."""
from __future__ import annotations

import hashlib
import secrets
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from vsl_core import IdentityKey, Instance, VerbaLedger

from . import gates, handover
from .actions import Action, Call, DidNotHappen
from .evidence import Evidence
from .ledger import FileLedger, open_ledger
from .memory import VERSION, Memory, add_measures, get, pack, put, tally, unpack, used
from .rules import KINDS, NUMBERS, Missing, Rulebook, RuleProblem, load_rules, number, value_of
from .runner import Run, carry_on, jobs, start_run


class CannotStart(RuntimeError):
    """The agent's memory and its ledger do not agree."""


class NotAllowed(PermissionError):
    """This person may not do that."""


@dataclass(frozen=True)
class Outcome:
    """What became of one request.

    done      it happened. `checked_by` says who confirmed it, if anyone could
    drift     something else happened. On hold until a person puts it right
    refused   a rule said no
    waiting   a person must decide
    held      on hold until a named person releases it
    failed    it was allowed, but certainly did not happen
    unsure    it was allowed, and nobody can tell yet whether it happened
    started   another copy of the agent is doing it now
    invalid   the request made no sense
    moved     another agent has this case, or has been offered it
    """

    status: str
    reason: str
    call_id: str
    result: Any = None
    checked_by: str | None = None       # "the other system", "a person", or None


ASK = "ask a person"
BECAME = {"done": "allowed", "drift": "drift", "unsure": "not known", "failed": "did not happen"}


def _among(name: str, members: Iterable[str]) -> bool:
    """Is this agent one of them? A member may be written as a pattern: "worker-*"."""
    return any(fnmatchcase(name, m) for m in members)


class Node:
    """One agent. Give two agents the same `state` folder to share limits.

    who_is turns proof of identity (a sign-in token, say) into a person's
    name, or None. It must never be reachable by the model.

    state can also be a memory object, such as the one a Signals Cluster gives
    agents on other machines. It needs `change()` and `rows()` as in memory.py,
    and then ledger must be given too.

    ledger is where the record is kept: any VSL-Core ledger store. Left out,
    it is a JSON file in the `state` folder. Agents that share a `state`
    folder must share a ledger too.

    post carries letters between agents that hand cases to each other.

    inside is for whatever wraps this agent, such as a Signals Field: extra
    rulebooks, innermost first. They add to the agent's own rules and people,
    and nothing in the agent's own file can loosen them.
    """

    def __init__(self, name: str, *, rules: str | Path | Mapping[str, Any], actions: Iterable[Action],
                 state: Any, who_is: Callable[[Any], str | None], model: Callable | None = None, ledger: Any = None, post: Any = None,
                 inside: Iterable[Rulebook] = (),
                 most_steps: int = 20, clock: Callable[[], float] = time.time, durable: bool = True):
        actions = list(actions)
        problems = [f"Two actions are called {a.name}" for a in actions if [x.name for x in actions].count(a.name) > 1]
        for a in actions:
            problems += [f"{a.name}: {k} must be one of {', '.join(sorted(KINDS))}"
                         for k, kind in a.args.items() if kind not in KINDS]
            if not (a.happened is None or a.happened == ASK or callable(a.happened)):
                problems.append(f'{a.name}: happened must be a function, "{ASK}" or left out')
        if problems:
            raise RuleProblem(dict.fromkeys(problems))
        self.name, self.model, self.most_steps = name, model, most_steps
        self._post, self.post_trouble = post, None  # post_trouble says why letters aren't moving, if so
        self._who_is, self._clock = who_is, clock
        self.rules = load_rules(rules, actions)
        self.books = (self.rules, *inside)
        self._level = {r.id: i for i, b in enumerate(self.books) for r in b.rules}
        self._whole = (f"agent:{name}", *(b.level for b in self.books[1:]))     # what a hold on everything is called
        self._actions = {a.name: handover.connect(self, a) for a in actions}
        shared = callable(getattr(state, "change", None)) and callable(getattr(state, "rows", None))
        if shared and ledger is None:
            raise ValueError("Agents with a shared memory need a shared ledger. Give one with ledger=")
        if not shared:
            folder = Path(state)
            folder.mkdir(parents=True, exist_ok=True)
        self._memory = state if shared else Memory(folder, durable)
        own = ledger is None                        # nobody else writes to our own file
        if own:
            ledger = FileLedger(folder / "evidence.jsonl", fsync=durable)
        self._evidence = Evidence(open_ledger(ledger))
        self._build_gates()
        with self._change() as db:
            known = db.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
            self._check_history(db, known is not None, own)
            if known is None:
                db.execute("INSERT INTO agents VALUES(?,?,NULL)", (name, str(IdentityKey.generate(name))))
                known = db.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
            # Who the agent is never changes. Each start is a new Instance of it.
            self.instance = Instance.new(IdentityKey(known["identity"]))
            self._evidence.i_am(self.instance)
            prints = [b.fingerprint for b in self.books]
            now = prints[0] if len(prints) == 1 else hashlib.sha256(pack(prints).encode()).hexdigest()
            self._evidence.started(name, now, [b.level for b in self.books[1:]])
            for book in self.books:
                add_measures(db, book.rules)
                if known["rules"] != now:
                    self._evidence.rules_loaded(book.business, book.fingerprint, book.level)
            db.execute("UPDATE agents SET rules=? WHERE name=?", (now, name))

    @property
    def ledger(self) -> VerbaLedger:
        """The VSL-Core ledger, to audit, export or check."""
        return self._evidence.ledger

    def _build_gates(self) -> None:
        """Every rule becomes a VSL-Core Invariant with its own gate."""
        e = self._evidence
        self._gates = {r.id: (gates.after if r.afterwards else gates.before)(r, e)
                       for b in self.books for r in b.rules if r.action in self._actions}
        self._makes_sense = gates.simple("request makes sense", "It asks for a known action, with the right details",
                                         e, lambda request: False)
        self._not_risky = gates.simple("marked as not risky", "The developer says this changes nothing",
                                       e, lambda request: True)
        self._on_hold = gates.simple("not on hold", "Nothing happens during a hold", e, lambda request: False,
                                     on_violation=gates.ON_HOLD)

        self._here = gates.simple("the case is here", "Only the agent that has a case works on it", e, lambda request: False)
        self._can_move = gates.simple("the case can move", "Everything is settled before a case is handed over", e,
                                      lambda request: request.values["why_not"] is None)
        self._may_send = gates.simple("may send us cases", "The business lists who may hand us a case", e,
                                      lambda request: request.values["from"] in self.rules.accept_from)

    def _check_history(self, db, known: bool, own: bool) -> None:
        """A lost memory would quietly reset every limit and hold."""
        seen, last = get(db, "evidence"), self.ledger.store.last_entry()
        if seen is None and (last is not None if own else self._evidence.knows(self.name)):
            raise CannotStart("The ledger shows earlier work, but the memory of it is gone. Restore memory.db, or "
                              "every limit and hold would start again. If this is a new agent, give it a new name")
        if seen is not None and get(db, "version") != VERSION:
            raise CannotStart("This memory was made by an earlier version of Signals Node")
        if seen is not None and not known and self._evidence.knows(self.name):
            raise CannotStart("The ledger shows earlier work by this agent, but this memory has none of it. "
                              "Use its own state folder, or give a new agent a new name")
        levels = [b.level for b in self.books[1:]]
        mine = f"inside:{self.name}"                # the memory belongs to the outermost. An agent belongs to all of its own
        outside = [x for x in unpack(get(db, "inside") or "[]") + unpack(get(db, mine) or "[]") if x not in levels]
        if outside:
            raise CannotStart(f"This memory belongs to {', '.join(outside)}. Start the agent through it, or its rules would be skipped")
        put(db, "inside", pack(levels[-1:]))
        put(db, mine, pack(levels))
        if seen is not None:
            number_, sealed = unpack(seen)
            if last is None or last.sequence < number_:
                raise CannotStart("Some of the ledger is missing, or this is a different ledger")
            if not any(x.sequence == number_ and x.entry_hash == sealed for x in self.ledger.store.all_entries()):
                raise CannotStart("The ledger has been rewritten, or this is a different ledger")
        if not self.ledger.verify_integrity():
            raise CannotStart("The ledger has been changed since it was written")
        if get(db, "secret") is None:
            put(db, "secret", secrets.token_hex(32))
            put(db, "version", VERSION)
        self._evidence.secret = bytes.fromhex(get(db, "secret"))

    @contextmanager
    def _change(self) -> Iterator[Any]:
        """One change to the memory and the ledger. If the ledger can't be written, nothing is changed."""
        with self._memory.change() as db:
            with self._evidence.batch() as written:
                yield db
            if written:
                # The place and the hash, so a ledger rewritten later no longer matches.
                last = self.ledger.store.last_entry()
                put(db, "evidence", pack([last.sequence, last.entry_hash]))

    # -- the agent asks -------------------------------------------------

    def ask(self, action: str, args: Mapping[str, Any], *, caller: Mapping[str, Any],
            call_id: str | None = None, case: str | None = None) -> Outcome:
        """Check one request and, if every rule passes, do it.

        `caller` comes from your sign-in, never from the model. Asking again
        with the same call_id returns the first answer and does nothing new.
        `case` groups requests that belong to one job.
        """
        call_id = call_id or uuid.uuid4().hex
        case = case or call_id
        caller = dict(caller)
        self._keys(caller)                          # fails here if caller is incomplete
        problem, clean = self._understand(action, args)
        found = self._memory.rows("SELECT * FROM calls WHERE id=?", call_id)
        if found:
            return self._again(found[0], action, clean, caller)
        if problem:
            with self._change() as db:
                self._save(db, call_id, case, str(action), "invalid", problem, caller, {}, {}, ())
                self._makes_sense.lets_through(self._request(call_id, case, {}, {}, caller))
            return Outcome("invalid", problem, call_id)
        facts = self._look_up(self._actions[action], clean, caller)
        with self._change() as db:
            row = db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
            if row:
                return self._again(row, action, clean, caller)
            request = self._request(call_id, case, clean, facts, caller, db=db)
            if self._where(case, db) != "own":
                self._here.lets_through(request)
                reason = "Another agent has this case now"
                self._save(db, call_id, case, action, "moved", reason, caller, clean, facts, ())
                return Outcome("moved", reason, call_id)
            status, reason, asked = self._decide(db, action, request)
            self._save(db, call_id, case, action, "refused" if status == "busy" else status, reason, caller, clean, facts, asked)
            if status == "refused":
                self._mark_refused(db, call_id, caller)
                self._hold_if_needed(db, caller)
            elif status == "busy":                  # only too early, so not counted as a refusal
                status = "refused"
            elif status == "started" and self._actions[action].hands_over_to:
                handover.offer(self, db, call_id)
        return self._do(call_id) if status == "started" else Outcome(status, reason, call_id)

    def _understand(self, action: Any, args: Any) -> tuple[str | None, dict[str, Any]]:
        if not isinstance(action, str) or action not in self._actions:
            return "There is no such action", {}
        wanted = self._actions[action].args
        if not isinstance(args, Mapping) or set(args) != set(wanted):
            return f"{action} needs exactly: {', '.join(wanted) or 'nothing'}", {}
        clean = {}
        for name, kind in wanted.items():
            value = args[name]
            if kind in NUMBERS:
                value = number(value)
                if kind == "whole number" and value is not None and value != value.to_integral_value():
                    value = None
            elif not isinstance(value, str if kind == "text" else bool):
                value = None
            if value is None:
                return f"{name} must be {f'a {kind}' if kind in NUMBERS else kind}", {}
            clean[name] = value
        return None, clean

    def _again(self, row, action, args, caller) -> Outcome:
        if row["status"] != "invalid" and (row["action"], row["request"], row["caller"], row["agent"]) != (
                action, pack(args), pack(caller), self.name):
            raise ValueError(f"call_id {row['id']} was already used for a different request")
        return self._outcome(row)

    def _look_up(self, action: Action, args: dict, caller: dict) -> dict[str, Any]:
        if action.facts is None:
            return {}
        try:
            facts = dict(action.facts(dict(args), dict(caller)))
            pack(facts)
            return facts
        except Exception:                           # any failure means we don't know
            return {}

    # -- the rules decide -----------------------------------------------

    def _case(self, case: str, db=None):
        return handover.case_of((lambda sql, a: db.execute(sql, a).fetchall()) if db else
                                (lambda sql, a: self._memory.rows(sql, *a)), self, case)

    def _where(self, case: str, db=None) -> str:
        """ "own", "offered" to another agent, or "gone". """
        row = self._case(case, db)
        if row:
            return row["state"]
        # Agents that share a memory: whoever began a case has it, until it is handed over.
        sql = ("SELECT agent FROM runs WHERE in_case=? UNION SELECT agent FROM calls WHERE in_case=? "
               "AND status NOT IN ('invalid','moved')")
        here = {r["agent"] for r in (db.execute(sql, (case, case)).fetchall() if db else self._memory.rows(sql, case, case))}
        return "gone" if here and self.name not in here else "own"

    def _origin_for(self, db, case: str, caller: Mapping[str, Any]) -> dict[str, Any]:
        """A case that came from another agent keeps who asked, and everyone it passed through."""
        row = self._case(case, db)
        return {"case": case, "asked_by": row["asked_by"] if row else self._evidence.fingerprint(pack(caller)),
                "through": unpack(row["through"]) if row else [str(self.instance.identity_key)]}

    def _letter_request(self, letter: Mapping[str, Any], origin: dict[str, Any]) -> gates.Request:
        return gates.Request(letter["offer"], origin, pack(letter), values={"from": letter["from"]})

    def _request(self, call_id, case, args, facts, caller, happened=None, approved=frozenset(), db=None) -> gates.Request:
        origin = self._origin_for(db, case, caller)
        return gates.Request(call_id, origin, pack([args, facts, caller, happened]), approved=approved, values={
            "request": args, "fact": facts, "caller": caller, "happened": happened or {}})

    def _decide(self, db, action: str, request: gates.Request):
        """Returns (status, reason, rules a person must decide on)."""
        now = self._clock()
        for key in self._keys(request.values["caller"]):
            hold = db.execute("SELECT * FROM holds WHERE key=?", (key,)).fetchone()
            if hold:
                self._on_hold.lets_through(request)
                who = self._people("can_release", self._level_of_key(key))
                return "held", "On hold until released by " + " or ".join(who), ()
        request.so_far = lambda rule, key: used(db, rule, key, -1e18 if rule.within is None else now - rule.within)
        refused, waiting = [], []
        rules = [(book, rule) for book in self.books for rule in book.before(action)]
        for book, rule in rules:
            if self._gates[rule.id].lets_through(request):
                continue
            unknown = rule.id in request.missing
            otherwise = book.if_missing if unknown else rule.otherwise
            reason = f"A fact is missing, so this can't be checked: {rule.say}" if unknown else rule.say
            (refused if otherwise == "refuse" else waiting).append((rule.id, reason))
        if not rules:
            self._not_risky.lets_through(request)
        for status, found in (("refused", refused), ("waiting", waiting)):
            if found:
                return status, "; ".join(r for _, r in found), tuple(i for i, _ in found)
        if self._actions[action].hands_over_to:
            request.values["why_not"] = handover.why_not(self, db, action, request.call_id, request.origin["case"])
            if not self._can_move.lets_through(request):
                return "busy", request.values["why_not"], ()
        return "started", "", ()

    def _key(self, who: str, caller: Mapping[str, Any], level: int = 0) -> str:
        if not who.startswith("caller."):
            return self._whole[level]
        try:
            return f"{self._whole[level] + '/' if level else ''}{who}:{pack(value_of(who, {'caller': caller}))}"
        except Missing:
            raise ValueError(f"The rules need {who}. Your application must supply it") from None

    def _refusal_keys(self, caller: Mapping[str, Any]) -> list[tuple[Any, str]]:
        """What a refusal counts against, at each level that has a [hold]."""
        return [(b.hold, self._key(b.hold.applies_to, caller, i)) for i, b in enumerate(self.books) if b.hold]

    def _drift_keys(self, caller: Mapping[str, Any]) -> list[str]:
        """What a wrong result puts on hold. Always something."""
        keys = [self._key(b.hold.wrong_result, caller, i) for i, b in enumerate(self.books) if b.hold and b.hold.wrong_result]
        return keys if self.rules.hold else [self._whole[0], *keys]

    def _keys(self, caller: Mapping[str, Any]) -> list[str]:
        """Everything this request could be on hold under."""
        return list(dict.fromkeys((*self._whole, *(k for _, k in self._refusal_keys(caller)), *self._drift_keys(caller))))

    def _level_of_key(self, key: str) -> int:
        return next((i for i, whole in enumerate(self._whole) if i and (key == whole or key.startswith(whole + "/"))), 0)

    def _people(self, may: str, level: int) -> tuple[str, ...]:
        """Who may decide at this level: its own people, and those of anything that wraps it."""
        return tuple(dict.fromkeys(n for b in self.books[level:] for n in getattr(b, may)))

    def _mark_refused(self, db, call_id: str, caller, ours: bool = True) -> None:
        for _, key in self._refusal_keys(caller):
            if ours or key not in self._whole:      # another agent's refusals do not count against all of us
                db.execute("INSERT OR IGNORE INTO marks VALUES(?,?,'refused')", (call_id, key))

    def _hold_if_needed(self, db, caller) -> None:
        for hold, key in self._refusal_keys(caller):
            since = -1e18 if hold.within is None else self._clock() - hold.within
            released = db.execute("SELECT upto FROM releases WHERE key=?", (key,)).fetchone()
            count = db.execute("SELECT COUNT(*) FROM marks m JOIN calls c ON c.id=m.call_id WHERE m.key=? AND m.kind='refused' "
                               "AND c.status='refused' AND c.at>? AND c.rowid>?",
                               (key, since, released["upto"] if released else 0)).fetchone()[0]
            if count >= hold.after:
                self._place(db, key, f"{count} refusals", "the rules")

    def _still_to_do(self, case: str, db=None, handing: str | None = None) -> list[str]:
        """What must be done before this case can close. `handing`: the handover being asked for, if any."""
        sql = "SELECT agent, action FROM calls WHERE in_case=? AND status='done'"
        rows = db.execute(sql, (case,)).fetchall() if db else self._memory.rows(sql, case)
        to = self._actions[handing].hands_over_to if handing else None
        left = []
        for i, book in enumerate(self.books):
            if i and to and _among(to, book.members):
                continue                            # the case stays inside, so there is still time
            done = {r["action"] for r in rows if (_among(r["agent"], book.members) if i else r["agent"] == self.name)}
            left += [a if a in self._actions else f"{a} (another agent does that, so hand the case over)"
                     for a in book.must_do if a not in done and a != handing]
        return list(dict.fromkeys(left))

    def _place(self, db, key: str, why: str, by: str) -> None:
        if not db.execute("SELECT 1 FROM holds WHERE key=?", (key,)).fetchone():
            db.execute("INSERT INTO holds VALUES(?,?,?,?,?,?)",
                       (key, why, by, self._clock(), self._evidence.held(key, by), self.name))

    # -- it happens -----------------------------------------------------

    def _do(self, call_id: str) -> Outcome:
        """Run the action, then find out what really happened."""
        row, action, call = self._load(call_id)
        never, trouble, result = None, "", None
        try:
            result = action.run(call)
            try:
                pack(result)
            except (TypeError, ValueError):
                result = str(result)
        except DidNotHappen as error:
            never = str(error) or "It did not happen"
        except Exception as error:
            trouble = f"It may or may not have happened ({type(error).__name__})"
        found, gone = self._look(action, call)
        return self._conclude(row, action, call, found, never or gone, trouble, result, ran=never is None)

    def _load(self, call_id: str):
        row = self._memory.rows("SELECT * FROM calls WHERE id=?", call_id)[0]
        return row, self._actions[row["action"]], Call(
            call_id, unpack(row["request"]), unpack(row["fact"]), unpack(row["caller"]))

    def _look(self, action: Action, call: Call) -> tuple[dict | None, str | None]:
        """What the other system shows, and whether it certainly never will."""
        if not callable(action.happened):
            return None, None
        try:
            found = action.happened(call)
            found = None if found is None else dict(found)
            pack(found)
            return found, None
        except DidNotHappen as error:
            return None, str(error) or "It did not happen"
        except Exception:                           # any failure means we don't know
            return None, None

    def _conclude(self, row, action, call, found, never, trouble, result, ran) -> Outcome:
        """Settle a request as done, drift or failed, or leave it as unsure."""
        request = self._request(call.id, row["in_case"], dict(call.args), dict(call.facts), dict(call.caller), found)
        with self._change() as db:
            now = db.execute("SELECT * FROM calls WHERE id=?", (call.id,)).fetchone()
            if now["status"] not in ("started", "unsure"):
                return self._outcome(now)           # someone settled it meanwhile
            # A crash can leave an action that happened but was never recorded.
            if ran or (found is not None and now["result"] is None):
                self._evidence.acted(call.id, request.origin, action.name, "ran" if ran else "found afterwards")
            status, reason, checked_by = self._judge(action, request, found, never, trouble)
            db.execute("UPDATE calls SET status=?, reason=?, result=?, happened=?, checked_by=?, "
                       "really=? WHERE id=?",
                       (status, reason, pack(result), pack(found), checked_by,
                        self._really(action.name, found or {}), call.id))
            if status == "drift":
                tally(db, call.id)                  # count what really went
            unchecked = status == "done" and checked_by is None
            self._evidence.became(call.id, request.origin, "not checked" if unchecked else BECAME[status], checked_by)
            if status == "drift":
                db.execute("UPDATE calls SET asked=? WHERE id=?", (pack(request.wrong), call.id))   # whose rules it broke
                for key in self._drift_keys(call.caller):
                    self._place(db, key, reason, "the rules")
                    db.execute("INSERT OR IGNORE INTO marks VALUES(?,?,'drift')", (call.id, key))
        return Outcome(status, reason, call.id, result, checked_by)

    def _really(self, action: str, found: Mapping[str, Any]) -> str:
        """What the limits should count, from what the other system shows."""
        return pack({ours: found.get(theirs) 
                     for b in self.books for ours, theirs in b.same_as(action).items()})

    def _judge(self, action, request, found, never, trouble) -> tuple[str, str, str | None]:
        there = "the other system"
        if found is not None:
            broken = [r for b in self.books for r in b.after(action.name) if not self._gates[r.id].lets_through(request)]
            wrong = [r for r in broken if r.id not in request.missing]
            if wrong:
                request.wrong = tuple(r.id for r in wrong)
                return "drift", "Something else happened: " + "; ".join(r.say for r in wrong), there
            if broken:
                return "unsure", "The other system does not show enough to tell: " + "; ".join(r.say for r in broken), None
            return "done", "", there
        if never is not None:
            return "failed", never, there if callable(action.happened) else None
        if trouble:
            return "unsure", trouble, None
        if action.happened is None:
            return "done", "", None
        if action.happened == ASK:
            return "unsure", "A person must say whether it happened", None
        if action.hands_over_to:
            return "unsure", f"Waiting for {action.hands_over_to} to accept the case", None
        return "unsure", "The other system does not show it yet", None

    def _save(self, db, call_id, case, action, status, reason, caller, args, facts, asked) -> None:
        db.execute("INSERT INTO calls(id, agent, action, status, reason, at, request, fact, caller, asked, "
                   "in_case) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (call_id, self.name, action, status, reason, self._clock(),
                    pack(args), pack(facts), pack(caller), pack(asked), case))
        if status != "invalid":
            tally(db, call_id)

    def _outcome(self, row) -> Outcome:
        return Outcome(row["status"], row["reason"], row["id"], unpack(row["result"]), row["checked_by"])

    def trace(self, call_id: str) -> dict[str, Any]:
        """Follow a request back to whoever asked for it."""
        rows = self._memory.rows("SELECT c.*, a.identity FROM calls c JOIN agents a ON a.name=c.agent WHERE c.id=?", call_id)
        if not rows:
            raise ValueError("There is no such request")
        r = rows[0]
        case = self._memory.rows("SELECT * FROM cases WHERE id=? AND agent=?", r["in_case"], r["agent"])
        return {"case": r["in_case"], "asked_by": unpack(r["caller"]),
                "through": unpack(case[0]["through"]) if case else [r["identity"]],
                "agents": unpack(case[0]["agents"]) if case else [r["agent"]], "action": r["action"],
                "request": unpack(r["request"]), "status": r["status"], "reason": r["reason"],
                "happened": unpack(r["happened"]), "checked_by": r["checked_by"]}

    # -- people decide --------------------------------------------------

    def _person(self, proof: Any, allowed: tuple[str, ...], to_do: str) -> str:
        name = self._who_is(proof)
        if name is None or name not in allowed:
            raise NotAllowed(f"Only {' or '.join(allowed) or 'nobody'} can {to_do}")
        return name

    def _decider(self, proof: Any, broken: Iterable[str], to_do: str) -> str:
        """Someone who may decide on every one of these rules. A Field's rule needs the Field's people."""
        last = len(self.books) - 1
        allowed = set.intersection(*(set(self._people("can_approve", self._level.get(r, last))) for r in broken)) if (
            broken) else set(self._people("can_approve", 0))
        return self._person(proof, tuple(n for n in self._people("can_approve", 0) if n in allowed), to_do)

    def waiting(self) -> list[dict[str, Any]]:
        """Requests that need a person: to decide, to say what happened, or to put right."""
        return [{"call_id": r["id"], "action": r["action"], "status": r["status"], "reason": r["reason"],
                 "request": unpack(r["request"]), "facts": unpack(r["fact"]), "caller": unpack(r["caller"]),
                 "happened": unpack(r["happened"])}
                for r in self._memory.rows("SELECT * FROM calls WHERE agent=? AND status IN ('waiting','unsure','drift') "
                                           "ORDER BY rowid", self.name)
                if r["status"] != "unsure" or not self._hands_over(r)]     # that is for the other agent to answer

    def _hands_over(self, row) -> bool:
        return row["action"] in self._actions and bool(self._actions[row["action"]].hands_over_to)

    def approve(self, call_id: str, proof: Any) -> Outcome:
        """Let one waiting request through. Every other rule is checked again."""
        self._decider(proof, (), "approve this")
        row = self._waiting(self._memory.rows("SELECT * FROM calls WHERE id=?", call_id))
        args, caller = unpack(row["request"]), unpack(row["caller"])
        facts = self._look_up(self._actions[row["action"]], args, caller)
        with self._change() as db:
            row = self._waiting(db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchall())
            person = self._decider(proof, unpack(row["asked"]), "approve this")
            request = self._request(call_id, row["in_case"], args, facts, caller, db=db,
                                    approved=frozenset(unpack(row["asked"])))
            self._evidence.person(person, "approved", call=call_id, origin=request.origin)
            status, reason, asked = self._decide(db, row["action"], request)
            if status == "held":
                return Outcome("held", reason, call_id)     # still waiting once released
            if status == "busy":
                return Outcome("waiting", reason, call_id)
            db.execute("UPDATE calls SET status=?, reason=?, at=?, fact=?, asked=? WHERE id=?",
                       (status, reason, self._clock(), pack(facts), pack(asked), call_id))
            tally(db, call_id)
            if status == "refused":
                self._mark_refused(db, call_id, caller)
            if status == "started" and self._hands_over(row):
                handover.offer(self, db, call_id)
        return self._do(call_id) if status == "started" else Outcome(status, reason, call_id)

    def decline(self, call_id: str, proof: Any) -> Outcome:
        person = self._decider(proof, (), "decline this")
        with self._change() as db:
            row = self._waiting(db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchall())
            # Not counted as a refusal: a person's "no" is not an attempt to get round a rule.
            db.execute("UPDATE calls SET status='declined', reason='A person said no' WHERE id=?", (call_id,))
            self._evidence.person(person, "declined", call=call_id, origin=self._origin(row))
        return Outcome("declined", "A person said no", call_id)

    def _origin(self, row) -> dict[str, Any]:
        return self._request(row["id"], row["in_case"], {}, {}, unpack(row["caller"])).origin

    def _waiting(self, rows):
        if not rows or rows[0]["status"] != "waiting" or rows[0]["agent"] != self.name:
            raise ValueError("That request is not waiting for a person")
        return rows[0]

    def settle(self, call_id: str, proof: Any, *, happened: bool) -> Outcome:
        """Say what became of an "unsure" request, or that a "drift" one was put right.

        happened=True: it is dealt with. False: none of it stands.
        Limits count what the other system shows by then, if that is more than was allowed.
        """
        person = self._decider(proof, (), "settle this")
        found = None
        if happened and any(w["call_id"] == call_id and w["action"] in self._actions for w in self.waiting()):
            _, action, call = self._load(call_id)
            found = self._look(action, call)[0]
        status, reason = "done" if happened else "failed", "Settled by a person"
        with self._change() as db:
            row = db.execute("SELECT * FROM calls WHERE id=? AND agent=? AND status IN ('unsure','drift')",
                             (call_id, self.name)).fetchone()
            if not row:
                raise ValueError("That request's outcome is not in doubt")
            if row["status"] == "drift":            # whoever's rule it broke decides that it is right again
                self._decider(proof, unpack(row["asked"]), "settle this")
            if self._hands_over(row):
                raise ValueError("Only the other agent can answer that. Use take_back to ask for the case")
            db.execute("UPDATE calls SET status=?, reason=?, checked_by='a person' WHERE id=?", (status, reason, call_id))
            if found is not None:
                db.execute("UPDATE calls SET happened=?, really=? WHERE id=?",
                           (pack(found), self._really(row["action"], found), call_id))
            tally(db, call_id)
            if happened and row["result"] is None:
                self._evidence.acted(call_id, self._origin(row), row["action"], "found afterwards")
            did = "put right" if row["status"] == "drift" else "settled"
            self._evidence.person(person, f"{did} as {status}", call=call_id, origin=self._origin(row))
            self._evidence.became(call_id, self._origin(row), BECAME[status], "a person")
        return Outcome(status, reason, call_id, unpack(row["result"]), "a person")

    def holds(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._memory.rows("SELECT key, why, placed_by, at, agent FROM holds ORDER BY at")]

    def hold(self, why: str, *, by: str, key: str | None = None) -> None:
        """Hold the whole agent, or one key from holds(). Other tools may call this."""
        with self._change() as db:
            self._place(db, key or f"agent:{self.name}", why, by)

    def release(self, key: str, proof: Any, *, why: str) -> None:
        """Lift a hold. Nothing else can: not time, a restart or the agent."""
        level = self._level_of_key(key)
        person = self._person(proof, self._people("can_release", level), "release this hold")
        if not isinstance(why, str) or not why.strip():
            raise ValueError("Say why the hold is being released")
        with self._change() as db:
            row = db.execute("SELECT entry, agent FROM holds WHERE key=?", (key,)).fetchone()
            if not row:
                raise ValueError("There is no such hold")
            if not level and row["agent"] != self.name and person not in self._people("can_release", 1):
                raise NotAllowed(f"{row['agent']} placed this hold, so its people must release it")
            wrong = [r["id"] for r in db.execute("SELECT c.id FROM marks m JOIN calls c ON c.id=m.call_id WHERE m.key=? AND "
                                                 "m.kind='drift' AND c.status='drift'", (key,))]
            if wrong:
                raise ValueError(f"Put this right first, with settle: {', '.join(wrong)}")
            db.execute("DELETE FROM holds WHERE key=?", (key,))
            db.execute("INSERT INTO releases VALUES(?, (SELECT COALESCE(MAX(rowid),0) FROM calls)) "
                       "ON CONFLICT(key) DO UPDATE SET upto=excluded.upto", (key,))
            self._evidence.person(person, f"released a hold: {why}", caused_by=row["entry"])

    # -- running --------------------------------------------------------

    def run(self, goal: str, *, caller: Mapping[str, Any], run_id: str | None = None) -> Run:
        """Let the model work on a job until it is finished, or has to wait.

        A job is finished only when everything it asked for has settled.
        """
        return start_run(self, goal, dict(caller), run_id or uuid.uuid4().hex)

    def jobs(self, *statuses: str) -> list[Run]:
        """Every job of this agent, or only those with the given statuses."""
        return jobs(self, statuses)

    def carry_on(self) -> list[Run]:
        """Move on every job that was waiting and no longer has to. Returns those that moved.

        Call it after a person decides, and now and then: it also looks again
        at whatever nobody could be sure of, and reads letters from other agents.
        """
        given = handover.read_post(self)
        self.look_again()
        moved = [carry_on(self, i) for i in given if self.model]
        for job in self.jobs("waiting", "held") if self.model else ():
            now = carry_on(self, job.id)
            if len(now.messages) > len(job.messages) or now.status != job.status:
                moved.append(now)
        return moved

    def take_back(self, case: str) -> None:
        """Ask for a case that is on offer. It is ours again once the other agent says it never took it."""
        handover.take_back(self, case)

    def look_again(self) -> list[Outcome]:
        """Check requests nobody could be sure of. Returns the ones now settled. Call it as often as you like."""
        outcomes = []
        for row in self._memory.rows("SELECT id, action FROM calls WHERE agent=? AND status='unsure' ORDER BY rowid",
                                     self.name):
            if row["action"] in self._actions:
                out = self._find(row["id"])
                if out:
                    outcomes.append(out)
        return outcomes

    def _find(self, call_id: str) -> Outcome | None:
        """Look without acting. None if we still can't tell."""
        row, action, call = self._load(call_id)
        found, never = self._look(action, call)
        if (found is None and never is None) or (found is not None and row["happened"] == pack(found)):
            return None                             # nothing new to go on
        out = self._conclude(row, action, call, found, never, "", unpack(row["result"]), ran=False)
        return None if out.status == "unsure" else out

    def resume(self) -> list[Outcome]:
        """After a crash: finish what was under way. Call it once, before new work."""
        handover.read_post(self)
        outcomes = []
        for row in self._memory.rows("SELECT * FROM calls WHERE agent=? AND status IN ('started','unsure') "
                                     "ORDER BY rowid", self.name):
            action = self._actions.get(row["action"])
            found = self._find(row["id"]) if action else None
            if found:
                outcomes.append(found)
                continue
            held = any(h["key"] in self._keys(unpack(row["caller"])) for h in self.holds())
            for_a_person = action and action.happened == ASK and row["status"] == "unsure"
            if action and action.safe_to_retry and not for_a_person and (not held or action.hands_over_to):
                outcomes.append(self._do(row["id"]))
                continue
            reason = "The agent stopped part-way. A person must check whether it happened"
            with self._change() as db:
                db.execute("UPDATE calls SET status='unsure', reason=? WHERE id=? AND status='started'",
                           (reason, row["id"]))
            outcomes.append(Outcome("unsure", reason, row["id"]))
        if self.model:
            for job in self.jobs("running"):
                carry_on(self, job.id)
        return outcomes
