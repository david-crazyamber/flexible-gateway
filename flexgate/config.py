from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from flexgate.migrate import CURRENT_CONFIG_VERSION, detect_config_version

FLEXGATE_HOME = os.path.expanduser("~/.flexgate")


def get_default_config_path() -> str:
    """Config path priority: FLEXGATE_CONFIG env > ~/.flexgate/config.yaml."""
    env = os.environ.get("FLEXGATE_CONFIG")
    if env:
        return env
    return os.path.join(FLEXGATE_HOME, "config.yaml")


def ensure_home_dir() -> None:
    os.makedirs(FLEXGATE_HOME, exist_ok=True)


# Heuristic placeholders that the default template ships with; callers use
# this to avoid hitting upstream with template keys.
PLACEHOLDER_MARKERS = ("your-", "xxx", "changeme", "placeholder")


def is_placeholder_key(key: str) -> bool:
    if not key:
        return True
    low = key.lower()
    return any(marker in low for marker in PLACEHOLDER_MARKERS)


@dataclass
class ClientKey:
    """A client-facing API key scoped to one profile (one config file).

    ``models`` is an optional list of regex patterns matched against the
    incoming (alias-normalized) model name; empty allows every model.
    ``targets`` is an optional list of ``provider`` or ``provider/model``
    entries limiting which upstream routing targets the key may use; empty
    allows every target.
    """
    key: str
    name: str = ""
    models: list[str] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)

    @property
    def fingerprint(self) -> str:
        import hashlib

        return hashlib.sha256(self.key.encode()).hexdigest()[:16]

    @property
    def label(self) -> str:
        return self.name or f"key:{self.fingerprint[:8]}"


@dataclass
class ApiKey:
    """One API key for a provider, with an optional human-readable note.

    ``organization``/``project`` identify the team a GLM Coding Plan *team*
    key belongs to (the z.ai and bigmodel.cn endpoints share one account
    system); the usage check passes them as the bigmodel-organization/
    bigmodel-project headers of the team quota query.

    ``admin_key`` is an optional OpenAI Admin API key used only for the
    organization costs and hard-spend-limit queries. It is never used for
    inference; without it OpenAI usage checks fall back to a Responses probe.

    ``unlimited_weekly`` overrides whether the key has an unbounded weekly
    quota (MiniMax also auto-detects ``current_weekly_status == 3``).
    ``five_hour_weight`` records relative 5h capacity (e.g. 0.25 for a key
    with a small 5h bucket compared to peers) so the scheduler protects it.
    """
    key: str
    note: str = ""
    organization: str = ""
    project: str = ""
    unlimited_weekly: bool | None = None
    five_hour_weight: float = 1.0
    admin_key: str = ""

    @property
    def fingerprint(self) -> str:
        import hashlib

        return hashlib.sha256(self.key.encode()).hexdigest()[:16]


PREFIX_STICKY_MODES = ("off", "weak", "strict")
DEFAULT_PREFIX_CACHE_TTL_SECONDS = 3 * 24 * 3600.0  # 3 days max retention

# How a multi-target pool route chooses which enabled target gets the first
# attempt: "auto" = balanced mode (base weight × local usage complement),
# "failover" = first available in config order, "round_robin" = rotate new
# sessions. All pick from the currently usable targets only.
ROUTE_STRATEGIES = ("auto", "round_robin", "failover")


@dataclass
class SchedulingConfig:
    """Per-provider quota-aware load balancing and 5h pacing settings."""
    enabled: bool = False
    poll_interval_seconds: float = 60.0
    prefix_sticky: str = "weak"  # "off" | "weak" | "strict"
    prefix_cache_ttl_seconds: float = DEFAULT_PREFIX_CACHE_TTL_SECONDS
    prefix_cache_max_entries: int = 512
    weak_sticky_switch_delay_seconds: float = 5.0
    spread_new_requests: bool = True
    five_hour_reserve_percent: float = 5.0
    five_hour_switch_threshold_percent: float = 10.0
    five_hour_pace_start_used: float = 20.0
    max_delay_seconds: float = 30.0
    cooldown_429_seconds: float = 60.0


# Upstream wire protocols. "anthropic" (default) speaks Anthropic Messages
# (`{base_url}/v1/messages`, x-api-key auth) — the Claude Code path. "responses"
# speaks the OpenAI Responses API (`{base_url}/responses`, Bearer auth) —
# what Codex CLI requires; upstreams such as OpenAI (api.openai.com/v1), GLM
# (api.z.ai/api/v1) and Kimi (api.kimi.com/coding/v1) expose Responses-compatible
# endpoints. A
# POST /v1/responses request routed to an anthropic-wire provider is
# translated by flexgate.responses, so every provider can serve Codex CLI.
WIRES = ("anthropic", "responses")


