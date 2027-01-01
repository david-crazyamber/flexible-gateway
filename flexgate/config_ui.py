"""Config management page served by the gateway at ``GET /config``.

Edits never touch the live profile directly: providers and routes are kept as
a draft in the system database (``flexgate.db``) which the page autosaves.
Only the "应用" button merges the draft into the live encrypted profile:
validate with the normal loader, keep a timestamped database backup, and
save the profile. The gateway's 2-second watcher then applies the change.

Trust boundary: this is localhost-only (the gateway binds 127.0.0.1 by
default) and unauthenticated, like the rest of the gateway. POST endpoints
require ``Content-Type: application/json``; a cross-origin HTML form cannot
send that, and no CORS headers are served, so browsers block CSRF writes.
"""

from __future__ import annotations

import asyncio
import base64
import glob
import json
import math
import os
import shutil
import datetime
import time
from urllib.parse import urlsplit

import httpx
import yaml
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from flexgate import __version__, admin
from flexgate.config import ApiKey, ProviderConfig, load_config, parse_config_raw
from flexgate.healthcheck import _check_one, check_client_styles_async
from flexgate.migrate import CURRENT_CONFIG_VERSION, read_raw_config
from flexgate import db
from flexgate.profile import (
    EXPORT_VERSION,
    decrypt_profile,
    encrypt_profile,
    list_profiles,
    profile_path,
    read_profile,
    rename_profile,
    save_profile,
    set_active,
    validate_name,
)

BACKUP_KEEP = 5


def _config_path(request: Request) -> str | None:
    return getattr(request.app.state, "config_path", None)


