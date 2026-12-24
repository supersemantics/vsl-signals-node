"""Handing a case from one agent to another.

A handover is an action like any other: the business's rules decide whether it
may happen, and it has not settled until the other agent accepts. One agent
owns a case at all times:

    the sender stops, and offers the case
    the receiver answers "accepted" or "declined", and never changes its answer
    asked for the case back, a receiver that hasn't accepted promises it never will

What goes with the case: who first asked, every agent it has passed through,
what was done, and what that person has already used up or been refused.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from .actions import Action, Call, DidNotHappen
from .memory import COUNTS, UNSETTLED, _key_text, pack, tally, unpack

if TYPE_CHECKING:
    from .node import Node

ELSEWHERE = "elsewhere:"            # marks calls made by an agent that has its own memory
CARRIED = ("id", "action", "status", "at", "request", "fact", "caller", "really", "case")


def hand_over_to(agent: str, *, about: str = "", args: Mapping[str, str] | None = None,
                 facts: Callable | None = None, fact_names: tuple[str, ...] = ()) -> Action:
    """An action that gives the case to another agent. The model may add a note.

    Like any risky action it needs a rule. `args` and `facts` are there for
    your rules to check, as in any other action.
    """
    return Action("hand_over_to_" + re.sub(r"\W+", "_", agent), run=lambda call: None,
                  about=about or f"Give this case to {agent}, and stop working on it",
                  args={**(args or {}), "note": "text"}, facts=facts, fact_names=fact_names,
                  safe_to_retry=True, hands_over_to=agent)


def connect(node: Node, action: Action) -> Action:
    """Give a handover its two halves: send the offer, and look for the answer."""
    if not action.hands_over_to:
        return action
    if node._post is None:
        raise ValueError(f"{action.name} needs post=, so letters can reach {action.hands_over_to}")
    if action.hands_over_to == node.name:
        raise ValueError(f"{action.name}: an agent cannot hand a case to itself")

    def run(call: Call) -> str:
        _send(node, _offer_id(node, call.id))
        return f"Offered to {action.hands_over_to}"

    def happened(call: Call) -> dict[str, Any] | None:
        row = node._memory.rows("SELECT * FROM handovers WHERE id=? AND side='out'", _offer_id(node, call.id))[0]
        if row["answer"] == "declined":
            raise DidNotHappen(row["why"])
        return {"accepted_by": action.hands_over_to} if row["answer"] else None

    return replace(action, run=run, happened=happened)


def _offer_id(node: Node, call_id: str) -> str:
    return f"{node.instance.identity_key}/{call_id}"


# -- where a case is ----------------------------------------------------


def case_of(db_rows: Callable, node: Node, case: str):
    found = db_rows("SELECT * FROM cases WHERE id=? AND agent=?", (case, node.name))
    return found[0] if found else None


def why_not(node: Node, db, action: str, call_id: str, case: str) -> str | None:
    """Why this case can't be handed over now, if it can't."""
    others = db.execute(f"SELECT action FROM calls WHERE in_case=? AND agent=? AND id<>? AND status IN "
                        f"({','.join('?' * len(UNSETTLED))})", (case, node.name, call_id, *UNSETTLED)).fetchall()
    if others:
        return "Not yet. These have not settled: " + ", ".join(sorted({r["action"] for r in others}))
    left = node._still_to_do(case, db, action)
    return "Not yet. Still to do: " + ", ".join(left) if left else None


# -- the sender ---------------------------------------------------------


def offer(node: Node, db, call_id: str) -> None:
    """The moment the sender stops. The letter is kept, so it can be sent again unchanged."""
    call = db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
    case, caller, to = call["in_case"], unpack(call["caller"]), node._actions[call["action"]].hands_over_to
    known = case_of(lambda sql, a: db.execute(sql, a).fetchall(), node, case)
    run = db.execute("SELECT messages FROM runs WHERE in_case=? AND agent=?", (case, node.name)).fetchone()
    args = unpack(call["request"])
    origin = node._origin_for(db, case, caller)
    letter = {
        "kind": "offer", "offer": _offer_id(node, call_id), "from": node.name, "to": to, "case": case, "caller": caller,
        "asked_by": origin["asked_by"], "through": origin["through"], "agents": _agents(node, known),
        "goal": unpack(run["messages"])[0]["text"] if run else args["note"], "note": args["note"],
        "so_far": _so_far(node, db, case, known), "used": _used_by(node, db, case, caller)}
    if known is None:
        db.execute("INSERT INTO cases VALUES(?,?,'own',?,?,?,'[]')",
                   (case, node.name, origin["asked_by"], pack(origin["through"]), pack([node.name])))
    db.execute("UPDATE cases SET state='offered' WHERE id=? AND agent=?", (case, node.name))
    db.execute("INSERT INTO handovers VALUES(?,'out',?,?,?,NULL,NULL,?,0)",
               (letter["offer"], node.name, case, to, pack(letter)))


def _agents(node: Node, known) -> list[str]:
    return unpack(known["agents"]) if known else [node.name]


def _so_far(node: Node, db, case: str, known) -> list[dict[str, Any]]:
    """What was done, from the memory and not from what any model said."""
    earlier = unpack(known["so_far"]) if known else []
    mine = [{"id": r["id"], "by": node.name, "action": r["action"], "request": unpack(r["request"]), "status": r["status"],
             "result": unpack(r["result"])}
            for r in db.execute("SELECT * FROM calls WHERE in_case=? AND agent=? AND status NOT IN ('invalid','moved') "
                                "ORDER BY rowid", (case, node.name))
            if r["action"] in node._actions and not node._actions[r["action"]].hands_over_to]
    return earlier + [x for x in mine if x not in earlier]


def _used_by(node: Node, db, case: str, caller: dict[str, Any]) -> list[dict[str, Any]]:
    """Everything this person has used up or been refused, so a handover can't wipe it."""
    paths = {r.for_each for b in node.books for r in b.rules if r.for_each.startswith("caller.")}
    keys = [k for k in node._keys(caller) if k not in node._whole]
    ids = {r[0] for r in db.execute("SELECT id FROM calls WHERE in_case=? OR caller=?", (case, pack(caller)))}
    for path in paths:
        measures = [m["id"] for m in db.execute("SELECT id FROM measures WHERE for_each=?", (path,))]
        value = caller.get(path.split(".", 1)[1])
        for m in measures if value is not None else ():
            ids |= {r[0] for r in db.execute("SELECT call_id FROM usage WHERE measure=? AND key=?", (m, _key_text(value)))}
    for key in keys:
        ids |= {r[0] for r in db.execute("SELECT call_id FROM marks WHERE key=? AND kind='refused'", (key,))}
    identities = {r["name"]: r["identity"] for r in db.execute("SELECT * FROM agents")}
    forgiven = {r["key"]: r["upto"] for r in db.execute("SELECT * FROM releases")}
    used = []
    for i in sorted(ids):
        r = db.execute("SELECT rowid, * FROM calls WHERE id=?", (i,)).fetchone()
        against = [m["key"] for m in db.execute("SELECT key FROM marks WHERE call_id=? AND kind='refused'", (i,))]
        if r["status"] not in COUNTS and not (r["status"] == "refused" and any(
                r["rowid"] > forgiven.get(k, 0) for k in against if k in keys)):
            continue
        name = i if r["agent"].startswith(ELSEWHERE) else f"{identities[r['agent']]}/{i}"
        if db.execute("SELECT 1 FROM handovers WHERE id=?", (name,)).fetchone():
            continue                                # the handovers themselves use nothing up
        used.append({"id": name, "action": r["action"], "status": r["status"], "at": r["at"],
                     "request": unpack(r["request"]), "fact": unpack(r["fact"]), "caller": unpack(r["caller"]),
                     "really": unpack(r["really"]), "case": r["in_case"]})
    return used