@dataclass
class ProviderConfig:
    name: str
    base_url: str
    api_keys: list[ApiKey] = field(default_factory=list)
    available_models: list[str] = field(default_factory=list)
    wire: str = "anthropic"
    scheduling: SchedulingConfig | None = None
    use_proxy: bool = False
    # A disabled provider stays configured (and in place) but receives no traffic.
    disabled: bool = False

    @property
    def default_model(self) -> str | None:
        return self.available_models[0] if self.available_models else None

    @property
    def api_key(self) -> str:
        """The primary key (first of api_keys); later keys are fallbacks."""
        return self.api_keys[0].key if self.api_keys else ""

    @api_key.setter
    def api_key(self, value: str) -> None:
        if self.api_keys:
            self.api_keys[0].key = value
        else:
            self.api_keys.append(ApiKey(key=value))


@dataclass
class RouteTarget:
    """One (provider, model) member of a multi-target virtual model pool."""
    provider_name: str
    model: str | None = None
    weight: float = 1.0
    # A disabled member stays configured but receives no traffic.
    disabled: bool = False


@dataclass
class RouteConfig:
    pattern: re.Pattern[str]
    provider_name: str
    model: str | None = None
    # Fingerprint of the provider key this route starts from ("" = the first
    # key). Stored by fingerprint, never by position, so reordering or removing
    # keys can never silently point a route at another account. The proxy
    # advances it in memory when a key fails.
    active_key: str = ""
    # When True and `model` is omitted, forward the incoming request's model
    # name verbatim instead of falling back to `available_models[0]`.
    preserve_model: bool = False
    # Optional multi-target virtual model pool (e.g. "pro-model" serving
    # k3.1-pro, glm-5.4, MiniMax-M4 across multiple providers under one
    # unified quota-aware scheduler).
    targets: list[RouteTarget] = field(default_factory=list)
    scheduling: SchedulingConfig | None = None
    # Pool target order for the first attempt (see ROUTE_STRATEGIES).
    strategy: str = "auto"
    # Public model name advertised on GET /v1/models; unset routes are not listed.
    favor_name: str | None = None

    @property
    def is_pool(self) -> bool:
        return bool(self.targets)


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8765


@dataclass
class ClaudeSettings:
    default_opus_model: str = "claude-opus-4-7"
    default_sonnet_model: str = "claude-sonnet-4-6"
    default_haiku_model: str = "claude-haiku-4-5"
    api_timeout_ms: int = 3000000


@dataclass
class ScheduleEntry:
    name: str
    start_minutes: int
    end_minutes: int
    routes: list[RouteConfig] = field(default_factory=list)


@dataclass
class GatewayConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    routes: list[RouteConfig] = field(default_factory=list)
    schedule: list[ScheduleEntry] = field(default_factory=list)
    client_keys: list[ClientKey] = field(default_factory=list)
    claude_settings: ClaudeSettings = field(default_factory=ClaudeSettings)


def _parse_hhmm(value: str) -> int:
    """Parse 'HH:MM' string to minutes since midnight."""
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid time format '{value}', expected 'HH:MM'")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 24 and 0 <= m <= 59):
        raise ValueError(f"Time out of range: '{value}'")
    return h * 60 + m


def _parse_positive_float(label: str, value: object, default: float, *, allow_zero: bool = False) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number (got {value!r})")
    num = float(value)
    if (allow_zero and num < 0) or (not allow_zero and num <= 0):
        bound = ">= 0" if allow_zero else "> 0"
        raise ValueError(f"{label} must be {bound} (got {num})")
    return num