def _fail(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": message}, status_code=status)


async def _json_request(request: Request):
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        return None, _fail("expected application/json", 415)
    try:
        return await request.json(), None
    except Exception:
        return None, _fail("invalid JSON body")


def _admin_tokens(request: Request) -> set[str]:
    tokens = getattr(request.app.state, "admin_tokens", None)
    if tokens is None:
        tokens = set()
        request.app.state.admin_tokens = tokens
    return tokens


def _request_token(request: Request) -> str:
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def admin_authorized(request: Request) -> bool:
    token = _request_token(request)
    return bool(token) and token in _admin_tokens(request)


async def admin_status(request: Request) -> JSONResponse:
    path = _config_path(request)
    if not path:
        return _fail("server was started without a config path", 500)
    try:
        configured = admin.is_configured(path)
    except Exception as exc:
        return _fail(f"failed to read admin state: {exc}", 500)
    return JSONResponse({
        "ok": True, "configured": configured, "authed": admin_authorized(request),
    })


async def admin_setup(request: Request) -> JSONResponse:
    path = _config_path(request)
    if not path:
        return _fail("server was started without a config path", 500)
    body, err = await _json_request(request)
    if err:
        return err
    password = body.get("password") if isinstance(body, dict) else None
    if not isinstance(password, str) or len(password) < 6:
        return _fail("password must be at least 6 characters")
    try:
        if admin.is_configured(path):
            return _fail("admin password already set", 409)
        admin.set_password(path, password)
    except Exception as exc:
        return _fail(f"failed to save admin password: {exc}", 500)
    token = admin.new_token()
    _admin_tokens(request).add(token)
    return JSONResponse({"ok": True, "token": token})


async def admin_login(request: Request) -> JSONResponse:
    path = _config_path(request)
    if not path:
        return _fail("server was started without a config path", 500)
    body, err = await _json_request(request)
    if err:
        return err
    password = body.get("password") if isinstance(body, dict) else None
    if not isinstance(password, str):
        return _fail("password is required")
    try:
        ok = admin.verify_password(path, password)
    except Exception as exc:
        return _fail(f"failed to read admin state: {exc}", 500)
    if not ok:
        return JSONResponse({"ok": False, "error": "invalid password"}, status_code=401)
    token = admin.new_token()
    _admin_tokens(request).add(token)
    return JSONResponse({"ok": True, "token": token})


async def admin_logout(request: Request) -> JSONResponse:
    token = _request_token(request)
    if token:
        _admin_tokens(request).discard(token)
    return JSONResponse({"ok": True})


async def config_page(request: Request) -> HTMLResponse:
    html = INDEX_HTML.replace("{{FLEXGATE_VERSION}}", __version__)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


def _profile_of(config_path: str) -> str:
    _base, name = db.split_config_path(config_path)
    return name or db.active_profile_name(config_path) or db.FIRST_PROFILE_NAME


def _legacy_dir(config_path: str) -> str:
    return os.path.dirname(os.path.abspath(config_path))


def _read_draft(config_path: str) -> tuple[dict | None, list | None]:
    profile = _profile_of(config_path)
    providers = db.get_draft(config_path, profile, "providers")
    routes = db.get_draft(config_path, profile, "routes")
    legacy_dir = _legacy_dir(config_path)
    if providers is None:
        legacy = os.path.join(legacy_dir, "config.draft.providers.json")
        if os.path.exists(legacy):
            with open(legacy, encoding="utf-8") as f:
                providers = json.load(f)
            db.set_draft(config_path, profile, "providers", providers)
            _unlink(legacy)
    if routes is None:
        legacy = os.path.join(legacy_dir, "config.draft.routes.yml")
        if os.path.exists(legacy):
            with open(legacy, encoding="utf-8") as f:
                routes = yaml.safe_load(f)
            db.set_draft(config_path, profile, "routes", routes)
            _unlink(legacy)
    return providers, routes


def _remove_draft(config_path: str, scope: str = "all") -> None:
    db.delete_draft(config_path, _profile_of(config_path), scope)


def _read_ui(config_path: str) -> dict:
    profile = _profile_of(config_path)
    data = db.get_pref(config_path, profile, "ui", None)
    if data is None:
        legacy = os.path.join(_legacy_dir(config_path), "config.ui.json")
        try:
            with open(legacy, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
            db.set_pref(config_path, profile, "ui", data)
            _unlink(legacy)
        except Exception:
            data = {}
    return data if isinstance(data, dict) else {}


async def config_load(request: Request) -> JSONResponse:
    path = _config_path(request)
    if not path:
        return _fail("server was started without a config path", 500)
    try:
        raw = read_raw_config(path)
    except Exception as exc:
        return _fail(f"failed to read config: {exc}", 500)
    try:
        providers, routes = _read_draft(path)
    except Exception as exc:
        return _fail(f"failed to read draft: {exc}", 500)
    has_draft = providers is not None or routes is not None
    if providers is not None:
        raw["providers"] = providers
    if routes is not None:
        raw["routes"] = routes
    scheduler = getattr(request.app.state, "scheduler", None)
    return JSONResponse({
        "ok": True,
        "config": raw,
        "path": path,
        "has_draft": has_draft,
        "drafts": {"providers": providers is not None, "routes": routes is not None},
        "current_version": CURRENT_CONFIG_VERSION,
        "ui": _read_ui(path),
        "auto_usage": scheduler.usage_snapshot() if scheduler is not None else {},
        "auto_last": scheduler.last_activity_snapshot() if scheduler is not None else {},
    })


async def provider_test(request: Request):
    body, err = await _json_request(request)
    if err:
        return err
    base_url = str(body.get("base_url") or "").strip().rstrip("/")
    api_key = str(body.get("api_key") or "").strip()
    wire = body.get("wire") or "anthropic"
    model = str(body.get("model") or "").strip() or None
    if not base_url or not api_key:
        return _fail("base_url and api_key are required")
    if wire not in ("anthropic", "responses"):
        return _fail("wire must be 'anthropic' or 'responses'")

    provider = ProviderConfig(
        name="probe",
        base_url=base_url,
        api_keys=[ApiKey(key=api_key)],
        available_models=[model] if model else [],
        wire=wire,
    )
    client: httpx.AsyncClient = request.app.state.client
    if body.get("client"):
        result, styles = await asyncio.gather(
            _check_one(client, provider, model, timeout=20.0),
            check_client_styles_async(client, provider, model, timeout=20.0),
        )
        client_results = {
            name: {"ok": r.ok, "status": r.status, "message": r.message}
            for name, r in styles.items()
        }
    else:
        result = await _check_one(client, provider, model, timeout=20.0)
        client_results = None
    payload = {"ok": result.ok, "status": result.status, "message": result.message}
    if client_results is not None:
        payload["client_ok"] = all(r["ok"] for r in client_results.values())
        payload["client"] = client_results
    return JSONResponse(payload)


def _model_url_candidates(base_url: str, api_key: str, wire: str) -> list[tuple[str, dict[str, str]]]:
    if wire == "responses":
        headers = {"authorization": f"Bearer {api_key}"}
    else:
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    parts = urlsplit(base_url)
    origin = f"{parts.scheme}://{parts.netloc}"
    urls = dict.fromkeys((f"{base_url}/models", f"{origin}/v1/models", f"{origin}/models"))
    return [(url, headers) for url in urls]


async def provider_models(request: Request):
    body, err = await _json_request(request)
    if err:
        return err
    base_url = str(body.get("base_url") or "").strip().rstrip("/")
    api_key = str(body.get("api_key") or "").strip()
    wire = body.get("wire") or "anthropic"
    if not base_url or not api_key:
        return _fail("base_url and api_key are required")

    client: httpx.AsyncClient = request.app.state.client
    errors: list[str] = []
    for url, headers in _model_url_candidates(base_url, api_key, wire):
        try:
            resp = await client.get(url, headers=headers, timeout=15.0)
        except Exception as exc:
            errors.append(f"{url}: {exc}")
            continue
        if resp.status_code != 200:
            errors.append(f"{url}: HTTP {resp.status_code}")
            continue
        try:
            data = resp.json()
        except ValueError:
            errors.append(f"{url}: not JSON")
            continue
        items = data.get("data") if isinstance(data, dict) else None
        if items is None and isinstance(data, dict):
            items = data.get("models")
        if not isinstance(items, list):
            errors.append(f"{url}: unexpected body")
            continue
        ids = [
            str(item.get("id") or item.get("name"))
            for item in items
            if isinstance(item, dict) and (item.get("id") or item.get("name"))
        ]
        if ids:
            return JSONResponse({"ok": True, "models": list(dict.fromkeys(ids))})
        errors.append(f"{url}: empty list")
    return JSONResponse({
        "ok": False,
        "models": [],
        "error": "; ".join(errors[-3:]) or "no model-list endpoint found",
    })


def _backup(config_path: str) -> str | None:
    source = db.db_path(config_path)
    if not os.path.exists(source):
        return None
    backup = f"{source}.backup-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')}"
    db.backup_db(source, backup)
    for old in sorted(glob.glob(f"{source}.backup-*"))[:-BACKUP_KEEP]:
        try:
            os.remove(old)
        except OSError:
            pass
    return backup


def _draft_sections(
    body: object, scope: str = "all",
) -> tuple[dict | None, list | None, JSONResponse | None]:
    if not isinstance(body, dict):
        return None, None, _fail("body must be a JSON object")
    providers = body.get("providers")
    routes = body.get("routes")
    if scope in ("all", "providers"):
        if not isinstance(providers, dict):
            return None, None, _fail("'providers' must be a JSON object")
    elif providers is not None and not isinstance(providers, dict):
        return None, None, _fail("'providers' must be a JSON object")
    if scope in ("all", "routes"):
        if not isinstance(routes, list):
            return None, None, _fail("'routes' must be a JSON array")
    elif routes is not None and not isinstance(routes, list):
        return None, None, _fail("'routes' must be a JSON array")
    if scope == "providers":
        routes = None
    elif scope == "routes":
        providers = None
    return providers, routes, None


async def draft_save(request: Request):
    path = _config_path(request)
    if not path:
        return _fail("server was started without a config path", 500)
    body, err = await _json_request(request)
    if err:
        return err
    if not isinstance(body, dict):
        return _fail("body must be a JSON object")
    providers = body.get("providers")
    routes = body.get("routes")
    if providers is None and routes is None:
        return _fail("'providers' or 'routes' is required")
    if providers is not None and not isinstance(providers, dict):
        return _fail("'providers' must be a JSON object")
    if routes is not None and not isinstance(routes, list):
        return _fail("'routes' must be a JSON array")
    profile = _profile_of(path)
    try:
        if providers is not None:
            db.set_draft(path, profile, "providers", providers)
        if routes is not None:
            db.set_draft(path, profile, "routes", routes)
    except Exception as exc:
        return _fail(f"failed to write draft: {exc}", 500)
    return JSONResponse({"ok": True})


async def draft_apply(request: Request):
    path = _config_path(request)
    if not path:
        return _fail("server was started without a config path", 500)
    body, err = await _json_request(request)
    if err:
        return err
    if not isinstance(body, dict):
        return _fail("body must be a JSON object")
    scope = body.get("scope") or "all"
    if scope not in ("all", "providers", "routes"):
        return _fail("scope must be 'all', 'providers' or 'routes'")
    providers, routes, err = _draft_sections(body, scope)
    if err:
        return err

    profile = _profile_of(path)
    try:
        if providers is not None:
            db.set_draft(path, profile, "providers", providers)
        if routes is not None:
            db.set_draft(path, profile, "routes", routes)
        data = read_raw_config(path)
    except Exception as exc:
        return _fail(f"failed to read config: {exc}", 500)
    if providers is not None:
        data["providers"] = providers
    if routes is not None:
        data["routes"] = routes
    data["config_version"] = CURRENT_CONFIG_VERSION

    try:
        parse_config_raw(data, path)
    except Exception as exc:
        return _fail(f"config rejected: {exc}", 400)

    try:
        backup = _backup(path)
        db.save_raw(path, data)
    except Exception as exc:
        return _fail(f"failed to write config: {exc}", 500)
    if providers is not None:
        db.delete_draft(path, profile, "providers")
    if routes is not None:
        db.delete_draft(path, profile, "routes")
    return JSONResponse({"ok": True, "backup": os.path.basename(backup) if backup else None})


async def draft_discard(request: Request):
    path = _config_path(request)
    if not path:
        return _fail("server was started without a config path", 500)
    body, err = await _json_request(request)
    if err:
        return err
    scope = body.get("scope") or "all" if isinstance(body, dict) else "all"
    if scope not in ("all", "providers", "routes"):
        return _fail("scope must be 'all', 'providers' or 'routes'")
    _remove_draft(path, scope)
    return JSONResponse({"ok": True})


def _client_key_conflict(base: str, profile: str, keys: list[str]) -> str | None:
    """Return the other profile that already owns one of these client keys.

    Client keys select a profile at request time, so the same key in two
    profiles would silently shadow one of them.
    """
    wanted = set(keys)
    if not wanted:
        return None
    for name in list_profiles(base):
        if name == profile:
            continue
        try:
            raw = db.load_raw(base, name)
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        for item in raw.get("client_keys") or []:
            k = item.get("key") if isinstance(item, dict) else item
            if isinstance(k, str) and k.strip() in wanted:
                return name
    return None


async def client_keys_list(request: Request) -> JSONResponse:
    path = _config_path(request)
    if not path:
        return _fail("server was started without a config path", 500)
    try:
        raw = read_raw_config(path)
    except Exception as exc:
        return _fail(f"failed to read config: {exc}", 500)
    entries = raw.get("client_keys") or []
    if not isinstance(entries, list):
        entries = []
    keys = []
    for item in entries:
        if isinstance(item, str):
            keys.append({"key": item})
        elif isinstance(item, dict):
            keys.append({k: item[k] for k in ("key", "name", "models", "targets") if k in item})
    return JSONResponse({
        "ok": True,
        "profile": getattr(request.app.state, "profile", ""),
        "path": os.path.abspath(db.db_path(path)),
        "client_keys": keys,
    })


async def client_keys_save(request: Request) -> JSONResponse:
    path = _config_path(request)
    if not path:
        return _fail("server was started without a config path", 500)
    body, err = await _json_request(request)
    if err:
        return err
    if not isinstance(body, dict) or not isinstance(body.get("client_keys"), list):
        return _fail("'client_keys' must be a JSON array")
    try:
        data = read_raw_config(path)
    except Exception as exc:
        return _fail(f"failed to read config: {exc}", 500)
    if body["client_keys"]:
        data["client_keys"] = body["client_keys"]
    else:
        data.pop("client_keys", None)
    data["config_version"] = CURRENT_CONFIG_VERSION

    try:
        parse_config_raw(data, path)
    except Exception as exc:
        return _fail(f"config rejected: {exc}", 400)
    keys = [
        (item.get("key") if isinstance(item, dict) else item)
        for item in (data.get("client_keys") or [])
    ]
    owner = _client_key_conflict(
        _base_path(request) or path,
        _profile_of(path),
        [k.strip() for k in keys if isinstance(k, str)],
    )
    if owner:
        return _fail(f"client key already used by profile {owner!r}", 409)
    try:
        backup = _backup(path)
        db.save_raw(path, data)
    except Exception as exc:
        return _fail(f"failed to write config: {exc}", 500)
    return JSONResponse({"ok": True, "backup": os.path.basename(backup) if backup else None})


def _color_pref(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    color = value.get("color")
    opacity = value.get("opacity")
    if not isinstance(color, str) or len(color) != 7 or not color.startswith("#"):
        return None
    try:
        int(color[1:], 16)
    except ValueError:
        return None
    if isinstance(opacity, bool) or not isinstance(opacity, (int, float)):
        return None
    if opacity < 0 or opacity > 100:
        return None
    return {"color": color.lower(), "opacity": int(round(opacity))}


def _position_pref(value: dict) -> dict | None:
    x, y = value.get("x"), value.get("y")
    if isinstance(x, bool) or isinstance(y, bool):
        return None
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return None
    if not math.isfinite(x) or not math.isfinite(y):
        return None
    if abs(x) > 1_000_000 or abs(y) > 1_000_000:
        return None
    return {"x": int(round(x)), "y": int(round(y))}


def _canvas_pref(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    routes, models = value.get("routes"), value.get("models")
    if not isinstance(routes, list) or not isinstance(models, list):
        return None
    if len(routes) > 5000 or len(models) > 5000:
        return None
    out_routes = []
    for item in routes:
        if not isinstance(item, dict):
            return None
        pattern = item.get("pattern")
        pos = _position_pref(item)
        if not isinstance(pattern, str) or pos is None:
            return None
        out_routes.append({"pattern": pattern, **pos})
    out_models = []
    for item in models:
        if not isinstance(item, dict):
            return None
        route, provider, model = item.get("route"), item.get("provider"), item.get("model")
        pos = _position_pref(item)
        if not all(isinstance(v, str) for v in (route, provider, model)) or pos is None:
            return None
        out_models.append({
            "route": route, "provider": provider, "model": model, **pos,
        })
    return {"routes": out_routes, "models": out_models}


def _sanitize_ui(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    ui = {}
    if "palette_width" in value:
        width = value.get("palette_width")
        if (
            isinstance(width, bool)
            or not isinstance(width, (int, float))
            or not 120 <= width <= 2000
        ):
            return None
        ui["palette_width"] = int(round(width))
    for key in ("route_bg", "model_bg"):
        if key in value:
            pref = _color_pref(value.get(key))
            if pref is None:
                return None
            ui[key] = pref
    if "canvas" in value:
        canvas = _canvas_pref(value.get("canvas"))
        if canvas is None:
            return None
        ui["canvas"] = canvas
    if "collapsed_providers" in value:
        names = value.get("collapsed_providers")
        if (
            not isinstance(names, list)
            or len(names) > 5000
            or not all(isinstance(n, str) for n in names)
        ):
            return None
        ui["collapsed_providers"] = list(dict.fromkeys(names))
    return ui


async def ui_save(request: Request):
    path = _config_path(request)
    if not path:
        return _fail("server was started without a config path", 500)
    body, err = await _json_request(request)
    if err:
        return err
    if not isinstance(body, dict):
        return _fail("body must be a JSON object")
    ui = _read_ui(path)
    if "palette_width" in body:
        width = body.get("palette_width")
        if isinstance(width, bool) or not isinstance(width, (int, float)):
            return _fail("'palette_width' must be a number")
        if width < 120 or width > 2000:
            return _fail("'palette_width' must be between 120 and 2000")
        ui["palette_width"] = int(round(width))
    for key in ("route_bg", "model_bg"):
        if key in body:
            pref = _color_pref(body.get(key))
            if pref is None:
                return _fail(f"'{key}' must be {{'color': '#rrggbb', 'opacity': 0-100}}")
            ui[key] = pref
    if "canvas" in body:
        canvas = _canvas_pref(body.get("canvas"))
        if canvas is None:
            return _fail("'canvas' must be {'routes': [...], 'models': [...]} with numeric x/y")
        ui["canvas"] = canvas
    if "collapsed_providers" in body:
        names = body.get("collapsed_providers")
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            return _fail("'collapsed_providers' must be a list of provider names")
        ui["collapsed_providers"] = list(dict.fromkeys(names))
    try:
        db.set_pref(path, _profile_of(path), "ui", ui)
    except Exception as exc:
        return _fail(f"failed to save ui preferences: {exc}", 500)
    return JSONResponse({"ok": True, "ui": ui})


async def stats_snapshot(request: Request):
    stats = getattr(request.app.state, "stats", None)
    if stats is None:
        return JSONResponse({"ok": True, "routes": {}})
    config = getattr(request.app.state, "config", None)
    patterns = [r.pattern.pattern for r in getattr(config, "routes", [])]
    profile = getattr(request.app.state, "profile", "")
    labels = {ck.fingerprint: ck.label for ck in getattr(config, "client_keys", [])}

    def _relabel(rows):
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("key"), str):
                row["key"] = labels.get(row["key"], row["key"])
        return rows

    routes = stats.snapshot(profile, patterns)
    for entry in routes.values():
        for data in entry.values():
            if isinstance(data, dict) and isinstance(data.get("keys"), list):
                _relabel(data["keys"])
    totals = {
        period: _relabel(rows) for period, rows in stats.key_totals(profile).items()
    }
    return JSONResponse({"ok": True, "routes": routes, "keys": totals})


async def stats_day(request: Request):
    stats = getattr(request.app.state, "stats", None)
    if stats is None:
        return JSONResponse({"ok": True, "models": [], "hours": []})
    pattern = request.query_params.get("pattern", "")
    day = request.query_params.get("day", "")
    profile = getattr(request.app.state, "profile", "")
    return JSONResponse({"ok": True, **stats.day_hours(profile, pattern, day)})


async def stats_clear(request: Request):
    body, err = await _json_request(request)
    if err:
        return err
    if not isinstance(body, dict):
        return _fail("body must be a JSON object")
    stats = getattr(request.app.state, "stats", None)
    if stats is not None:
        stats.clear(getattr(request.app.state, "profile", ""))
    return JSONResponse({"ok": True})


def _base_path(request: Request) -> str | None:
    return getattr(request.app.state, "base_config_path", None) or _config_path(request)


async def profiles_list(request: Request):
    active = getattr(request.app.state, "profile", "")
    base = _base_path(request)
    names = list_profiles(base) if base else []
    profiles = [{"name": name} for name in names]
    return JSONResponse({"ok": True, "active": active, "profiles": profiles})


def _reload_effective(request: Request) -> JSONResponse | None:
    reload_fn = getattr(request.app.state, "reload_effective", None)
    if reload_fn is None:
        return _fail("server does not support live profile switching", 500)
    if not reload_fn():
        return _fail("failed to load the selected profile config", 500)
    return None


async def profiles_switch(request: Request):
    body, err = await _json_request(request)
    if err:
        return err
    if not isinstance(body, dict):
        return _fail("body must be a JSON object")
    base = _base_path(request)
    if not base:
        return _fail("server was started without a config path", 500)
    name = body.get("name")
    if not isinstance(name, str):
        return _fail("'name' must be a string")
    if name not in list_profiles(base):
        return _fail(f"unknown profile {name!r}")
    set_active(base, name)
    err = _reload_effective(request)
    if err:
        return err
    return JSONResponse({"ok": True, "active": name})


async def profiles_new(request: Request):
    path = _config_path(request)
    if not path:
        return _fail("server was started without a config path", 500)
    body, err = await _json_request(request)
    if err:
        return err
    if not isinstance(body, dict):
        return _fail("body must be a JSON object")
    try:
        name = validate_name(str(body.get("name") or ""))
    except ValueError as exc:
        return _fail(str(exc))
    base = _base_path(request)
    if not base:
        return _fail("server was started without a config path", 500)
    if name in list_profiles(base):
        return _fail(f"profile {name!r} already exists")
    try:
        raw = read_raw_config(path)
    except Exception as exc:
        return _fail(f"failed to read current config: {exc}", 500)
    save_profile(base, name, raw)
    set_active(base, name)
    err = _reload_effective(request)
    if err:
        return err
    return JSONResponse({"ok": True, "active": name})


async def profiles_rename(request: Request):
    body, err = await _json_request(request)
    if err:
        return err
    if not isinstance(body, dict):
        return _fail("body must be a JSON object")
    old = body.get("name")
    new = body.get("new_name")
    if not isinstance(old, str) or not isinstance(new, str):
        return _fail("'name' and 'new_name' must be strings")
    base = _base_path(request)
    if not base:
        return _fail("server was started without a config path", 500)
    if old not in list_profiles(base):
        return _fail(f"unknown profile {old!r}")
    try:
        rename_profile(base, old, new)
    except (ValueError, FileExistsError, FileNotFoundError) as exc:
        return _fail(str(exc))
    if getattr(request.app.state, "profile", None) == old:
        err = _reload_effective(request)
        if err:
            return err
    return JSONResponse({"ok": True, "name": new})


async def profiles_delete(request: Request):
    body, err = await _json_request(request)
    if err:
        return err
    if not isinstance(body, dict):
        return _fail("body must be a JSON object")
    name = body.get("name")
    if not isinstance(name, str):
        return _fail("'name' must be a string")
    base = _base_path(request)
    if not base:
        return _fail("server was started without a config path", 500)
    names = list_profiles(base)
    if name not in names:
        return _fail(f"unknown profile {name!r}")
    remaining = [p for p in names if p != name]
    if not remaining:
        return _fail("cannot delete the last profile")
    db.delete_profile(base, name)
    if getattr(request.app.state, "profile", None) == name:
        set_active(base, remaining[0])
        err = _reload_effective(request)
        if err:
            return err
        return JSONResponse({"ok": True, "active": remaining[0]})
    return JSONResponse({"ok": True})


async def profiles_export(request: Request):
    body, err = await _json_request(request)
    if err:
        return err
    if not isinstance(body, dict):
        return _fail("body must be a JSON object")
    name = body.get("name")
    password = body.get("password") or ""
    if not isinstance(name, str) or not isinstance(password, str):
        return _fail("'name' and 'password' are required")
    base = _base_path(request)
    if not base:
        return _fail("server was started without a config path", 500)
    if name not in list_profiles(base):
        return _fail(f"unknown profile {name!r}")
    try:
        raw = read_profile(base, name)
    except Exception as exc:
        return _fail(f"failed to read profile: {exc}", 500)
    payload = dict(raw)
    payload.pop("config_version", None)
    ui = db.get_pref(base, name, "ui", None)
    if isinstance(ui, dict):
        payload["ui"] = ui
    payload["profile_name"] = name
    payload["profile_id"] = db.profile_id(base, name)
    payload["format_version"] = EXPORT_VERSION
    payload["exported_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    if password:
        try:
            data = encrypt_profile(payload, password)
        except Exception as exc:
            return _fail(f"failed to encrypt: {exc}", 500)
        filename = f"{name}.flexgate-profile"
    else:
        # empty password = plaintext JSON backup (import reads it as YAML too)
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        filename = f"{name}.json"
    return JSONResponse({
        "ok": True,
        "filename": filename,
        "data_b64": base64.b64encode(data).decode("ascii"),
    })


async def profiles_import(request: Request):
    body, err = await _json_request(request)
    if err:
        return err
    if not isinstance(body, dict):
        return _fail("body must be a JSON object")
    password = body.get("password")
    data_b64 = body.get("data_b64")
    if not isinstance(password, str) or not isinstance(data_b64, str):
        return _fail("'password' and 'data_b64' are required")
    try:
        data = base64.b64decode(data_b64, validate=True)
    except Exception:
        return _fail("'data_b64' is not valid base64")
    try:
        payload = decrypt_profile(data, password)
    except ValueError as exc:
        return _fail(str(exc))
    export_name = payload.pop("profile_name", None)
    payload.pop("exported_at", None)
    format_version = payload.pop("format_version", None)
    export_id = payload.pop("profile_id", None)
    ui = payload.pop("ui", None)
    if isinstance(format_version, int) and format_version > EXPORT_VERSION:
        return _fail("this export was written by a newer flexgate", 400)
    if ui is not None:
        ui = _sanitize_ui(ui)
        if ui is None:
            return _fail("export has invalid ui preferences", 400)
    name = body.get("name")
    if name is None:
        if not isinstance(export_name, str) or not export_name:
            return _fail("the export has no usable profile name; pass 'name'")
        name = export_name
    name = str(name)
    try:
        name = validate_name(name)
    except ValueError as exc:
        return _fail(str(exc))
    base = _base_path(request)
    if not base:
        return _fail("server was started without a config path", 500)
    existed = db.exists(base, name)
    if existed and body.get("overwrite") is not True:
        return JSONResponse(
            {
                "ok": False,
                "error": f"profile {name!r} already exists",
                "name": name,
                "exists": True,
            },
            status_code=409,
        )
    try:
        imported_cfg = parse_config_raw(payload, name)
    except Exception as exc:
        return _fail(f"config rejected: {exc}", 400)
    owner = _client_key_conflict(base, name, [ck.key for ck in imported_cfg.client_keys])
    if owner:
        return _fail(f"client key already used by profile {owner!r}", 409)
    save_profile(base, name, payload)
    if not existed and isinstance(export_id, int):
        db.adopt_profile_id(base, name, export_id)
    if ui is not None:
        db.set_pref(base, name, "ui", ui)
    active = getattr(request.app.state, "profile", "")
    if name == active:
        err = _reload_effective(request)
        if err:
            return err
    return JSONResponse({
        "ok": True,
        "name": name,
        "id": db.profile_id(base, name),
        "active": name == active,
    })


def _unlink(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>flexgate 配置 v{{FLEXGATE_VERSION}}</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--fg:#1f2328;--dim:#6b7280;--line:#e5e7eb;
--accent:#2563eb;--ok:#0f9d58;--bad:#d93025;--off:#fdecea;--chip:#eef2ff;
--tab-bg:#e4e9ef;--route-bg:rgba(250,204,21,.3);--model-bg:rgba(250,204,21,.3)}
@media (prefers-color-scheme:dark){:root{--bg:#111417;--card:#1a1e23;--fg:#e6e8eb;
--dim:#9aa4af;--line:#2c3238;--accent:#4f8ff7;--ok:#34c759;--bad:#ff6b6b;
--off:#3a1f1f;--chip:#1e2a3a;--tab-bg:#2b323a}}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 -apple-system,"Segoe UI",Roboto,"Helvetica Neue",sans-serif;
background:var(--bg);color:var(--fg)}
header{position:sticky;top:0;z-index:5;display:flex;align-items:center;gap:12px;
padding:12px 20px;background:var(--card);border-bottom:1px solid var(--line)}
header h1{font-size:16px;margin:0;font-weight:600}
header h1 .version{font-size:12px;font-weight:400;color:var(--dim);margin-left:6px}
.profile-bar{margin-left:auto;display:flex;align-items:center;gap:6px;font-size:12px;color:var(--dim)}
.profile-bar select{font-size:12px;padding:3px 6px;max-width:180px}
.profile-bar button{font-size:12px;padding:3px 8px}
#status{margin-left:auto;text-align:right}
main{padding:12px 16px 16px;width:100%}
button{font:inherit;padding:6px 12px;border:1px solid var(--line);border-radius:8px;
background:var(--card);color:var(--fg);cursor:pointer;transition:border-color .12s,background .12s,box-shadow .12s}
button:hover:not(:disabled){border-color:var(--accent)}
button:disabled{opacity:.5;cursor:not-allowed}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button.primary:hover:not(:disabled){filter:brightness(1.05)}
button.danger{color:var(--bad)}
button.dlg-danger{background:var(--bad);border-color:var(--bad);color:#fff}
button.dlg-danger:hover:not(:disabled){border-color:var(--bad);filter:brightness(1.05)}
button.tiny{padding:2px 8px;line-height:1.2}
@keyframes apply-breathe{
  0%,100%{border-color:var(--accent);box-shadow:0 0 0 0 rgba(37,99,235,.55)}
  50%{border-color:var(--accent);box-shadow:0 0 0 6px rgba(37,99,235,0)}
}
button.needs-apply{border-color:var(--accent);animation:apply-breathe 1.4s ease-in-out infinite}
@media (prefers-reduced-motion:reduce){
  button.needs-apply{animation:none;outline:2px solid var(--accent);outline-offset:1px}
}
input,select,textarea{font:inherit;padding:6px 9px;border:1px solid var(--line);border-radius:8px;
background:var(--card);color:var(--fg)}
textarea{width:100%;min-height:90px;resize:vertical;font-family:ui-monospace,Menlo,monospace;font-size:13px}
#providers{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(460px,100%),1fr));gap:14px;align-items:start}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px;
box-shadow:0 1px 3px rgba(0,0,0,.05)}
.card-head{display:flex;align-items:center;gap:8px;margin-bottom:12px;flex-wrap:wrap}
.card-title{display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-width:0}
.card-head .spacer{flex:1}
.card-head b{font-size:15px}
.card-actions{display:flex;gap:6px;flex:none}
.card-actions button{padding:4px 10px;font-size:13px}
.tag{font-size:11px;color:var(--dim);border:1px solid var(--line);border-radius:999px;padding:2px 8px;white-space:nowrap}
.pgrid{display:grid;grid-template-columns:88px minmax(0,1fr);column-gap:14px;row-gap:10px;align-items:start}
.plabel{color:var(--dim);font-size:12px;text-align:right;line-height:26px;white-space:nowrap}
.pval{min-width:0;line-height:26px;font-size:13px}
.purl code{word-break:break-all}
.pmeta{color:var(--dim);font-size:12px;margin-left:8px}
.chips{display:flex;flex-wrap:wrap;gap:4px;line-height:1.6}
code{font-family:ui-monospace,Menlo,monospace;font-size:13px}
.dim{color:var(--dim)}
.chip{background:var(--chip);border:1px solid var(--line);border-radius:999px;padding:1px 8px;font-size:12px;line-height:1.6;white-space:nowrap}
.testctl{display:flex;flex-wrap:wrap;gap:6px;align-items:center;line-height:1.4}
.testctl .tpsel{flex:1 1 180px;min-width:150px;max-width:100%;padding:4px 8px;font-size:13px}
.testctl button{padding:4px 10px;font-size:13px}
.testres{display:grid;gap:5px;margin-top:8px}
.tres{display:grid;grid-template-columns:minmax(70px,auto) minmax(0,1fr);gap:8px;align-items:baseline;
background:var(--chip);border-radius:7px;padding:5px 9px;line-height:1.4}
.tres .tres-model{font-family:ui-monospace,Menlo,monospace;font-size:12px;color:var(--dim);
overflow-wrap:anywhere}
.tres .res-ok,.tres .res-bad{margin-top:0}
.targets{margin:6px 0}
.trow{display:flex;align-items:center;gap:8px;padding:6px 0;border-top:1px dashed var(--line)}
.trow.off{background:var(--off);border-radius:6px;padding-left:6px;opacity:.75}
.trow .tmodel{flex:1}
.sw{display:flex;align-items:center;gap:4px;font-size:12px;color:var(--dim);min-width:64px}
.addrow{display:flex;gap:8px;margin-top:10px;padding-top:10px;border-top:1px solid var(--line)}
.addrow input{flex:1}
.pattern{font-family:ui-monospace,Menlo,monospace;flex:1;font-size:13px}
.warn{color:var(--bad);font-size:12px;margin-top:6px}
.res-bad{color:var(--bad);font-size:12px;line-height:1.35;margin-top:3px;word-break:break-word;white-space:pre-wrap}
.res-ok{color:var(--ok);font-size:12px;line-height:1.35;margin-top:3px;word-break:break-word;white-space:pre-wrap}
.empty{color:var(--dim);padding:8px 0}
.toolbar{display:flex;justify-content:flex-end;gap:8px;margin:4px 0}
#status{font-size:12px;color:var(--dim)}
#status.err{color:var(--bad)}
dialog{border:1px solid var(--line);border-radius:14px;background:var(--card);color:var(--fg);
padding:20px;width:min(560px,92vw)}
dialog::backdrop{background:rgba(0,0,0,.4)}
dialog h3{margin:0 0 12px;font-size:15px}
dialog label{display:block;margin:10px 0 2px;color:var(--dim);font-size:12px}
dialog .field{display:flex;gap:8px;align-items:center;margin-top:14px}
#app-dialog{width:min(420px,92vw)}
#app-dialog-msg{white-space:pre-wrap;line-height:1.6;font-size:13px}
dialog input[type=text],dialog select{width:100%}
#client-keys-dialog{width:min(880px,96vw)}
.ck-context{display:grid;gap:3px;padding:10px 12px;margin-bottom:12px;border:1px solid var(--line);
border-radius:10px;background:var(--chip);font-size:12px;line-height:1.5}
.ck-context code{word-break:break-all}
.ck-addrow{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px;align-items:center}
.ck-addrow input{width:100%;min-width:0}
.ck-addrow button{white-space:nowrap}
.ck-table-wrap{margin-top:14px;border:1px solid var(--line);border-radius:10px;overflow:hidden}
.ck-table{width:100%;border-collapse:collapse;table-layout:fixed}
.ck-table th{font-size:11px;font-weight:600;color:var(--dim);text-align:left;padding:8px 10px;
background:var(--chip);border-bottom:1px solid var(--line)}
.ck-table th:first-child{width:140px}
.ck-table th:nth-child(3),.ck-table td:nth-child(3){width:44px;text-align:right}
.ck-table th:nth-child(4),.ck-table td:nth-child(4){width:84px;text-align:right}
.ck-table th:last-child,.ck-table td:last-child{width:72px;text-align:right}
.ck-table td{padding:8px 10px;border-top:1px solid var(--line);vertical-align:middle;font-size:13px}
.ck-table tbody tr:first-child td{border-top:none}
.ck-name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:500}
.ck-keycell{display:flex;align-items:center;gap:8px;min-width:0}
.ck-mask{font-family:ui-monospace,Menlo,monospace;color:var(--dim);letter-spacing:.05em;cursor:pointer;user-select:none}
.ck-mask.revealed{color:var(--fg);letter-spacing:0;white-space:nowrap;user-select:text;cursor:text}
.ck-empty{text-align:center;color:var(--dim);padding:18px 10px;font-size:12px}
.ck-table td button{padding:3px 9px;font-size:12px;white-space:nowrap}
.frow{display:flex;gap:8px;margin-top:16px;justify-content:flex-end}
.cv-wrap{display:flex;gap:0;height:calc(100vh - 100px);min-height:520px}
#palette{width:230px;flex:none;background:var(--card);border:1px solid var(--line);
border-radius:12px;padding:10px;overflow:hidden;display:flex;flex-direction:column}
#pal-splitter{flex:none;width:12px;cursor:col-resize;position:relative;touch-action:none}
#pal-splitter::after{content:"";position:absolute;left:5px;top:0;bottom:0;width:2px;
border-radius:1px;background:var(--line)}
#pal-splitter:hover::after,#pal-splitter.dragging::after{background:var(--accent)}
.palette-head{flex:none;display:flex;align-items:center;flex-wrap:wrap;gap:4px 6px;margin-bottom:8px}
.palette-title{flex:1 1 140px;min-width:0;font-weight:600;font-size:13px}
#apply-providers,#add-provider{flex:none;padding:3px 8px;font-size:11px}
#palette-list{flex:1;min-height:0;overflow:auto;padding-right:2px}
.pgroup{margin-bottom:8px;padding:6px 7px;border:1px solid var(--line);border-radius:10px;
background:var(--card)}
.pgroup-head{display:flex;align-items:center;gap:4px;min-width:0}
.pgroup-name{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
font-size:12px;font-weight:600}
.pgroup-actions{display:flex;gap:3px;flex:none}
.pgroup-meta{font-size:10px;color:var(--dim);margin:1px 0 5px;overflow:hidden;
text-overflow:ellipsis;white-space:nowrap}
.pmini{padding:1px 5px;font-size:10px;line-height:1.4;border-radius:5px}
.pmini.danger{background:var(--bad);border-color:var(--bad);color:#fff}
.pmini.danger:hover:not(:disabled){background:var(--bad);border-color:var(--bad);filter:brightness(1.08)}
.pitem-wrap{margin:4px 0}
.pitem{display:flex;align-items:center;gap:4px;padding:4px 6px;border:1px solid var(--line);
border-radius:8px;background:var(--chip);font-size:12px;font-family:ui-monospace,Menlo,monospace;
cursor:grab;min-width:0}
.pitem:hover{border-color:var(--accent)}
.pitem:active{cursor:grabbing}
.pitem-name{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pitem-err{font-size:10px;color:var(--bad);line-height:1.3;margin:2px 2px 0;
overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;word-break:break-word}
.pres{font-size:11px;flex:none}
.pres-ok{color:var(--ok)}
.pres-bad{color:var(--bad)}
.ptest{flex:none;padding:1px 5px;font-size:10px;line-height:1.4;border-radius:5px}
#canvas{position:relative;flex:1;overflow:hidden;background:var(--card);
border:1px solid var(--line);border-radius:12px;cursor:grab;
background-image:radial-gradient(var(--line) 1px,transparent 1px);background-size:20px 20px}
#canvas.panning{cursor:grabbing}
.cv-toolbar{position:absolute;top:8px;left:8px;right:8px;z-index:3;display:flex;gap:10px;
align-items:center;flex-wrap:wrap;background:var(--card);border:1px solid var(--line);
border-radius:8px;padding:4px 8px;font-size:12px}
.cv-group{display:flex;align-items:center;gap:6px}
.cv-group + .cv-group{padding-left:10px;border-left:1px solid var(--line)}
.cv-group.grp-test,.cv-group.grp-stats,.cv-group.grp-help{padding:3px 8px;border-radius:8px}
.cv-group.grp-test{background:rgba(37,99,235,.08);border:1px solid rgba(37,99,235,.28)}
.cv-group.grp-stats{background:rgba(217,119,6,.12);border:1px solid rgba(217,119,6,.32)}
.cv-group.grp-help{background:var(--chip);border:1px solid var(--line);margin-left:0;flex:1;justify-content:flex-end;min-width:0}
.cv-float{position:absolute;top:50px;right:8px;z-index:3;display:flex;gap:6px;align-items:center}
.cv-float button{font-size:11px;padding:3px 7px;background:var(--card);
box-shadow:0 2px 6px rgba(0,0,0,.12)}
.z-slider{display:flex;align-items:center;gap:6px;height:26px;padding:0 7px;
background:var(--card);border:1px solid var(--line);border-radius:8px;
box-shadow:0 2px 6px rgba(0,0,0,.12)}
#z-slider{width:78px;margin:0;accent-color:var(--accent);cursor:pointer}
#z-val{font-size:11px;min-width:34px;text-align:right}
#cv-hint{margin-left:8px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--dim);font-size:11px}
#world{position:absolute;left:0;top:0;width:0;height:0;transform-origin:0 0}
#edges{position:absolute;left:0;top:0;width:1px;height:1px;overflow:visible;z-index:1;pointer-events:none}
#edges .edge{fill:none;stroke:var(--accent);stroke-width:2;opacity:.75}
#edges .edge.off{stroke:var(--dim);stroke-dasharray:6 4;opacity:.55}
#edges .edge-hit{fill:none;stroke:transparent;stroke-width:14;pointer-events:stroke;cursor:pointer}
#edges .eg:hover .edge{stroke:var(--bad);stroke-width:3;opacity:1}
#temp-edge{fill:none;stroke:var(--accent);stroke-width:2;stroke-dasharray:5 4;pointer-events:none}
#nodes{position:absolute;left:0;top:0;z-index:2}
.cnode{position:absolute;background:var(--card);border:1px solid var(--line);border-radius:10px;
box-shadow:0 2px 8px rgba(0,0,0,.08);cursor:grab;user-select:none}
.cnode.route{width:230px;padding:10px;background:var(--route-bg)}
.cnode.route.linking{border-color:var(--accent);box-shadow:0 0 0 3px var(--chip)}
.cnode.model{width:max-content;min-width:240px;max-width:340px;padding:8px 12px;background:var(--model-bg)}
.mcheck{display:flex;gap:12px;margin:4px 2px 0}
.mcheck>span{flex:0 1 auto;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mcheck .res-ok,.mcheck .res-bad,.mcheck .res-idle{margin-top:0;font-size:11px}
.mcheck .res-idle{color:var(--dim)}
.cnode.model.off{background:var(--off);opacity:.75}
.cnode.model .pdis-line{display:none}
.cnode.model.pdis{min-width:0;padding:5px 10px}
.cnode.model.pdis>*:not(.pdis-line){display:none}
.cnode.model.pdis .pdis-line{display:block;white-space:nowrap;font-size:12px;color:var(--dim)}
.eye-btn{display:inline-flex;align-items:center;padding:2px 6px}
.pgroup.off .pgroup-name,.pgroup.off .pitem-name{color:var(--dim);text-decoration:line-through}
.pgroup.collapsed .pgroup-meta,.pgroup.collapsed .pitem-wrap{display:none}
.node-head{display:flex;align-items:center;gap:6px;margin-bottom:6px}
.node-head b{font-size:12px;color:var(--dim);font-weight:600}
.node-head .spacer{flex:1}
.route-tok{font-size:11px;color:var(--dim);font-variant-numeric:tabular-nums}
.nstat-row{display:flex;align-items:center;gap:6px;margin-top:6px;font-size:11px}
.route-tok-label{color:var(--dim)}
#stats-dialog{width:min(1000px,96vw)}
.stats-controls{display:flex;gap:14px;align-items:center;margin-bottom:10px;font-size:12px}
.stats-controls label{display:flex;align-items:center;gap:4px;cursor:pointer}
.stats-hint{color:var(--dim);font-size:11px;margin-left:auto}
#stats-body{max-height:70vh;overflow:auto;font-size:12px}
.stats-block{margin-bottom:16px}
.stats-pat{font-weight:600;margin-bottom:4px}
.stat-svg{display:block;width:100%;height:auto;cursor:grab;user-select:none;touch-action:none}
.stat-svg:active{cursor:grabbing}
.stat-axis-label{font-size:10px;fill:var(--dim)}
.stat-line{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round;pointer-events:stroke}
.stat-legend{display:flex;flex-wrap:wrap;gap:10px;margin-top:6px;font-size:11px;color:var(--dim)}
.stat-swatch{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:4px}
.stat-tip{position:fixed;z-index:1000;background:var(--fg);color:var(--bg);padding:8px 12px;border-radius:6px;pointer-events:none;font-size:11px;line-height:1.7}
.stat-tip .stat-tip-date{color:var(--dim);margin-bottom:2px}
.stat-tip table{border-collapse:collapse}
.stat-tip td{padding:1px 10px 1px 0;white-space:nowrap}
.stat-tip td:first-child{opacity:.6}
.port{width:14px;height:14px;border-radius:50%;background:var(--accent);border:2px solid var(--card);
position:absolute;right:-8px;top:50%;transform:translateY(-50%);cursor:crosshair}
.port:hover{box-shadow:0 0 0 4px var(--chip)}
.npattern{width:100%;font-family:ui-monospace,Menlo,monospace;font-size:13px;padding:4px 6px}
.nfavor{width:100%;margin-top:4px;font-size:12px;padding:3px 6px;color:var(--dim)}
.nstrategy-row{display:flex;gap:6px;align-items:center;margin-top:6px}
.nstrategy{flex:1;min-width:0;font-size:12px;padding:4px 6px}
.help-btn{padding:3px 8px;font-size:12px;border-radius:8px}
.color-row{display:flex;align-items:center;gap:10px;margin-top:6px}
.color-row input[type=color]{width:48px;height:30px;padding:2px}
.color-row input[type=range]{flex:1;margin:0;accent-color:var(--accent)}
.color-row span{width:42px;text-align:right;font-size:12px;color:var(--dim)}
.mhead{display:flex;align-items:center;gap:6px;margin-bottom:4px}
.mname{flex:1;min-width:0;font-family:ui-monospace,Menlo,monospace;font-size:12px;word-break:break-all}
.mprov{display:flex;align-items:center;gap:6px;margin-top:4px;min-width:0}
.mprov-text{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:11px;color:var(--dim)}
.mord{font-size:11px;color:var(--dim);white-space:nowrap;flex:none}
.mweight{display:flex;align-items:center;gap:6px;margin-top:4px;font-size:11px;color:var(--dim)}
.mweight input{width:72px;font-size:12px;padding:2px 4px}
.mlast{font-size:11px;color:var(--dim);font-variant-numeric:tabular-nums;white-space:nowrap}
.mnext{font-size:11px;color:var(--ok);font-weight:600;white-space:nowrap}
.mprov .sw{min-width:0;flex:none;margin-left:auto}
.ord-btns{display:inline-flex;gap:3px;flex:none}
.ord-btn{width:21px;height:21px;padding:0;border-radius:6px;font-size:12px;font-weight:700;line-height:19px;
text-align:center;box-shadow:0 1px 2px rgba(0,0,0,.15)}
.ord-btn.up{background:#16a34a;border-color:#15803d;color:#fff}
.ord-btn.up:hover:not(:disabled){background:#15803d;border-color:#166534}
.ord-btn.down{background:#ea580c;border-color:#c2410c;color:#fff}
.ord-btn.down:hover:not(:disabled){background:#c2410c;border-color:#9a3412}
.ord-btn:disabled{background:var(--tab-bg);border-color:var(--line);color:var(--dim);
box-shadow:none;opacity:.55;cursor:not-allowed}
.help-list p{margin:8px 0}
.btn-x{border:none;background:none;padding:0 4px;color:var(--dim);font-size:14px;line-height:1}
.btn-x:hover{color:var(--bad)}
#admin-gate{position:fixed;inset:0;z-index:9999;display:none;align-items:center;justify-content:center;background:var(--bg,#111);color:var(--fg,#eee)}
#admin-gate.open{display:flex}
#admin-gate .gate-box{width:min(360px,90vw);padding:24px;border:1px solid var(--border,#444);border-radius:10px;background:var(--panel,#1a1a1a);display:flex;flex-direction:column;gap:10px}
#admin-gate input{padding:8px;font-size:14px}
#admin-gate .gate-msg{font-size:13px;color:var(--bad,#e55);min-height:16px}
</style>
</head>
<body>
<div id="admin-gate">
  <div class="gate-box">
    <h2 id="admin-gate-title">管理员登录</h2>
    <div id="admin-gate-desc" class="dim"></div>
    <input id="admin-gate-pass" type="password" autocomplete="current-password" placeholder="密码">
    <input id="admin-gate-pass2" type="password" autocomplete="new-password" placeholder="再次输入密码" hidden>
    <button id="admin-gate-submit" type="button" class="primary">登录</button>
    <div id="admin-gate-msg" class="gate-msg"></div>
  </div>
</div>
<header>
  <h1>flexgate 配置 <span class="version">v{{FLEXGATE_VERSION}}</span></h1>
  <span id="status"></span>
  <div class="profile-bar">
    <button id="client-keys-open" type="button" title="管理当前 profile 的客户端 API key">客户端 API key</button>
    <label for="profile-select">Profile</label>
    <select id="profile-select" title="切换 profile（整套 providers/路由，含 API key）"></select>
    <button id="profile-new" type="button" title="把当前配置复制成新 profile 并切换">新建</button>
    <button id="profile-import" type="button" title="导入 .flexgate-profile 或明文 YAML">导入</button>
    <button id="profile-export" type="button" title="导出当前或指定 profile（密码加密）">导出</button>
    <button id="profile-rename" type="button" title="重命名当前选中的 profile">改名</button>
    <button id="profile-delete" type="button" title="删除当前选中的 profile">删除</button>
  </div>
</header>
<main>
  <div class="cv-wrap">
    <aside id="palette">
      <div class="palette-head">
        <div class="palette-title">Providers / 模型 <span class="dim">（拖到画布）</span></div>
        <button id="add-provider" type="button">＋ 添加 provider</button>
        <button id="apply-providers" type="button" class="primary" disabled>应用</button>
      </div>
      <div id="palette-list"></div>
    </aside>
    <div id="pal-splitter" title="拖动调整模型列表宽度"></div>
    <div id="canvas">
      <div class="cv-toolbar">
        <div class="cv-group">
          <button id="add-route" type="button">＋ 添加路由</button>
        </div>
        <div class="cv-group grp-test">
          <button id="global-test" type="button">测试所有路由</button>
          <button id="apply-routes" type="button" class="primary" disabled>应用路由</button>
        </div>
        <div class="cv-group grp-stats">
          <button id="global-stats" type="button">统计</button>
        </div>
        <div class="cv-group grp-help">
          <button class="help-btn" type="button" data-act="strategy-help" title="路由策略帮助">路由策略帮助</button>
          <span id="cv-hint">左侧拖模型到画布；拖路由带模型（Shift 只拖路由）；平移空白处、滚轮缩放；点线断开；卡片 ↑↓ 调整顺序</span>
        </div>
      </div>
      <div class="cv-float">
        <label class="z-slider" title="缩放（50%–200%）">
          <input id="z-slider" type="range" min="0" max="4" step="1" value="1">
          <span id="z-val">100%</span>
        </label>
        <button id="z-reset" type="button" title="重置视图">重置视图</button>
        <button id="auto-layout" type="button" title="自动布局">自动布局</button>
        <button id="ui-settings-open" type="button" title="颜色与透明度设置">设置</button>
      </div>
      <div id="world">
        <svg id="edges"><g id="edges-g"></g><path id="temp-edge"></path></svg>
        <div id="nodes"></div>
      </div>
    </div>
  </div>
</main>

<dialog id="profile-dialog">
  <h3 id="pd-title">新建 profile</h3>
  <div id="pd-new">
    <label>名称（1-32 个字母/数字/_/-，不能用 default）</label>
    <input id="pd-name" type="text" spellcheck="false" autocomplete="off">
    <p class="dim">把当前 profile 的配置（含 API key）复制成新 profile 并切换过去。</p>
  </div>
  <div id="pd-import" hidden>
    <label>名称（留空则用导出文件里的名字）</label>
    <input id="pd-import-name" type="text" spellcheck="false" autocomplete="off">
    <label>密码（解密 .flexgate-profile；明文 YAML/JSON 随便填）</label>
    <input id="pd-import-password" type="password" autocomplete="off">
    <label>文件（.flexgate-profile 或明文 .yaml）</label>
    <input id="pd-import-file" type="file" accept=".flexgate-profile,.yaml,.yml">
  </div>
  <div id="pd-export" hidden>
    <label>导出哪个 profile</label>
    <select id="pd-export-select"></select>
    <label>密码（导入方凭同一密码解密；留空则导出明文 JSON，含 API key）</label>
    <input id="pd-export-password" type="password" autocomplete="off">
    <label>再输一遍密码</label>
    <input id="pd-export-password2" type="password" autocomplete="off">
  </div>
  <div class="frow">
    <button id="pd-cancel" type="button">取消</button>
    <button id="pd-ok" type="button" class="primary">确定</button>
  </div>
</dialog>

<dialog id="client-keys-dialog">
  <h3>客户端 API key</h3>
  <div class="ck-context">
    <div>当前 Profile：<b id="ck-profile">-</b></div>
    <div>对应数据库：<code id="ck-path">-</code></div>
  </div>
  <div class="ck-addrow">
    <input id="ck-name" type="text" placeholder="输入名称，例如 alice" spellcheck="false" autocomplete="off">
    <button id="ck-add" type="button" class="primary">添加 key</button>
  </div>
  <div class="ck-table-wrap">
    <table class="ck-table">
      <thead><tr><th>名称</th><th>API Key</th><th></th><th></th><th></th></tr></thead>
      <tbody id="ck-list"></tbody>
    </table>
  </div>
  <div class="frow">
    <button id="ck-close" type="button">关闭</button>
  </div>
</dialog>

<dialog id="ui-settings">
  <h3>外观设置</h3>
  <label>路由入口卡片背景</label>
  <div class="color-row">
    <input id="c-route-color" type="color" value="#facc15">
    <input id="c-route-opacity" type="range" min="0" max="100" step="1" value="30">
    <span id="c-route-opacity-val">30%</span>
  </div>
  <label>模型卡片背景</label>
  <div class="color-row">
    <input id="c-model-color" type="color" value="#facc15">
    <input id="c-model-opacity" type="range" min="0" max="100" step="1" value="30">
    <span id="c-model-opacity-val">30%</span>
  </div>
  <div class="frow">
    <button id="ui-settings-reset" type="button">恢复默认</button>
    <button id="ui-settings-cancel" type="button">取消</button>
    <button id="ui-settings-save" type="button" class="primary">保存</button>
  </div>
</dialog>

<dialog id="modal">
  <h3 id="mtitle">添加 provider</h3>
  <label>名称（config 里的 key；重命名会同步更新路由引用）</label>
  <input id="f-name" type="text" placeholder="e.g. deepseek-official" spellcheck="false" autocomplete="off">
  <label>base_url</label>
  <input id="f-base" type="text" placeholder="https://api.deepseek.com/anthropic" spellcheck="false" autocomplete="off">
  <label>wire（上游协议）</label>
  <select id="f-wire">
    <option value="anthropic">anthropic（/v1/messages，x-api-key）</option>
    <option value="responses">responses（/responses，Bearer）</option>
  </select>
  <label>api_keys（每行一条，至少一条）</label>
  <textarea id="f-keys" spellcheck="false" autocomplete="off" placeholder="sk-...&#10;sk-..."></textarea>
  <label>available_models（每行一个）</label>
  <textarea id="f-models" spellcheck="false" autocomplete="off" placeholder="deepseek-v4-pro&#10;deepseek-flash"></textarea>
  <div class="field">
    <button id="f-test" type="button">测试并拉取模型</button>
    <span id="f-result" class="dim"></span>
  </div>
  <div class="frow">
    <button id="f-cancel" type="button">取消</button>
    <button id="f-save" type="button" class="primary">确定</button>
  </div>
</dialog>

<dialog id="stats-dialog">
  <h3 id="stats-title">统计</h3>
  <div class="stats-controls">
    <label><input type="checkbox" id="stats-show-tokens" checked> 调用量（折线）</label>
    <label><input type="checkbox" id="stats-show-requests" checked> 调用次数（柱状）</label>
    <span class="stats-hint">滚轮/捏合缩放 · 拖动平移 · 点某天背景看小时详情</span>
  </div>
  <div id="stats-body"></div>
  <div id="stats-tip" class="stat-tip" hidden>
    <div class="stat-tip-date" id="stats-tip-date"></div>
    <div id="stats-tip-body"></div>
  </div>
  <div class="frow">
    <button id="stats-clear" type="button" class="dlg-danger">清空统计数据</button>
    <button id="stats-close" type="button" class="primary">关闭</button>
  </div>
</dialog>

<dialog id="app-dialog">
  <h3 id="app-dialog-title">提示</h3>
  <div id="app-dialog-msg"></div>
  <div class="frow">
    <button id="app-dialog-cancel" type="button">取消</button>
    <button id="app-dialog-ok" type="button" class="primary">确定</button>
  </div>
</dialog>

<dialog id="strategy-help">
  <h3>路由策略说明</h3>
  <div class="help-list">
    <p><b>1. 首次建立会话</b>：没有会话绑定记录时，按所选策略从当前可用目标里选一个；请求成功后，把会话绑定到这个 provider/model/key。</p>
    <p><b>2. 正常后续请求</b>：固定走绑定目标，不管策略是什么，也不因为“剩余额度变低”就提前切走；只要还能用就一直用。</p>
    <p><b>3. 目标不可用时切换</b>：触发条件包括 5 小时/周/月限额耗尽、冷却中、目标被禁用、绑定目标请求失败且 fallback 成功。此时把这次切换当成“重新选一次”，仍然用原策略从剩余可用目标中选择：</p>
    <p style="margin-left:18px">· <b>auto</b>（均衡模式）：按模型卡片上设置的基础权重和近期用量均衡选择，用量越高权重越低<br>· <b>failover</b>（第一可用优先）：按你排的顺序选第一个可用（卡片上的顺序 #1、#2…，用 ↑↓ 调整），只有它不可用或本次请求失败时才往后 fallback<br>· <b>round_robin</b>（轮询模式）：新会话继续轮到一个可用目标</p>
    <p><b>4. 切换后固定到新目标</b>：不再因为旧目标恢复就自动跳回去，否则会话会来回抖、缓存全废。只有新目标也再次不可用时才再切一次。</p>
    <p><b>5. 全都不可用</b>：直接报错，不随便乱选。</p>
    <p><b>6. 切换后的第一轮</b>：新目标没有之前的缓存，需要完整 prefill 一次；从下一轮开始重新积累并命中它自己的缓存。这是无法避免的代价，但会话固定在新目标后就能稳定下来。</p>
  </div>
  <div class="frow">
    <button id="strategy-help-close" type="button" class="primary">知道了</button>
  </div>
</dialog>

<script>
const $ = (s, el) => (el || document).querySelector(s);
const state = {raw: null, providers: [], graph: {routes: [], models: []},
  view: {pan: {x: 20, y: 20}, zoom: 1}, linkingRouteId: null, results: {}, testing: new Set(),
  testingModels: new Set(), epResults: {}, epTesting: new Set(), routeTesting: new Set(),
  autoLaid: true, dirtyProviders: false, dirtyRoutes: false,
  pendingProviders: false, pendingRoutes: false, globalTesting: false, stats: {}, statsMode: null,
  statsShow: {tokens: true, requests: true}, statsDay: null,
  autoUsage: {}, autoLast: {}, collapsed: new Set()};
let idSeq = 0;
function nextId(prefix){ return prefix + (++idSeq); }

function esc(s){ return String(s == null ? '' : s).replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function mask(k){ k = String(k || ''); return k.length > 8 ? k.slice(0,4) + '…' + k.slice(-4) : (k ? '••…' : '（空）'); }
function lines(sel){ return $(sel).value.split('\\n').map(s => s.trim()).filter(Boolean); }

function adminToken(){ return sessionStorage.getItem('flexgate_admin_token') || ''; }
async function api(path, body){
  const headers = {};
  const token = adminToken();
  if (token) headers['authorization'] = 'Bearer ' + token;
  const opt = body === undefined ? {} :
    {method:'POST', headers:{'content-type':'application/json'}, body: JSON.stringify(body)};
  if (body === undefined) opt.headers = headers;
  else Object.assign(opt.headers, headers);
  try {
    const res = await fetch(path, opt);
    if (res.status === 401 && !path.startsWith('/config/api/auth/')){
      showAdminGate();
    }
    return await res.json();
  } catch (e) {
    return {ok:false, error:String(e)};
  }
}
let adminGateMode = 'login';
function showAdminGate(){
  const gate = $('#admin-gate');
  gate.classList.add('open');
  $('#admin-gate-title').textContent = adminGateMode === 'setup' ? '首次使用：设置管理员密码' : '管理员登录';
  $('#admin-gate-desc').textContent = adminGateMode === 'setup'
    ? '配置此密码后，访问配置界面需要先用它登录。' : '请输入管理员密码以访问配置界面。';
  $('#admin-gate-pass2').hidden = adminGateMode !== 'setup';
  $('#admin-gate-submit').textContent = adminGateMode === 'setup' ? '设置密码并进入' : '登录';
  $('#admin-gate-msg').textContent = '';
  $('#admin-gate-pass').value = '';
  $('#admin-gate-pass2').value = '';
  $('#admin-gate-pass').focus();
}
async function submitAdminGate(){
  const pw = $('#admin-gate-pass').value;
  const msg = $('#admin-gate-msg');
  if (!pw){ msg.textContent = '请输入密码'; return; }
  if (adminGateMode === 'setup' && pw !== $('#admin-gate-pass2').value){
    msg.textContent = '两次输入不一致'; return;
  }
  const path = adminGateMode === 'setup' ? '/config/api/auth/setup' : '/config/api/auth/login';
  const r = await api(path, {password: pw});
  if (!r.ok){ msg.textContent = r.error || '失败'; return; }
  sessionStorage.setItem('flexgate_admin_token', r.token);
  $('#admin-gate').classList.remove('open');
  await loadPage();
}
$('#admin-gate-submit').onclick = submitAdminGate;
$('#admin-gate-pass').addEventListener('keydown', e => { if (e.key === 'Enter') submitAdminGate(); });
$('#admin-gate-pass2').addEventListener('keydown', e => { if (e.key === 'Enter') submitAdminGate(); });
function showStatus(msg, isErr){
  const el = $('#status'); el.textContent = msg; el.className = isErr ? 'err' : '';
}
let appDialogResolve = null;
function uiDialog(opts){
  const d = $('#app-dialog');
  const ok = $('#app-dialog-ok');
  $('#app-dialog-title').textContent = opts.title || '提示';
  $('#app-dialog-msg').textContent = opts.message || '';
  ok.textContent = opts.okText || '确定';
  ok.className = opts.danger ? 'dlg-danger' : 'primary';
  const cancel = $('#app-dialog-cancel');
  cancel.textContent = opts.cancelText || '取消';
  cancel.hidden = !!opts.alert;
  d.returnValue = '';
  return new Promise(resolve => { appDialogResolve = resolve; d.showModal(); });
}
function uiAlert(message, opts){
  return uiDialog(Object.assign({message, okText:'知道了', alert:true}, opts)).then(() => undefined);
}
function uiConfirm(message, opts){
  return uiDialog(Object.assign({message, okText:'确定', cancelText:'取消'}, opts));
}
$('#app-dialog-ok').onclick = () => $('#app-dialog').close('ok');
$('#app-dialog-cancel').onclick = () => $('#app-dialog').close('cancel');
$('#app-dialog').addEventListener('close', () => {
  const resolve = appDialogResolve;
  appDialogResolve = null;
  if (resolve) resolve($('#app-dialog').returnValue === 'ok');
});
function testFailReason(status, raw){
  const s = String(raw || '').toLowerCase();
  let cat = '';
  if (/5\\s*-?\\s*hour|five.?hour|5\\s*小时|rolling.?window|window.?limit/.test(s)) cat = '5 小时窗口限制';
  else if (/quota|insufficient|balance|credit|额度|余额|流量|积分|exhaust|used up|limit reached/.test(s)) cat = '额度/流量不足';
  else if (/rate.?limit|too many requests|频率|限流/.test(s)) cat = '请求限流';
  else if (status === 401 || status === 403) cat = '认证失败';
  else if (status === 402) cat = '余额不足/需付费';
  else if (status === 429) cat = '限流或额度受限';
  else if (status === 404) cat = '模型或接口不存在';
  else if (status === 400) cat = '请求被拒绝';
  else if (status >= 500) cat = '上游服务异常';
  const detail = raw || ('HTTP ' + status);
  return cat ? `${cat}：${detail}` : detail;
}
function clientCheckOutcome(r){
  const styles = r.client || {};
  const upOk = !!r.ok;
  const sm = styles.messages, sr = styles.responses;
  const clientOk = !!(sm && sr && sm.ok && sr.ok);
  const upMsg = upOk ? 'ok' : testFailReason(r.status, r.message || r.error || '失败');
  let clientMsg = 'ok';
  if (!clientOk){
    const parts = [];
    if (!sm) parts.push('未返回客户端测试结果');
    else if (!sm.ok) parts.push('CC方式(/v1/messages)不通：' + testFailReason(sm.status, sm.message || '失败'));
    if (!sr) parts.push('未返回 Codex 测试结果');
    else if (!sr.ok) parts.push('Codex方式(/v1/responses)不通：' + testFailReason(sr.status, sr.message || '失败'));
    clientMsg = parts.join('；');
  }
  return {
    ok: upOk && clientOk,
    message: upOk ? (clientOk ? 'ok' : clientMsg) : upMsg,
    upOk, upMsg, clientOk, clientMsg,
  };
}

/* ---------- model <-> view ---------- */
function keyEntries(prov){
  if (Array.isArray(prov.api_keys))
    return prov.api_keys.map(e => typeof e === 'string' ? {key:e} : Object.assign({}, e));
  if (prov.api_key) return [{key: prov.api_key}];
  return [];
}
function normalize(){
  const provs = state.raw.providers || {};
  state.providers = Object.keys(provs).map(name => {
    const p = provs[name] || {};
    return {name, base_url:p.base_url || '', wire:p.wire || 'anthropic',
            disabled:!!p.disabled,
            keys:keyEntries(p), models:(p.available_models || []).slice(), orig:p};
  });
  const g = {routes: [], models: []};
  (state.raw.routes || []).forEach(r => {
    const rid = nextId('r');
    const isPool = Array.isArray(r.targets);
    g.routes.push({id: rid, pattern: r.pattern || '', strategy: r.strategy || 'auto',
                   _orig: r, _single: !isPool, x: 40, y: 30});
    const targets = isPool
      ? r.targets.map(t => ({provider: t.provider, model: t.model || '', disabled: !!t.disabled,
                             weight: Number.isFinite(Number(t.weight)) && Number(t.weight) > 0 ? Number(t.weight) : 10}))
      : [{provider: r.provider, model: r.model || '', disabled: false, weight: 10}];
    targets.forEach(t => {
      g.models.push({id: nextId('m'), provider: t.provider, model: t.model,
                     disabled: t.disabled, weight: t.weight, routeId: rid, x: 360, y: 30});
    });
  });
  state.graph = g;
  state.linkingRouteId = null;
  if (!restoreCanvasPositions(savedCanvas)) packGraph();
}
let savedCanvas = null;
function restoreCanvasPositions(saved){
  if (!saved || !Array.isArray(saved.routes) || !Array.isArray(saved.models)) return false;
  const routeQueues = new Map();
  for (const s of saved.routes){
    const k = String(s.pattern || '');
    if (!routeQueues.has(k)) routeQueues.set(k, []);
    routeQueues.get(k).push(s);
  }
  let ok = true;
  for (const r of state.graph.routes){
    const q = routeQueues.get(r.pattern || '');
    const pos = q && q.shift();
    if (pos && typeof pos.x === 'number' && typeof pos.y === 'number'){
      r.x = pos.x; r.y = pos.y;
    } else ok = false;
  }
  const modelQueues = new Map();
  for (const s of saved.models){
    const k = [s.route || '', s.provider || '', s.model || ''].join('\u0000');
    if (!modelQueues.has(k)) modelQueues.set(k, []);
    modelQueues.get(k).push(s);
  }
  for (const m of state.graph.models){
    const r = state.graph.routes.find(x => x.id === m.routeId);
    const k = [r ? (r.pattern || '') : '', m.provider || '', m.model || ''].join('\u0000');
    const q = modelQueues.get(k);
    const pos = q && q.shift();
    if (pos && typeof pos.x === 'number' && typeof pos.y === 'number'){
      m.x = pos.x; m.y = pos.y;
    } else ok = false;
  }
  return ok;
}
function canvasPositions(){
  return {
    routes: state.graph.routes.map(r => ({
      pattern: r.pattern || '', x: Math.round(r.x), y: Math.round(r.y),
    })),
    models: state.graph.models.map(m => {
      const r = state.graph.routes.find(x => x.id === m.routeId);
      return {
        route: r ? (r.pattern || '') : '', provider: m.provider || '', model: m.model || '',
        x: Math.round(m.x), y: Math.round(m.y),
      };
    }),
  };
}
function saveCanvasPositions(){
  if (!state.graph) return;
  api('/config/api/ui', {canvas: canvasPositions()});
}
let canvasSaveTimer = null;
function scheduleCanvasSave(){
  clearTimeout(canvasSaveTimer);
  canvasSaveTimer = setTimeout(() => {
    canvasSaveTimer = null;
    saveCanvasPositions();
  }, 400);
}

/* ---------- rendering ---------- */
function providerDisabled(name){
  const p = state.providers.find(x => x.name === name);
  return !!(p && p.disabled);
}
function providerRefs(name){
  const pats = new Set();
  const scan = r => {
    if (!r) return;
    if (r.provider === name && r.pattern) pats.add(r.pattern);
    (r.targets || []).forEach(t => { if (t.provider === name && r.pattern) pats.add(r.pattern); });
  };
  (state.raw.schedule || []).forEach(s => (s.routes || []).forEach(scan));
  state.graph.routes.forEach(r => {
    const used = state.graph.models.some(m => m.routeId === r.id && m.provider === name);
    if (used && r.pattern) pats.add(r.pattern);
  });
  return [...pats];
}
function strategyOptions(cur){
  return [['auto','均衡模式'],['round_robin','轮询模式'],['failover','第一可用优先']]
    .map(([v,l]) => `<option value="${v}"${v === cur ? ' selected' : ''}>${l}</option>`).join('');
}
function hhmm(ts){
  const d = new Date(ts * 1000);
  return String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
}
function autoPick(routeId){
  const ms = state.graph.models.filter(m => m.routeId === routeId && !m.disabled);
  if (ms.length < 2) return null;
  const weights = ms.map(m => (Number.isFinite(m.weight) && m.weight > 0) ? m.weight : 1);
  const baseSum = weights.reduce((a, b) => a + b, 0);
  const usage = ms.map(m => Number(state.autoUsage[modelKey(m.provider, m.model)]) || 0);
  const total = usage.reduce((a, b) => a + b, 0);
  let comps;
  if (total > 0){
    comps = usage.map(u => 1 - u / total);
    const csum = comps.reduce((a, b) => a + b, 0) || 1;
    comps = comps.map(c => c / csum);
  } else {
    comps = ms.map(() => 1);
  }
  let best = 0, bestScore = -1;
  for (let i = 0; i < ms.length; i++){
    const s = (weights[i] / baseSum) * comps[i];
    if (s > bestScore){ bestScore = s; best = i; }
  }
  return ms[best].id;
}
function eyeIcon(open){
  return open
    ? '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M1 12s4-7 11-7 11 7 11 7-4 7-11 7S1 12 1 12z"/><circle cx="12" cy="12" r="3" fill="currentColor"/></svg>'
    : '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M1 12s4-7 11-7 11 7 11 7-4 7-11 7S1 12 1 12z"/><line x1="3" y1="21" x2="21" y2="3"/></svg>';
}
function renderPalette(){
  const el = $('#palette-list');
  if (!state.providers.length){ el.innerHTML = '<p class="empty">还没有 provider，点下方 ＋ 添加。</p>'; return; }
  el.innerHTML = state.providers.map((p, i) => {
    const first = p.keys[0] || {};
    const allTesting = state.testing.has(p.name);
    const items = p.models.length
      ? p.models.map(m => {
          const mk = modelKey(p.name, m);
          const res = state.results[mk];
          const oneTesting = state.testingModels.has(mk);
          const testing = allTesting || oneTesting;
          const mark = testing ? '<span class="pres dim">…</span>'
            : res ? `<span class="pres ${res.ok ? 'pres-ok' : 'pres-bad'}" title="${esc(res.ok ? '可用' : res.message)}">${res.ok ? '✅' : '❌'}</span>` : '';
          const err = res && !res.ok ? `<div class="pitem-err">${esc(res.message)}</div>` : '';
          return `<div class="pitem-wrap">
            <div class="pitem" draggable="true" data-provider="${esc(p.name)}" data-model="${esc(m)}" title="拖到画布">
              <span class="pitem-name">${esc(m)}</span>${mark}
              <button class="ptest" type="button" data-act="test-model" data-provider="${i}" data-model="${esc(m)}"
                title="测试模型 ${esc(m)}"${testing ? ' disabled' : ''}>${testing ? '…' : '测试'}</button>
            </div>${err}</div>`;
        }).join('')
      : '<div class="dim">未设置模型</div>';
    const metaTitle = `${p.base_url}\\n${mask(first.key)} · ${p.keys.length} 条 key`;
    const collapsed = state.collapsed.has(p.name);
    return `<div class="pgroup${p.disabled ? ' off' : ''}${collapsed ? ' collapsed' : ''}">
      <div class="pgroup-head">
        <span class="pgroup-name" title="${esc(p.name)}">${esc(p.name)}</span>
        <span class="pgroup-actions">
          <button class="pmini" type="button" data-act="toggle-provider" data-provider="${i}"
            title="${p.disabled ? '启用' : '禁用'} provider ${esc(p.name)}">${p.disabled ? '启用' : '禁用'}</button>
          <button class="pmini eye-btn" type="button" data-act="toggle-collapse" data-provider="${i}"
            title="${collapsed ? '展开' : '收起'} provider ${esc(p.name)}">${eyeIcon(!collapsed)}</button>
          <button class="pmini" type="button" data-act="test-all" data-provider="${i}"
            title="测试 ${esc(p.name)} 的全部模型"${allTesting || !p.models.length ? ' disabled' : ''}>${allTesting ? '…' : '测全部'}</button>
          <button class="pmini" type="button" data-act="edit" data-provider="${i}" title="编辑 provider">编辑</button>
          <button class="pmini danger" type="button" data-act="del" data-provider="${i}" title="删除 provider">删除</button>
        </span>
      </div>
      <div class="pgroup-meta" title="${esc(metaTitle)}">${esc(p.wire)} · ${p.keys.length} key</div>
      ${items}
    </div>`;
  }).join('');
}
function edgePath(e){
  const dx = Math.max(60, Math.abs(e.x2 - e.x1) * 0.5);
  return `M ${e.x1} ${e.y1} C ${e.x1 + dx} ${e.y1}, ${e.x2 - dx} ${e.y2}, ${e.x2} ${e.y2}`;
}
function drawEdges(){
  const g = $('#edges-g'); if (!g) return;
  const parts = [];
  for (const m of state.graph.models){
    if (!m.routeId) continue;
    const r = state.graph.routes.find(x => x.id === m.routeId);
    if (!r) continue;
    const rel = $(`.cnode[data-id="${r.id}"]`);
    const mel = $(`.cnode[data-id="${m.id}"]`);
    const x1 = r.x + (rel ? rel.offsetWidth : 230);
    const y1 = r.y + (rel ? rel.offsetHeight / 2 : 52);
    const x2 = m.x;
    const y2 = m.y + (mel ? mel.offsetHeight / 2 : 30);
    const d = edgePath({x1, y1, x2, y2});
    parts.push(`<g class="eg" data-mid="${m.id}"><path class="edge-hit" d="${d}"></path>` +
      `<path class="edge${m.disabled || providerDisabled(m.provider) ? ' off' : ''}" d="${d}"></path></g>`);
  }
  g.innerHTML = parts.join('');
}
const ZOOM_STEPS = [0.5, 1, 1.25, 1.5, 2];
function applyView(){
  const v = state.view;
  const world = $('#world');
  if (world) world.style.transform = `translate(${v.pan.x}px, ${v.pan.y}px) scale(${v.zoom})`;
  const z = $('#z-val'); if (z) z.textContent = Math.round(v.zoom * 100) + '%';
  const sl = $('#z-slider');
  if (sl){
    let best = 0;
    for (let i = 1; i < ZOOM_STEPS.length; i++){
      if (Math.abs(Math.log(v.zoom / ZOOM_STEPS[i])) < Math.abs(Math.log(v.zoom / ZOOM_STEPS[best]))) best = i;
    }
    sl.value = best;
  }
}
function renderRoutes(){
  renderPalette();
  const hint = $('#cv-hint');
  if (hint) hint.textContent = state.linkingRouteId
    ? '点击一个模型卡片完成连线（Esc 取消）'
    : '左侧拖模型到画布；拖路由带模型（Shift 只拖路由）；平移空白处、滚轮缩放；点线断开；卡片 ↑↓ 调整顺序';
  const routeHtml = state.graph.routes.map(r => `
    <div class="cnode route${state.linkingRouteId === r.id ? ' linking' : ''}" data-id="${r.id}" data-kind="route"
         style="left:${r.x}px;top:${r.y}px">
      <div class="node-head"><b>路由起点</b><span class="spacer"></span>
        <button class="tiny" data-act="test-route" data-id="${r.id}"${state.routeTesting.has(r.id) ? ' disabled' : ''}>${state.routeTesting.has(r.id) ? '测试中…' : '路由测试'}</button>
        <button class="btn-x" data-act="del-route" data-id="${r.id}" title="删除路由">×</button></div>
      <input class="npattern" data-id="${r.id}" value="${esc(r.pattern)}" placeholder="pattern，如 ^claude-opus-4-7" spellcheck="false" autocomplete="off">
      <input class="nfavor" data-id="${r.id}" value="${esc(r._orig ? r._orig.favor_name || '' : '')}" placeholder="favor_name（GET /v1/models 暴露名，留空则不暴露）" spellcheck="false" autocomplete="off">
      <div class="nstrategy-row">
        <select class="nstrategy" data-id="${r.id}">${strategyOptions(r.strategy)}</select>
      </div>
      <div class="nstat-row">
        <button class="tiny" data-act="route-stats" data-id="${r.id}">统计</button>
        <span class="route-tok-label">已使用 token</span>
        <span class="route-tok" title="今日 token 总数">${routeTodayTokens(r.pattern)}</span>
      </div>
      <div class="port" data-port="${r.id}" title="拖到模型卡片连线（或点击后再点模型卡片）"></div>
    </div>`).join('');
  const modelHtml = state.graph.models.map(m => {
    const linked = !!m.routeId;
    const hasRoute = linked && state.graph.routes.some(r => r.id === m.routeId);
    const sibs = hasRoute ? state.graph.models.filter(x => x.routeId === m.routeId) : [];
    const order = hasRoute ? sibs.indexOf(m) + 1 : 0;
    const route = hasRoute ? state.graph.routes.find(x => x.id === m.routeId) : null;
    const showWeight = !!(route && route.strategy === 'auto' && (sibs.length > 1 || !route._single));
    const nextPick = showWeight ? autoPick(m.routeId) : null;
    const res = state.epResults[m.id];
    const testing = state.epTesting.has(m.id);
    const upText = testing ? '上游测试：测试中…' : (res ? '上游测试：' + (res.upOk ? '✅ 可用' : '❌ ' + (res.upMsg || res.message || '')) : '上游测试：未测试');
    const clientText = testing ? '客户端测试：测试中…' : (res ? '客户端测试：' + (res.clientOk ? '✅ 可用' : '❌ ' + (res.clientMsg || '')) : '客户端测试：未测试');
    const resHtml = `<div class="mcheck">
          <span class="${res && !testing ? (res.upOk ? 'res-ok' : 'res-bad') : 'res-idle'}" title="${esc(upText)}">${esc(upText)}</span>
          <span class="${res && !testing ? (res.clientOk ? 'res-ok' : 'res-bad') : 'res-idle'}" title="${esc(clientText)}">${esc(clientText)}</span>
        </div>`;
    const provOff = providerDisabled(m.provider);
    return `
    <div class="cnode model${m.disabled || provOff ? ' off' : ''}${provOff ? ' pdis' : ''}" data-id="${m.id}" data-kind="model"
         style="left:${m.x}px;top:${m.y}px">
      <div class="pdis-line">${esc(m.provider)} · ${esc(m.model || '（未指定模型）')}</div>
      <div class="mhead">
        <div class="mname">${esc(m.model || '（未指定模型）')}</div>
        <button class="tiny" data-act="test-endpoint" data-id="${m.id}"${testing ? ' disabled' : ''}>测试</button>
        <button class="btn-x" data-act="del-model" data-id="${m.id}" title="移除卡片">×</button>
      </div>
      ${resHtml}
      <div class="mprov">
        ${hasRoute && sibs.length > 1 ? `<span class="ord-btns"><button class="ord-btn up" type="button" data-act="move-up" data-id="${m.id}" title="上移（更优先）"${order === 1 ? ' disabled' : ''}>↑</button><button class="ord-btn down" type="button" data-act="move-down" data-id="${m.id}" title="下移"${order === sibs.length ? ' disabled' : ''}>↓</button></span>` : ''}
        <span class="mprov-text" title="${esc(m.provider)}${hasRoute ? '' : ' · 未连接'}">${esc(m.provider)}${hasRoute ? '' : ' · 未连接'}</span>
        ${hasRoute ? `<span class="mord">顺序 #${order}</span>` : ''}
        <label class="sw" title="连通 / 断线"><input type="checkbox" class="ten" data-id="${m.id}"${m.disabled ? '' : ' checked'}${hasRoute ? '' : ' disabled'}><span>${m.disabled ? '断线' : '连通'}</span></label>
      </div>
      ${showWeight ? `<div class="mweight"><span>基础权重</span><input class="nweight" data-id="${m.id}" type="number" min="0" step="any" value="${m.weight}" title="均衡模式下的基础权重，越大越优先">${state.autoLast[modelKey(m.provider, m.model)] ? `<span class="mlast" title="最后一次访问时间">${hhmm(state.autoLast[modelKey(m.provider, m.model)])}</span>` : ''}${nextPick === m.id ? '<span class="mnext" title="按当前基础权重和近期用量，下一个新会话会选中它">下一次命中</span>' : ''}</div>` : ''}
    </div>`;
  }).join('');
  $('#nodes').innerHTML = routeHtml + modelHtml;
  applyView();
  drawEdges();
  scheduleCanvasSave();
}
function renderAll(){ renderRoutes(); }

/* ---------- route stats ---------- */
function fmtTokens(n){
  n = Number(n) || 0;
  if (n >= 1e6) return (n/1e6).toFixed(1).replace(/\\.0$/, '') + 'M';
  if (n >= 1e3) return (n/1e3).toFixed(1).replace(/\\.0$/, '') + 'k';
  return String(n);
}
function routeStatsOf(pattern){ return (pattern && state.stats[pattern]) || null; }
function routeTodayTokens(pattern){
  const s = routeStatsOf(pattern);
  return s ? fmtTokens(s.today.input_tokens + s.today.output_tokens) : '0';
}
const STATS_COLORS = ['#2563eb','#0f9d58','#d97706','#9333ea','#dc2626','#0891b2','#65a30d','#db2777'];
const STATS_W = 900, STATS_H = 224, STATS_X0 = 56, STATS_X1 = 844, STATS_Y0 = 10, STATS_Y1 = 190;
function statsTrendChart(d, idx, pat){
  const show = state.statsShow, isHour = !!state.statsDay, m = isHour ? {from: 0, to: 23} : state.statsMode;
  const days = d.days || [];
  const models = (d.models || []).map(x => x.model);
  const color = {};
  (d.colorModels || models).forEach((mm, i) => { color[mm] = STATS_COLORS[i % STATS_COLORS.length]; });
  const span = m.to - m.from + 1;
  const dayW = (STATS_X1 - STATS_X0) / span;
  const xOf = i => STATS_X0 + (i - m.from) * dayW;
  const first = Math.max(0, Math.floor(m.from)), last = Math.min(days.length - 1, Math.ceil(m.to));
  const bandH = STATS_Y1 - STATS_Y0;
  let maxTok = 0, maxReq = 0;
  for (let i = first; i <= last; i++){
    (days[i].models || []).forEach(mm => {
      maxTok = Math.max(maxTok, mm.input_tokens + mm.output_tokens);
      maxReq = Math.max(maxReq, mm.requests);
    });
  }
  const tokScale = maxTok || 1, reqScale = maxReq || 1;
  const yTok = v => STATS_Y1 - v / tokScale * bandH;
  const yReq = v => STATS_Y1 - v / reqScale * bandH;
  let bands = '', bars = '', lines = '', dots = '', labels = '';
  const step = Math.max(1, Math.ceil(span / 8));
  for (let i = first; i <= last; i++){
    const x0 = Math.max(STATS_X0, xOf(i)), x1 = Math.min(STATS_X1, xOf(i + 1));
    const row = days[i];
    if (x1 > x0) bands += `<rect class="stat-band" data-day="${row.day}" x="${x0.toFixed(1)}" y="${STATS_Y0}" width="${(x1 - x0).toFixed(1)}" height="${bandH}" fill="rgba(148,163,184,${i % 2 ? .16 : .06})"/>`;
    if ((i - first) % step === 0) labels += `<text class="stat-axis-label" x="${((xOf(i) + xOf(i + 1)) / 2).toFixed(1)}" y="${STATS_Y1 + 14}" text-anchor="middle">${row.label || row.day.slice(5)}</text>`;
    if (show.requests){
      const list = (row.models || []).filter(mm => mm.requests > 0);
      if (list.length){
        const bw = Math.max(2, Math.min(9, dayW * 0.6 / list.length));
        let bx = xOf(i) + (dayW - (bw * list.length + list.length - 1)) / 2;
        list.forEach(mm => {
          const h = Math.max(1, mm.requests / reqScale * bandH);
          bars += `<rect class="stat-bar" x="${bx.toFixed(1)}" y="${(STATS_Y1 - h).toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}" fill="${color[mm.model] || '#888'}" opacity=".75"/>`;
          bx += bw + 1;
        });
      }
    }
  }
  if (show.tokens){
    models.forEach(mm => {
      const pts = [];
      for (let i = first; i <= last; i++){
        const row = (days[i].models || []).find(x => x.model === mm);
        const v = row ? row.input_tokens + row.output_tokens : 0;
        const cx = xOf(i) + dayW / 2, cy = yTok(v);
        pts.push(cx.toFixed(1) + ',' + cy.toFixed(1));
        dots += `<circle class="stat-dot" cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="2.2" fill="${color[mm]}"/>`;
      }
      lines += `<polyline class="stat-line" stroke="${color[mm]}" points="${pts.join(' ')}"/>`;
    });
  }
  const ylabels =
    `<text class="stat-axis-label" x="${STATS_X0 - 6}" y="${STATS_Y0 + 9}" text-anchor="end">tokens ${fmtTokens(maxTok)}</text>` +
    `<text class="stat-axis-label" x="${STATS_X0 - 6}" y="${STATS_Y1}" text-anchor="end">0</text>` +
    `<text class="stat-axis-label" x="${STATS_X1 + 6}" y="${STATS_Y0 + 9}" text-anchor="start">次 ${maxReq}</text>` +
    `<text class="stat-axis-label" x="${STATS_X1 + 6}" y="${STATS_Y1}" text-anchor="start">0</text>`;
  const legend = `<div class="stat-legend"><span>左轴：调用量 tokens（折线）</span><span>右轴：调用次数（柱状）</span>` +
    models.map(mm => `<span class="stat-legend-item"><span class="stat-swatch" style="background:${color[mm]}"></span>${esc(mm)}</span>`).join('') + `</div>`;
  return `<svg class="stat-svg" viewBox="0 0 ${STATS_W} ${STATS_H}" data-pat="${esc(pat)}" data-mode="${isHour ? 'hour' : 'day'}">` +
    `<defs><clipPath id="stat-clip-${idx}"><rect x="${STATS_X0}" y="${STATS_Y0}" width="${STATS_X1 - STATS_X0}" height="${bandH}"/></clipPath></defs>` +
    ylabels + `<g clip-path="url(#stat-clip-${idx})">${bands}${bars}${lines}${dots}</g>` +
    `<line x1="${STATS_X0}" y1="${STATS_Y1}" x2="${STATS_X1}" y2="${STATS_Y1}" stroke="var(--line)"/>` + labels + `</svg>` + legend;
}
function statsZoom(f, anchor){
  const m = state.statsMode; if (!m) return;
  const span = m.to - m.from + 1;
  const ns = Math.min(30, Math.max(1, span * f));
  let from = anchor - (anchor - m.from) / span * ns;
  if (from < 0) from = 0;
  if (from + ns - 1 > 29) from = 29 - ns + 1;
  m.from = from; m.to = from + ns - 1;
  renderStatsDialog();
}
function statsPan(df){
  const m = state.statsMode; if (!m) return;
  const span = m.to - m.from + 1;
  const from = Math.max(0, Math.min(30 - span, m.from + df));
  m.from = from; m.to = from + span - 1;
  renderStatsDialog();
}
function statsKeyLines(rows){
  if (!rows || !rows.length) return '';
  return `<div class="dim" style="font-size:12px;margin:4px 0 8px">` + rows.map(k =>
    `${esc(k.key)} · ${k.requests} 次 · ${fmtTokens(k.input_tokens + k.output_tokens)} tokens（in ${fmtTokens(k.input_tokens)} / out ${fmtTokens(k.output_tokens)}）`
  ).join('<br>') + `</div>`;
}
function renderStatsDayDialog(){
  const sd = state.statsDay;
  const title = `${esc(sd.pattern)} · ${esc(sd.day)} 按小时（UTC）`;
  $('#stats-clear').hidden = true;
  if (sd.loading || !sd.data){
    $('#stats-body').innerHTML = `<div class="stats-block"><div class="stats-pat">${title}</div><div class="dim">加载中…</div></div><button type="button" id="stats-day-back">← 返回</button>`;
    $('#stats-day-back').onclick = closeStatsDay;
    return;
  }
  const s = state.stats[sd.pattern] || {};
  const baseModels = (s.recent && s.recent.models ? s.recent.models : []).map(m => m.model);
  const rows = sd.data.hours.map(h => ({
    day: String(h.hour).padStart(2, '0') + ':00',
    label: String(h.hour).padStart(2, '0'),
    models: h.models || []
  }));
  sd.rows = rows;
  $('#stats-body').innerHTML = `<div class="stats-block"><div class="stats-pat">${title} <button type="button" id="stats-day-back">← 返回</button></div>` +
    statsTrendChart({days: rows, models: sd.data.models || [], colorModels: baseModels}, 0, sd.pattern) + `</div>`;
  $('#stats-day-back').onclick = closeStatsDay;
}
async function openStatsDay(pat, day){
  state.statsDay = {pattern: pat, day: day, loading: true, data: null};
  renderStatsDialog();
  const r = await api('/config/api/stats/day?pattern=' + encodeURIComponent(pat) + '&day=' + encodeURIComponent(day));
  const sd = state.statsDay;
  if (!sd || sd.day !== day || sd.pattern !== pat) return;
  if (!r.ok || !r.hours){
    state.statsDay = null;
    renderStatsDialog();
    showStatus('获取当天详情失败：' + ((r && r.error) || '未知错误'), true);
    return;
  }
  sd.loading = false;
  sd.data = r;
  renderStatsDialog();
}
function closeStatsDay(){
  state.statsDay = null;
  renderStatsDialog();
}
function renderStatsDialog(){
  const mode = state.statsMode;
  if (!mode) return;
  if (state.statsDay){
    renderStatsDayDialog();
    $('#stats-tip').hidden = true;
    return;
  }
  $('#stats-title').textContent = mode.pattern !== null ? '路由统计：' + mode.pattern : '全部路由统计';
  $('#stats-clear').hidden = mode.pattern !== null;
  const patterns = mode.pattern !== null ? [mode.pattern] : Object.keys(state.stats);
  const html = patterns.map((pat, idx) => {
    const s = state.stats[pat];
    const d = s && s.recent;
    if (!d) return '';
    const days = d.days || [];
    const f = Math.max(0, Math.floor(mode.from)), t = Math.min(days.length - 1, Math.ceil(mode.to));
    let req = 0, inp = 0, out = 0;
    for (let i = f; i <= t; i++) (days[i].models || []).forEach(mm => { req += mm.requests; inp += mm.input_tokens; out += mm.output_tokens; });
    return `<div class="stats-block"><div class="stats-pat">${esc(pat)} <span class="dim">· 可见 ${req} 次 · ${fmtTokens(inp + out)} tokens（in ${fmtTokens(inp)} / out ${fmtTokens(out)}）</span></div>${statsTrendChart(d, idx, pat)}</div>`;
  }).join('');
  const keyRows = mode.pattern === null ? ((state.statsKeys || {}).all || []) : [];
  const keyBlock = keyRows.length
    ? `<div class="stats-block"><div class="stats-pat">按 API key 合计（全部时间）</div>${statsKeyLines(keyRows)}</div>`
    : '';
  $('#stats-body').innerHTML = (keyBlock + html) || '<div class="dim">暂无统计数据</div>';
  $('#stats-tip').hidden = true;
}
function openStats(pattern){
  state.statsDay = null;
  state.statsMode = {pattern: pattern === undefined ? null : pattern, from: 23, to: 29};
  $('#stats-title').textContent = state.statsMode.pattern !== null ? '路由统计：' + state.statsMode.pattern : '全部路由统计';
  $('#stats-show-tokens').checked = state.statsShow.tokens;
  $('#stats-show-requests').checked = state.statsShow.requests;
  renderStatsDialog();
  $('#stats-dialog').showModal();
}
async function loadStats(){
  const r = await api('/config/api/stats');
  state.stats = (r && r.ok && r.routes) || {};
  state.statsKeys = (r && r.ok && r.keys) || {};
}
async function clearStats(){
  if (!(await uiConfirm('清空全部路由的统计数据？（不可恢复）', {title:'清空统计', okText:'清空', danger:true}))) return;
  const r = await api('/config/api/stats/clear', {});
  if (!r.ok){ showStatus('清空统计失败：' + (r.error || '未知错误'), true); return; }
  await loadStats();
  renderRoutes();
  state.statsDay = null;
  if ($('#stats-dialog').open) renderStatsDialog();
  showStatus('统计已清空');
}

/* ---------- events ---------- */
document.addEventListener('click', e => {
  const b = e.target.closest('button'); if (!b) return;
  const act = b.dataset.act;
  if (act === 'edit') openModal(Number(b.dataset.provider));
  else if (act === 'del') delProvider(Number(b.dataset.provider));
  else if (act === 'toggle-provider'){
    const p = state.providers[Number(b.dataset.provider)];
    if (p){
      p.disabled = !p.disabled;
      const entry = state.raw.providers[p.name];
      if (entry){ if (p.disabled) entry.disabled = true; else delete entry.disabled; }
      renderRoutes(); scheduleDraft('providers');
    }
  } else if (act === 'toggle-collapse'){
    const p = state.providers[Number(b.dataset.provider)];
    if (p){
      if (state.collapsed.has(p.name)) state.collapsed.delete(p.name);
      else state.collapsed.add(p.name);
      api('/config/api/ui', {collapsed_providers: [...state.collapsed]});
      renderPalette();
    }
  }
  else if (act === 'test-model'){
    const p = state.providers[Number(b.dataset.provider)];
    if (p) testOneModel(p.name, b.dataset.model);
  } else if (act === 'test-all'){
    const p = state.providers[Number(b.dataset.provider)];
    if (p) testAllModels(p.name);
  } else if (act === 'del-route') delRoute(b.dataset.id);
  else if (act === 'del-model') delModel(b.dataset.id);
  else if (act === 'test-endpoint') testEndpoint(b.dataset.id);
  else if (act === 'test-route') testRoute(b.dataset.id);
  else if (act === 'route-stats'){ const r = state.graph.routes.find(x => x.id === b.dataset.id); openStats(r ? r.pattern : ''); }
  else if (act === 'move-up') moveModel(b.dataset.id, -1);
  else if (act === 'move-down') moveModel(b.dataset.id, 1);
  else if (act === 'strategy-help'){
    const d = $('#strategy-help');
    if (d && !d.open) d.showModal();
  }
});
document.addEventListener('input', e => {
  const t = e.target;
  if (t.classList.contains('npattern')){
    const r = state.graph.routes.find(x => x.id === t.dataset.id);
    if (r) r.pattern = t.value;
    scheduleDraft('routes');
  } else if (t.classList.contains('nfavor')){
    const v = state.graph.routes.find(x => x.id === t.dataset.id);
    if (v){
      const s = t.value.trim();
      if (!v._orig) v._orig = {};
      if (s) v._orig.favor_name = s;
      else delete v._orig.favor_name;
      scheduleDraft('routes');
    }
  } else if (t.classList.contains('nweight')){
    const m = state.graph.models.find(x => x.id === t.dataset.id);
    const w = parseFloat(t.value);
    if (m && Number.isFinite(w) && w > 0){
      m.weight = w;
      scheduleDraft('routes');
    }
  }
});
document.addEventListener('change', e => {
  const t = e.target;
  if (t.classList.contains('ten')){
    const m = state.graph.models.find(x => x.id === t.dataset.id);
    if (m){ m.disabled = !t.checked; renderRoutes(); scheduleDraft('routes'); }
  } else if (t.classList.contains('nstrategy')){
    const r = state.graph.routes.find(x => x.id === t.dataset.id);
    if (r){ r.strategy = t.value; renderRoutes(); scheduleDraft('routes'); }
  } else if (t.classList.contains('nweight')){
    const m = state.graph.models.find(x => x.id === t.dataset.id);
    const w = parseFloat(t.value);
    if (m && Number.isFinite(w) && w > 0) m.weight = w;
    renderRoutes();
  }
});

/* ---------- canvas: connect, drag, pan, zoom, drop ---------- */
function toWorld(cx, cy){
  const rect = $('#canvas').getBoundingClientRect();
  const v = state.view;
  return {x: (cx - rect.left - v.pan.x) / v.zoom, y: (cy - rect.top - v.pan.y) / v.zoom};
}
function connectModel(routeId, modelId){
  const m = state.graph.models.find(x => x.id === modelId);
  if (!m) return;
  m.routeId = routeId;
  state.linkingRouteId = null;
  renderRoutes(); scheduleDraft('routes');
  showStatus(`已连线：${m.provider} / ${m.model}`);
}
async function delRoute(id){
  const r = state.graph.routes.find(x => x.id === id);
  if (!r) return;
  if (!(await uiConfirm(`删除路由 ${r.pattern || '(未命名)'}？`, {title:'删除路由', okText:'删除', danger:true}))) return;
  state.graph.routes = state.graph.routes.filter(x => x.id !== id);
  state.graph.models.forEach(m => { if (m.routeId === id) m.routeId = null; });
  renderRoutes(); scheduleDraft('routes');
}
function delModel(id){
  state.graph.models = state.graph.models.filter(m => m.id !== id);
  renderRoutes(); scheduleDraft('routes');
}
function moveModel(id, dir){
  const m = state.graph.models.find(x => x.id === id);
  if (!m || !m.routeId) return;
  const sibs = state.graph.models.filter(x => x.routeId === m.routeId);
  const i = sibs.indexOf(m), j = i + dir;
  if (j < 0 || j >= sibs.length) return;
  const other = sibs[j];
  const a = state.graph.models.indexOf(m), b = state.graph.models.indexOf(other);
  [state.graph.models[a], state.graph.models[b]] = [other, m];
  if (state.autoLaid) layoutGraph();
  else {
    const pos = {x: m.x, y: m.y};
    m.x = other.x; m.y = other.y;
    other.x = pos.x; other.y = pos.y;
  }
  renderRoutes(); scheduleDraft('routes');
}
let connecting = null, dragging = null, panning = null;
function startConnect(routeId, e){
  const r = state.graph.routes.find(x => x.id === routeId);
  if (!r) return;
  const el = $(`.cnode[data-id="${routeId}"]`);
  connecting = {
    routeId, sx: e.clientX, sy: e.clientY, moved: false,
    p1: {x: r.x + (el ? el.offsetWidth : 230), y: r.y + (el ? el.offsetHeight / 2 : 52)},
  };
}
function updateTemp(clientX, clientY){
  if (!connecting) return;
  const w = toWorld(clientX, clientY);
  $('#temp-edge').setAttribute('d', edgePath({x1: connecting.p1.x, y1: connecting.p1.y, x2: w.x, y2: w.y}));
}
function finishConnect(e){
  const c = connecting; connecting = null;
  $('#temp-edge').setAttribute('d', '');
  if (!c) return;
  const el = document.elementFromPoint(e.clientX, e.clientY);
  const target = el && el.closest ? el.closest('.cnode.model') : null;
  if (target){ connectModel(c.routeId, target.dataset.id); return; }
  if (!c.moved){
    state.linkingRouteId = c.routeId;
    renderRoutes();
  }
}
function zoomBy(f, cx, cy){
  const rect = $('#canvas').getBoundingClientRect();
  const mx = cx === undefined ? rect.width / 2 : cx - rect.left;
  const my = cy === undefined ? rect.height / 2 : cy - rect.top;
  const v = state.view;
  const z = Math.min(2, Math.max(0.5, v.zoom * f));
  const wx = (mx - v.pan.x) / v.zoom, wy = (my - v.pan.y) / v.zoom;
  v.pan.x = mx - wx * z; v.pan.y = my - wy * z; v.zoom = z;
  applyView();
}
$('#canvas').addEventListener('pointerdown', e => {
  if (e.button !== 0) return;
  if (e.target.closest && e.target.closest('.cv-toolbar,.cv-float')) return;
  const port = e.target.closest ? e.target.closest('.port') : null;
  if (port){
    e.preventDefault(); e.stopPropagation();
    startConnect(port.dataset.port, e);
    return;
  }
  const node = e.target.closest ? e.target.closest('.cnode') : null;
  if (node){
    if (e.target.closest('input,select,button,textarea,label')) return;
    if (state.linkingRouteId){
      if (node.dataset.kind === 'model') connectModel(state.linkingRouteId, node.dataset.id);
      return;
    }
    const isRoute = node.dataset.kind === 'route';
    const item = isRoute
      ? state.graph.routes.find(r => r.id === node.dataset.id)
      : state.graph.models.find(m => m.id === node.dataset.id);
    if (!item) return;
    const members = [{item, el: node}];
    if (isRoute && !e.shiftKey){
      for (const m of state.graph.models){
        if (m.routeId !== item.id) continue;
        const el = $(`.cnode.model[data-id="${m.id}"]`);
        if (el) members.push({item: m, el});
      }
    }
    const w = toWorld(e.clientX, e.clientY);
    dragging = {item, dx: w.x - item.x, dy: w.y - item.y, members};
    state.autoLaid = false;
    e.preventDefault();
    return;
  }
  if (e.target.closest && e.target.closest('.eg')) return;
  if (state.linkingRouteId){ state.linkingRouteId = null; renderRoutes(); return; }
  panning = {sx: e.clientX, sy: e.clientY, px: state.view.pan.x, py: state.view.pan.y};
  $('#canvas').classList.add('panning');
});
document.addEventListener('pointermove', e => {
  if (connecting){
    const dx = e.clientX - connecting.sx, dy = e.clientY - connecting.sy;
    if (dx * dx + dy * dy > 25) connecting.moved = true;
    if (connecting.moved) updateTemp(e.clientX, e.clientY);
  }
  if (dragging){
    const w = toWorld(e.clientX, e.clientY);
    const nx = Math.round(w.x - dragging.dx), ny = Math.round(w.y - dragging.dy);
    const dx = nx - dragging.item.x, dy = ny - dragging.item.y;
    if (dx || dy){
      for (const mem of dragging.members){
        mem.item.x += dx; mem.item.y += dy;
        mem.el.style.left = mem.item.x + 'px';
        mem.el.style.top = mem.item.y + 'px';
      }
      drawEdges();
    }
  }
  if (panning){
    state.view.pan.x = panning.px + (e.clientX - panning.sx);
    state.view.pan.y = panning.py + (e.clientY - panning.sy);
    applyView();
  }
});
document.addEventListener('pointerup', e => {
  if (connecting) finishConnect(e);
  if (dragging){ dragging = null; saveCanvasPositions(); }
  if (panning){ panning = null; $('#canvas').classList.remove('panning'); }
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && state.linkingRouteId){ state.linkingRouteId = null; renderRoutes(); }
});
$('#edges').addEventListener('click', e => {
  const g = e.target.closest ? e.target.closest('.eg') : null;
  if (!g) return;
  const m = state.graph.models.find(x => x.id === g.dataset.mid);
  if (!m) return;
  m.routeId = null;
  renderRoutes(); scheduleDraft('routes');
  showStatus(`已断开连线：${m.provider} / ${m.model}`);
});
$('#canvas').addEventListener('wheel', e => {
  e.preventDefault();
  zoomBy(Math.exp(-e.deltaY * 0.0015), e.clientX, e.clientY);
}, {passive: false});
$('#z-slider').addEventListener('input', e => {
  const z = ZOOM_STEPS[Number(e.target.value)];
  if (z) zoomBy(z / state.view.zoom);
});
$('#z-reset').onclick = () => { state.view = {pan: {x: 20, y: 20}, zoom: 1}; applyView(); };
(function(){
  const sp = $('#pal-splitter'), pal = $('#palette');
  if (!sp || !pal) return;
  let drag = null;
  sp.addEventListener('pointerdown', e => {
    if (e.button !== 0) return;
    e.preventDefault();
    sp.setPointerCapture(e.pointerId);
    sp.classList.add('dragging');
    drag = {x: e.clientX, w: pal.getBoundingClientRect().width};
  });
  sp.addEventListener('pointermove', e => {
    if (!drag) return;
    const max = Math.max(260, window.innerWidth - 380);
    pal.style.width = Math.min(max, Math.max(140, drag.w + e.clientX - drag.x)) + 'px';
  });
  const end = () => {
    if (!drag) return;
    drag = null; sp.classList.remove('dragging');
    const width = Math.round(pal.getBoundingClientRect().width);
    api('/config/api/ui', {palette_width: width}).then(r => {
      if (!r.ok) showStatus('布局保存失败：' + (r.error || ''), true);
    });
  };
  sp.addEventListener('pointerup', end);
  sp.addEventListener('pointercancel', end);
})();
function modelCardHeight(m){
  return providerDisabled(m.provider) ? 30 : 112;
}
function packGraph(){
  const canvas = $('#canvas');
  const cw = (canvas && canvas.clientWidth) || Math.max(600, window.innerWidth - 320);
  const ch = (canvas && canvas.clientHeight) || Math.max(400, window.innerHeight - 160);
  const limit = Math.max(280, ch * 0.8);
  const left = 20, top = 72, gapX = 30, gapY = 16, groupW = 660;
  const maxCols = Math.max(1, Math.floor((cw - left - 20 + gapX) / (groupW + gapX)));
  let col = 0, y = top;
  const place = (h, apply) => {
    if (y > top && y + h - top > limit && col + 1 < maxCols){ col++; y = top; }
    const x = left + col * (groupW + gapX);
    apply(x, y);
    y += h + gapY;
  };
  for (const r of state.graph.routes){
    const ms = state.graph.models.filter(m => m.routeId === r.id);
    const modelsH = ms.reduce((s, m) => s + modelCardHeight(m) + 14, 0);
    place(Math.max(140, modelsH), (x, gy) => {
      r.x = x; r.y = gy;
      let cy = gy;
      for (const m of ms){
        m.x = x + 320; m.y = cy;
        cy += modelCardHeight(m) + 14;
      }
    });
  }
  for (const m of state.graph.models){
    if (m.routeId && state.graph.routes.some(r => r.id === m.routeId)) continue;
    place(modelCardHeight(m), (x, gy) => { m.x = x; m.y = gy; });
  }
}
function layoutGraph(){
  const snap = v => Math.round(v / 20) * 20;
  const cluster = (items, valFn, tol) => {
    const out = [];
    for (const it of items.slice().sort((a, b) => valFn(a) - valFn(b))){
      const v = valFn(it);
      const last = out[out.length - 1];
      if (last && v - last.anchor <= tol){ last.items.push(it); last.sum += v; }
      else out.push({anchor: v, sum: v, items: [it]});
    }
    for (const c of out) c.center = c.sum / c.items.length;
    return out;
  };
  const routes = state.graph.routes;
  const rowY = new Map();
  for (const rc of cluster(routes, r => r.y, 60)){
    const y = Math.max(72, snap(rc.center));
    for (const r of rc.items) rowY.set(r, y);
  }
  const colX = new Map();
  let prevX = null;
  for (const cc of cluster(routes, r => r.x, 240)){
    let x = Math.max(40, snap(cc.center));
    if (prevX !== null) x = Math.max(x, prevX + 690);
    prevX = x;
    for (const r of cc.items) colX.set(r, x);
  }
  const columns = new Map();
  for (const r of routes){
    const x = colX.get(r);
    if (!columns.has(x)) columns.set(x, []);
    columns.get(x).push(r);
  }
  for (const [x, rs] of columns){
    rs.sort((a, b) => a.y - b.y || routes.indexOf(a) - routes.indexOf(b));
    let prevBottom = -Infinity;
    for (const r of rs){
      const ms = state.graph.models.filter(m => m.routeId === r.id);
      const modelsH = ms.reduce((s, m) => s + modelCardHeight(m) + 14, 0);
      let y = rowY.get(r);
      if (prevBottom !== -Infinity) y = Math.max(y, prevBottom + 16);
      r.x = x; r.y = y;
      let cy = y;
      for (const m of ms){
        m.x = x + 320; m.y = cy;
        cy += modelCardHeight(m) + 14;
      }
      prevBottom = y + Math.max(140, modelsH);
    }
  }
  const unlinked = state.graph.models.filter(m =>
    !m.routeId || !routes.some(r => r.id === m.routeId));
  for (const uc of cluster(unlinked, m => m.x, 120)){
    const x = Math.max(40, snap(uc.center));
    const ms = uc.items.slice().sort((a, b) =>
      a.y - b.y || state.graph.models.indexOf(a) - state.graph.models.indexOf(b));
    let y = Math.max(72, snap(ms[0].y));
    for (const m of ms){
      m.x = x; m.y = y;
      y += modelCardHeight(m) + 14;
    }
  }
}
async function probeTarget(m){
  const p = state.providers.find(x => x.name === m.provider);
  const key = p ? ((p.keys[0] || {}).key || '') : '';
  if (!p || !p.base_url || !key){
    const msg = 'provider 缺少 base_url 或 api_key';
    return {ok: false, upOk: false, upMsg: msg, clientOk: false, clientMsg: msg};
  }
  state.epTesting.add(m.id);
  renderRoutes();
  const res = await api('/config/api/provider/test',
    {base_url: p.base_url, api_key: key, wire: p.wire, model: m.model, client: true});
  state.epTesting.delete(m.id);
  return clientCheckOutcome(res);
}
async function testEndpoint(id){
  const m = state.graph.models.find(x => x.id === id);
  if (!m) return;
  const route = state.graph.routes.find(r => r.id === m.routeId);
  const out = await probeTarget(m);
  state.epResults[id] = out;
  if (state.autoLaid) layoutGraph();
  renderRoutes();
  const prefix = route && route.pattern ? route.pattern + ' → ' : '';
  const summary = out.ok ? '可用' : `上游${out.upOk ? '可用' : '❌ ' + out.upMsg}；客户端双协议${out.clientOk ? '可用' : '❌ ' + out.clientMsg}`;
  showStatus(`${prefix}${m.provider} / ${m.model}: ${summary}`);
}
async function testRoute(routeId){
  const r = state.graph.routes.find(x => x.id === routeId);
  if (!r) return;
  const ms = state.graph.models.filter(m => m.routeId === routeId);
  if (!ms.length){ showStatus(`路由 ${r.pattern || '(未命名)'} 没有连线模型`); return; }
  state.routeTesting.add(routeId);
  renderRoutes();
  let failed = 0;
  for (const m of ms){
    if (!state.graph.routes.some(x => x.id === routeId)) break;
    const out = await probeTarget(m);
    state.epResults[m.id] = out;
    m.disabled = !out.ok;
    if (!out.ok) failed++;
    if (state.autoLaid) layoutGraph();
    renderRoutes();
  }
  state.routeTesting.delete(routeId);
  renderRoutes(); scheduleDraft('routes');
  showStatus(`路由 ${r.pattern || '(未命名)'} 测试完成：${ms.length - failed} 通过已连通，${failed} 失败已断开`);
}
async function testAllRoutes(){
  if (state.globalTesting) return;
  if (!state.graph.routes.length){ showStatus('还没有路由'); return; }
  state.globalTesting = true;
  const btn = $('#global-test');
  if (btn){ btn.disabled = true; btn.textContent = '测试中…'; }
  let total = 0, failed = 0, routeCount = 0;
  for (const r of state.graph.routes.slice()){
    if (!state.graph.routes.some(x => x.id === r.id)) continue;
    const ms = state.graph.models.filter(m => m.routeId === r.id);
    routeCount++;
    if (ms.length){
      state.routeTesting.add(r.id);
      renderRoutes();
      for (const m of ms){
        if (!state.graph.models.some(x => x.id === m.id)) continue;
        const out = await probeTarget(m);
        state.epResults[m.id] = out;
        m.disabled = !out.ok;
        total++;
        if (!out.ok) failed++;
        if (state.autoLaid) layoutGraph();
        renderRoutes();
      }
      state.routeTesting.delete(r.id);
      renderRoutes();
    }
  }
  state.globalTesting = false;
  if (btn){ btn.disabled = false; btn.textContent = '测试所有路由'; }
  scheduleDraft('routes');
  showStatus(`测试所有路由完成：${routeCount} 条路由 / ${total} 个模型，${total - failed} 通过已连通，${failed} 失败已断开`);
}
$('#global-test').onclick = testAllRoutes;
function autoLayout(){
  layoutGraph();
  state.autoLaid = true;
  state.view = {pan: {x: 20, y: 20}, zoom: 1};
  renderRoutes();
  saveCanvasPositions();
  showStatus('已自动布局');
}
$('#auto-layout').onclick = autoLayout;
$('#add-route').onclick = () => {
  const maxY = state.graph.routes.reduce((a, r) => Math.max(a, r.y), 0);
  const r = {id: nextId('r'), pattern: '', strategy: 'auto', _orig: {}, _single: false,
             x: 40, y: state.graph.routes.length ? maxY + 150 : 30};
  state.graph.routes.push(r);
  renderRoutes(); scheduleDraft('routes');
  const inp = $(`.cnode[data-id="${r.id}"] .npattern`);
  if (inp) inp.focus();
};
document.addEventListener('dragstart', e => {
  if (e.target.closest && e.target.closest('button')){ e.preventDefault(); return; }
  const it = e.target.closest ? e.target.closest('.pitem') : null;
  if (!it) return;
  e.dataTransfer.setData('application/json',
    JSON.stringify({provider: it.dataset.provider, model: it.dataset.model}));
  e.dataTransfer.effectAllowed = 'copy';
});
$('#canvas').addEventListener('dragover', e => {
  e.preventDefault();
  e.dataTransfer.dropEffect = 'copy';
});
$('#canvas').addEventListener('drop', e => {
  e.preventDefault();
  let payload = null;
  try { payload = JSON.parse(e.dataTransfer.getData('application/json')); } catch (_) {}
  if (!payload || !payload.provider || !payload.model) return;
  const w = toWorld(e.clientX, e.clientY);
  const routeEl = e.target.closest ? e.target.closest('.cnode.route') : null;
  const rid = routeEl ? routeEl.dataset.id : null;
  let x = Math.round(w.x - 105), y = Math.round(w.y - 28);
  if (rid){
    const r = state.graph.routes.find(z => z.id === rid);
    const n = state.graph.models.filter(m => m.routeId === rid).length;
    if (r){ x = r.x + 280; y = r.y + n * 96; }
  }
  state.graph.models.push({id: nextId('m'), provider: payload.provider, model: payload.model,
    disabled: false, weight: 10, routeId: rid, x, y});
  renderRoutes(); scheduleDraft('routes');
  showStatus(rid
    ? `已添加并连线：${payload.provider} / ${payload.model}`
    : `已添加模型卡片：${payload.provider} / ${payload.model}（拖路由圆点连线）`);
});
async function delProvider(i){
  const p = state.providers[i];
  const refs = providerRefs(p.name);
  if (refs.length){ await uiAlert(`“${p.name}” 仍被这些路由引用，不能删除：\\n${refs.join(', ')}`, {title:'无法删除'}); return; }
  if (!(await uiConfirm(`删除 provider “${p.name}”？（写入草稿，应用后才生效）`, {title:'删除 provider', okText:'删除', danger:true}))) return;
  state.providers.splice(i, 1);
  delete state.raw.providers[p.name];
  renderAll(); scheduleDraft('providers');
}

/* ---------- provider model tests ---------- */
function modelKey(provName, model){ return provName + '::' + model; }
async function testModel(provName, model){
  const mk = modelKey(provName, model);
  const p = state.providers.find(x => x.name === provName);
  const key = p ? ((p.keys[0] || {}).key || '') : '';
  if (!p || !p.base_url || !key){
    if (p) state.results[mk] = {ok:false, message:'缺少 base_url 或 api_key'};
    renderPalette();
    showStatus(`${provName} / ${model}: ❌ 缺少 base_url 或 api_key`, true);
    return false;
  }
  state.testingModels.add(mk);
  renderPalette();
  const r = await api('/config/api/provider/test',
    {base_url:p.base_url, api_key:key, wire:p.wire, model});
  state.testingModels.delete(mk);
  state.results[mk] = {ok: !!r.ok, message: r.ok ? 'ok' : testFailReason(r.status, r.message || r.error || '失败')};
  renderPalette();
  showStatus(`${provName} / ${model}: ${r.ok ? '✅ 可用' : '❌ ' + state.results[mk].message}`, !r.ok);
  return !!r.ok;
}
async function testOneModel(provName, model){
  const mk = modelKey(provName, model);
  if (state.testingModels.has(mk) || state.testing.has(provName)) return;
  await testModel(provName, model);
}
async function testAllModels(provName){
  const p = state.providers.find(x => x.name === provName);
  if (!p || !p.models.length || state.testing.has(provName)) return;
  const models = p.models.slice();
  state.testing.add(provName);
  renderPalette();
  let failed = 0;
  for (const m of models){
    if (!state.providers.some(x => x.name === provName)) break;
    if (!(await testModel(provName, m))) failed++;
  }
  state.testing.delete(provName);
  renderPalette();
  showStatus(`${provName} 测试完成：${models.length - failed} 通过，${failed} 失败`, failed > 0);
}

/* ---------- provider modal ---------- */
let editing = null;
function openModal(i){
  editing = (i === null || i === undefined) ? null : i;
  const p = editing === null
    ? {name:'', base_url:'', wire:'anthropic', keys:[], models:[]}
    : state.providers[editing];
  $('#mtitle').textContent = editing === null ? '添加 provider' : `编辑 provider · ${p.name}`;
  $('#f-name').value = p.name; $('#f-name').disabled = false;
  $('#f-base').value = p.base_url;
  $('#f-wire').value = p.wire;
  $('#f-keys').value = p.keys.map(k => k.key).join('\\n');
  $('#f-models').value = p.models.join('\\n');
  $('#f-result').textContent = '';
  $('#modal').showModal();
}
function buildKeys(list, prev){
  const byVal = new Map(prev.map(k => [k.key, k]));
  const seen = new Set(); const out = [];
  for (const v of list){ if (seen.has(v)) continue; seen.add(v); out.push(byVal.get(v) || v); }
  return out;
}
$('#add-provider').onclick = () => openModal(null);
$('#f-cancel').onclick = () => $('#modal').close();
$('#f-test').onclick = async () => {
  const keys = lines('#f-keys');
  const base_url = $('#f-base').value.trim().replace(/\\/$/, '');
  const wire = $('#f-wire').value;
  if (!base_url || !keys.length){ await uiAlert('先填 base_url 和一条 api_key'); return; }
  $('#f-result').textContent = '测试中…';
  const r = await api('/config/api/provider/test', {base_url, api_key:keys[0], wire});
  $('#f-result').textContent = (r.ok ? '✅ ' : '❌ ') + (r.message || r.error || '');
  if (!r.ok) return;
  const m = await api('/config/api/provider/models', {base_url, api_key:keys[0], wire});
  if (m.ok && m.models.length){
    const merged = [...new Set([...lines('#f-models'), ...m.models])];
    $('#f-models').value = merged.join('\\n');
    $('#f-result').textContent += ` · 拉到 ${m.models.length} 个模型`;
  } else {
    $('#f-result').textContent += ' · 未拉到模型列表，可手填';
  }
};
function renameProviderRefs(oldName, newName){
  const fix = r => {
    if (!r) return;
    if (r.provider === oldName) r.provider = newName;
    (r.targets || []).forEach(t => { if (t.provider === oldName) t.provider = newName; });
  };
  (state.raw.routes || []).forEach(fix);
  (state.raw.schedule || []).forEach(s => (s.routes || []).forEach(fix));
  state.graph.routes.forEach(v => fix(v._orig));
  state.graph.models.forEach(m => { if (m.provider === oldName) m.provider = newName; });
}
$('#f-save').onclick = async () => {
  const name = $('#f-name').value.trim();
  const base = $('#f-base').value.trim();
  const wire = $('#f-wire').value;
  const keys = lines('#f-keys');
  const models = lines('#f-models');
  if (!name || !base || !keys.length){ await uiAlert('名称、base_url、至少一条 api_key 必填'); return; }
  if (editing === null && state.providers.some(p => p.name === name)){
    await uiAlert('同名 provider 已存在'); return;
  }
  const oldName = editing === null ? null : state.providers[editing].name;
  if (oldName !== null && name !== oldName){
    if (state.providers.some((p, idx) => idx !== editing && p.name === name)){
      await uiAlert('同名 provider 已存在'); return;
    }
    const next = {};
    for (const [k, v] of Object.entries(state.raw.providers || {})){
      if (k === oldName) next[name] = null; else next[k] = v;
    }
    state.raw.providers = next;
    renameProviderRefs(oldName, name);
  }
  const prevKeys = editing === null ? [] : state.providers[editing].keys;
  const orig = editing === null ? {} : state.providers[editing].orig;
  const entry = Object.assign({}, orig, {base_url:base, api_keys:buildKeys(keys, prevKeys)});
  if (wire === 'anthropic') delete entry.wire; else entry.wire = wire;
  if (models.length) entry.available_models = models; else delete entry.available_models;
  state.raw.providers = state.raw.providers || {};
  state.raw.providers[name] = entry;
  const view = {name, base_url:base, wire, disabled:!!entry.disabled, keys:keyEntries(entry), models, orig:entry};
  if (editing === null) state.providers.push(view); else state.providers[editing] = view;
  $('#modal').close();
  renderAll(); scheduleDraft('providers');
};

/* ---------- draft autosave + apply ---------- */
let draftTimer = null;
function updateApplyIndicators(){
  const p = $('#apply-providers');
  if (p){
    p.disabled = !state.pendingProviders;
    p.classList.toggle('needs-apply', !!state.pendingProviders);
  }
  const r = $('#apply-routes');
  if (r){
    r.disabled = !state.pendingRoutes;
    r.classList.toggle('needs-apply', !!state.pendingRoutes);
  }
}
function scheduleDraft(section){
  if (section === 'providers'){
    state.dirtyProviders = true;
    state.pendingProviders = true;
  } else if (section === 'routes'){
    state.dirtyRoutes = true;
    state.pendingRoutes = true;
  }
  updateApplyIndicators();
  clearTimeout(draftTimer);
  draftTimer = setTimeout(flushDraft, 500);
}
async function flushDraft(){
  clearTimeout(draftTimer); draftTimer = null;
  if (!state.raw) return true;
  const sendProviders = state.dirtyProviders;
  const sendRoutes = state.dirtyRoutes;
  if (!sendProviders && !sendRoutes) return true;
  state.dirtyProviders = false;
  state.dirtyRoutes = false;
  const body = {};
  if (sendProviders) body.providers = state.raw.providers || {};
  if (sendRoutes) body.routes = buildRoutes(true);
  const r = await api('/config/api/draft', body);
  if (r.ok) showStatus('草稿已自动保存（未应用）');
  else {
    if (sendProviders) state.dirtyProviders = true;
    if (sendRoutes) state.dirtyRoutes = true;
    showStatus('草稿保存失败：' + (r.error || ''), true);
    return false;
  }
  return true;
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'hidden' && draftTimer) flushDraft();
});

function buildRoutes(quiet){
  const out = [];
  for (const v of state.graph.routes){
    if (!v.pattern && !quiet) throw new Error('路由 pattern 不能为空');
    const o = JSON.parse(JSON.stringify(v._orig || {}));
    o.pattern = v.pattern;
    ['provider','model','targets','strategy','preserve_model','active_key'].forEach(k => delete o[k]);
    if (o.favor_name === '') delete o.favor_name;
    const ts = state.graph.models.filter(m => m.routeId === v.id)
      .map(t => ({provider:t.provider, model:t.model || '', disabled:!!t.disabled}));
    if (!ts.length){
      if (!quiet) throw new Error(`路由 ${v.pattern} 至少需要一个模型连线`);
      o.targets = [];
      if (v.strategy !== 'auto') o.strategy = v.strategy;
      out.push(o); continue;
    }
    if (v._single && ts.length === 1 && !ts[0].disabled){
      o.provider = ts[0].provider;
      if (ts[0].model) o.model = ts[0].model;
      if (v._orig && v._orig.provider === ts[0].provider){
        if (v._orig.preserve_model && !ts[0].model) o.preserve_model = true;
        if (v._orig.active_key) o.active_key = v._orig.active_key;
      }
      if (v.strategy !== 'auto') o.strategy = v.strategy;
      out.push(o); continue;
    }
    o.targets = ts.map(t => {
      const d = {provider:t.provider};
      if (t.model) d.model = t.model;
      if (t.weight !== 1 && Number.isFinite(t.weight) && t.weight > 0) d.weight = t.weight;
      if (t.disabled) d.disabled = true;
      return d;
    });
    if (v.strategy !== 'auto') o.strategy = v.strategy;
    out.push(o);
  }
  return out;
}
const BG_DEFAULTS = {route_bg:{color:'#facc15', opacity:30}, model_bg:{color:'#facc15', opacity:30}};
let bgPrefs = {route_bg:{...BG_DEFAULTS.route_bg}, model_bg:{...BG_DEFAULTS.model_bg}};
function validBgPref(v, fallback){
  if (!v || typeof v.color !== 'string' || !/^#[0-9a-fA-F]{6}$/.test(v.color)) return {...fallback};
  const opacity = Number(v.opacity);
  if (!Number.isFinite(opacity)) return {...fallback};
  return {color:v.color.toLowerCase(), opacity:Math.max(0, Math.min(100, Math.round(opacity)))};
}
function rgbaOf(pref){
  const n = parseInt(pref.color.slice(1), 16);
  return `rgba(${n >> 16}, ${(n >> 8) & 255}, ${n & 255}, ${(pref.opacity / 100).toFixed(2)})`;
}
function applyBgPrefs(prefs){
  const p = prefs || bgPrefs;
  document.documentElement.style.setProperty('--route-bg', rgbaOf(p.route_bg));
  document.documentElement.style.setProperty('--model-bg', rgbaOf(p.model_bg));
}
function applyUi(ui){
  const w = ui && ui.palette_width;
  if (typeof w === 'number'){
    const max = Math.max(260, window.innerWidth - 380);
    $('#palette').style.width = Math.min(max, Math.max(120, w)) + 'px';
  }
  savedCanvas = ui && ui.canvas ? ui.canvas : null;
  state.collapsed = new Set(Array.isArray(ui && ui.collapsed_providers) ? ui.collapsed_providers : []);
  bgPrefs = {
    route_bg: validBgPref(ui && ui.route_bg, BG_DEFAULTS.route_bg),
    model_bg: validBgPref(ui && ui.model_bg, BG_DEFAULTS.model_bg),
  };
  applyBgPrefs();
}
function fillColorSettings(){
  for (const k of ['route', 'model']){
    const p = bgPrefs[k + '_bg'];
    $(`#c-${k}-color`).value = p.color;
    $(`#c-${k}-opacity`).value = p.opacity;
    $(`#c-${k}-opacity-val`).textContent = p.opacity + '%';
  }
}
function colorSettingsValue(){
  const read = k => ({color: $(`#c-${k}-color`).value, opacity: Number($(`#c-${k}-opacity`).value)});
  return {route_bg: read('route'), model_bg: read('model')};
}
function previewColorSettings(){
  const p = colorSettingsValue();
  for (const k of ['route', 'model']) $(`#c-${k}-opacity-val`).textContent = p[k + '_bg'].opacity + '%';
  applyBgPrefs(p);
}
$('#ui-settings-open').onclick = () => { fillColorSettings(); $('#ui-settings').showModal(); };
$('#ui-settings').addEventListener('close', () => applyBgPrefs());
for (const k of ['route', 'model']){
  $(`#c-${k}-color`).addEventListener('input', previewColorSettings);
  $(`#c-${k}-opacity`).addEventListener('input', previewColorSettings);
}
$('#ui-settings-reset').onclick = () => {
  for (const k of ['route', 'model']){
    $(`#c-${k}-color`).value = BG_DEFAULTS[k + '_bg'].color;
    $(`#c-${k}-opacity`).value = BG_DEFAULTS[k + '_bg'].opacity;
  }
  previewColorSettings();
};
$('#ui-settings-cancel').onclick = () => $('#ui-settings').close();
$('#ui-settings-save').onclick = async () => {
  const p = colorSettingsValue();
  const r = await api('/config/api/ui', p);
  if (!r.ok){ showStatus('外观设置保存失败：' + (r.error || ''), true); return; }
  bgPrefs = p;
  applyBgPrefs();
  $('#ui-settings').close();
  showStatus('外观设置已保存');
};
async function reload(){
  const data = await api('/config/api/load');
  if (!data.ok){ showStatus('加载失败：' + (data.error || ''), true); return false; }
  state.raw = data.config || {};
  state.autoUsage = data.auto_usage || {};
  state.autoLast = data.auto_last || {};
  if (data.drafts){
    state.pendingProviders = !!data.drafts.providers;
    state.pendingRoutes = !!data.drafts.routes;
  }
  updateApplyIndicators();
  applyUi(data.ui);
  await loadStats();
  normalize(); renderAll();
  return data;
}
async function applyProviders(){
  if (!(await flushDraft())) return;
  showStatus('应用中…');
  const r = await api('/config/api/apply', {scope: 'providers', providers: state.raw.providers || {}});
  if (!r.ok){ showStatus('Provider 应用失败：' + (r.error || '未知错误'), true); return; }
  state.dirtyProviders = false;
  await reload();
  showStatus(`Provider 已应用${r.backup ? '，备份 ' + r.backup : ''}，约 2 秒后自动生效`);
}
async function applyRoutes(){
  let routes;
  try { routes = buildRoutes(false); }
  catch (e){ await uiAlert(e.message); return; }
  if (!(await flushDraft())) return;
  showStatus('应用中…');
  const r = await api('/config/api/apply', {scope: 'routes', routes});
  if (!r.ok){ showStatus('路由应用失败：' + (r.error || '未知错误'), true); return; }
  state.dirtyRoutes = false;
  await reload();
  showStatus(`路由已应用${r.backup ? '，备份 ' + r.backup : ''}，约 2 秒后自动生效`);
}
$('#apply-providers').onclick = applyProviders;
$('#apply-routes').onclick = applyRoutes;
$('#global-stats').onclick = () => openStats();
$('#stats-clear').onclick = clearStats;
$('#stats-close').onclick = () => { $('#stats-tip').hidden = true; $('#stats-dialog').close(); };
$('#stats-show-tokens').onchange = e => { state.statsShow.tokens = e.target.checked; renderStatsDialog(); };
$('#stats-show-requests').onchange = e => { state.statsShow.requests = e.target.checked; renderStatsDialog(); };
let statsDrag = null, statsSuppressClick = false;
$('#stats-body').addEventListener('wheel', e => {
  const svg = e.target.closest && e.target.closest('svg.stat-svg');
  const m = state.statsMode;
  if (!svg || !m || svg.dataset.mode !== 'day') return;
  e.preventDefault();
  if (Math.abs(e.deltaX) > Math.abs(e.deltaY)){ statsPan(e.deltaX * (m.to - m.from + 1) / 240); return; }
  const rect = svg.getBoundingClientRect();
  const px = (e.clientX - rect.left) / rect.width * STATS_W;
  const span = m.to - m.from + 1;
  const anchor = Math.min(m.to, Math.max(m.from, m.from + (px - STATS_X0) / (STATS_X1 - STATS_X0) * span));
  statsZoom(Math.exp(e.deltaY * 0.002), anchor);
}, {passive: false});
$('#stats-body').addEventListener('pointerdown', e => {
  const svg = e.target.closest && e.target.closest('svg.stat-svg');
  if (!svg || svg.dataset.mode !== 'day') return;
  statsDrag = {x: e.clientX, moved: false};
  e.preventDefault();
});
window.addEventListener('pointermove', e => {
  if (!statsDrag || !state.statsMode) return;
  const svg = $('#stats-body svg.stat-svg');
  if (!svg){ statsDrag = null; return; }
  const span = state.statsMode.to - state.statsMode.from + 1;
  const dayPx = svg.getBoundingClientRect().width * (STATS_X1 - STATS_X0) / STATS_W / span;
  const dx = e.clientX - statsDrag.x;
  if (Math.abs(dx) < 2 || !dayPx) return;
  statsDrag.x = e.clientX;
  statsDrag.moved = true;
  statsPan(-dx / dayPx);
});
window.addEventListener('pointerup', () => {
  if (statsDrag && statsDrag.moved) statsSuppressClick = true;
  statsDrag = null;
});
$('#stats-body').addEventListener('click', e => {
  if (statsSuppressClick){ statsSuppressClick = false; return; }
  if (state.statsDay) return;
  const band = e.target.closest && e.target.closest('.stat-band');
  const svg = e.target.closest && e.target.closest('svg.stat-svg');
  if (!band || !svg || !band.dataset.day) return;
  openStatsDay(svg.dataset.pat, band.dataset.day);
});
$('#stats-body').addEventListener('mousemove', e => {
  const tip = $('#stats-tip');
  const svg = !statsDrag && e.target.closest && e.target.closest('svg.stat-svg');
  if (!svg){ tip.hidden = true; return; }
  const isHour = svg.dataset.mode === 'hour';
  const m = isHour ? {from: 0, to: 23} : state.statsMode;
  const rect = svg.getBoundingClientRect();
  const px = (e.clientX - rect.left) / rect.width * STATS_W;
  const span = m.to - m.from + 1;
  const idx = Math.floor(m.from + (px - STATS_X0) / (STATS_X1 - STATS_X0) * span);
  const s = state.stats[svg.dataset.pat];
  const d = isHour
    ? (state.statsDay && state.statsDay.rows && state.statsDay.rows[idx])
    : (s && s.recent && s.recent.days && s.recent.days[idx]);
  if (px < STATS_X0 || px > STATS_X1 || !d){ tip.hidden = true; return; }
  $('#stats-tip-date').textContent = isHour ? state.statsDay.day + ' ' + d.day + '（UTC）' : d.day;
  $('#stats-tip-body').innerHTML = '<table>' + (d.models || []).map(mm =>
    `<tr><td>${esc(mm.model)}</td><td>${mm.requests} 次</td><td>${fmtTokens(mm.input_tokens + mm.output_tokens)} tokens</td></tr>`
  ).join('') + '</table>';
  tip.hidden = false;
  tip.style.left = Math.max(4, Math.min(e.clientX + 12, window.innerWidth - tip.offsetWidth - 8)) + 'px';
  tip.style.top = (e.clientY + 14) + 'px';
});
$('#stats-body').addEventListener('mouseleave', () => { $('#stats-tip').hidden = true; });
$('#strategy-help-close').onclick = () => $('#strategy-help').close();

/* ---------- profiles ---------- */
let profileList = [];
async function loadProfiles(){
  const r = await api('/config/api/profiles');
  if (!r.ok) return;
  profileList = r.profiles || [];
  const sel = $('#profile-select');
  sel.innerHTML = '';
  for (const p of profileList){
    const opt = document.createElement('option');
    opt.value = p.name;
    opt.textContent = p.name;
    sel.appendChild(opt);
  }
  sel.value = r.active || (profileList[0] && profileList[0].name) || '';
}
$('#profile-select').onchange = async () => {
  const name = $('#profile-select').value;
  if (name === ($('#profile-select').dataset.active || 'default')) return;
  const r = await api('/config/api/profiles/switch', {name});
  if (!r.ok){ showStatus('切换失败：' + (r.error || ''), true); await loadProfiles(); return; }
  location.reload();
};
let pdMode = 'new';
function openProfileDialog(mode){
  pdMode = mode;
  $('#pd-new').hidden = mode !== 'new';
  $('#pd-import').hidden = mode !== 'import';
  $('#pd-export').hidden = mode !== 'export';
  $('#pd-title').textContent = {new:'新建 profile', import:'导入 profile', export:'导出 profile'}[mode];
  if (mode === 'export'){
    const sel = $('#pd-export-select');
    sel.innerHTML = '';
    for (const p of profileList){
      const opt = document.createElement('option');
      opt.value = p.name; opt.textContent = p.name;
      sel.appendChild(opt);
    }
    sel.value = $('#profile-select').value;
    $('#pd-export-password').value = ''; $('#pd-export-password2').value = '';
  }
  if (mode === 'new') $('#pd-name').value = '';
  if (mode === 'import'){ $('#pd-import-name').value = ''; $('#pd-import-password').value = ''; $('#pd-import-file').value = ''; }
  $('#profile-dialog').showModal();
}
$('#profile-new').onclick = () => openProfileDialog('new');
$('#profile-import').onclick = () => openProfileDialog('import');
$('#profile-export').onclick = () => openProfileDialog('export');
$('#pd-cancel').onclick = () => $('#profile-dialog').close();
$('#pd-ok').onclick = async () => {
  if (pdMode === 'new'){
    const name = $('#pd-name').value.trim();
    if (!name){ await uiAlert('请输入名称'); return; }
    const r = await api('/config/api/profiles/new', {name});
    if (!r.ok){ await uiAlert('新建失败：' + (r.error || '')); return; }
    location.reload();
  } else if (pdMode === 'import'){
    const file = $('#pd-import-file').files[0];
    if (!file){ await uiAlert('请选择文件'); return; }
    const buf = await file.arrayBuffer();
    let bin = '';
    const bytes = new Uint8Array(buf);
    for (let i = 0; i < bytes.length; i += 0x8000)
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    const body = {password: $('#pd-import-password').value, data_b64: btoa(bin)};
    const name = $('#pd-import-name').value.trim();
    if (name) body.name = name;
    let r = await api('/config/api/profiles/import', body);
    if (r.exists && await uiConfirm(`profile “${r.name}” 已存在，用导入的内容覆盖它？（当前内容会被替换）`, {title:'导入 profile', okText:'覆盖', danger:true})){
      body.overwrite = true;
      r = await api('/config/api/profiles/import', body);
    }
    if (!r.ok){ await uiAlert('导入失败：' + (r.error || '')); return; }
    $('#profile-dialog').close();
    if (r.active){ location.reload(); return; }
    await loadProfiles();
    showStatus('已导入 profile：' + r.name + '（在右上角下拉切换）');
  } else {
    const p1 = $('#pd-export-password').value, p2 = $('#pd-export-password2').value;
    if (p1 !== p2){ await uiAlert('两次密码不一致'); return; }
    const r = await api('/config/api/profiles/export', {name: $('#pd-export-select').value, password: p1});
    if (!r.ok){ await uiAlert('导出失败：' + (r.error || '')); return; }
    const bin = atob(r.data_b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const blob = new Blob([bytes], {type: r.filename.endsWith('.json') ? 'application/json' : 'application/octet-stream'});
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob); a.download = r.filename;
    a.click(); URL.revokeObjectURL(a.href);
    $('#profile-dialog').close();
  }
};
$('#profile-rename').onclick = async () => {
  const old = $('#profile-select').value;
  if (!old) return;
  const next = (prompt(`把 profile “${old}” 改名为：`, old) || '').trim();
  if (!next || next === old) return;
  const r = await api('/config/api/profiles/rename', {name: old, new_name: next});
  if (!r.ok){ showStatus('改名失败：' + (r.error || ''), true); return; }
  location.reload();
};
$('#profile-delete').onclick = async () => {
  const name = $('#profile-select').value;
  if (!name) return;
  if (!(await uiConfirm(`删除 profile “${name}”？（不可恢复）`, {title:'删除 profile', okText:'删除', danger:true}))) return;
  const r = await api('/config/api/profiles/delete', {name});
  if (!r.ok){ showStatus('删除失败：' + (r.error || ''), true); return; }
  if (r.active) location.reload();
  else await loadProfiles();
};

/* ---------- client keys ---------- */
let ckList = [];
function genClientKey(profile){
  const b = new Uint8Array(18);
  crypto.getRandomValues(b);
  let s = '';
  for (const x of b) s += String.fromCharCode(x);
  const nonce = btoa(s).replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, '');
  return 'sk-' + (profile || 'default') + '-' + nonce;
}
function maskClientKey(k){
  const s = String(k || '');
  if (s.startsWith('fg-')) return 'fg-••••••••';
  const i = s.lastIndexOf('-');
  if (s.startsWith('sk-') && i > 2) return s.slice(0, i + 1) + '••••••••';
  return '••••••••';
}
async function copyToClipboard(text){
  let wrote = false;
  try {
    if (navigator.clipboard && window.isSecureContext){
      await navigator.clipboard.writeText(text);
      wrote = true;
    }
  } catch (e) {}
  if (!wrote){
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed'; ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.focus(); ta.select();
    try { wrote = document.execCommand('copy'); } catch (e) {}
    ta.remove();
  }
  if (!wrote) return false;
  // read back: some browsers report success while writing nothing
  try {
    if (navigator.clipboard && navigator.clipboard.readText && window.isSecureContext){
      return (await navigator.clipboard.readText()) === text;
    }
  } catch (e) {}
  return true;
}
function renderClientKeys(){
  const box = $('#ck-list');
  box.innerHTML = '';
  if (!ckList.length){
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 5; td.className = 'ck-empty'; td.textContent = '还没有 API key';
    tr.appendChild(td); box.appendChild(tr);
    return;
  }
  ckList.forEach((k, i) => {
    const tr = document.createElement('tr');
    const name = document.createElement('td'); name.className = 'ck-name';
    name.textContent = k.name || '(未命名)';
    const key = document.createElement('td');
    const keyWrap = document.createElement('div'); keyWrap.className = 'ck-keycell';
    const maskEl = document.createElement('span'); maskEl.className = 'ck-mask';
    maskEl.textContent = maskClientKey(k.key);
    maskEl.title = '点击显示/隐藏完整 key';
    const eye = document.createElement('button');
    eye.type = 'button'; eye.className = 'tiny'; eye.textContent = '👁';
    eye.title = '显示/隐藏完整 key';
    const setShown = shown => {
      maskEl.classList.toggle('revealed', shown);
      maskEl.textContent = shown ? k.key : maskClientKey(k.key);
      eye.textContent = shown ? '🙈' : '👁';
    };
    maskEl.onclick = () => setShown(!maskEl.classList.contains('revealed'));
    eye.onclick = () => setShown(!maskEl.classList.contains('revealed'));
    const copy = document.createElement('button');
    copy.type = 'button'; copy.className = 'tiny'; copy.textContent = '复制';
    copy.onclick = async () => {
      const ok = await copyToClipboard(k.key);
      if (ok){
        copy.textContent = '已复制';
        setTimeout(() => { if (copy.isConnected) copy.textContent = '复制'; }, 1200);
      } else {
        await uiAlert('复制失败，请重试');
      }
    };
    keyWrap.appendChild(maskEl);
    key.appendChild(keyWrap);
    const eyeTd = document.createElement('td'); eyeTd.appendChild(eye);
    const copyTd = document.createElement('td'); copyTd.appendChild(copy);
    const action = document.createElement('td');
    const del = document.createElement('button');
    del.type = 'button'; del.className = 'danger'; del.textContent = '删除';
    del.onclick = () => removeClientKey(i);
    action.appendChild(del);
    tr.append(name, key, eyeTd, copyTd, action);
    box.appendChild(tr);
  });
}
async function loadClientKeys(){
  const r = await api('/config/api/client-keys');
  if (!r.ok){ await uiAlert('加载失败：' + (r.error || '')); return; }
  ckList = r.client_keys || [];
  $('#ck-profile').textContent = r.profile || 'default';
  $('#ck-path').textContent = r.path || '';
  renderClientKeys();
}
async function saveClientKeys(next){
  const r = await api('/config/api/client-keys', {client_keys: next});
  if (!r.ok){ await uiAlert('保存失败：' + (r.error || '')); return false; }
  ckList = next;
  renderClientKeys();
  showStatus('客户端 API key 已更新' + (r.backup ? '，备份 ' + r.backup : '') + '，约 2 秒后自动生效');
  return true;
}
async function removeClientKey(i){
  const k = ckList[i];
  if (!(await uiConfirm(`删除客户端 key “${k.name || '(未命名)'}”？`, {title:'删除客户端 key', okText:'删除', danger:true}))) return;
  await saveClientKeys(ckList.filter((_, j) => j !== i));
}
async function addClientKey(){
  const name = $('#ck-name').value.trim();
  if (!name){ await uiAlert('请输入名称'); $('#ck-name').focus(); return; }
  if (ckList.some(k => k.name === name)){ await uiAlert('同名 API key 已存在'); $('#ck-name').focus(); return; }
  if (await saveClientKeys(ckList.concat([{key: genClientKey($('#ck-profile').textContent), name}]))){
    $('#ck-name').value = '';
    $('#ck-name').focus();
  }
}
$('#client-keys-open').onclick = async () => {
  ckList = [];
  await loadClientKeys();
  $('#client-keys-dialog').showModal();
};
$('#ck-close').onclick = () => $('#client-keys-dialog').close();
$('#ck-add').onclick = addClientKey;
$('#ck-name').addEventListener('keydown', (e) => {
  if (e.key === 'Enter'){ e.preventDefault(); addClientKey(); }
});

/* ---------- boot ---------- */
async function loadPage(){
  showStatus('加载中…');
  await loadProfiles();
  $('#profile-select').dataset.active = $('#profile-select').value;
  const data = await reload();
  if (!data) return;
  showStatus(data.has_draft ? '已载入未应用的草稿' : '');
}
(async function boot(){
  localStorage.removeItem('flexgate_admin_token');
  const r = await api('/config/api/auth/status');
  if (r.ok && !r.authed){
    adminGateMode = r.configured ? 'login' : 'setup';
    showAdminGate();
    return;
  }
  if (!r.ok){ showStatus('加载失败：' + (r.error || ''), true); return; }
  await loadPage();
})();
</script>
</body>
</html>
"""