def _send(node: Node, offer_id: str) -> None:
    row = node._memory.rows("SELECT * FROM handovers WHERE id=? AND side='out'", offer_id)[0]
    if row["answer"] is None:
        _post(node, "send", row["other"], unpack(row["letter"]))
        if row["asked_back"]:
            _post(node, "send", row["other"], _short("take back", node, row))


def _post(node: Node, do: str, *what: Any) -> Any:
    """Use the post office. If it is down, other work goes on and the letter is sent again later."""
    try:
        done = getattr(node._post, do)(*what)
        node.post_trouble = None
        return True if done is None else done
    except Exception as error:
        node.post_trouble = f"{type(error).__name__}: {error}"
        return None


def _short(kind: str, node: Node, row, why: str = "") -> dict[str, Any]:
    return {"kind": kind, "offer": row["id"], "from": node.name, "to": row["other"], "why": why}


def take_back(node: Node, case: str) -> None:
    with node._change() as db:
        row = db.execute("SELECT * FROM handovers WHERE side='out' AND agent=? AND in_case=? AND answer IS NULL",
                         (node.name, case)).fetchone()
        if not row:
            raise ValueError("That case is not on offer")
        db.execute("UPDATE handovers SET asked_back=1 WHERE id=? AND side='out'", (row["id"],))
    _send(node, row["id"])


