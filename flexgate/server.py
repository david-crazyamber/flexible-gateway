from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import signal
import time
from collections.abc import AsyncGenerator

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from flexgate.config import (
    ClientKey,
    GatewayConfig,
    get_default_config_path,
    load_config,
    parse_config_raw,
)
from flexgate.config_ui import (
    admin_authorized,
    admin_login,
    admin_logout,
    admin_setup,
    admin_status,
    client_keys_list,
    client_keys_save,
    config_load,
    config_page,
    draft_apply,
    draft_discard,
    draft_save,
    provider_models,
    provider_test,
    profiles_delete,
    profiles_rename,
    profiles_export,
    profiles_import,
    profiles_list,
    profiles_new,
    profiles_switch,
    stats_clear,
    stats_day,
    stats_snapshot,
    ui_save,
)
from flexgate.fallback import error_json, fallback
from flexgate.images import images_edits, images_generate
from flexgate.proxy import handle_pool_request, handle_request
from flexgate.stats import load_stats
from flexgate.profile import active_profile, effective_config_path
from flexgate import db
from flexgate.responses import (
    TranslationError,
    responses_request_to_anthropic,
    translate_response,
)
from flexgate.router import (
    ClientKeyForbiddenError,
    NoRouteMatchError,
    NoTargetAvailableError,
    resolve,
    resolve_pool_targets,
)
from flexgate.scheduler import QuotaScheduler
from flexgate.upstream_proxy import close_upstream_proxy_clients

logger = logging.getLogger("flexgate")


def _error_json(error_type: str, message: str, status: int) -> JSONResponse:
    return JSONResponse(
        {"type": "error", "error": {"type": error_type, "message": message}},
        status_code=status,
    )


def _extract_client_key(headers) -> str:
    key = headers.get("x-api-key", "").strip()
    if key:
        return key
    auth = headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _client_key_index(app) -> dict[str, tuple[str, GatewayConfig, ClientKey]]:
    """Map every profile's client API keys to (profile, config, client_key).

    Cached on the app and rebuilt only when the stored profiles change, so a
    key configured in any profile selects that profile for the request.
    """
    base = getattr(app.state, "base_config_path", None) or getattr(
        app.state, "config_path", None
    )
    if not base:
        return {}
    signature = db.profile_signature(base)
    cached = getattr(app.state, "client_key_index", None)
    if cached is not None and cached[0] == signature:
        return cached[1]
    index: dict[str, tuple[str, GatewayConfig, ClientKey]] = {}
    for name in db.profile_names(base):
        try:
            raw = db.load_raw(base, name)
            if raw is None:
                continue
            config = parse_config_raw(raw, db.profile_virtual_path(base, name))
        except Exception:
            logger.exception("Skipping profile %s while indexing client keys", name)
            continue
        for ck in config.client_keys:
            index.setdefault(ck.key, (name, config, ck))
    app.state.client_key_index = (signature, index)
    return index


def _request_config(request: Request) -> GatewayConfig:
    return getattr(request.state, "config", None) or request.app.state.config


def _authenticate(request: Request) -> tuple[ClientKey | None, JSONResponse | None]:
    """Resolve the profile a request belongs to from its client API key.

    A key configured in any profile selects that profile for this request
    (routing, upstream keys, /v1/models and stats) without changing the active
    profile. Unknown or absent keys fall back to the active profile, which keeps
    the legacy open access when it has no client_keys.
    """
    presented = _extract_client_key(request.headers)
    if presented:
        for key, (profile_name, config, ck) in _client_key_index(request.app).items():
            if hmac.compare_digest(key, presented):
                request.state.client_key = ck
                request.state.config = config
                request.state.profile = profile_name
                return ck, None
    config: GatewayConfig = request.app.state.config
    request.state.config = config
    request.state.profile = getattr(request.app.state, "profile", "")
    if not config.client_keys:
        return None, None
    logger.warning(
        "Rejected %s %s: invalid or missing client API key",
        request.method, request.url.path,
    )
    return None, error_json(
        "Invalid or missing client API key", 401, "authentication_error", "invalid_api_key"
    )


def _make_record(request: Request):
    stats = getattr(request.app.state, "stats", None)
    if stats is None:
        return None
    profile = getattr(request.state, "profile", None) or getattr(
        request.app.state, "profile", ""
    )
    client_key = getattr(request.state, "client_key", None)
    key_label = client_key.fingerprint if client_key else ""

    def record(pattern, model, input_tokens=0, output_tokens=0):
        stats.record(
            pattern, model, input_tokens, output_tokens,
            profile=profile, client_key=key_label,
        )

    return record


