"""Optional native observers using the platform metadata contract."""

from .core import Observer, Span, capabilities
from .provider import InstrumentedClient

__all__ = ["InstrumentedClient", "Observer", "Span", "capabilities"]
