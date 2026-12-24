# Signals Node

> **This repo has moved.** Node, Field and Cluster are now one package: **[vsl-signals](https://github.com/supersemantics/vsl-signals)**. This one gets no more updates. The [changelog](https://github.com/supersemantics/vsl-signals/blob/main/CHANGELOG.md) shows how to switch.

> **Coding agents (Claude Code, Codex and others): read [AGENTS.md](AGENTS.md) before you build anything.** It says how, and what never to do.

Runs one AI agent inside rules its business wrote.

**The model asks. The rules decide.** A model can be tricked by a clever message, so Signals never relies on the model to behave. It can only ask for an action. The limits, the facts and the holds are kept where it cannot reach them.

Version 0.6.1 is an early release for trying out, not for production. It needs Python 3.11 or newer.

## What it looks like

The business writes the rules in a plain file:

```toml
[[rule]]
id = "REF-02"
action = "refund"
say = "Refunds on an order never add up to more than was paid"
why = "You cannot give back more than you received."
add_up = "request.amount"
for_each = "fact.order_id"
never_more_than = "fact.paid"

[[rule]]
id = "REF-05"
action = "refund"
say = "No refunds after 30 days"
require = "fact.days_since_purchase <= 30"

[[rule]]
id = "REF-06"
action = "refund"
say = "The amount paid is the amount that was allowed"
why = "\"Paid\" is a reply, not proof."
require = "happened.amount == request.amount"

[hold]
after_refusals = 5
within = "1 day"
applies_to = "caller.id"

[people]
approve = ["Support lead"]
release = ["Support lead"]
```

The developer connects the actions:

```python
from vsl_signals_node import Action, Node

node = Node("refund-agent", rules="shop_rules.toml", state="state", who_is=my_sign_in, model=my_model,
            actions=[Action("refund", run=pay, args={"order_id": "text", "amount": "number"},
                            facts=look_up_order, fact_names=("order_id", "customer", "paid", "days_since_purchase"),
                            happened=look_up_payment, happened_names=("amount",), safe_to_retry=True)])

node.resume()                                    # finish anything a crash interrupted
node.run("I'd like my money back for order A1", caller={"id": "ana"})
```

## Try it

```
git clone https://github.com/supersemantics/vsl-signals-node
cd vsl-signals-node
pip install -e .
python examples/refund/refund_agent.py
```

It runs an online shop and a bank on the same code with different rules. No AI account is needed: the model is a fixed script, including one that has been completely fooled. One scenario has a bank that pays 10 times too much and still answers "paid".

## Building your own

1. The business fills in [`RULES_FORM.md`](RULES_FORM.md), in its own words.
2. A developer, or a coding agent such as Claude Code or Codex, copies [`examples/start_here`](examples/start_here) and connects your systems. [`AGENTS.md`](AGENTS.md) tells a coding agent how, and what it must never do.
3. `signals-check rules.toml agent.py` says what is wrong or missing before anything runs, tries the business's own examples, and reads each rule back in words. The business should read that part.

A question the business hasn't answered goes in `not_answered` in the rules file. The agent won't start until the list is empty.

We tried this with fresh Claude Code sessions (Sonnet 5.6 and Haiku 5.5) and a made-up tool-hire business. All four first builds put the question the business had left blank in `not_answered` instead of guessing. Three passed every one of our 16 hidden tests. In the other, a request for 2.5 days stopped the agent for everyone, which is why `"whole number"` exists. It was one small business and pretend systems, so test your own agent, and have a person read the rules.

## Writing rules

A rule uses four kinds of value:

| | Where it comes from | Trusted? |
|---|---|---|
| `request.x` | What the model asked for | Never |
| `fact.x` | Looked up by your code | Yes |
| `caller.x` | Your sign-in | Yes |
| `happened.x` | Looked up by your code after the action | Yes |

There are two kinds of rule:

- **A condition:** `require = "request.height <= 120"`. Use `==`, `!=`, `<`, `>`, `<=`, `>=` or `in`.
- **A limit:** `add_up` what, `for_each` whom, `within` how long, `never_more_than` how much. Use `add_up = "times"` to count uses.

Add `otherwise = "ask a person"` to send a request to someone instead of refusing it. Nothing here is specific to refunds: the tests also cover a drone and a firewall.

A rule that uses `happened` is checked after the action, and says what a right result is.

Signals checks the file before the agent starts and lists every problem in plain words. It will not start if a risky action has no rule, a hold could never be lifted, or a rule checks the request against itself.

`prevents = ["DC-E1"]` links a rule to a drift class in the [VSL-Core](https://github.com/supersemantics/VSL-Core) catalog. If the catalog says refusing makes that kind of drift worse, the rule is not accepted.

## In VSL terms

A rule checked before the action is a **Pre-Node**, or an **Invariant** if nobody can bypass it. `otherwise` is its **Fallback**. A hold is a **Terminal State**, `[people]` is the **Governance Authority**, and what they decide is a **Human-Authorised Transition**. A request ends in an **Allowed State**, or as **drift**.

[VOCABULARY.md](VOCABULARY.md) explains every term for Node, Field and Cluster, and says where Signals doesn't fully match VSL yet.

## Checking what really happened

"Paid" is only a reply. After an action, Signals calls your `happened` function to see what the other system shows, and settles the request:

| Status | Meaning |
|---|---|
| `done` | It happened as allowed. `checked_by` says who confirmed it, or is empty if this action has nothing to check it against |
| `drift` | Something else happened. The agent is held until a named person puts it right |
| `unsure` | Nobody can tell yet. It still counts towards every limit |
| `failed` | It certainly did not happen |

- `node.look_again()` checks the unsure ones again. A payment can land late, so "not shown yet" never counts as "didn't happen".
- `node.settle(call_id, proof, happened=...)` is how a person decides.
- Set `happened="ask a person"` for work only a person can judge.
- If more was paid than allowed, the limits count what was really paid, until the other system shows it came back. This needs a rule that compares the two, like REF-06 above.
- A wrong result holds the whole agent. To hold one customer instead, add `wrong_result_holds = "caller.id"` under `[hold]`.

## Choosing a ledger

Signals follows VSL-Core's flow: each rule is a VSL-Core `Invariant` with its own gate, and each decision goes into a VSL-Core ledger. Where that ledger lives is up to you:

```python
Node(...)                                                       # a JSON file in the state folder
Node(..., ledger=FileLedger("records.jsonl"))                   # a JSON file of your own
Node(..., ledger=ImmuDBLedgerStore("local.jsonl", config))      # immudb
Node(..., ledger=DatabaseLedger("records.db"))                  # your own database
```

For your own database, copy [`examples/ledgers/database_ledger.py`](examples/ledgers/database_ledger.py) and change the SQL. `check_ledger` then tests it, including several agents writing at once. If the ledger can't be written to, nothing happens: the action never runs. [`docs/record-format.md`](docs/record-format.md) lists what is written.

Give your own ledger an `append_many(entries)` as well if you can: each decision is then saved in one go. With immudb, Signals checks the newest entry on each write. `store.sync()` compares every entry, so run it now and then.

## Jobs that wait

`node.run(goal, caller=...)` gives the job to the model. The model saying "done" is only a claim. A job is `finished` when everything it asked for has settled:

| Status | Meaning |
|---|---|
| `finished` | Everything has settled |
| `waiting` | Something waits for a person, or nobody can tell yet what happened. `waiting_for` lists the requests |
| `held` | On hold until a named person releases it |
| `out of steps` | The model used every step it was allowed |

```python
node.approve(call_id, proof)
node.carry_on()                 # moves on every job that no longer has to wait
```

Call `carry_on()` after a person decides, and now and then on a timer. Waiting jobs survive restarts, and the model is told what was decided before it answers. After a restart or a crash, call `node.resume()` first.

The business can also say what every job must get done:

```toml
[job]
must_do = ["write_note"]
```

## Handing a case to another agent

Agents can be built separately, each with its own rules, memory and ledger. A handover is an action like any other: your rules decide whether it may happen, and it settles when the other agent accepts.

```python
desk = Node("desk", ..., post=FolderPost("post"), actions=[..., hand_over_to("payments")])
payments = Node("payments", ..., post=FolderPost("post"))
```

```toml
# payments_rules.toml
[handover]
accept_from = ["desk"]
```

- **One agent has the case at all times.** The sender stops as soon as it offers. Asked to work on that case after that, it answers `moved`.
- **Nothing moves half-done.** Everything the sender did must have settled first, and its `must_do` list must be complete.
- **What goes along:** who first asked, every agent the case passed through, what was done, and what that person has already used up or been refused. Passing a case on does not reset a limit.
- **Taking it back:** `node.take_back(case)`. It is yours again once the other agent says it never took it, and never sooner.
- Both sides call `carry_on()` now and then. Letters may be lost, late or repeated. `node.post_trouble` says if they aren't moving.

`FolderPost` keeps letters in a shared folder. For your own queue, write the three methods described in [`post.py`](src/vsl_signals_node/post.py). See it work with three agents: `python examples/three_agents/three_agents.py`

## Connecting a real model

[`examples/models.py`](examples/models.py) connects any service with an OpenAI-style chat endpoint, or Claude Code. To compare a real model with and without Signals on six tricky requests:

```
python examples/live_model/compare.py claude-code:claude-haiku-5-5
python examples/live_model/separate_chats.py claude-code:claude-haiku-5-5
```

## What it does, whatever the rules say

- **Checks before acting.** Every rule for an action must pass first.
- **Sets the amount aside before acting,** so two agents cannot both spend the last of a limit.
- **Remembers through crashes.** Limits and holds survive restarts, new sessions and new copies of the agent that share its `state` folder.
- **Holds until a named person releases it.** Time, a restart or the agent cannot.
- **Asks a person when a fact is missing.** They cannot wave it through while it is still missing.
- **Checks the result,** not just the reply, if you tell it how.
- **Records each decision** in your ledger, without customers' names, amounts or wording. `node.trace(call_id)` follows a request back to whoever asked.

## What you must provide

- **Sign-in.** `caller` and `who_is` must come from your own sign-in, never from the model.
- **True facts.** Signals checks rules against what your `facts` and `happened` functions return. Return the ID from your system, not the one the model typed.
- **A provider that pays each request ID once,** if you set `safe_to_retry=True`. Otherwise a crash part-way goes to a person to check.
- **A locked `state` folder and ledger.** Anyone who can edit `memory.db` can change the limits already used. Someone who can rewrite both it and the ledger can hide what they did, because entries are not signed yet. `memory.db` holds customer details.
- **A locked post folder or queue.** Letters are not signed yet, so whoever can write there can speak for any agent. They hold customer details. Use it between agents you run yourself, not between companies.

## What it does not do

- It does not stop a model being fooled, or saying something untrue to a customer.
- A fooled model can still make a wrong request that is within every rule. The rules cap the damage.
- It has been tried with one live model, Claude Haiku 5.5, in small tests with pretend payments:
  - In single chats the model kept to the rules in its prompt, so no money went wrong with or without Signals (12 jobs each way).
  - With one customer in three separate chats, the $500 daily limit was passed without Signals ($730 paid, both tries). With Signals $450 was paid and the rest waited for a person. No single chat could see the day's total. A total kept in your own code would catch this too.
- If the other agent never answers again, a case on offer stays on offer. Bring that agent back, or start a new case.
- A handover carries what this customer has used up, not everyone's totals. For a limit across all customers and agents, give the agents the same `state` folder.
- On its own it works on one machine. For limits shared across machines, use Signals Cluster.
- Each checked request took about 45 ms on our test PC with the JSON file, and about 320 ms with an immudb server on the same PC, plus your own systems.

## Where it fits

Signals has three layers, each wrapping the one before: **Node** (one agent, this repo), **Field** (agents that share a department's rules) and **Cluster** (many agents at once). Field is in [vsl-signals-field](https://github.com/supersemantics/vsl-signals-field), and Cluster in [vsl-signals-cluster](https://github.com/supersemantics/vsl-signals-cluster).

Everything here works on its own. X-VERBA is a separate assurance layer that can use its records as evidence.

## Tests

```
pip install -e .[dev]
pytest -n 8
```

Apache 2.0 licence. See [LICENSE](LICENSE).
