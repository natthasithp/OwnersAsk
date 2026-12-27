"""OwnersAsk: hand off whole tasks to a cheaper model and get a capped,
draft-only packet back.

Importing this package needs the standard library only; the model client
(instructor, openai, pydantic) is loaded with the first job of the built-in worker."""

from .budget import is_budget_text
from .core import OwnersAsk
from .gaps import count_gaps, gap_reasons, switched_off, unrated
from .packet import fit_packet
from .reader import Reader, Refused, serve
from .settings import Settings
from .store import JobStore

__version__ = "0.3.0"

__all__ = [
    "JobStore",
    "OwnersAsk",
    "Reader",
    "Refused",
    "Settings",
    "__version__",
    "count_gaps",
    "fit_packet",
    "gap_reasons",
    "is_budget_text",
    "serve",
    "switched_off",
    "unrated",
]
