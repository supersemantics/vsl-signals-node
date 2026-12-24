"""How letters travel between agents. Replace it with your own queue if you like.

A post office is any object with three methods:

    send(to, letter)      deliver a letter (a dict of plain values) to an agent
    letters(name)         every letter waiting for this agent, in any order
    remove(name, letter)  this agent has dealt with it

Letters may arrive late, twice or out of order, or be lost: Signals sends them
again. What it must do is keep strangers out, because whoever can write here
can speak for any agent. Letters are not signed yet.
"""
from __future__ import annotations

import hashlib
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .memory import pack, unpack


def _name(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _patiently(do: Callable[[], Any]) -> Any:
    """Windows refuses to touch a file for the moment someone else has it open."""
    for wait in (0.01, 0.02, 0.05, 0.1, 0.2, 0.5):
        try:
            return do()
        except PermissionError:
            time.sleep(wait)
    return do()


class FolderPost:
    """Letters as files in a folder that every agent can reach."""

    def __init__(self, folder: Path | str):
        self.folder = Path(folder)

    def _file(self, to: str, letter: dict[str, Any]) -> Path:
        return self.folder / _name(to) / f"{_name(pack([letter.get('kind'), letter.get('offer')]))}.json"

    def send(self, to: str, letter: dict[str, Any]) -> None:
        file = self._file(to, letter)
        file.parent.mkdir(parents=True, exist_ok=True)
        draft = file.with_suffix(f".{uuid.uuid4().hex}.draft")
        with draft.open("w", encoding="utf-8") as f:
            f.write(pack(letter))
            f.flush()
            os.fsync(f.fileno())
        _patiently(lambda: os.replace(draft, file))         # so nobody ever reads half a letter

    def letters(self, name: str) -> list[dict[str, Any]]:
        found = []
        for file in sorted((self.folder / _name(name)).glob("*.json")):
            try:
                letter = unpack(_patiently(lambda: file.read_text(encoding="utf-8")))
            except FileNotFoundError:
                continue                                    # another copy of this agent dealt with it
            except ValueError:
                letter = None
            if isinstance(letter, dict) and file == self._file(name, letter):
                found.append(letter)
        return found

    def remove(self, name: str, letter: dict[str, Any]) -> None:
        _patiently(lambda: self._file(name, letter).unlink(missing_ok=True))
