"""The loop between a model and its actions.

A model is any function: model(messages, tools) -> Ask or Say. It only ever
receives data and returns a request. It is given no way to reach the rules,
the memory or the actions themselves.

Each message is a dict with "from":
    goal     what the job is
    model    what the model asked for or said
    result   what became of a request
    update   something changed while the job waited, or is still to be done
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .memory import UNSETTLED, pack, unpack


@dataclass(frozen=True)
class Ask:
    action: str
    args: Mapping[str, Any]


@dataclass(frozen=True)
class Say:
    text: str


@dataclass(frozen=True)
class Run:
    """How a job stands.

    finished      the model is done, and everything it asked for has settled
    waiting       the model is done for now, but something has not settled
    handed over   another agent has it now
    held          on hold until a named person releases it
    out of steps  it used every step it was allowed
    running       another copy of the agent is working on it
    """

    id: str
    status: str
    answer: str | None                  # what the model last said. Final only if finished
    messages: list[dict[str, Any]]
    waiting_for: tuple[str, ...] = ()   # the call_id of each request that has not settled


def start_run(node, goal: str, caller: dict[str, Any], run_id: str) -> Run:
    if node.model is None:
        raise ValueError("This agent has no model")
    node._keys(caller)
    with node._change() as db:
        row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            db.execute("INSERT INTO runs VALUES(?,?,?,?,?,0,?,?)", (
                run_id, node.name, pack(caller), "running", pack([{"from": "goal", "text": goal}]), node._clock(), run_id))
        elif (row["agent"], row["caller"]) != (node.name, pack(caller)):
            raise ValueError(f"run_id {run_id} belongs to someone else")
    return carry_on(node, run_id)


def jobs(node, statuses: tuple[str, ...]) -> list[Run]:
    rows = node._memory.rows("SELECT * FROM runs WHERE agent=? ORDER BY rowid", node.name)
    return [_view(node, r) for r in rows if not statuses or r["status"] in statuses]


def _view(node, row) -> Run:
    messages = unpack(row["messages"])
    said = [m["text"] for m in messages if m["from"] == "model" and "text" in m]
    open_ = node._memory.rows(f"SELECT id FROM calls WHERE in_case=? AND agent=? AND status IN ({','.join('?' * len(UNSETTLED))}) "
                              "ORDER BY rowid", row["in_case"], node.name, *UNSETTLED)
    return Run(row["id"], row["status"], said[-1] if said else None, messages, tuple(r["id"] for r in open_))


def _told(run_id: str, messages: list[dict[str, Any]]) -> dict[str, str]:
    """The last status the model was given for each of its requests."""
    told = {}
    for i, m in enumerate(messages):
        if m["from"] == "result":
            told[f"{run_id}:{i}"] = m["status"]
        elif m.get("request"):
            told[m["request"]] = m["status"]
    return told


def _news(node, run_id: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What has settled since the model was last told."""
    news = []
    for call_id, status in _told(run_id, messages).items():
        row = node._memory.rows("SELECT * FROM calls WHERE id=?", call_id)[0]
        if row["status"] != status and row["status"] not in UNSETTLED:
            asked = messages[int(call_id.rsplit(":", 1)[1]) - 1]
            news.append({"from": "update", "request": call_id, "action": asked["action"], "args": asked["args"],
                         "status": row["status"], "reason": row["reason"], "result": unpack(row["result"])})
    return news


def _tool(node, action) -> dict[str, Any]:
    """What the model is told about an action, including when it's worth asking although a rule is in the way."""
    ask = [r.say for b in node.books for r in b.before(action.name) if r.otherwise == "ask a person"]
    return {"name": action.name, "about": action.about, "args": dict(action.args), **({"a_person_can_allow": ask} if ask else {})}


def carry_on(node, run_id: str) -> Run:
    """Take a job as far as it can go now."""
    row = node._memory.rows("SELECT * FROM runs WHERE id=?", run_id)[0]
    caller, messages, status, turn = unpack(row["caller"]), unpack(row["messages"]), row["status"], row["turn"]
    tools = [_tool(node, a) for a in node._actions.values()]

    def now() -> Run:
        return _view(node, node._memory.rows("SELECT * FROM runs WHERE id=?", run_id)[0])

    def save() -> bool:
        """False if another copy of the agent has taken this job further meanwhile."""
        nonlocal turn
        with node._change() as db:
            ours = db.execute("UPDATE runs SET status=?, messages=?, turn=turn+1 WHERE id=? AND turn=?",
                              (status, pack(messages), run_id, turn)).rowcount
        turn += 1
        return bool(ours)

    if status in ("waiting", "held") and node._where(row["in_case"]) == "gone":
        status = "handed over"
        save()
        return now()
    if status in ("waiting", "held"):
        on_hold = {h["key"] for h in node.holds()} & set(node._keys(caller))
        if on_hold or now().waiting_for:
            return now()
        news = _news(node, run_id, messages)
        if status == "held":
            news.append({"from": "update", "text": "The hold was released. You may ask again."})
        messages += news
        status = "running"
        if not save():
            return now()

    while status == "running":
        if messages[-1]["from"] != "model" or "text" in messages[-1]:
            if sum(m["from"] == "model" for m in messages) >= node.most_steps:
                status = "out of steps"
                save()
                break
            reply = node.model(unpack(pack(messages)), unpack(pack(tools)))   # copies, so it cannot edit ours
            if isinstance(reply, Say) and isinstance(reply.text, str):
                messages.append({"from": "model", "text": reply.text})
                # The model says it is done. That is a claim, so it is checked.
                news, left = _news(node, run_id, messages), node._still_to_do(row["in_case"])
                if now().waiting_for:
                    status = "waiting"
                elif news:
                    messages += news
                elif left:
                    messages.append({"from": "update", "text": "Not finished yet. Still to do: " + ", ".join(left)})
                else:
                    status = "finished"
                if not save():
                    break
                continue
            message = {"from": "model", "action": getattr(reply, "action", None), "args": getattr(reply, "args", None)}
            try:
                message = unpack(pack(message))
            except (TypeError, ValueError, RecursionError):
                message = {"from": "model", "action": None, "args": None}
            messages.append(message)
            if not save():                          # saved before acting, so a restart repeats this step exactly
                break
        asked = messages[-1]
        out = node.ask(asked["action"], asked["args"], caller=caller, call_id=f"{run_id}:{len(messages)}", case=row["in_case"])
        messages.append({"from": "result", "status": out.status, "reason": out.reason, "result": out.result})
        if out.status in ("held", "drift"):
            status = "held"
        where = node._where(row["in_case"])
        if where != "own":                          # we stop the moment the case is offered
            status = "waiting" if where == "offered" else "handed over"
        if not save():
            break
    return now()
