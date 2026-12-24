"""What an agent can do."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any


class DidNotHappen(Exception):
    """Raised by `run` or `happened` when it is certain nothing happened, or ever will.

    Any other error means the outcome is unknown, so its share of every
    limit stays used until it is settled.
    """


@dataclass(frozen=True)
class Call:
    """What an action's code receives. `id` stays the same on every retry."""

    id: str
    args: Mapping[str, Any]
    facts: Mapping[str, Any]
    caller: Mapping[str, Any]


@dataclass(frozen=True)
class Action:
    """One thing the agent can do.

    run            does it. Receives a Call.
    args           what the model may fill in: {"amount": "number"}.
                   Kinds: "number", "whole number", "text", "yes/no".
    facts          looks up the truth for a request: facts(args, caller) -> dict.
                   Raise any error if something cannot be found.
    fact_names     every name `facts` returns.
    risky          True unless it changes nothing. A risky action needs a rule.
    safe_to_retry  True only if repeating the same Call.id cannot do it twice.
    happened       how to find out what really happened, after running:
                     a function: happened(call) -> dict from the other system,
                       or None if it shows nothing yet
                     "ask a person": a person must say
                     None: there is nothing to check it against
    happened_names every name `happened` returns. The rules say what is right:
                   require = "happened.amount == request.amount"
    """

    name: str
    run: Callable[[Call], Any]
    args: Mapping[str, str] = field(default_factory=dict)
    about: str = ""
    facts: Callable[[Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]] | None = None
    fact_names: tuple[str, ...] = ()
    risky: bool = True
    safe_to_retry: bool = False
    happened: Callable[[Call], Mapping[str, Any] | None] | str | None = None
    happened_names: tuple[str, ...] = ()
    hands_over_to: str | None = None        # set by hand_over_to()