def _parse_scheduling(name: str, raw: object) -> SchedulingConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"Provider '{name}': 'scheduling' must be a mapping")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError(f"Provider '{name}': scheduling.enabled must be a boolean")

    sticky_raw = raw.get("prefix_sticky", "weak")
    if isinstance(sticky_raw, bool):
        prefix_sticky = "weak" if sticky_raw else "off"
    elif isinstance(sticky_raw, str) and sticky_raw in PREFIX_STICKY_MODES:
        prefix_sticky = sticky_raw
    else:
        raise ValueError(
            f"Provider '{name}': scheduling.prefix_sticky must be one of {PREFIX_STICKY_MODES} "
            f"(got {sticky_raw!r})"
        )

    spread = raw.get("spread_new_requests", True)
    if not isinstance(spread, bool):
        raise ValueError(f"Provider '{name}': scheduling.spread_new_requests must be a boolean")

    max_entries_raw = raw.get("prefix_cache_max_entries", 512)
    if isinstance(max_entries_raw, bool) or not isinstance(max_entries_raw, int) or max_entries_raw < 1:
        raise ValueError(f"Provider '{name}': scheduling.prefix_cache_max_entries must be a positive integer")

    reserve = _parse_positive_float(
        f"Provider '{name}': scheduling.five_hour_reserve_percent",
        raw.get("five_hour_reserve_percent"),
        5.0,
        allow_zero=True,
    )
    switch_threshold = _parse_positive_float(
        f"Provider '{name}': scheduling.five_hour_switch_threshold_percent",
        raw.get("five_hour_switch_threshold_percent"),
        10.0,
        allow_zero=True,
    )
    pace_start = _parse_positive_float(
        f"Provider '{name}': scheduling.five_hour_pace_start_used",
        raw.get("five_hour_pace_start_used"),
        20.0,
        allow_zero=True,
    )
    if reserve > 100.0 or switch_threshold > 100.0 or pace_start > 100.0:
        raise ValueError(f"Provider '{name}': scheduling percent thresholds must be <= 100")

    return SchedulingConfig(
        enabled=enabled,
        poll_interval_seconds=_parse_positive_float(
            f"Provider '{name}': scheduling.poll_interval_seconds",
            raw.get("poll_interval_seconds"),
            60.0,
        ),
        prefix_sticky=prefix_sticky,
        prefix_cache_ttl_seconds=_parse_positive_float(
            f"Provider '{name}': scheduling.prefix_cache_ttl_seconds",
            raw.get("prefix_cache_ttl_seconds"),
            DEFAULT_PREFIX_CACHE_TTL_SECONDS,
        ),
        prefix_cache_max_entries=max_entries_raw,
        weak_sticky_switch_delay_seconds=_parse_positive_float(
            f"Provider '{name}': scheduling.weak_sticky_switch_delay_seconds",
            raw.get("weak_sticky_switch_delay_seconds"),
            5.0,
            allow_zero=True,
        ),
        spread_new_requests=spread,
        five_hour_reserve_percent=reserve,
        five_hour_switch_threshold_percent=switch_threshold,
        five_hour_pace_start_used=pace_start,
        max_delay_seconds=_parse_positive_float(
            f"Provider '{name}': scheduling.max_delay_seconds",
            raw.get("max_delay_seconds"),
            30.0,
            allow_zero=True,
        ),
        cooldown_429_seconds=_parse_positive_float(
            f"Provider '{name}': scheduling.cooldown_429_seconds",
            raw.get("cooldown_429_seconds"),
            60.0,
            allow_zero=True,
        ),
    )


def _parse_api_keys(name: str, prov: dict) -> list[ApiKey]:
    """Parse a provider's key list.

    Current schema: ``api_keys`` — a list whose entries are either a plain
    key string or a mapping ``{key: ..., note: ..., organization: ...,
    project: ..., unlimited_weekly: ..., five_hour_weight: ..., admin_key: ...}``.
    The legacy schema (``api_key`` plus optional ``fallback_keys``) is still accepted.
    """
    raw = prov.get("api_keys")
    if raw is None:
        raw = [prov["api_key"]]
        raw.extend(prov.get("fallback_keys", []) or [])
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"Provider '{name}': 'api_keys' must be a non-empty list")
    keys: list[ApiKey] = []
    for item in raw:
        if isinstance(item, str):
            keys.append(ApiKey(key=item))
        elif isinstance(item, dict) and isinstance(item.get("key"), str):
            organization = str(item.get("organization") or "")
            project = str(item.get("project") or "")
            if bool(organization) != bool(project):
                raise ValueError(
                    f"Provider '{name}': api_keys entry '{item['key'][:4]}***' sets "
                    f"only one of 'organization'/'project' — set both or neither"
                )
            unlimited_raw = item.get("unlimited_weekly")
            if unlimited_raw is not None and not isinstance(unlimited_raw, bool):
                raise ValueError(
                    f"Provider '{name}': api_keys entry '{item['key'][:4]}***' "
                    f"'unlimited_weekly' must be a boolean"
                )
            weight = _parse_positive_float(
                f"Provider '{name}': api_keys entry '{item['key'][:4]}***' five_hour_weight",
                item.get("five_hour_weight"),
                1.0,
            )
            keys.append(ApiKey(
                key=item["key"],
                note=str(item.get("note") or ""),
                organization=organization,
                project=project,
                unlimited_weekly=unlimited_raw,
                five_hour_weight=weight,
                admin_key=str(item.get("admin_key") or ""),
            ))
        else:
            raise ValueError(
                f"Provider '{name}': each api_keys entry must be a key string "
                f"or a mapping with 'key' (and optional 'note')"
            )
    return keys


