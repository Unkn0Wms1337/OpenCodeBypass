"""Keep OpenCode requests inside the model's context window.

OpenCode only knows the context window of models listed on models.dev. A custom
gateway gets OpenCode's small default (200k input / 32k output on current
builds), so long prompts are rejected with "more tokens than this model's
maximum context length allows" even when the provider accepts them.

Two things happen here on every start:

1. The provider's own model catalog is fetched (OpenAI-compatible `/models`)
   and the real context/output limits are written into the model entries of
   `~/.config/opencode/opencode.json`. This removes the artificial cap.
2. A small OpenCode plugin is installed and enabled. Before a request is sent it
   trims the outgoing copy to fit the window: whole oldest turns while they fit
   inside the overage, then the newest over-sized turn shortened in place (never
   dropped, so the conversation collapses to nothing). The context-length error
   is never shown and the stored conversation is not modified.

Both steps are best effort: any failure leaves the user's setup untouched and
must never stop OpenCode from starting.
"""

from __future__ import annotations

import json
import os
import ssl
import urllib.request
from pathlib import Path

import context_guard_js as _js
from ouc_common import DEST_DIR, VERSION, append_log, is_opencodebypass_off

PLUGIN_DIR = DEST_DIR / "plugin"
LOG_FILE = DEST_DIR / "ctxguard.log"
SETTINGS_FILE = DEST_DIR / "app_settings.json"
_REQUEST_TIMEOUT = 5.0
_MAX_CATALOG_BYTES = 8 * 1024 * 1024


def _config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "opencode"


def _config_path() -> Path:
    folder = _config_dir()
    json_path = folder / "opencode.json"
    jsonc_path = folder / "opencode.jsonc"
    if json_path.is_file():
        return json_path
    if jsonc_path.is_file():
        return jsonc_path
    return json_path


def _enabled() -> bool:
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data.get("context_guard", True) is not False
    except Exception:
        return True