# -- letters ------------------------------------------------------------


def _sound(node: Node, letter: dict[str, Any]) -> bool:
    text = all(isinstance(letter.get(k), str) and letter[k] for k in ("kind", "offer", "from"))
    if not text or letter.get("to") != node.name:
        return False
    if letter["kind"] != "offer":
        return letter["kind"] in ("take back", "accepted", "declined")
    return (all(isinstance(letter.get(k), str) for k in ("case", "asked_by", "goal", "note"))
            and isinstance(letter.get("caller"), dict)
            and all(isinstance(letter.get(k), list) for k in ("through", "agents", "so_far", "used"))
            and all(isinstance(c, dict) and set(c) == set(CARRIED) and c["status"] in (*COUNTS, "refused")
                    for c in letter["used"]))


def read_post(node: Node) -> list[str]:
    """Deal with every letter waiting. Returns the runs that have just been given to us."""
    if node._post is None:
        return []
    for row in node._memory.rows("SELECT id FROM handovers WHERE side='out' AND agent=? AND answer IS NULL", node.name):
        _send(node, row["id"])                      # again, in case it was lost
    given = []
    order = {"accepted": 0, "declined": 0, "take back": 1, "offer": 2}
    for letter in sorted(_post(node, "letters", node.name) or [], key=lambda x: order.get(str(x.get("kind")), 3)):
        if _sound(node, letter) and letter["kind"] in ("accepted", "declined"):
            _heard(node, letter)
        elif all(isinstance(letter.get(k), str) for k in ("offer", "from")) and letter.get("kind") in ("offer", "take back"):
            try:
                if not _sound(node, letter):
                    raise ValueError("The letter is not complete")
                row, run = _asked(node, letter)
            except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError):
                with node._change() as db:
                    row, run = _answer(node, db, letter, "declined", f"{node.name} could not read the offer"), None
            if row is None:
                continue                            # can't answer yet. The letter stays
            given += [run] if run else []
            if not _post(node, "send", row["other"], _short(row["answer"], node, row, row["why"])):
                continue                            # it stays, so the answer is given next time
        _post(node, "remove", node.name, letter)    # last, so a crash only means reading it again
    return given


def _heard(node: Node, letter: dict[str, Any]) -> None:
    """The sender learns the answer. The first one counts, and only from whoever was asked."""
    with node._change() as db:
        row = db.execute("SELECT * FROM handovers WHERE id=? AND side='out' AND agent=? AND other=? AND answer IS NULL",
                         (letter["offer"], node.name, letter["from"])).fetchone()
        if row:
            db.execute("UPDATE handovers SET answer=?, why=? WHERE id=? AND side='out'",
                       (letter["kind"], str(letter.get("why") or "It was declined"), row["id"]))
            db.execute("UPDATE cases SET state=? WHERE id=? AND agent=?",
                       ("gone" if letter["kind"] == "accepted" else "own", row["in_case"], node.name))


def _answer(node: Node, db, letter: dict[str, Any], answer: str, why: str = ""):
    """Give an answer once. After that, the same one is always repeated."""
    db.execute("INSERT OR IGNORE INTO handovers VALUES(?,'in',?,?,?,?,?,NULL,0)",
               (letter["offer"], node.name, letter.get("case") if isinstance(letter.get("case"), str) else "",
                letter["from"], answer, why))
    return db.execute("SELECT * FROM handovers WHERE id=? AND side='in'", (letter["offer"],)).fetchone()