def _parse_client_keys(raw: object, providers: dict[str, ProviderConfig]) -> list[ClientKey]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("client_keys must be a list")
    keys: list[ClientKey] = []
    seen_keys: set[str] = set()
    seen_names: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            data: dict = {"key": item}
        elif isinstance(item, dict):
            data = item
        else:
            raise ValueError("each client_keys entry must be a key string or a mapping")
        key = data.get("key")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("each client_keys entry needs a non-empty 'key'")
        key = key.strip()
        if key in seen_keys:
            raise ValueError(f"duplicate client key {key[:8]}***")
        seen_keys.add(key)
        name = str(data.get("name") or "").strip()
        if name:
            if name in seen_names:
                raise ValueError(f"duplicate client key name '{name}'")
            seen_names.add(name)
        models_raw = data.get("models", [])
        if isinstance(models_raw, str):
            models_raw = [models_raw]
        if not isinstance(models_raw, list):
            raise ValueError(f"client key '{name or key[:8] + '***'}': 'models' must be a list")
        models: list[str] = []
        for pat in models_raw:
            if not isinstance(pat, str) or not pat:
                raise ValueError(f"client key '{name or key[:8] + '***'}': 'models' entries must be non-empty regex strings")
            try:
                re.compile(pat)
            except re.error as exc:
                raise ValueError(f"client key '{name or key[:8] + '***'}': invalid model regex {pat!r}: {exc}") from exc
            models.append(pat)
        targets_raw = data.get("targets", [])
        if isinstance(targets_raw, str):
            targets_raw = [targets_raw]
        if not isinstance(targets_raw, list):
            raise ValueError(f"client key '{name or key[:8] + '***'}': 'targets' must be a list")
        targets: list[str] = []
        for target in targets_raw:
            if not isinstance(target, str) or not target.strip() or target.strip().endswith("/"):
                raise ValueError(f"client key '{name or key[:8] + '***'}': invalid target {target!r}")
            target = target.strip()
            prov_name = target.split("/", 1)[0]
            if prov_name not in providers:
                raise ValueError(f"client key '{name or key[:8] + '***'}': unknown target provider '{prov_name}'")
            targets.append(target)
        keys.append(ClientKey(key=key, name=name, models=models, targets=targets))
    return keys


def _serialize_client_keys(keys: list[ClientKey]) -> list[dict | str]:
    out: list[dict | str] = []
    for ck in keys:
        if not ck.name and not ck.models and not ck.targets:
            out.append(ck.key)
            continue
        data: dict = {"key": ck.key}
        if ck.name:
            data["name"] = ck.name
        if ck.models:
            data["models"] = list(ck.models)
        if ck.targets:
            data["targets"] = list(ck.targets)
        out.append(data)
    return out


def _parse_strategy(pattern: str, raw: object) -> str:
    strategy = raw.get("strategy", "auto") if isinstance(raw, dict) else "auto"
    if strategy not in ROUTE_STRATEGIES:
        raise ValueError(
            f"Route '{pattern}': 'strategy' must be one of {ROUTE_STRATEGIES} (got {strategy!r})"
        )
    return strategy


def _parse_active_key(pattern: str, raw: object, provider: ProviderConfig) -> str:
    """Fingerprint of the route's starting API key ("" = first key).

    Older configs and exports store a 1-based position; it is mapped to that
    key's fingerprint so later reordering or removal cannot shift it.
    """
    if raw is None or raw == "":
        return ""
    if isinstance(raw, str):
        return raw
    n = len(provider.api_keys)
    if isinstance(raw, bool) or not isinstance(raw, int) or not (1 <= raw <= n):
        raise ValueError(
            f"Route '{pattern}': 'active_key' must be a key fingerprint or a "
            f"position 1..{n} in provider '{provider.name}'"
        )
    return provider.api_keys[raw - 1].fingerprint


