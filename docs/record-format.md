# What Signals writes to the ledger

Format 1. Every entry is an ordinary [VSL-Core](https://github.com/supersemantics/VSL-Core) ledger entry, written with VSL-Core's own calls, so anything that reads a VSL-Core ledger can read this one.

## On every entry

| Field | Meaning |
|---|---|
| `identity_key` | Which agent. Created once and kept for good, whatever model or framework it uses |
| `instance_id` | Which start of that agent. New each time it starts |
| `decision_id` | Which request |
| `caused_by` | The entry this one answers |

Entries about a request also carry `origin`:

| Field | Meaning |
|---|---|
| `origin.case` | The job the request belongs to |
| `origin.asked_by` | A keyed fingerprint of who asked. `node.trace(call_id)` gives the person. It stays the same when the case moves to another agent, so their ledgers can be matched |
| `origin.through` | The identity of every agent the case has passed through, in order |

## The entries, in order

| When | VSL-Core call | What it adds |
|---|---|---|
| The agent starts | `write_monitor` | `started`: agent name, rules fingerprint, `format`, `signing`, and `inside`: what wraps it, if anything |
| The rules are new or changed | `write(SPECIFICATION_UPDATE)` | `business`, `rules_sha256`, and `level` for rules that wrap the agent. Those rules' names start with it: `field:shop/TEAM-01` |
| A rule is checked, before the action | `write_gate_decision` | `request`: a keyed fingerprint of the details |
| A rule says no | `write(PRE_NODE)`, then `write_verification` | `stopped_by` |
| The action ran | `write_action` | `how`: `ran`, or `found afterwards` |
| A rule is checked, after the action | `write_gate_decision` | `after_action: true` |
| We know what it became | `write_monitor` | `became` and `checked_by` |
| A case is accepted from another agent | `write_gate_decision`, then `write_monitor` | `case_received_from`: the sender's identity |
| A hold is placed | `write(TERMINAL)` | `held` (a keyed fingerprint), `placed_by` |
| A person decides | `write(HUMAN_AUTHORISED_TRANSITION)` | `person`, `did` |

`became` is one of:

| Value | Meaning |
|---|---|
| `allowed` | It happened, and every rule about the result holds |
| `drift` | Something else happened |
| `not known` | Nobody can tell yet |
| `did not happen` | It certainly did not |
| `not checked` | It ran, and this action has nothing to check it against |

## What is left out

Customers' names, amounts and wording are never written, because a ledger entry cannot be removed later. They stay in `memory.db`, and the fingerprints link the two. The names of staff who approve or release, and the reason they give for a release, **are** written.

## Signing

`signing` is `none` in this version. The chain of hashes shows an entry that was changed on its own. It does not stop someone who can rewrite the whole ledger and `memory.db` together. Later versions will name the signing method here.