def _apply_effective(app, load_file: bool = False) -> bool:
    """Resolve the active profile marker and sync config/config_path/profile.

    When the effective path or profile name changed, reload that file and
    update all three (hot switch). Returns True when a reload happened."""
    base = getattr(app.state, "base_config_path", None)
    if not base:
        return False
    effective, name = effective_config_path(base)
    same = (
        getattr(app.state, "config_path", None) == effective
        and getattr(app.state, "profile", None) == name
    )
    if same and not load_file:
        return False
    new_config = _load_new_config(effective)
    if new_config is None:
        return False
    app.state.config = new_config
    app.state.config_path = effective
    app.state.profile = name
    logger.info("Config reloaded for profile %s", name)
    return True


async def messages(request: Request) -> JSONResponse:
    t0 = time.monotonic()
    client: httpx.AsyncClient = request.app.state.client
    client_key, auth_error = _authenticate(request)
    if auth_error is not None:
        return auth_error
    config: GatewayConfig = _request_config(request)
    client_key_fp = client_key.fingerprint if client_key else ""

    body_bytes = await request.body()
    try:
        body_json = json.loads(body_bytes)
    except json.JSONDecodeError:
        return _error_json("invalid_request_error", "Invalid JSON in request body", 400)

    model_name = body_json.get("model", "")

    try:
        provider, model_override, schedule_name, route = resolve(
            config, model_name, client_key=client_key
        )
    except NoRouteMatchError as exc:
        return _error_json("not_found_error", str(exc), 503)
    except NoTargetAvailableError as exc:
        return _error_json("not_found_error", str(exc), 503)
    except ClientKeyForbiddenError as exc:
        return _error_json("permission_error", str(exc), 403)

    incoming_headers = dict(request.headers)
    scheduler: QuotaScheduler | None = getattr(request.app.state, "scheduler", None)
    if route.is_pool:
        try:
            targets = resolve_pool_targets(config, route, client_key=client_key)
        except NoTargetAvailableError as exc:
            return _error_json("not_found_error", str(exc), 503)
        except ClientKeyForbiddenError as exc:
            return _error_json("permission_error", str(exc), 403)
        pool_label = f"pool({','.join(f'{p.name}/{m}' for p, m, _ in targets)})"
        logger.info("[%s] %s -> %s", schedule_name, model_name, pool_label)
        assert scheduler is not None
        resp = await handle_pool_request(
            client, body_json, incoming_headers, targets, route, scheduler, request=request,
            record=_make_record(request), client_key_fp=client_key_fp,
        )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        logger.info(
            "[%s] %s -> %s | %s | %dms",
            schedule_name, model_name, pool_label, resp.status_code, elapsed_ms,
        )
        return resp

    display_model = model_override or model_name
    logger.info("[%s] %s -> %s (%s)", schedule_name, model_name, provider.name, display_model)

    resp = await handle_request(
        client, body_bytes, body_json, incoming_headers, provider, model_override, route,
        scheduler=scheduler, request=request, record=_make_record(request),
        client_key_fp=client_key_fp,
    )

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    logger.info(
        "[%s] %s -> %s (%s) | %s | %dms",
        schedule_name, model_name, provider.name, display_model, resp.status_code, elapsed_ms,
    )
    return resp


