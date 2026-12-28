from dataclasses import dataclass, field
from uuid import uuid4


@dataclass(frozen=True)
class Event:
    name: str
    at: float
    turn_id: int
    cause_id: str | None = None
    data: dict = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid4().hex)