def _parse_routes(raw_routes: list[dict], providers: dict[str, ProviderConfig]) -> list[RouteConfig]:
    routes: list[RouteConfig] = []
    for r in raw_routes:
        raw_targets = r.get("targets")
        if raw_targets is not None:
            if not isinstance(raw_targets, list) or not raw_targets:
                raise ValueError(f"Route '{r['pattern']}': 'targets' must be a non-empty list")
            targets: list[RouteTarget] = []
            for item in raw_targets:
                if not isinstance(item, dict) or not isinstance(item.get("provider"), str):
                    raise ValueError(
                        f"Route '{r['pattern']}': each target must be a mapping with 'provider'"
                    )
                tp = item["provider"]
                if tp not in providers:
                    raise ValueError(f"Route '{r['pattern']}' target references unknown provider '{tp}'")
                tm = item.get("model")
                if tm is None and not providers[tp].available_models:
                    raise ValueError(
                        f"Route '{r['pattern']}' target '{tp}' omits 'model' and has no 'available_models'"
                    )
                tw = _parse_positive_float(
                    f"Route '{r['pattern']}' target '{tp}' weight",
                    item.get("weight"),
                    1.0,
                )
                disabled = item.get("disabled", False)
                if not isinstance(disabled, bool):
                    raise ValueError(
                        f"Route '{r['pattern']}' target '{tp}': 'disabled' must be a boolean"
                    )
                targets.append(RouteTarget(
                    provider_name=tp, model=tm, weight=tw, disabled=disabled,
                ))

            sched = _parse_scheduling(f"route:{r['pattern']}", r.get("scheduling"))
            if sched is None:
                sched = SchedulingConfig(enabled=True)
            routes.append(RouteConfig(
                pattern=re.compile(r["pattern"]),
                provider_name=targets[0].provider_name,
                model=targets[0].model,
                active_key="",
                preserve_model=False,
                targets=targets,
                scheduling=sched,
                strategy=_parse_strategy(r["pattern"], r),
                favor_name=_parse_favor_name(r),
            ))
            continue

        prov_name = r["provider"]
        if prov_name not in providers:
            raise ValueError(f"Route references unknown provider '{prov_name}'")
        model = r.get("model")
        preserve_model = r.get("preserve_model", False)
        if not isinstance(preserve_model, bool):
            raise ValueError(f"Route '{r['pattern']}': 'preserve_model' must be a boolean")
        if model is None and not preserve_model and not providers[prov_name].available_models:
            raise ValueError(
                f"Route '{r['pattern']}' omits 'model' but provider '{prov_name}' "
                f"has no 'available_models' to fall back to. "
                f"Add 'available_models' to provider '{prov_name}', set 'preserve_model: true', or set an explicit 'model' on the route."
            )
        n_keys = len(providers[prov_name].api_keys)
        active_key = _parse_active_key(
            r["pattern"], r.get("active_key"), providers[prov_name]
        )
        routes.append(RouteConfig(
            pattern=re.compile(r["pattern"]),
            provider_name=prov_name,
            model=model,
            active_key=active_key,
            preserve_model=preserve_model,
            strategy=_parse_strategy(r["pattern"], r),
            favor_name=_parse_favor_name(r),
        ))
    return routes


def _parse_favor_name(raw: dict) -> str | None:
    name = raw.get("favor_name")
    if name is None:
        return None
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"Route '{raw['pattern']}': 'favor_name' must be a non-empty string")
    return name.strip()


def config_exists(path: str | None = None) -> bool:
    from flexgate import db

    return db.exists(path or get_default_config_path())


