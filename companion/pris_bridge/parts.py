"""What sources and actions are made of. Neither knows about approvals, Telegram or Pris."""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol


class Locked(Exception):
    """The source needs its owner to unlock it on this computer."""


@dataclass(frozen=True, repr=False)
class Secret:
    fields: dict[str, str]
    confidential: frozenset[str]  # names of the fields that must never leave this computer

    def __post_init__(self) -> None:
        for name in self.confidential:
            if not self.fields[name]:
                raise ValueError(f"secret field {name} is empty")

    def __getitem__(self, name: str) -> str:
        return self.fields[name]

    def __repr__(self) -> str:
        return "<secret>"

    def confidential_values(self) -> list[str]:
        return [self.fields[name] for name in self.confidential]


class Source(Protocol):
    def check_ref(self, ref: str) -> None:
        """ValueError when a configured reference cannot name a secret of this source."""

    async def read(self, ref: str) -> Secret:
        """The secret a configured reference names. Locked when the owner has to unlock the source first."""


@dataclass(frozen=True)
class Result:
    summary: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Action:
    title: str
    description: str
    parameters: dict[str, Any]  # JSON Schema of an object
    slots: frozenset[str]  # names of the secrets run() gets; the configuration says where each comes from
    rows: Callable[[dict[str, Any]], list[tuple[str, str]]]  # what the owner is shown, besides accounts and reason
    run: Callable[[dict[str, Any], dict[str, Secret]], Awaitable[Result]]
