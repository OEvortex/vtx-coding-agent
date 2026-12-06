"""Whether the turn being drawn is a FreePi turn.

The sponsor card and the credit meter belong to one provider's account, so they
show only when the provider is FreePi **and** the model in use is a model that
provider serves. Either half alone is not enough: a FreePi model routed through
another provider is not ad-gated, and another provider's model selected on a
FreePi account has no credits of its own to report.

The model half is answered from FreePi's own catalog first — the id set the
provider fetcher cached, plus the provider's fixed known models — because that is
the list the server actually serves. Only when no catalog knows the id at all
does the provider's word decide, so a brand-new model is never hidden behind a
stale list.
"""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

FREE_PROVIDER = "freepi"
#: A positive id is stable for the life of the process; a negative one can go
#: stale the first time the catalog is fetched, so it expires.
_MEMO_TTL_S = 60.0
_MEMO: dict[str, tuple[bool, float]] = {}
_MEMO_MAX = 512


def is_freepi_provider(provider: Any) -> bool:
    return str(provider or "").strip().lower() == FREE_PROVIDER


def serves_model(model: str) -> bool:
    """Whether ``model`` is one FreePi serves.

    Unknown everywhere counts as served: the provider is then the only witness,
    and it has already said yes.
    """
    if not model:
        return True
    now = time.monotonic()
    cached = _MEMO.get(model)
    if cached is not None and (cached[0] or now - cached[1] < _MEMO_TTL_S):
        return cached[0]
    answer = _serves_model(model)
    if len(_MEMO) >= _MEMO_MAX:
        _MEMO.clear()
    _MEMO[model] = (answer, now)
    return answer


def _serves_model(model: str) -> bool:
    try:
        from ctx.ai.model_fetcher import fetched_ids
        from ctx.ai.provider_catalog import get

        info = get(FREE_PROVIDER)
        if info is not None and (model in fetched_ids(info) or model in info.known_models):
            return True
    except Exception:  # noqa: BLE001
        logger.debug("freepi catalog membership check failed", exc_info=True)
    try:
        from ctx.ai.models import get_model

        resolved = get_model(model)
    except Exception:  # noqa: BLE001
        return True
    return resolved is None or is_freepi_provider(getattr(resolved, "provider", ""))


def is_freepi_turn(provider: Any, model: Any) -> bool:
    """Provider and model both FreePi: the only state that shows its panel."""
    if not is_freepi_provider(provider):
        return False
    return serves_model(str(model or ""))


__all__ = ["FREE_PROVIDER", "is_freepi_provider", "is_freepi_turn", "serves_model"]