def _asked(node: Node, letter: dict[str, Any]):
    """The receiver decides. Returns its answer, and the run to work on if it has just accepted."""
    with node._change() as db:
        row = db.execute("SELECT * FROM handovers WHERE id=? AND side='in'", (letter["offer"],)).fetchone()
        if row:
            return row, None
        if letter["kind"] == "take back":
            return _answer(node, db, letter, "declined", "It was taken back"), None
        case, caller = letter["case"], letter["caller"]
        known = case_of(lambda sql, a: db.execute(sql, a).fetchall(), node, case)
        try:
            keys = node._keys(caller)
        except ValueError as error:
            return _answer(node, db, letter, "declined", str(error)), None
        if known and known["state"] == "offered":
            return None, None                       # our own offer must be answered first
        if db.execute(f"SELECT 1 FROM holds WHERE key IN ({','.join('?' * len(keys))})", keys).fetchone():
            return None, None                       # on hold. The sender can still take it back
        ours = db.execute("SELECT 1 FROM calls WHERE in_case=? AND agent=? UNION SELECT 1 FROM runs WHERE in_case=? AND agent=?",
                          (case, node.name, case, node.name)).fetchone()
        if (known and (known["state"] != "gone" or known["asked_by"] != letter["asked_by"])) or (ours and not known):
            return _answer(node, db, letter, "declined", f"{node.name} already has a different case called {case}"), None
        origin = {"case": case, "asked_by": letter["asked_by"], "through": letter["through"] + [str(node.instance.identity_key)]}
        if not node._may_send.lets_through(node._letter_request(letter, origin)):
            return _answer(node, db, letter, "declined", f"{node.name} does not take cases from {letter['from']}"), None
        row = _answer(node, db, letter, "accepted")
        db.execute("INSERT OR REPLACE INTO cases VALUES(?,?,'own',?,?,?,?)",
                   (case, node.name, letter["asked_by"], pack(origin["through"]), pack(letter["agents"] + [node.name]),
                    pack(letter["so_far"])))
        node._evidence.received(letter["offer"], origin)
        _carry_in(node, db, letter["used"])
        node._hold_if_needed(db, caller)
        return row, _give_to_model(node, db, letter)


def _carry_in(node: Node, db, used: list[dict[str, Any]]) -> None:
    ours = {r["identity"] for r in db.execute("SELECT identity FROM agents")}
    for c in used:
        identity = c["id"].split("/", 1)[0]
        if identity in ours:
            continue                                # already in this memory: ours, or an agent's that shares it
        now = db.execute("SELECT status FROM calls WHERE id=?", (c["id"],)).fetchone()
        if now and now["status"] not in UNSETTLED:
            continue
        db.execute("INSERT INTO calls(id, agent, action, status, reason, at, request, fact, caller, in_case, really) "
                   "VALUES(?,?,?,?,'',?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status, really=excluded.really",
                   (c["id"], ELSEWHERE + identity, c["action"], c["status"], c["at"],
                    pack(c["request"]), pack(c["fact"]), pack(c["caller"]), c["case"], pack(c["really"])))
        tally(db, c["id"])
        if c["status"] == "refused":
            node._mark_refused(db, c["id"], c["caller"], ours=False)


def _give_to_model(node: Node, db, letter: dict[str, Any]) -> str:
    news = {"handed_over_by": letter["from"], "note": letter["note"], "so_far": letter["so_far"]}
    run = db.execute("SELECT * FROM runs WHERE in_case=? AND agent=?", (letter["case"], node.name)).fetchone()
    if run:                                         # it has been here before
        messages = unpack(run["messages"]) + [{"from": "update", "text": "This case has come back to you.", **news}]
        db.execute("UPDATE runs SET status='running', turn=turn+1, messages=? WHERE id=?", (pack(messages), run["id"]))
        return run["id"]
    # Our own name is in the ID, so our requests never share an ID with the sender's.
    run_id = f"{letter['case']}@{node.name}"
    db.execute("INSERT INTO runs VALUES(?,?,?,?,?,0,?,?)", (
        run_id, node.name, pack(letter["caller"]), "running",
        pack([{"from": "goal", "text": letter["goal"], **news}]), node._clock(), letter["case"]))
    return run_id