def parse_config_raw(raw: object, path: str = "<config>") -> GatewayConfig:
    """Validate and build a GatewayConfig from a raw config mapping."""
    if not isinstance(raw, dict):
        raise ValueError(f"Config file {path} must be a YAML mapping")

    config_version = detect_config_version(raw)
    if config_version > CURRENT_CONFIG_VERSION:
        raise ValueError(
            f"{path} was written by a newer flexgate (config_version {config_version} > "
            f"{CURRENT_CONFIG_VERSION}). Run 'flexgate update' to upgrade."
        )

    cfg = GatewayConfig()

    srv = raw.get("server", {})
    host = srv.get("host", "127.0.0.1")
    port = srv.get("port", 8765)
    if not isinstance(host, str) or not host:
        raise ValueError("server.host must be a non-empty string")
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError("server.port must be an integer between 1 and 65535")
    cfg.server = ServerConfig(
        host=host,
        port=port,
    )

    for name, prov in raw.get("providers", {}).items():
        available = prov.get("available_models", []) or []
        if not isinstance(available, list):
            raise ValueError(
                f"Provider '{name}': 'available_models' must be a list of model names"
            )
        wire = prov.get("wire", "anthropic")
        if wire not in WIRES:
            raise ValueError(
                f"Provider '{name}': 'wire' must be one of {WIRES} (got '{wire}')"
            )
        use_proxy = prov.get("use_proxy", False)
        if not isinstance(use_proxy, bool):
            raise ValueError(f"Provider '{name}': 'use_proxy' must be a boolean")
        disabled = prov.get("disabled", False)
        if not isinstance(disabled, bool):
            raise ValueError(f"Provider '{name}': 'disabled' must be a boolean")
        cfg.providers[name] = ProviderConfig(
            name=name,
            base_url=prov["base_url"].rstrip("/"),
            api_keys=_parse_api_keys(name, prov),
            available_models=[str(m) for m in available],
            wire=wire,
            scheduling=_parse_scheduling(name, prov.get("scheduling")),
            use_proxy=use_proxy,
            disabled=disabled,
        )

    cfg.routes = _parse_routes(raw.get("routes", []), cfg.providers)
    cfg.client_keys = _parse_client_keys(raw.get("client_keys"), cfg.providers)

    for entry in raw.get("schedule", []):
        cfg.schedule.append(ScheduleEntry(
            name=entry.get("name", ""),
            start_minutes=_parse_hhmm(entry["start"]),
            end_minutes=_parse_hhmm(entry["end"]),
            routes=_parse_routes(entry.get("routes", []), cfg.providers),
        ))

    cs = raw.get("claude_settings", {})
    if cs:
        cfg.claude_settings = ClaudeSettings(
            default_opus_model=cs.get("default_opus_model", cfg.claude_settings.default_opus_model),
            default_sonnet_model=cs.get("default_sonnet_model", cfg.claude_settings.default_sonnet_model),
            default_haiku_model=cs.get("default_haiku_model", cfg.claude_settings.default_haiku_model),
            api_timeout_ms=cs.get("api_timeout_ms", cfg.claude_settings.api_timeout_ms),
        )

    return cfg


def load_config(path: str | None = None) -> GatewayConfig:
    from flexgate import db

    if path is None:
        path = get_default_config_path()
    raw = db.load_raw(path)
    if raw is None:
        raise FileNotFoundError(f"Config not found: {path}")
    cfg = parse_config_raw(raw, path)
    cfg.source_path = os.path.abspath(path)
    return cfg


def _serialize_routes(routes: list[RouteConfig]) -> list[dict]:
    result: list[dict] = []
    for route in routes:
        if route.targets:
            t_list = []
            for t in route.targets:
                td: dict = {"provider": t.provider_name}
                if t.model:
                    td["model"] = t.model
                if t.weight != 1.0:
                    td["weight"] = t.weight
                if t.disabled:
                    td["disabled"] = True
                t_list.append(td)
            r: dict = {"pattern": route.pattern.pattern, "targets": t_list}
            if route.strategy != "auto":
                r["strategy"] = route.strategy
            if route.scheduling is not None:
                r["scheduling"] = _serialize_scheduling(route.scheduling)
            if route.favor_name:
                r["favor_name"] = route.favor_name
            result.append(r)
            continue
        r = {"pattern": route.pattern.pattern, "provider": route.provider_name}
        if route.model:
            r["model"] = route.model
        if route.preserve_model:
            r["preserve_model"] = True
        if route.favor_name:
            r["favor_name"] = route.favor_name
        if route.active_key:
            r["active_key"] = route.active_key
        if route.strategy != "auto":
            r["strategy"] = route.strategy
        result.append(r)
    return result


def _format_hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _serialize_key(k: ApiKey) -> dict | str:
    """Key entry → YAML value: a plain string, or a mapping that keeps the
    note, team organization/project, OpenAI admin key, and quota hints."""
    has_meta = (
        k.note
        or k.organization
        or k.project
        or k.admin_key
        or k.unlimited_weekly is not None
        or k.five_hour_weight != 1.0
    )
    if not has_meta:
        return k.key
    data: dict = {"key": k.key}
    if k.note:
        data["note"] = k.note
    if k.organization:
        data["organization"] = k.organization
    if k.project:
        data["project"] = k.project
    if k.admin_key:
        data["admin_key"] = k.admin_key
    if k.unlimited_weekly is not None:
        data["unlimited_weekly"] = k.unlimited_weekly
    if k.five_hour_weight != 1.0:
        data["five_hour_weight"] = k.five_hour_weight
    return data


