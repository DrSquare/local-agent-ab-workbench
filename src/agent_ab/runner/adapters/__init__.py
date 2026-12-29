"""Agent adapters the runner can execute."""

from agent_ab.runner.adapters.base import (
    Adapter,
    AdapterContext,
    AdapterNotAvailable,
    AdapterOutcome,
)
from agent_ab.runner.adapters.generic_cli import GenericCliAdapter
from agent_ab.runner.adapters.mock import MockAdapter

_ADAPTERS: dict[str, type] = {
    "mock": MockAdapter,
    "generic_cli": GenericCliAdapter,
    # openclaw_cli is generic_cli with the openclaw harness profile as its default.
    "openclaw_cli": GenericCliAdapter,
}


def get_adapter(kind: str) -> Adapter:
    try:
        return _ADAPTERS[kind]()
    except KeyError:
        raise AdapterNotAvailable(
            f"adapter '{kind}' has no runner implementation yet; "
            f"available: {', '.join(sorted(_ADAPTERS))}"
        ) from None


__all__ = [
    "Adapter",
    "AdapterContext",
    "AdapterNotAvailable",
    "AdapterOutcome",
    "GenericCliAdapter",
    "MockAdapter",
    "get_adapter",
]
