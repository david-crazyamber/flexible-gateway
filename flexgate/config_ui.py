"""Config management page served by the gateway at ``GET /config``.

Edits never touch ``config.yaml`` directly: providers and routes are kept as
a draft in two files next to it (``config.draft.providers.json`` and
``config.draft.routes.yml``) which the page autosaves. Only the "应用"
button merges the draft into the live config: validate with the normal
loader, keep a timestamped backup, atomically replace the file. The gateway's
2-second mtime watcher then applies the change.

Trust boundary: this is localhost-only (the gateway binds 127.0.0.1 by
default) and unauthenticated, like the rest of the gateway. POST endpoints
require ``Content-Type: application/json``; a cross-origin HTML form cannot
send that, and no CORS headers are served, so browsers block CSRF writes.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import time
from urllib.parse import urlsplit

import httpx
import yaml
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from flexgate.config import ApiKey, ProviderConfig, load_config
from flexgate.healthcheck import _check_one
from flexgate.migrate import CURRENT_CONFIG_VERSION, read_raw_config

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


async def config_page(request: Request) -> HTMLResponse:
    return HTMLResponse(INDEX_HTML)


def _draft_paths(config_path: str) -> tuple[str, str]:
    directory = os.path.dirname(os.path.abspath(config_path))
    return (
        os.path.join(directory, "config.draft.providers.json"),
        os.path.join(directory, "config.draft.routes.yml"),
    )


def _read_draft(config_path: str) -> tuple[dict | None, list | None]:
    providers_path, routes_path = _draft_paths(config_path)
    providers = routes = None
    if os.path.exists(providers_path):
        with open(providers_path, encoding="utf-8") as f:
            providers = json.load(f)
    if os.path.exists(routes_path):
        with open(routes_path, encoding="utf-8") as f:
            routes = yaml.safe_load(f)
    return providers, routes


def _remove_draft(config_path: str, scope: str = "all") -> None:
    providers_path, routes_path = _draft_paths(config_path)
    if scope in ("all", "providers"):
        _unlink(providers_path)
    if scope in ("all", "routes"):
        _unlink(routes_path)


def _ui_path(config_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(config_path)), "config.ui.json")


def _read_ui(config_path: str) -> dict:
    path = _ui_path(config_path)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _atomic_text(path: str, text: str) -> None:
    tmp = f"{path}.tmp-{time.time_ns()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o600)  # the providers draft holds API keys
    os.replace(tmp, path)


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
    return JSONResponse({
        "ok": True,
        "config": raw,
        "path": path,
        "has_draft": has_draft,
        "current_version": CURRENT_CONFIG_VERSION,
        "ui": _read_ui(path),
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
    result = await _check_one(client, provider, model, timeout=20.0)
    return JSONResponse({"ok": result.ok, "status": result.status, "message": result.message})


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


def _backup(path: str) -> str | None:
    if not os.path.exists(path):
        return None
    backup = f"{path}.backup-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(path, backup)
    for old in sorted(glob.glob(f"{path}.backup-*"))[:-BACKUP_KEEP]:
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
    providers_path, routes_path = _draft_paths(path)
    try:
        if providers is not None:
            _atomic_text(providers_path, json.dumps(providers, ensure_ascii=False, indent=2))
        if routes is not None:
            _atomic_text(routes_path, yaml.safe_dump(routes, allow_unicode=True, sort_keys=False))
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

    providers_path, routes_path = _draft_paths(path)
    try:
        if providers is not None:
            _atomic_text(providers_path, json.dumps(providers, ensure_ascii=False, indent=2))
        if routes is not None:
            _atomic_text(routes_path, yaml.safe_dump(routes, allow_unicode=True, sort_keys=False))
        data = read_raw_config(path)
    except Exception as exc:
        return _fail(f"failed to read config: {exc}", 500)
    if providers is not None:
        data["providers"] = providers
    if routes is not None:
        data["routes"] = routes
    data["config_version"] = CURRENT_CONFIG_VERSION

    tmp = f"{path}.tmp-{time.time_ns()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False, default_flow_style=False)
        load_config(tmp)
    except Exception as exc:
        _unlink(tmp)
        return _fail(f"config rejected: {exc}", 400)

    try:
        backup = _backup(path)
        os.replace(tmp, path)
    except Exception as exc:
        _unlink(tmp)
        return _fail(f"failed to write config: {exc}", 500)
    if providers is not None:
        _unlink(providers_path)
    if routes is not None:
        _unlink(routes_path)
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
    try:
        _atomic_text(_ui_path(path), json.dumps(ui, ensure_ascii=False, indent=2))
    except Exception as exc:
        return _fail(f"failed to save ui preferences: {exc}", 500)
    return JSONResponse({"ok": True, "ui": ui})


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
<title>flexgate 配置</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--fg:#1f2328;--dim:#6b7280;--line:#e5e7eb;
--accent:#2563eb;--ok:#0f9d58;--bad:#d93025;--off:#fdecea;--chip:#eef2ff;
--tab-bg:#e4e9ef}
@media (prefers-color-scheme:dark){:root{--bg:#111417;--card:#1a1e23;--fg:#e6e8eb;
--dim:#9aa4af;--line:#2c3238;--accent:#4f8ff7;--ok:#34c759;--bad:#ff6b6b;
--off:#3a1f1f;--chip:#1e2a3a;--tab-bg:#2b323a}}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 -apple-system,"Segoe UI",Roboto,"Helvetica Neue",sans-serif;
background:var(--bg);color:var(--fg)}
header{position:sticky;top:0;z-index:5;display:grid;grid-template-columns:1fr auto 1fr;
align-items:center;gap:12px;padding:12px 20px;background:var(--card);
border-bottom:1px solid var(--line)}
header h1{font-size:16px;margin:0;font-weight:600;justify-self:start}
#status{justify-self:end;text-align:right}
nav{display:flex;gap:10px;justify-self:center}
.tab{width:160px;padding:9px 24px;border:1px solid var(--line);border-radius:10px;
background:var(--tab-bg);color:var(--fg);cursor:pointer;font:inherit;font-size:15px;
font-weight:600;text-align:center}
.tab:hover{border-color:var(--accent)}
.tab.active{background:var(--accent);border-color:var(--accent);color:#fff}
main{padding:16px 20px 80px;width:100%}
button{font:inherit;padding:6px 12px;border:1px solid var(--line);border-radius:8px;
background:var(--card);color:var(--fg);cursor:pointer}
button:hover{border-color:var(--accent)}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button.danger{color:var(--bad)}
button.tiny{padding:2px 8px;line-height:1.2}
input,select,textarea{font:inherit;padding:6px 9px;border:1px solid var(--line);border-radius:8px;
background:var(--card);color:var(--fg)}
textarea{width:100%;min-height:90px;resize:vertical;font-family:ui-monospace,Menlo,monospace;font-size:13px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:12px 0}
.card-head{display:flex;align-items:center;gap:8px;margin-bottom:8px}
.card-head b{font-size:15px}
.tag{font-size:11px;color:var(--dim);border:1px solid var(--line);border-radius:999px;padding:1px 8px}
.kv{display:flex;gap:8px;align-items:baseline;margin:4px 0;flex-wrap:wrap}
.kv .k{color:var(--dim);min-width:64px}
code{font-family:ui-monospace,Menlo,monospace;font-size:13px}
.dim{color:var(--dim)}
.chip{background:var(--chip);border-radius:6px;padding:1px 7px;font-size:12px;margin:1px}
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
dialog input[type=text],dialog select{width:100%}
.frow{display:flex;gap:8px;margin-top:16px;justify-content:flex-end}
.cv-wrap{display:flex;gap:0;height:calc(100vh - 170px);min-height:520px}
#palette{width:230px;flex:none;background:var(--card);border:1px solid var(--line);
border-radius:12px;padding:10px;overflow:auto}
#pal-splitter{flex:none;width:12px;cursor:col-resize;position:relative;touch-action:none}
#pal-splitter::after{content:"";position:absolute;left:5px;top:0;bottom:0;width:2px;
border-radius:1px;background:var(--line)}
#pal-splitter:hover::after,#pal-splitter.dragging::after{background:var(--accent)}
.palette-title{font-weight:600;font-size:13px;margin-bottom:8px}
.pgroup{margin-bottom:10px}
.pgroup-title{font-size:12px;color:var(--dim);margin:4px 0}
.pitem{padding:6px 8px;margin:4px 0;border:1px solid var(--line);border-radius:8px;
background:var(--chip);cursor:grab;font-size:12px;font-family:ui-monospace,Menlo,monospace;word-break:break-all}
.pitem:active{cursor:grabbing}
#canvas{position:relative;flex:1;overflow:hidden;background:var(--card);
border:1px solid var(--line);border-radius:12px;cursor:grab;
background-image:radial-gradient(var(--line) 1px,transparent 1px);background-size:20px 20px}
#canvas.panning{cursor:grabbing}
.cv-toolbar{position:absolute;top:8px;left:8px;right:8px;z-index:3;display:flex;gap:10px;
align-items:center;flex-wrap:wrap;background:var(--card);border:1px solid var(--line);
border-radius:8px;padding:4px 8px;font-size:12px}
.cv-group{display:flex;align-items:center;gap:6px}
.cv-group.view{padding-left:10px;border-left:1px solid var(--line)}
#cv-hint{margin-left:auto;flex:1 1 220px;min-width:0;text-align:right;color:var(--dim);font-size:11px}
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
.cnode.route{width:230px;padding:10px}
.cnode.route.linking{border-color:var(--accent);box-shadow:0 0 0 3px var(--chip)}
.cnode.model{width:210px;padding:8px 10px}
.cnode.model.off{background:var(--off);opacity:.75}
.node-head{display:flex;align-items:center;gap:6px;margin-bottom:6px}
.node-head b{font-size:12px;color:var(--dim);font-weight:600}
.node-head .spacer{flex:1}
.port{width:14px;height:14px;border-radius:50%;background:var(--accent);border:2px solid var(--card);
position:absolute;right:-8px;top:50%;transform:translateY(-50%);cursor:crosshair}
.port:hover{box-shadow:0 0 0 4px var(--chip)}
.npattern{width:100%;font-family:ui-monospace,Menlo,monospace;font-size:13px;padding:4px 6px}
.nstrategy{width:100%;font-size:12px;margin-top:6px;padding:4px 6px}
.mname{font-family:ui-monospace,Menlo,monospace;font-size:12px;word-break:break-all}
.mprov{font-size:11px;color:var(--dim);margin-top:2px}
.btn-x{border:none;background:none;padding:0 4px;color:var(--dim);font-size:14px;line-height:1}
.btn-x:hover{color:var(--bad)}
</style>
</head>
<body>
<header>
  <h1>flexgate 配置</h1>
  <nav>
    <button class="tab active" data-tab="providers">Providers</button>
    <button class="tab" data-tab="routes">路由</button>
  </nav>
  <span id="status"></span>
</header>
<main>
  <section id="tab-providers">
    <div class="toolbar">
      <button id="add-provider">＋ 添加 provider</button>
      <button id="discard-providers">放弃草稿</button>
      <button id="apply-providers" class="primary">应用 Provider</button>
    </div>
    <div id="providers"></div>
  </section>
  <section id="tab-routes" hidden>
    <div class="cv-wrap">
      <aside id="palette">
        <div class="palette-title">模型列表 <span class="dim">（拖到画布）</span></div>
        <div id="palette-list"></div>
      </aside>
      <div id="pal-splitter" title="拖动调整模型列表宽度"></div>
      <div id="canvas">
        <div class="cv-toolbar">
          <div class="cv-group">
            <button id="add-route" type="button">＋ 添加路由</button>
            <button id="auto-layout" type="button">自动布局</button>
            <button id="global-test" type="button">全局测试</button>
            <button id="apply-routes" type="button" class="primary">应用路由</button>
            <button id="discard-routes" type="button">放弃草稿</button>
          </div>
          <div class="cv-group view">
            <button id="z-out" type="button" class="tiny">−</button>
            <span id="z-val" class="dim">100%</span>
            <button id="z-in" type="button" class="tiny">＋</button>
            <button id="z-reset" type="button" class="tiny">重置视图</button>
          </div>
          <span id="cv-hint">拖动节点、平移空白处；滚轮缩放；从路由右侧圆点拖到模型卡片连线；点线可断开</span>
        </div>
        <div id="world">
          <svg id="edges"><g id="edges-g"></g><path id="temp-edge"></path></svg>
          <div id="nodes"></div>
        </div>
      </div>
    </div>
  </section>
</main>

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

<script>
const $ = (s, el) => (el || document).querySelector(s);
const state = {raw: null, providers: [], graph: {routes: [], models: []},
  view: {pan: {x: 40, y: 20}, zoom: 1}, linkingRouteId: null, results: {}, testing: new Set(),
  epResults: {}, epTesting: new Set(), routeTesting: new Set(), autoLaid: true,
  dirtyProviders: false, dirtyRoutes: false, globalTesting: false};
let idSeq = 0;
function nextId(prefix){ return prefix + (++idSeq); }

function esc(s){ return String(s == null ? '' : s).replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function mask(k){ k = String(k || ''); return k.length > 8 ? k.slice(0,4) + '…' + k.slice(-4) : (k ? '••…' : '（空）'); }
function lines(sel){ return $(sel).value.split('\\n').map(s => s.trim()).filter(Boolean); }

async function api(path, body){
  const opt = body === undefined ? {} :
    {method:'POST', headers:{'content-type':'application/json'}, body: JSON.stringify(body)};
  try {
    const res = await fetch(path, opt);
    return await res.json();
  } catch (e) {
    return {ok:false, error:String(e)};
  }
}
function showStatus(msg, isErr){
  const el = $('#status'); el.textContent = msg; el.className = isErr ? 'err' : '';
}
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
            keys:keyEntries(p), models:(p.available_models || []).slice(), orig:p};
  });
  const g = {routes: [], models: []};
  (state.raw.routes || []).forEach(r => {
    const rid = nextId('r');
    const isPool = Array.isArray(r.targets);
    g.routes.push({id: rid, pattern: r.pattern || '', strategy: r.strategy || 'auto',
                   _orig: r, _single: !isPool, x: 40, y: 30});
    const targets = isPool
      ? r.targets.map(t => ({provider: t.provider, model: t.model || '', disabled: !!t.disabled}))
      : [{provider: r.provider, model: r.model || '', disabled: false}];
    targets.forEach(t => {
      g.models.push({id: nextId('m'), provider: t.provider, model: t.model,
                     disabled: t.disabled, routeId: rid, x: 360, y: 30});
    });
  });
  state.graph = g;
  state.linkingRouteId = null;
  layoutGraph();
}

/* ---------- rendering ---------- */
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
function renderProviders(){
  const el = $('#providers');
  if (!state.providers.length){ el.innerHTML = '<p class="empty">还没有 provider，点右上角添加。</p>'; return; }
  el.innerHTML = state.providers.map((p, i) => {
    const refs = providerRefs(p.name);
    const first = p.keys[0] || {};
    const note = first.note ? `<span class="dim"> · ${esc(first.note)}</span>` : '';
    const chips = p.models.length
      ? p.models.map(m => `<span class="chip">${esc(m)}</span>`).join('') : '<span class="dim">未设置</span>';
    const refChips = refs.length
      ? refs.map(r => `<span class="chip">${esc(r)}</span>`).join('') : '<span class="dim">未被引用</span>';
    const testResults = p.models.map(m => {
      const r = state.results[modelKey(p.name, m)];
      if (!r) return '';
      return `<span class="${r.ok ? 'res-ok' : 'res-bad'}">${esc(m)}: ${r.ok ? '✅ 可用' : '❌ ' + esc(r.message)}</span>`;
    }).filter(Boolean).join('');
    const testRow = p.models.length ? `<div class="kv"><span class="k">测试</span>
        <select class="tpsel" data-provider="${i}">${p.models.map(m => `<option value="${esc(m)}">${esc(m)}</option>`).join('')}</select>
        <button data-provider="${i}" data-act="test-one">测试模型</button>
        <button data-provider="${i}" data-act="test-all">测试全部模型</button>
        ${state.testing.has(p.name) ? '<span class="dim">测试中…</span>' : ''}</div>
      ${testResults ? `<div class="kv"><span class="k">结果</span>${testResults}</div>` : ''}` : '';
    return `<div class="card">
      <div class="card-head"><b>${esc(p.name)}</b><span class="tag">${esc(p.wire)}</span>
        <span class="spacer"></span>
        <button data-provider="${i}" data-act="edit">编辑</button>
        <button data-provider="${i}" data-act="del" class="danger">删除</button></div>
      <div class="kv"><span class="k">base_url</span><code>${esc(p.base_url)}</code></div>
      <div class="kv"><span class="k">key</span><code>${esc(mask(first.key))}</code><span class="dim"> · ${p.keys.length} 条${note}</span></div>
      <div class="kv"><span class="k">模型</span>${chips}</div>
      ${testRow}
      <div class="kv"><span class="k">被路由</span>${refChips}</div>
    </div>`;
  }).join('');
}
function strategyOptions(cur){
  return [['auto','自动（配额优先）'],['round_robin','轮询'],['failover','顺序'],['random','随机']]
    .map(([v,l]) => `<option value="${v}"${v === cur ? ' selected' : ''}>${l}</option>`).join('');
}
function renderPalette(){
  const el = $('#palette-list');
  if (!state.providers.length){ el.innerHTML = '<p class="empty">先添加 provider</p>'; return; }
  el.innerHTML = state.providers.map(p => {
    const items = p.models.length
      ? p.models.map(m => `<div class="pitem" draggable="true" data-provider="${esc(p.name)}" data-model="${esc(m)}" title="拖到画布">${esc(m)}</div>`).join('')
      : '<div class="dim">未设置模型</div>';
    return `<div class="pgroup"><div class="pgroup-title">${esc(p.name)}</div>${items}</div>`;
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
      `<path class="edge${m.disabled ? ' off' : ''}" d="${d}"></path></g>`);
  }
  g.innerHTML = parts.join('');
}
function applyView(){
  const v = state.view;
  const world = $('#world');
  if (world) world.style.transform = `translate(${v.pan.x}px, ${v.pan.y}px) scale(${v.zoom})`;
  const z = $('#z-val'); if (z) z.textContent = Math.round(v.zoom * 100) + '%';
}
function renderRoutes(){
  renderPalette();
  const hint = $('#cv-hint');
  if (hint) hint.textContent = state.linkingRouteId
    ? '点击一个模型卡片完成连线（Esc 取消）'
    : '拖动节点、平移空白处；滚轮缩放；从路由右侧圆点拖到模型卡片连线；点线可断开';
  const routeHtml = state.graph.routes.map(r => `
    <div class="cnode route${state.linkingRouteId === r.id ? ' linking' : ''}" data-id="${r.id}" data-kind="route"
         style="left:${r.x}px;top:${r.y}px">
      <div class="node-head"><b>路由起点</b><span class="spacer"></span>
        <button class="tiny" data-act="test-route" data-id="${r.id}"${state.routeTesting.has(r.id) ? ' disabled' : ''}>${state.routeTesting.has(r.id) ? '测试中…' : '路由测试'}</button>
        <button class="btn-x" data-act="del-route" data-id="${r.id}" title="删除路由">×</button></div>
      <input class="npattern" data-id="${r.id}" value="${esc(r.pattern)}" placeholder="pattern，如 ^claude-opus-4-7" spellcheck="false" autocomplete="off">
      <select class="nstrategy" data-id="${r.id}">${strategyOptions(r.strategy)}</select>
      <div class="port" data-port="${r.id}" title="拖到模型卡片连线（或点击后再点模型卡片）"></div>
    </div>`).join('');
  const modelHtml = state.graph.models.map(m => {
    const linked = !!m.routeId;
    const hasRoute = linked && state.graph.routes.some(r => r.id === m.routeId);
    const res = state.epResults[m.id];
    const testing = state.epTesting.has(m.id);
    const resHtml = testing
      ? '<div class="dim">测试中…</div>'
      : (res ? `<div class="${res.ok ? 'res-ok' : 'res-bad'}">${res.ok ? '✅ 可用' : '❌ ' + esc(res.message)}</div>` : '');
    return `
    <div class="cnode model${m.disabled ? ' off' : ''}" data-id="${m.id}" data-kind="model"
         style="left:${m.x}px;top:${m.y}px">
      <div class="node-head">
        <label class="sw" title="连通 / 断线"><input type="checkbox" class="ten" data-id="${m.id}"${m.disabled ? '' : ' checked'}${hasRoute ? '' : ' disabled'}><span>${m.disabled ? '断线' : '连通'}</span></label>
        <span class="spacer"></span>
        <button class="tiny" data-act="test-endpoint" data-id="${m.id}"${testing ? ' disabled' : ''}>测试</button>
        <button class="btn-x" data-act="del-model" data-id="${m.id}" title="移除卡片">×</button>
      </div>
      <div class="mname">${esc(m.model || '（未指定模型）')}</div>
      <div class="mprov">${esc(m.provider)}${hasRoute ? '' : ' · 未连接'}</div>
      ${resHtml}
    </div>`;
  }).join('');
  $('#nodes').innerHTML = routeHtml + modelHtml;
  applyView();
  drawEdges();
}
function renderAll(){ renderProviders(); renderRoutes(); }

/* ---------- events ---------- */
document.addEventListener('click', e => {
  const b = e.target.closest('button'); if (!b) return;
  const act = b.dataset.act;
  if (act === 'edit') openModal(Number(b.dataset.provider));
  else if (act === 'del') delProvider(Number(b.dataset.provider));
  else if (act === 'test-one'){
    const sel = b.closest('.card').querySelector('.tpsel');
    const p = state.providers[Number(b.dataset.provider)];
    if (p && sel && sel.value) testOneModel(p.name, sel.value);
  } else if (act === 'test-all'){
    const p = state.providers[Number(b.dataset.provider)];
    if (p) testAllModels(p.name);
  } else if (act === 'del-route') delRoute(b.dataset.id);
  else if (act === 'del-model') delModel(b.dataset.id);
  else if (act === 'test-endpoint') testEndpoint(b.dataset.id);
  else if (act === 'test-route') testRoute(b.dataset.id);
});
document.addEventListener('input', e => {
  const t = e.target;
  if (t.classList.contains('npattern')){
    const r = state.graph.routes.find(x => x.id === t.dataset.id);
    if (r) r.pattern = t.value;
    scheduleDraft('routes');
  }
});
document.addEventListener('change', e => {
  const t = e.target;
  if (t.classList.contains('ten')){
    const m = state.graph.models.find(x => x.id === t.dataset.id);
    if (m){ m.disabled = !t.checked; renderRoutes(); scheduleDraft('routes'); }
  } else if (t.classList.contains('nstrategy')){
    const r = state.graph.routes.find(x => x.id === t.dataset.id);
    if (r){ r.strategy = t.value; scheduleDraft('routes'); }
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
function delRoute(id){
  const r = state.graph.routes.find(x => x.id === id);
  if (!r) return;
  if (!confirm(`删除路由 ${r.pattern || '(未命名)'}？`)) return;
  state.graph.routes = state.graph.routes.filter(x => x.id !== id);
  state.graph.models.forEach(m => { if (m.routeId === id) m.routeId = null; });
  renderRoutes(); scheduleDraft('routes');
}
function delModel(id){
  state.graph.models = state.graph.models.filter(m => m.id !== id);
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
  const z = Math.min(2.5, Math.max(0.35, v.zoom * f));
  const wx = (mx - v.pan.x) / v.zoom, wy = (my - v.pan.y) / v.zoom;
  v.pan.x = mx - wx * z; v.pan.y = my - wy * z; v.zoom = z;
  applyView();
}
$('#canvas').addEventListener('pointerdown', e => {
  if (e.button !== 0) return;
  if (e.target.closest && e.target.closest('.cv-toolbar')) return;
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
    const item = node.dataset.kind === 'route'
      ? state.graph.routes.find(r => r.id === node.dataset.id)
      : state.graph.models.find(m => m.id === node.dataset.id);
    if (!item) return;
    const w = toWorld(e.clientX, e.clientY);
    dragging = {el: node, item, dx: w.x - item.x, dy: w.y - item.y};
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
    dragging.item.x = Math.round(w.x - dragging.dx);
    dragging.item.y = Math.round(w.y - dragging.dy);
    dragging.el.style.left = dragging.item.x + 'px';
    dragging.el.style.top = dragging.item.y + 'px';
    drawEdges();
  }
  if (panning){
    state.view.pan.x = panning.px + (e.clientX - panning.sx);
    state.view.pan.y = panning.py + (e.clientY - panning.sy);
    applyView();
  }
});
document.addEventListener('pointerup', e => {
  if (connecting) finishConnect(e);
  if (dragging) dragging = null;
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
$('#z-in').onclick = () => zoomBy(1.2);
$('#z-out').onclick = () => zoomBy(1 / 1.2);
$('#z-reset').onclick = () => { state.view = {pan: {x: 40, y: 20}, zoom: 1}; applyView(); };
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
  let h = 78;
  const res = state.epResults[m.id];
  if (res){
    const text = res.ok ? '✅ 可用' : ('❌ ' + (res.message || ''));
    const lines = Math.max(1, Math.ceil(text.length / 18));
    h += (lines + 1) * 17;
  } else if (state.epTesting.has(m.id)){
    h += 22;
  }
  return h;
}
function layoutGraph(){
  let y = 30;
  for (const r of state.graph.routes){
    const ms = state.graph.models.filter(m => m.routeId === r.id);
    r.x = 40; r.y = y;
    let cy = y;
    for (const m of ms){
      m.x = 360; m.y = cy;
      cy += modelCardHeight(m) + 14;
    }
    y += Math.max(140, cy - y + 16);
  }
  for (const m of state.graph.models){
    if (m.routeId && state.graph.routes.some(r => r.id === m.routeId)) continue;
    m.x = 40; m.y = y; y += modelCardHeight(m) + 14;
  }
}
async function probeTarget(m){
  const p = state.providers.find(x => x.name === m.provider);
  const key = p ? ((p.keys[0] || {}).key || '') : '';
  if (!p || !p.base_url || !key) return {ok: false, msg: 'provider 缺少 base_url 或 api_key'};
  state.epTesting.add(m.id);
  renderRoutes();
  const res = await api('/config/api/provider/test',
    {base_url: p.base_url, api_key: key, wire: p.wire, model: m.model});
  state.epTesting.delete(m.id);
  const ok = !!res.ok;
  return {ok, msg: ok ? 'ok' : testFailReason(res.status, res.message || res.error || '失败')};
}
async function testEndpoint(id){
  const m = state.graph.models.find(x => x.id === id);
  if (!m) return;
  const route = state.graph.routes.find(r => r.id === m.routeId);
  const {ok, msg} = await probeTarget(m);
  state.epResults[id] = {ok, message: msg};
  if (state.autoLaid) layoutGraph();
  renderRoutes();
  const prefix = route && route.pattern ? route.pattern + ' → ' : '';
  showStatus(`${prefix}${m.provider} / ${m.model}: ${ok ? '可用' : '❌ ' + msg}`);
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
    const {ok, msg} = await probeTarget(m);
    state.epResults[m.id] = {ok, message: msg};
    m.disabled = !ok;
    if (!ok) failed++;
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
        const {ok, msg} = await probeTarget(m);
        state.epResults[m.id] = {ok, message: msg};
        m.disabled = !ok;
        total++;
        if (!ok) failed++;
        if (state.autoLaid) layoutGraph();
        renderRoutes();
      }
      state.routeTesting.delete(r.id);
      renderRoutes();
    }
  }
  state.globalTesting = false;
  if (btn){ btn.disabled = false; btn.textContent = '全局测试'; }
  scheduleDraft('routes');
  showStatus(`全局测试完成：${routeCount} 条路由 / ${total} 个模型，${total - failed} 通过已连通，${failed} 失败已断开`);
}
$('#global-test').onclick = testAllRoutes;
function autoLayout(){
  layoutGraph();
  state.autoLaid = true;
  state.view = {pan: {x: 40, y: 20}, zoom: 1};
  renderRoutes();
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
    disabled: false, routeId: rid, x, y});
  renderRoutes(); scheduleDraft('routes');
  showStatus(rid
    ? `已添加并连线：${payload.provider} / ${payload.model}`
    : `已添加模型卡片：${payload.provider} / ${payload.model}（拖路由圆点连线）`);
});
function delProvider(i){
  const p = state.providers[i];
  const refs = providerRefs(p.name);
  if (refs.length){ alert(`“${p.name}” 仍被这些路由引用，不能删除：\\n${refs.join(', ')}`); return; }
  if (!confirm(`删除 provider “${p.name}”？（写入草稿，应用后才生效）`)) return;
  state.providers.splice(i, 1);
  delete state.raw.providers[p.name];
  renderAll(); scheduleDraft('providers');
}

/* ---------- provider model tests ---------- */
function modelKey(provName, model){ return provName + '::' + model; }
async function testModel(provName, model){
  const p = state.providers.find(x => x.name === provName);
  const key = p ? ((p.keys[0] || {}).key || '') : '';
  if (!p || !p.base_url || !key){
    if (p) state.results[modelKey(provName, model)] = {ok:false, message:'缺少 base_url 或 api_key'};
    renderProviders();
    return false;
  }
  const r = await api('/config/api/provider/test',
    {base_url:p.base_url, api_key:key, wire:p.wire, model});
  state.results[modelKey(provName, model)] =
    {ok:!!r.ok, message:r.ok ? 'ok' : testFailReason(r.status, r.message || r.error || '失败')};
  renderProviders();
  return !!r.ok;
}
async function testOneModel(provName, model){
  state.testing.add(provName);
  renderProviders();
  await testModel(provName, model);
  state.testing.delete(provName);
  renderProviders();
}
async function testAllModels(provName){
  const p = state.providers.find(x => x.name === provName);
  if (!p || !p.models.length) return;
  const models = p.models.slice();
  state.testing.add(provName);
  renderProviders();
  for (const m of models){
    if (!state.providers.some(x => x.name === provName)) break;
    await testModel(provName, m);
  }
  state.testing.delete(provName);
  renderProviders();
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
  if (!base_url || !keys.length){ alert('先填 base_url 和一条 api_key'); return; }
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
$('#f-save').onclick = () => {
  const name = $('#f-name').value.trim();
  const base = $('#f-base').value.trim();
  const wire = $('#f-wire').value;
  const keys = lines('#f-keys');
  const models = lines('#f-models');
  if (!name || !base || !keys.length){ alert('名称、base_url、至少一条 api_key 必填'); return; }
  if (editing === null && state.providers.some(p => p.name === name)){
    alert('同名 provider 已存在'); return;
  }
  const oldName = editing === null ? null : state.providers[editing].name;
  if (oldName !== null && name !== oldName){
    if (state.providers.some((p, idx) => idx !== editing && p.name === name)){
      alert('同名 provider 已存在'); return;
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
  const view = {name, base_url:base, wire, keys:keyEntries(entry), models, orig:entry};
  if (editing === null) state.providers.push(view); else state.providers[editing] = view;
  $('#modal').close();
  renderAll(); scheduleDraft('providers');
};

/* ---------- draft autosave + apply ---------- */
let draftTimer = null;
function scheduleDraft(section){
  if (section === 'providers') state.dirtyProviders = true;
  else if (section === 'routes') state.dirtyRoutes = true;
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
    if (!v.pattern && !quiet){ alert('路由 pattern 不能为空'); return null; }
    const o = JSON.parse(JSON.stringify(v._orig || {}));
    o.pattern = v.pattern;
    ['provider','model','targets','strategy','preserve_model','active_key'].forEach(k => delete o[k]);
    const ts = state.graph.models.filter(m => m.routeId === v.id)
      .map(t => ({provider:t.provider, model:t.model || '', disabled:!!t.disabled}));
    if (!ts.length){
      if (!quiet){ alert(`路由 ${v.pattern} 至少需要一个模型连线`); return null; }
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
      if (t.disabled) d.disabled = true;
      return d;
    });
    if (v.strategy !== 'auto') o.strategy = v.strategy;
    out.push(o);
  }
  return out;
}
function applyUi(ui){
  const w = ui && ui.palette_width;
  if (typeof w !== 'number') return;
  const max = Math.max(260, window.innerWidth - 380);
  $('#palette').style.width = Math.min(max, Math.max(120, w)) + 'px';
}
async function reload(){
  const data = await api('/config/api/load');
  if (!data.ok){ showStatus('加载失败：' + (data.error || ''), true); return false; }
  state.raw = data.config || {};
  applyUi(data.ui);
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
  const routes = buildRoutes(false);
  if (routes === null) return;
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
async function discardDraft(scope){
  const label = scope === 'providers' ? 'Provider' : '路由';
  if (!confirm(`放弃${label}草稿，恢复为当前 config.yaml 的内容？`)) return;
  if (!(await flushDraft())) return;
  clearTimeout(draftTimer); draftTimer = null;
  if (scope === 'providers') state.dirtyProviders = false;
  else state.dirtyRoutes = false;
  const r = await api('/config/api/discard', {scope});
  if (!r.ok){ showStatus('放弃失败：' + (r.error || ''), true); return; }
  await reload();
  showStatus(`已放弃${label}草稿`);
}
$('#discard-providers').onclick = () => discardDraft('providers');
$('#discard-routes').onclick = () => discardDraft('routes');

/* ---------- boot ---------- */
document.querySelectorAll('.tab').forEach(tab => tab.onclick = () => {
  document.querySelectorAll('.tab').forEach(x => x.classList.toggle('active', x === tab));
  $('#tab-providers').hidden = tab.dataset.tab !== 'providers';
  $('#tab-routes').hidden = tab.dataset.tab !== 'routes';
  if (tab.dataset.tab === 'routes' && state.graph){ renderRoutes(); }
});
(async function boot(){
  showStatus('加载中…');
  const data = await reload();
  if (!data) return;
  showStatus(data.has_draft ? '已载入未应用的草稿' : '');
})();
</script>
</body>
</html>
"""