def _serialize_scheduling(s: SchedulingConfig) -> dict:
    return {
        "enabled": s.enabled,
        "poll_interval_seconds": s.poll_interval_seconds,
        "prefix_sticky": s.prefix_sticky,
        "prefix_cache_ttl_seconds": s.prefix_cache_ttl_seconds,
        "prefix_cache_max_entries": s.prefix_cache_max_entries,
        "weak_sticky_switch_delay_seconds": s.weak_sticky_switch_delay_seconds,
        "spread_new_requests": s.spread_new_requests,
        "five_hour_reserve_percent": s.five_hour_reserve_percent,
        "five_hour_switch_threshold_percent": s.five_hour_switch_threshold_percent,
        "five_hour_pace_start_used": s.five_hour_pace_start_used,
        "max_delay_seconds": s.max_delay_seconds,
        "cooldown_429_seconds": s.cooldown_429_seconds,
    }


def save_config(cfg: GatewayConfig, path: str | None = None) -> None:
    import yaml

    if path is None:
        path = get_default_config_path()

    data: dict = {
        "config_version": CURRENT_CONFIG_VERSION,
        "server": {
            "host": cfg.server.host,
            "port": cfg.server.port,
        },
        "providers": {},
        "claude_settings": {
            "default_opus_model": cfg.claude_settings.default_opus_model,
            "default_sonnet_model": cfg.claude_settings.default_sonnet_model,
            "default_haiku_model": cfg.claude_settings.default_haiku_model,
            "api_timeout_ms": cfg.claude_settings.api_timeout_ms,
        },
        "routes": _serialize_routes(cfg.routes),
    }
    if cfg.client_keys:
        data["client_keys"] = _serialize_client_keys(cfg.client_keys)

    for name, prov in cfg.providers.items():
        entry: dict = {
            "base_url": prov.base_url,
            "api_keys": [_serialize_key(k) for k in prov.api_keys],
        }
        if prov.available_models:
            entry["available_models"] = list(prov.available_models)
        if prov.wire != "anthropic":
            entry["wire"] = prov.wire
        if prov.use_proxy:
            entry["use_proxy"] = True
        if prov.disabled:
            entry["disabled"] = True
        if prov.scheduling is not None:
            entry["scheduling"] = _serialize_scheduling(prov.scheduling)
        data["providers"][name] = entry

    if cfg.schedule:
        schedule_data: list[dict] = []
        for entry in cfg.schedule:
            schedule_data.append({
                "name": entry.name,
                "start": _format_hhmm(entry.start_minutes),
                "end": _format_hhmm(entry.end_minutes),
                "routes": _serialize_routes(entry.routes),
            })
        data["schedule"] = schedule_data

    from flexgate import db

    db.save_raw(path, data)


TIER_PATTERNS: dict[str, str] = {
    "opus": "^claude-opus",
    "sonnet": "^claude-sonnet",
    "haiku": "^claude-haiku",
}

