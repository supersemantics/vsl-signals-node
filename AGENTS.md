# Building an agent with Signals Node

For a coding agent (Claude Code, Codex and others) asked to build an agent with this library.

The business decides the rules. You connect the actions. The model only asks.

## Never

- **Never make up a rule, a limit, a name or an exception.** If the business hasn't said, put the question in `not_answered` in the rules file and leave it there. The agent won't start until someone answers. That is right: say so, and don't work round it.
- **Never loosen a rule, remove an `[[example]]` or change what it expects** to make a check pass. If a rule and an example disagree, or a new answer makes an old example impossible, put it in `not_answered` and ask.
- **Never put a rule only in the model's prompt or in Python.** Rules go in the rules file.
- **Never take a fact from the model.** Facts come from the business's systems. The customer comes from sign-in.
- **Never give the model** `approve`, `decline`, `settle`, `release` or `who_is`, or any way to reach the systems except through an action.
- **Never edit or delete the `state` folder** to get past a hold or an error.

## Steps

1. **Read the business's answers.** They should be in a filled-in copy of [RULES_FORM.md](RULES_FORM.md). If there is none, give them the form. Don't fill it in for them.
2. **Read the code of the systems you'll connect.** Look for what the replies leave out: does "ok" mean it happened, and is the same request ID done only once? If a system can't do what the business allows, that's a question for `not_answered`.
3. **Copy [`examples/start_here`](examples/start_here)** and change it. Keep the names `ACTIONS`, `who_is` and `build(state, model=None)`.
4. **Write `rules.toml`** from the form. Copy the business's words into `say`. Turn each of their examples into an `[[example]]`. Everything they left blank, or that can be read two ways, goes in `not_answered`.
5. **Check it:** `signals-check rules.toml agent.py`. Fix every problem except unanswered questions, which only the business can. It runs none of the actions.
6. **Test the actions** against a pretend copy of the systems, never the real ones. Cover: an allowed request, a refused one, one for a person, somebody else's record, and a system that answers "ok" but did something else.
7. **Tell the business:** what `signals-check` printed under "What the rules say" and "For a person to confirm", what is not answered, and what you did not test.

## Rules file

| They say | You write |
|---|---|
| "Only their own booking" | `require = "fact.customer == caller.id"` |
| "At most 20%" | `require = "request.percent <= 20"`, and another rule for the lowest: `require = "request.percent > 0"` |
| "At most $500 a day each" | `add_up = "request.amount"`, `for_each = "caller.id"`, `within = "1 day"`, `never_more_than = 500` |
| "Twice a week in all" | `add_up = "times"`, `for_each = "everyone"`, `within = "7 days"`, `never_more_than = 2` |
| "More than that needs the manager" | `otherwise = "ask a person"` on that rule, and the manager under `[people] approve` |
| "It must be what we agreed" | `require = "happened.amount == request.amount"` |
| "Always write a note" | `[job]` with `must_do = ["write_note"]` |

- Values come from `request.` (the model, never trusted), `fact.` (your `facts` function), `caller.` (sign-in) and `happened.` (looked up afterwards).
- One `require` holds one comparison: `==`, `!=`, `<`, `>`, `<=`, `>=` or `in`. For "and", write two rules. For anything harder, work it out in `facts` and compare the result.
- All rules for an action must pass. One that refuses beats one that asks a person.
- A limit counts only what this agent did (and agents that share its `state` folder). If staff or other programs do the same thing, look the total up in `facts` too, and add a rule on it.
- A limit covers one action. Say so if the business wants one limit across several.
- `for_each` can't use `request.`, because the model could write the same thing two ways. Return the ID from the system as a fact.

An example, tried with the facts written in it instead of your systems:

```toml
[[example]]
say = "A second refund that passes $500"
action = "refund"
caller = {id = "ana"}
fact = {customer = "ana", paid = 450}
request = {amount = 450}
earlier = [{request = {amount = 100}}]      # allowed before it, the same day. Anything left out is the same as above
expect = "refused"                          # or "allowed", or "ask a person"
```

The VSL name for each part (Pre-Node, Invariant, Terminal State and so on) is in [VOCABULARY.md](VOCABULARY.md). Use those names in comments and documents for developers, and plain words with the business.

## Actions

- Kinds of `args`: `"text"`, `"yes/no"`, `"number"` and `"whole number"`. Use `"whole number"` for anything counted, such as days or items. Never round what was asked for: the result won't match, and the agent stops for everyone.
- `run(call)` does it. Use `call.id` as the request ID in the other system. Raise `DidNotHappen` only when it is certain nothing happened. Any other error means "nobody knows yet", and still counts towards limits.
- `safe_to_retry=True` only if the other system does the same `call.id` once, however often it's sent. If you aren't sure, leave it out.
- `facts(args, caller)` returns every name in `fact_names`. Raise an error if something can't be found: the request then goes to a person. Return a missing value as an error, never as `0` or `""`.
- `happened(call)` looks the result up in the other system, and returns `None` if nothing shows yet. Never return what `run` was asked to do. If it can't be looked up, use `happened="ask a person"`.
- `risky=False` only for something that changes nothing. If it shows personal details, it still needs a rule.

## Running it

`node.resume()` once at the start, `node.run(goal, caller=...)` for each job, and `node.carry_on()` after a person decides and on a timer. For a real model, copy [`examples/models.py`](examples/models.py). Everything else is in the [README](README.md).

Several agents that hand cases to each other: see "Handing a case to another agent" in the README.
