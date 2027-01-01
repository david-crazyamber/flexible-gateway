from __future__ import annotations

import logging
import re
from datetime import datetime

from flexgate.config import ClientKey, GatewayConfig, ProviderConfig, RouteConfig

logger = logging.getLogger("flexgate")


class NoRouteMatchError(Exception):
    def __init__(self, model: str) -> None:
        self.model = model
        super().__init__(f"No route matches model: {model}")


class NoTargetAvailableError(Exception):
    """The route's only target/provider is disabled, or every pool member is."""


class ClientKeyForbiddenError(Exception):
    """The client API key is not allowed to use the requested model/target."""


def _current_minutes() -> int:
    now = datetime.now()
    return now.hour * 60 + now.minute


def _in_window(minutes: int, start: int, end: int) -> bool:
    if start == end:
        return True
    if start < end:
        return start <= minutes < end
    # Overnight wrap: e.g. 22:00-06:00
    return minutes >= start or minutes < end


def _match_route(routes: list[RouteConfig], model: str) -> RouteConfig | None:
    for route in routes:
        if route.pattern.search(model):
            return route
    return None


# Claude Code sends bare aliases ("sonnet", "default", "sonnet[plan]") and
# legacy numbered names ("claude-3-7-sonnet-latest") when the client-side
# default-model env vars are absent; without normalization these miss the
# "^claude-<tier>" route patterns and fall through to the catch-all.
_ALIASES = {
    "default": "claude-sonnet",
    "sonnet": "claude-sonnet",
    "opus": "claude-opus",
    "haiku": "claude-haiku",
}

_LEGACY_NUMBERED = re.compile(r"^claude-\d+(?:\.\d+)*(?:-\d+)*-(sonnet|opus|haiku)(?:-.*)?$")


def _normalize_model(model: str) -> str:
    m = model.strip().lower().removesuffix("[plan]")
    if m in _ALIASES:
        return _ALIASES[m]
    match = _LEGACY_NUMBERED.match(m)
    if match:
        return f"claude-{match.group(1)}"
    return model


def _target_allowed(client_key: ClientKey | None, provider_name: str, model: str) -> bool:
    if client_key is None or not client_key.targets:
        return True
    for entry in client_key.targets:
        if "/" in entry:
            prov, allowed_model = entry.split("/", 1)
            if prov == provider_name and allowed_model.casefold() == model.casefold():
                return True
        elif entry == provider_name:
            return True
    return False


def _model_allowed(client_key: ClientKey | None, model: str) -> bool:
    if client_key is None or not client_key.models:
        return True
    return any(re.search(pattern, model) for pattern in client_key.models)


def resolve(
    config: GatewayConfig,
    model: str,
    client_key: ClientKey | None = None,
) -> tuple[ProviderConfig, str | None, str, RouteConfig]:
    """Return (provider, model_override, schedule_name, route) for the match.

    model_override is always a concrete model name: if the matched route omits
    'model', it falls back to the provider's first available_models entry.
    The route object itself is returned so the proxy can read/advance the
    route's active-key pointer.
    """
    now = _current_minutes()
    normalized = _normalize_model(model)
    if not _model_allowed(client_key, normalized):
        raise ClientKeyForbiddenError(
            f"Client key '{client_key.label}' is not allowed to use model: {model}"
        )

    for entry in config.schedule:
        if _in_window(now, entry.start_minutes, entry.end_minutes):
            route = _match_route(entry.routes, normalized)
            if route:
                provider = config.providers[route.provider_name]
                model_override = _resolve_model(provider, route, model)
                if route.is_pool:
                    allowed = any(
                        _target_allowed(client_key, t.provider_name, t.model or config.providers[t.provider_name].default_model or "")
                        for t in route.targets
                    )
                else:
                    allowed = _target_allowed(client_key, provider.name, model_override)
                if not allowed:
                    raise ClientKeyForbiddenError(
                        f"Client key '{client_key.label}' is not allowed to route model: {model}"
                    )
                if not route.is_pool and provider.disabled:
                    raise NoTargetAvailableError(
                        f"Provider '{provider.name}' is disabled — enable it in the config UI"
                    )
                label = entry.name or f"{entry.start_minutes//60:02d}:{entry.start_minutes%60:02d}-{entry.end_minutes//60:02d}:{entry.end_minutes%60:02d}"
                logger.debug("schedule [%s] matched for model %s", label, model)
                return provider, model_override, label, route

    route = _match_route(config.routes, normalized)
    if route:
        provider = config.providers[route.provider_name]
        model_override = _resolve_model(provider, route, model)
        if route.is_pool:
            allowed = any(
                _target_allowed(client_key, t.provider_name, t.model or config.providers[t.provider_name].default_model or "")
                for t in route.targets
            )
        else:
            allowed = _target_allowed(client_key, provider.name, model_override)
        if not allowed:
            raise ClientKeyForbiddenError(
                f"Client key '{client_key.label}' is not allowed to route model: {model}"
            )
        if not route.is_pool and provider.disabled:
            raise NoTargetAvailableError(
                f"Provider '{provider.name}' is disabled — enable it in the config UI"
            )
        return provider, model_override, "default", route

    raise NoRouteMatchError(model)


def resolve_pool_targets(
    config: GatewayConfig,
    route: RouteConfig,
    client_key: ClientKey | None = None,
) -> list[tuple[ProviderConfig, str, float]]:
    """Expand a multi-target pool route into concrete ``(provider, model, weight)`` tuples."""
    targets: list[tuple[ProviderConfig, str, float]] = []
    allowed_any = False
    for t in route.targets:
        provider = config.providers[t.provider_name]
        model = t.model or provider.default_model
        if not model:
            raise ValueError(
                f"Pool target '{t.provider_name}' has no model and no available_models"
            )
        if not _target_allowed(client_key, provider.name, model):
            continue
        allowed_any = True
        if t.disabled or provider.disabled:
            continue
        targets.append((provider, model, t.weight))
    if client_key is not None and client_key.targets and not allowed_any:
        raise ClientKeyForbiddenError(
            f"Client key '{client_key.label}' is not allowed to route this model"
        )
    if not targets:
        raise NoTargetAvailableError(
            f"Route '{route.pattern.pattern}': every target is disabled — enable one in the config UI"
        )
    return targets


def _resolve_model(provider: ProviderConfig, route: RouteConfig, incoming_model: str = "") -> str:
    """Resolve the upstream model name.

    Explicit `route.model` always wins. When omitted, preserve the incoming
    model if `route.preserve_model` is set or the model is already listed in
    `provider.available_models` (matched case-insensitively, since upstreams
    spell the same model differently — MiniMax answers to both `deepseek-flash`
    and `DeepSeek-Flash`); otherwise fall back to the provider's first
    available model (for Claude tier aliases like `claude-sonnet-4-6`).
    """
    if route.model:
        return route.model
    if route.preserve_model and incoming_model:
        return incoming_model
    if incoming_model:
        folded = incoming_model.casefold()
        for available in provider.available_models:
            if available.casefold() == folded:
                return available
    if provider.available_models:
        return provider.available_models[0]
    raise ValueError(
        f"Provider '{provider.name}' has no model override and no available_models to fall back to"
    )