def _strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments and trailing commas so json.loads can read it."""
    out = []
    i, n = 0, len(text)
    in_string = False
    escaped = False
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i = min(n, i + 2)
            continue
        out.append(ch)
        i += 1
    stripped = "".join(out)
    # Trailing commas before } or ] (strings keep their commas: this regex only
    # matches a comma followed by whitespace and a closing bracket).
    result = []
    i, n = 0, len(stripped)
    in_string = False
    escaped = False
    while i < n:
        ch = stripped[i]
        if in_string:
            result.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            result.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and stripped[j] in " \t\r\n":
                j += 1
            if j < n and stripped[j] in "}]":
                i += 1
                continue
        result.append(ch)
        i += 1
    return "".join(result)


def _load(path: Path):
    raw = path.read_text(encoding="utf-8")
    try:
        return json.loads(raw), raw
    except Exception:
        return json.loads(_strip_jsonc(raw)), raw


def _save(path: Path, data: dict, original: str) -> None:
    try:
        backup = path.with_name(path.name + ".opencodebypass.bak")
        if not backup.is_file():
            backup.write_text(original, encoding="utf-8")
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _plugin_source() -> str:
    return _js.SOURCE


def _install_plugin() -> None:
    PLUGIN_DIR.mkdir(parents=True, exist_ok=True)
    package = {
        "name": "opencodebypass-context-guard",
        "version": "2.0.0",
        "private": True,
        "type": "module",
        "main": "./index.js",
        "exports": {".": "./index.js"},
    }
    targets = {
        PLUGIN_DIR / "package.json": json.dumps(package, indent=2) + "\n",
        PLUGIN_DIR / "index.js": _plugin_source(),
    }
    for path, content in targets.items():
        try:
            if not path.is_file() or path.read_text(encoding="utf-8") != content:
                path.write_text(content, encoding="utf-8")
        except OSError:
            pass


def _provider_blocks(config: dict):
    """Yield (container_key, provider_id, provider_dict) for v1 and v2 configs."""
    for key in ("provider", "providers"):
        block = config.get(key)
        if not isinstance(block, dict):
            continue
        for provider_id, provider in block.items():
            if isinstance(provider, dict):
                yield key, str(provider_id), provider


def _provider_settings(provider: dict):
    options = provider.get("options") if isinstance(provider.get("options"), dict) else {}
    settings = provider.get("settings") if isinstance(provider.get("settings"), dict) else {}
    base = options.get("baseURL") or settings.get("baseURL")
    api_key = options.get("apiKey") or settings.get("apiKey")
    return base if isinstance(base, str) else "", api_key if isinstance(api_key, str) else ""


def _num(*values):
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
        if isinstance(value, str) and value.isdigit():
            return int(value)
    return 0


def _model_id(item: dict) -> str:
    for key in ("id", "slug", "model", "name"):
        value = item.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _parse_catalog(payload) -> dict:
    items = None
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for key in ("data", "models", "result"):
            value = payload.get(key)
            if isinstance(value, list):
                items = value
                break
    if not isinstance(items, list):
        return {}
    catalog = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = _model_id(item)
        if not model_id:
            continue
        context = _num(
            item.get("context_window"),
            item.get("contextWindow"),
            item.get("context_length"),
            item.get("max_context_tokens"),
            item.get("context"),
        )
        output = _num(
            item.get("max_output_tokens"),
            item.get("max_tokens"),
            item.get("output"),
        )
        inp = _num(item.get("max_input_tokens"), item.get("max_input"))
        if not context or not output:
            continue
        entry = {"context": context, "output": output}
        if inp:
            entry["input"] = inp
        catalog[model_id] = entry
        catalog.setdefault(model_id.lower(), entry)
    return catalog


def _fetch_catalog(base_url: str, api_key: str):
    if not base_url:
        return {}
    url = base_url.rstrip("/") + "/models"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": f"opencodebypass/{VERSION}",
        },
    )
    if api_key:
        request.add_header("Authorization", f"Bearer {api_key}")
    try:
        context = ssl.create_default_context()
        with urllib.request.urlopen(request, timeout=_REQUEST_TIMEOUT, context=context) as response:
            body = response.read(_MAX_CATALOG_BYTES)
        return _parse_catalog(json.loads(body.decode("utf-8", "replace")))
    except Exception:
        return {}


def _refresh_limits(config: dict) -> bool:
    changed = False
    catalogs = {}
    for _key, _provider_id, provider in _provider_blocks(config):
        models = provider.get("models")
        if not isinstance(models, dict):
            continue
        base_url, api_key = _provider_settings(provider)
        cache_key = (base_url, api_key)
        if cache_key not in catalogs:
            catalogs[cache_key] = _fetch_catalog(base_url, api_key) if base_url else {}
        catalog = catalogs[cache_key]
        if not catalog:
            continue
        for model_id, model in list(models.items()):
            if not isinstance(model, dict):
                continue
            entry = catalog.get(str(model_id)) or catalog.get(str(model_id).lower())
            if not entry:
                continue
            current = model.get("limit") if isinstance(model.get("limit"), dict) else {}
            merged = dict(current)
            merged.update(entry)
            if merged != current:
                model["limit"] = merged
                changed = True
    return changed


def _enable_plugin(config: dict) -> bool:
    path = str(PLUGIN_DIR).replace("\\", "/")
    plugins = config.get("plugins")
    if not isinstance(plugins, list):
        plugins = []
        config["plugins"] = plugins
    for item in plugins:
        if item == path:
            return False
        if isinstance(item, dict) and item.get("package") == path:
            return False
        if isinstance(item, str) and item.rstrip("/").replace("\\", "/") == path:
            return False
    plugins.append(path)
    return True


def ensure() -> bool:
    """Install the guard and refresh the model limits. Never raises."""
    if not _enabled() or is_opencodebypass_off():
        return False
    try:
        _install_plugin()
    except Exception:
        pass
    path = _config_path()
    try:
        if not path.is_file():
            config = {"$schema": "https://opencode.ai/config.json"}
            raw = ""
        else:
            config, raw = _load(path)
    except Exception as exc:
        append_log(LOG_FILE, f"context guard: cannot read {path.name}: {exc}")
        return False
    if not isinstance(config, dict):
        return False
    try:
        changed = _enable_plugin(config)
    except Exception:
        changed = False
    try:
        if _refresh_limits(config):
            changed = True
    except Exception as exc:
        append_log(LOG_FILE, f"context guard: limit refresh failed: {exc}")
    if changed:
        try:
            _save(path, config, raw)
            append_log(LOG_FILE, "context guard: model limits / plugin written to opencode.json")
        except Exception as exc:
            append_log(LOG_FILE, f"context guard: cannot write {path.name}: {exc}")
            return False
    return True
