"""Writes what happened to a VSL-Core ledger. See docs/record-format.md.

Customers' names, amounts and wording are kept out of it: an entry cannot be
removed later. A keyed fingerprint links each entry to the details held in
memory.db.
"""
from __future__ import annotations

import hashlib
import hmac
from typing import Any

from vsl_core import Instance, LedgerEntryType, VerbaLedger, VerificationResult

from .ledger import Together

FORMAT, SIGNING = 1, "none"


class Evidence:
    def __init__(self, ledger: VerbaLedger):
        self.ledger = ledger
        self._together = Together(ledger.store)
        self._write = VerbaLedger(self._together)
        self.batch = self._together.batch      # every entry is written inside one
        self.secret = b""
        self.who: dict[str, Any] = {}

    def i_am(self, instance: Instance) -> None:
        self.who = {"identity_key": str(instance.identity_key), "instance_id": instance.instance_id}

    def fingerprint(self, text: str) -> str:
        return hmac.new(self.secret, text.encode(), hashlib.sha256).hexdigest()

    # -- the agent ------------------------------------------------------

    def started(self, agent: str, rules: str, inside: list[str]) -> None:
        self._write.write_monitor(**self.who, drift_detected=False, extra_payload={
            "started": {"agent": agent, "rules_sha256": rules, "format": FORMAT, "signing": SIGNING,
            **({"inside": inside} if inside else {})}})

    def knows(self, agent: str) -> bool:
        """Has an agent of this name ever written here?"""
        return any(isinstance(e.payload.get("started"), dict) and e.payload["started"].get("agent") == agent
                   for e in self.ledger.store.all_entries())

    def rules_loaded(self, business: str, fingerprint: str, level: str = "") -> None:
        self._write.write(LedgerEntryType.SPECIFICATION_UPDATE, **self.who,
                          payload={"business": business, "rules_sha256": fingerprint,
                                   **({"level": level} if level else {})})

    # -- one request ----------------------------------------------------

    def _answer(self, entry, call: str, origin: dict, rule: str) -> None:
        """VSL-Core expects every drift record to be answered, and the answer checked."""
        stop = self._write.write(LedgerEntryType.PRE_NODE, **self.who, decision_id=call, caused_by=entry.entry_id,
                                 payload={"stopped_by": rule, "origin": origin})
        self._write.write_verification(**self.who, decision_id=call, caused_by=stop.entry_id,
                                       result=VerificationResult.SUFFICIENT, extra_payload={"origin": origin})

    def checked(self, call: str, origin: dict, rule: str, passed: bool, details: str, **extra) -> None:
        entry = self._write.write_gate_decision(
            **self.who, primitive_name=rule, allowed=passed, decision_id=call,
            extra_payload={"request": self.fingerprint(details), "origin": origin, **extra})
        if not passed:
            self._answer(entry, call, origin, rule)

    def acted(self, call: str, origin: dict, action: str, how: str) -> None:
        self._write.write_action(**self.who, action_name=action, decision_id=call,
                                 extra_payload={"how": how, "origin": origin})

    def became(self, call: str, origin: dict, what: str, checked_by: str | None) -> None:
        entry = self._write.write_monitor(
            **self.who, drift_detected=what == "drift", decision_id=call,
            extra_payload={"became": what, "checked_by": checked_by, "origin": origin})
        if what == "drift":
            self._answer(entry, call, origin, "the result")

    def received(self, offer: str, origin: dict) -> None:
        self._write.write_monitor(**self.who, drift_detected=False, decision_id=offer,
                                  extra_payload={"case_received_from": origin["through"][-2], "origin": origin})

    # -- holds and people -----------------------------------------------

    def held(self, key: str, by: str) -> str:
        return self._write.write(LedgerEntryType.TERMINAL, **self.who,
                                 payload={"held": self.fingerprint(key), "placed_by": by}).entry_id

    def person(self, name: str, did: str, *, call: str | None = None, origin: dict | None = None,
               caused_by: str | None = None) -> None:
        # caused_by is always set, or an approval could be read as releasing a hold.
        self._write.write(LedgerEntryType.HUMAN_AUTHORISED_TRANSITION, **self.who, decision_id=call,
                          caused_by=caused_by or f"call:{call}",
                          payload={"person": name, "did": did, **({"origin": origin} if origin else {})})
