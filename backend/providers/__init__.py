from __future__ import annotations

from ..hub import TickHub
from .base import Provider, ProviderError


def make_provider(name: str, hub: TickHub) -> Provider:
    """Imports lazily so a missing optional SDK only matters when that provider is chosen."""
    if name == "kite":
        from .kite import KiteProvider
        return KiteProvider(hub)
    if name == "arrow":
        from .arrow import ArrowProvider
        return ArrowProvider(hub)
    if name == "mock":
        from .mock import MockProvider
        return MockProvider(hub)
    raise ValueError(f"unknown provider '{name}' (use arrow, kite or mock)")


__all__ = ["Provider", "ProviderError", "make_provider"]