async def responses(request: Request) -> JSONResponse:
    """OpenAI Responses API endpoint (POST /v1/responses) — the wire Codex
    CLI speaks. The body's ``model`` field drives the same regex routing as
    /v1/messages. Providers declaring ``wire: responses`` are pure
    passthrough; every other (Anthropic-wire) provider is served through
    ``flexgate.responses``, which translates request and answer (JSON and
    SSE) between the Responses and Messages protocols."""
    t0 = time.monotonic()
    client: httpx.AsyncClient = request.app.state.client
    client_key, auth_error = _authenticate(request)
    if auth_error is not None:
        return auth_error
    config: GatewayConfig = _request_config(request)
    client_key_fp = client_key.fingerprint if client_key else ""

    body_bytes = await request.body()
    try:
        body_json = json.loads(body_bytes)
    except json.JSONDecodeError:
        return error_json("Invalid JSON in request body", 400, "invalid_request_error", "invalid_json")

    model_name = body_json.get("model", "")

    try:
        provider, model_override, schedule_name, route = resolve(
            config, model_name, client_key=client_key
        )
    except NoRouteMatchError as exc:
        return error_json(str(exc), 503, "not_found_error", "route_not_found")
    except NoTargetAvailableError as exc:
        return error_json(str(exc), 503, "not_found_error", "route_not_found")
    except ClientKeyForbiddenError as exc:
        return error_json(str(exc), 403, "permission_error", "model_not_allowed")

    display_model = model_override or model_name
    native = provider.wire == "responses"
    wire_label = "responses" if native else "responses->anthropic"
    logger.info(
        "[%s] %s -> %s (%s) [%s]",
        schedule_name, model_name, provider.name, display_model, wire_label,
    )

    incoming_headers = dict(request.headers)
    scheduler: QuotaScheduler | None = getattr(request.app.state, "scheduler", None)
    if route.is_pool:
        try:
            targets = resolve_pool_targets(config, route, client_key=client_key)
        except NoTargetAvailableError as exc:
            return error_json(str(exc), 503, "not_found_error", "route_not_found")
        except ClientKeyForbiddenError as exc:
            return error_json(str(exc), 403, "permission_error", "model_not_allowed")
        pool_label = f"pool({','.join(f'{p.name}/{m}' for p, m, _ in targets)})"
        logger.info("[%s] %s -> %s [responses->pool]", schedule_name, model_name, pool_label)
        try:
            anthropic_body, ctx = responses_request_to_anthropic(
                body_json, model=model_name or display_model, forward_effort=True,
            )
        except TranslationError as exc:
            return error_json(str(exc), 400, "invalid_request_error", "invalid_request")
        assert scheduler is not None
        upstream = await handle_pool_request(
            client, anthropic_body, incoming_headers, targets, route, scheduler, request=request,
            record=_make_record(request), client_key_fp=client_key_fp,
        )
        resp = translate_response(upstream, ctx)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        logger.info(
            "[%s] %s -> %s [responses->pool] | %s | %dms",
            schedule_name, model_name, pool_label, resp.status_code, elapsed_ms,
        )
        return resp

    if native:
        resp = await handle_request(
            client, body_bytes, body_json, incoming_headers, provider, model_override, route,
            scheduler=scheduler, request=request, record=_make_record(request),
            client_key_fp=client_key_fp,
        )
    else:
        try:
            anthropic_body, ctx = responses_request_to_anthropic(body_json, model=display_model)
        except TranslationError as exc:
            return error_json(str(exc), 400, "invalid_request_error", "invalid_request")
        upstream = await handle_request(
            client, b"", anthropic_body, incoming_headers, provider, model_override, route,
            scheduler=scheduler, request=request, record=_make_record(request),
            client_key_fp=client_key_fp,
        )
        resp = translate_response(upstream, ctx)

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    logger.info(
        "[%s] %s -> %s (%s) [%s] | %s | %dms",
        schedule_name, model_name, provider.name, display_model, wire_label,
        resp.status_code, elapsed_ms,
    )
    return resp


async def models_list(request: Request) -> JSONResponse:
    """OpenAI-shaped GET /v1/models: list every route's favor_name (deduplicated)."""
    _, auth_error = _authenticate(request)
    if auth_error is not None:
        return auth_error
    config: GatewayConfig = _request_config(request)
    seen: set[str] = set()
    data = []
    for route in config.routes:
        name = route.favor_name
        if not name or name in seen:
            continue
        seen.add(name)
        data.append({
            "id": name,
            "object": "model",
            "created": 0,
            "owned_by": route.provider_name,
        })
    return JSONResponse({"object": "list", "data": data})


def _load_new_config(config_path: str) -> GatewayConfig | None:
    try:
        return load_config(config_path)
    except Exception as e:
        logger.error("Failed to reload config: %s", e)
        return None


# The gateway watches its config file so edits take effect within seconds no
# matter how the file was changed (flexgate config, an editor, sync). The
# CLI-side SIGUSR1 reload depends on the editing process reaching the systemd
# user bus, which is not always available (SSH sessions, agent shells).
CONFIG_WATCH_INTERVAL = 2.0


async def _watch_config(app, base_config_path: str | None) -> None:
    last = None  # (effective_path, mtime)
    while True:
        await asyncio.sleep(CONFIG_WATCH_INTERVAL)
        try:
            if not base_config_path:
                continue
            effective, _name = effective_config_path(base_config_path)
            mtime = db.db_mtime(effective)
            if mtime is None:
                continue
            if last == (effective, mtime):
                continue
            last = (effective, mtime)
            # Path change = profile switch (marker edited); same path with a
            # new mtime = file edit. Either way reload the effective config.
            _apply_effective(app, load_file=effective == getattr(app.state, "config_path", None))
            # Advance the marker even on failure so a broken file logs once,
            # not every poll; the corrected save rewrites the file (new mtime)
            # and reloads again.
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Config watcher error")


