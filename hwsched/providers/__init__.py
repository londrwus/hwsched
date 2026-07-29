"""Provider adapters. Concrete providers are imported lazily so that importing the
package never drags in a provider SDK (Modal) unless that provider is actually used."""

from __future__ import annotations

from typing import TYPE_CHECKING

from hwsched.config import HwschedConfig
from hwsched.providers.base import Provider, ProviderJob

if TYPE_CHECKING:  # pragma: no cover
    pass

__all__ = ["Provider", "ProviderJob", "get_provider"]


def get_provider(name: str, config: HwschedConfig | None = None) -> Provider:
    """Factory: resolve a provider by name, importing its module lazily.

    ``fake`` is always available (pure Python, for tests + local dry-run demos).
    ``modal`` requires the ``modal`` SDK (optional dependency)."""
    key = (name or "").lower()
    if key in {"fake", "test"}:
        from hwsched.providers.fake import FakeProvider

        return FakeProvider(config=config)
    if key == "modal":
        from hwsched.providers.modal import ModalProvider

        return ModalProvider(config=config)
    raise ValueError(f"unknown provider: {name!r} (known: 'modal', 'fake')")