DEFAULT_CONFIG_TEMPLATE = """\
server:
  host: "127.0.0.1"
  port: 8765

# Each provider must declare `available_models`. The first entry is used as the
# fallback model whenever a route below omits its own `model:` field.
#
# `api_keys`: one or more API keys for the SAME upstream; each entry is either
# a plain key string or {key, note} where `note` is a free-form label stored
# in the config (shown by `flexgate status`, included in fallback logs).
# Multiple accounts on the same upstream should be configured this way
# instead of as separate providers. GLM Coding Plan *team* keys also
# carry `organization`/`project` — the team IDs copied once from the team
# usage page's request headers; `flexgate usage` needs them to query the
# team plan quota, and without them the entry is treated as a personal
# coding-plan key. OpenAI entries may also carry an optional `admin_key`
# (OpenAI Admin API key), used only for organization cost/spend-limit queries;
# inference always uses the regular `key`.
# `wire` selects the upstream protocol: "anthropic" (default, /v1/messages,
# x-api-key) or "responses" (/v1/responses, Bearer) for Codex CLI against
# Responses-compatible upstreams such as OpenAI (https://api.openai.com/v1),
# z.ai (https://api.z.ai/api/v1), or Kimi (https://api.kimi.com/coding/v1).
# Anthropic-wire providers serve
# POST /v1/responses too — flexgate translates the protocol for them.
# A route's `active_key` (see below)
# selects which key its requests start from; when that key fails with a
# retryable error (401/402/403/429/5xx/529 or a connection error — e.g.
# quota exhausted or provider overloaded), the request is retried with the
# next key and the pointer advances automatically. If every key fails, the
# last error is returned.
providers:
  minimax:
    base_url: "https://api.minimaxi.com/anthropic"
    api_keys:
      - key: "your-minimax-api-key"
        note: "main account"
      - key: "your-minimax-api-key-2"
        note: "backup account"
      - "your-minimax-api-key-3"   # plain string entry (no note)
    available_models:
      - "MiniMax-M3"
  # GLM Coding Plan keys: z.ai (api.z.ai) and zhipu (open.bigmodel.cn) are
  # one account system — the same keys work on both endpoints, so either
  # base_url can be used (swap it if one endpoint is unstable). The usage
  # adapter is picked per key entry: without organization/project it is a
  # personal coding-plan key, with them a team key.
  zhipu:
    base_url: "https://open.bigmodel.cn/api/anthropic"
    api_keys:
      - "your-glm-personal-api-key"
    available_models:
      - "glm-5.3"      # used as fallback when a route omits `model`
      - "glm-4.6v"
  zhipu-team:
    base_url: "https://open.bigmodel.cn/api/anthropic"
    api_keys:
      - key: "your-glm-team-api-key"
        note: "teammate name"
        organization: "org-XXXXXXXX"   # GLM team IDs (see comment above)
        project: "proj_XXXXXXXX"
    available_models:
      - "glm-5.3"
  xiaomi:
    base_url: "https://token-plan-cn.xiaomimimo.com/anthropic"
    api_keys:
      - "your-xiaomi-api-key"
    available_models:
      - "mimo-v2.5-pro"
  ustc:
    base_url: "https://api.llm.ustc.edu.cn"
    api_keys:
      - "your-ustc-api-key"
    available_models:
      - "deepseek-v4-pro"
  # OpenAI / GPT: native Responses API with two fallback keys. use_proxy
  # auto-detects environment and common local HTTP/SOCKS proxies for both
  # inference and probes (5-minute selection cache, direct fallback).
  # The regular API key serves inference and availability probes. Set an optional OpenAI
  # Admin API key to query organization month-to-date costs and the remaining
  # monthly hard spend limit with `flexgate usage`.
  openai:
    base_url: "https://api.openai.com/v1"
    wire: responses
    use_proxy: true
    api_keys:
      - key: "your-openai-api-key-1"
        note: "main account"
        # admin_key: "your-openai-admin-key-1"  # optional, usage only
      - key: "your-openai-api-key-2"
        note: "backup account"
        # admin_key: "your-openai-admin-key-2"  # optional, usage only
    available_models:
      - "gpt-6.3-astra"
      - "gpt-6.2-sol"

claude_settings:
  default_opus_model: "claude-opus-4-7"
  default_sonnet_model: "claude-sonnet-4-6"
  default_haiku_model: "claude-haiku-4-5"
  api_timeout_ms: 3000000

# Scheduled routes (optional): switch model config by time of day; the first
# matching time window wins.
# schedule:
#   - name: "xiaomi-discount"
#     start: "16:00"
#     end: "24:00"
#     routes:
#       - pattern: "^claude-opus"
#         provider: zhipu
#         model: "glm-5.3"
#       - pattern: "^claude-sonnet"
#         provider: xiaomi
#         model: "mimo-v2.5-pro"
#       - pattern: "^claude-haiku"
#         provider: minimax
#         model: "MiniMax-M3"

# Default routes (used when no schedule window is active).
# Routes are matched top-to-bottom; first match wins.
# `model:` is optional — when omitted, the provider's first available_models
# entry is used. A provider referenced without `model` MUST have available_models.
# `active_key:` is optional — the 1-based position in the provider's api_keys
# that requests on this route start from (default 1). Fallback advances the
# pointer; a full circle of failures returns the last error.
routes:
  - pattern: "^claude-opus"
    provider: ustc
    model: "deepseek-v4-pro"
  - pattern: "^claude-haiku"
    provider: ustc
    model: "deepseek-v4-pro"
  - pattern: "^claude-sonnet"
    provider: ustc
    model: "deepseek-v4-pro"
  - pattern: "^gpt-"
    provider: openai
    preserve_model: true
  - pattern: ".*"           # catch-all
    provider: ustc
    model: "deepseek-v4-pro"
"""


def default_config_raw() -> dict:
    """Raw config of a freshly initialized gateway (template + current version)."""
    import yaml

    raw = yaml.safe_load(DEFAULT_CONFIG_TEMPLATE) or {}
    raw["config_version"] = CURRENT_CONFIG_VERSION
    return raw