def create_app(
    config: GatewayConfig,
    config_path: str | None = None,
    base_config_path: str | None = None,
    profile: str = "",
) -> Starlette:
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10, read=3600, write=10, pool=10),
    )
    scheduler = QuotaScheduler()
    if not profile:
        profile = active_profile(base_config_path or config_path or "") or ""
    stats = load_stats(base_config_path or config_path) if (base_config_path or config_path) else None

    def _authed_images(handler):
        async def endpoint(request: Request):
            _key, auth_error = _authenticate(request)
            if auth_error is not None:
                return auth_error
            return await handler(request)

        return endpoint

    def _admin_guarded(handler):
        async def endpoint(request: Request):
            if not admin_authorized(request):
                return JSONResponse(
                    {"ok": False, "error": "admin login required"}, status_code=401
                )
            return await handler(request)

        return endpoint

    routes = [
        Route("/v1/messages", messages, methods=["POST"]),
        Route("/v1/responses", responses, methods=["POST"]),
        Route("/v1/images/generations", _authed_images(images_generate), methods=["POST"]),
        Route("/v1/images/edits", _authed_images(images_edits), methods=["POST"]),
        Route("/v1/models", models_list, methods=["GET"]),
        # Config management UI (admin password protected, same port as the gateway).
        Route("/config", config_page, methods=["GET"]),
        Route("/config/api/auth/status", admin_status, methods=["GET"]),
        Route("/config/api/auth/setup", admin_setup, methods=["POST"]),
        Route("/config/api/auth/login", admin_login, methods=["POST"]),
        Route("/config/api/auth/logout", admin_logout, methods=["POST"]),
        Route("/config/api/load", _admin_guarded(config_load), methods=["GET"]),
        Route("/config/api/provider/test", _admin_guarded(provider_test), methods=["POST"]),
        Route("/config/api/provider/models", _admin_guarded(provider_models), methods=["POST"]),
        Route("/config/api/draft", _admin_guarded(draft_save), methods=["POST"]),
        Route("/config/api/apply", _admin_guarded(draft_apply), methods=["POST"]),
        Route("/config/api/discard", _admin_guarded(draft_discard), methods=["POST"]),
        Route("/config/api/ui", _admin_guarded(ui_save), methods=["POST"]),
        Route("/config/api/stats", _admin_guarded(stats_snapshot), methods=["GET"]),
        Route("/config/api/stats/day", _admin_guarded(stats_day), methods=["GET"]),
        Route("/config/api/stats/clear", _admin_guarded(stats_clear), methods=["POST"]),
        Route("/config/api/client-keys", _admin_guarded(client_keys_list), methods=["GET"]),
        Route("/config/api/client-keys", _admin_guarded(client_keys_save), methods=["POST"]),
        Route("/config/api/profiles", _admin_guarded(profiles_list), methods=["GET"]),
        Route("/config/api/profiles/switch", _admin_guarded(profiles_switch), methods=["POST"]),
        Route("/config/api/profiles/new", _admin_guarded(profiles_new), methods=["POST"]),
        Route("/config/api/profiles/delete", _admin_guarded(profiles_delete), methods=["POST"]),
        Route("/config/api/profiles/rename", _admin_guarded(profiles_rename), methods=["POST"]),
        Route("/config/api/profiles/export", _admin_guarded(profiles_export), methods=["POST"]),
        Route("/config/api/profiles/import", _admin_guarded(profiles_import), methods=["POST"]),
        # Catch-all last: structured, reasoned errors for anything unsupported.
        Route(
            "/{path:path}",
            fallback,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        ),
    ]

    async def lifespan(app: Starlette) -> AsyncGenerator[None, None]:
        app.state.config = config
        app.state.client = client
        app.state.scheduler = scheduler
        app.state.profile = profile
        watcher = asyncio.create_task(_watch_config(app, base_config_path))

        def _handle_sigusr1(signum, frame):
            # Marker may have changed (profile switch) or the file itself.
            _apply_effective(app, load_file=True)

        signal.signal(signal.SIGUSR1, _handle_sigusr1)
        try:
            yield
        finally:
            watcher.cancel()
        await close_upstream_proxy_clients()
        await client.aclose()

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.config = config
    app.state.scheduler = scheduler
    app.state.stats = stats
    app.state.admin_tokens = set()
    app.state.base_config_path = base_config_path or config_path
    app.state.config_path = config_path
    app.state.profile = profile
    app.state.reload_effective = lambda: _apply_effective(app, load_file=True)
    return app
