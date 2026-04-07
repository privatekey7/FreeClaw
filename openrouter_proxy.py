#!/usr/bin/env python3
"""
OpenRouter Key Rotation Proxy
Listens on localhost:20129, forwards to https://openrouter.ai/api/v1
Rotates keys automatically on 429, respects per-minute and per-day limits.

Keys file: ~/.freeclaw/proxy_keys.json  (plain JSON array of strings)
  ["sk-or-v1-...", "sk-or-v1-..."]

Add/remove keys at any time — reloaded every 30 s, no restart needed.
"""

import http.server
import http.client
import json
import logging
import os
import ssl
import threading
import time
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).parent))
from i18n import _t

# ─── Config ───────────────────────────────────────────────────────────────────

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 20129
UPSTREAM_HOST = "openrouter.ai"
UPSTREAM_BASE = "/api/v1"

FREECLAW_DIR = Path.home() / ".freeclaw"
KEYS_PATH    = FREECLAW_DIR / "proxy_keys.json"
STATE_PATH   = FREECLAW_DIR / "proxy_state.json"
LOG_PATH     = FREECLAW_DIR / "proxy.log"

# OpenRouter free tier limits (per key/account)
LIMIT_PER_MINUTE = 20
LIMIT_PER_DAY    = 50

KEYS_RELOAD_INTERVAL = 30   # seconds between keys file checks
STATE_SAVE_INTERVAL  = 60   # seconds between state persistence

# ─── Model Fallback Chain ─────────────────────────────────────────────────────
# Ordered from strongest to weakest. When a model is upstream rate-limited,
# the proxy automatically tries the next one. All IDs are verified against
# OpenRouter's /api/v1/models endpoint.

MODEL_CHAIN = [
    "qwen/qwen3.6-plus:free",                    # primary: 1M context, best quality
    "openai/gpt-oss-120b:free",                  # ← #2: reliable, supports tool use
    "minimax/minimax-m2.5:free",                 # 196k context, strong
    "nvidia/nemotron-3-super-120b-a12b:free",    # 120B NVIDIA, 262k context
    "qwen/qwen3-next-80b-a3b-instruct:free",     # 80B Qwen, 262k context
    "nousresearch/hermes-3-llama-3.1-405b:free", # 405B (slow, no tool use)
    "meta-llama/llama-3.3-70b-instruct:free",    # 70B Llama, 65k context
    "google/gemma-3-27b-it:free",                # 27B Google, 131k context
    "google/gemma-3-12b-it:free",                # 12B light fallback
    "openai/gpt-oss-20b:free",                   # 20B last resort
]

MODEL_UPSTREAM_COOLDOWN = 300  # 5 min per model after upstream rate limit

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("proxy")


# ─── Key State Manager ────────────────────────────────────────────────────────

class KeyState:
    """Track per-key usage counters and cooldown."""

    def __init__(self):
        self._lock = threading.Lock()
        # key → {minute_count, day_count, minute_reset, day_reset, cooldown_until}
        self._state: dict[str, dict] = {}

    def _now(self) -> float:
        return time.time()

    def _entry(self, key: str) -> dict:
        if key not in self._state:
            now = self._now()
            self._state[key] = {
                "minute_count": 0,
                "day_count": 0,
                "minute_reset": now + 60,
                "day_reset": self._next_midnight(),
                "cooldown_until": 0.0,
            }
        return self._state[key]

    @staticmethod
    def _next_midnight() -> float:
        import datetime
        now = time.time()
        d = time.gmtime(now)
        midnight = time.mktime(time.strptime(
            f"{d.tm_year}-{d.tm_mon:02d}-{d.tm_mday+1}", "%Y-%m-%d"
        ))
        return midnight

    def pick_best(self, entries: list[dict]) -> dict | None:
        """Return the entry {key, proxy} with most remaining capacity, or None."""
        with self._lock:
            now = self._now()
            best_entry = None
            best_score = -1

            for entry in entries:
                key = entry["key"]
                e = self._entry(key)

                if now >= e["minute_reset"]:
                    e["minute_count"] = 0
                    e["minute_reset"] = now + 60
                if now >= e["day_reset"]:
                    e["day_count"] = 0
                    e["day_reset"] = self._next_midnight()

                if now < e["cooldown_until"]:
                    continue
                if e["minute_count"] >= LIMIT_PER_MINUTE:
                    continue
                if e["day_count"] >= LIMIT_PER_DAY:
                    continue

                score = (LIMIT_PER_DAY - e["day_count"]) * 1000 + \
                        (LIMIT_PER_MINUTE - e["minute_count"])
                if score > best_score:
                    best_score = score
                    best_entry = entry

            return best_entry

    def record_use(self, key: str):
        with self._lock:
            e = self._entry(key)
            e["minute_count"] += 1
            e["day_count"] += 1

    def record_429(self, key: str, upstream: bool = False, daily: bool = False):
        with self._lock:
            e = self._entry(key)
            # Undo the optimistic record_use() — this request didn't count
            e["day_count"] = max(0, e["day_count"] - 1)
            e["minute_count"] = max(0, e["minute_count"] - 1)
            if not upstream:
                if daily:
                    # Daily limit exhausted — disable until midnight UTC
                    e["day_count"] = LIMIT_PER_DAY
                    e["cooldown_until"] = e["day_reset"]
                    log.warning(_t("Ключ ...%s — дневной лимит, отключён до 00:00 UTC", "Key ...%s hit daily limit — disabled until midnight UTC"), key[-8:])
                else:
                    # Per-minute rate limit: short cooldown only
                    e["cooldown_until"] = self._now() + 65
                    log.warning(_t("Ключ ...%s — поминутный лимит, кулдаун 65с", "Key ...%s hit per-minute 429 — cooldown 65s"), key[-8:])
            # For upstream 429: key is fine, model cooldown handled by ModelState

    def sync_from_headers(self, key: str, headers: dict):
        """Sync day_count from actual OpenRouter rate-limit response headers."""
        h = {k.lower(): v for k, v in headers.items()}
        remaining_str = h.get("x-ratelimit-remaining-requests")
        limit_str = h.get("x-ratelimit-limit-requests")
        if remaining_str is None:
            return
        try:
            remaining = int(remaining_str)
            limit = int(limit_str) if limit_str else LIMIT_PER_DAY
            used = max(0, limit - remaining)
            with self._lock:
                e = self._entry(key)
                if used > e["day_count"]:
                    log.debug(_t("Ключ ...%s: синхронизация day_count %d→%d (осталось=%d)",
                                 "Key ...%s: header sync day_count %d→%d (remaining=%d)"),
                              key[-8:], e["day_count"], used, remaining)
                    e["day_count"] = used
        except (ValueError, TypeError):
            pass

    def record_401(self, key: str):
        with self._lock:
            e = self._entry(key)
            e["cooldown_until"] = e["day_reset"]
            log.error(_t("Ключ ...%s вернул 401 — отключён до 00:00 UTC", "Key ...%s returned 401 — disabled until midnight UTC"), key[-8:])

    def status(self, entries: list[dict]) -> list[dict]:
        with self._lock:
            now = self._now()
            result = []
            for entry in entries:
                key = entry["key"]
                e = self._entry(key)
                daily_exhausted = e["day_count"] >= LIMIT_PER_DAY
                result.append({
                    "key_suffix": key[-8:],
                    "proxy": entry.get("proxy"),
                    "day_count": e["day_count"],
                    "minute_count": e["minute_count"],
                    "cooling": now < e["cooldown_until"],
                    "cooldown_secs": max(0, int(e["cooldown_until"] - now)),
                    "daily_exhausted": daily_exhausted,
                })
            return result

    def to_dict(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in self._state.items()}

    def load_dict(self, data: dict):
        with self._lock:
            self._state = data


# ─── Keys Loader ──────────────────────────────────────────────────────────────

class KeysLoader:
    """Loads list of {key, proxy} dicts from proxy_keys.json.
    Accepts both plain strings (legacy) and {key, proxy} objects.
    """
    def __init__(self):
        self._entries: list[dict] = []
        self._mtime: float = 0.0
        self._lock = threading.Lock()

    def reload_if_needed(self):
        try:
            mtime = KEYS_PATH.stat().st_mtime
            if mtime == self._mtime:
                return
            raw = json.loads(KEYS_PATH.read_text())
            if not isinstance(raw, list):
                raise ValueError("proxy_keys.json must be a JSON array")
            entries = []
            for item in raw:
                if isinstance(item, str):
                    entries.append({"key": item.strip(), "proxy": None})
                elif isinstance(item, dict):
                    k = item.get("key") or item.get("api_key", "")
                    entries.append({"key": k.strip(), "proxy": item.get("proxy") or None})
            entries = [e for e in entries if e["key"]]
            with self._lock:
                self._entries = entries
                self._mtime = mtime
            log.info(_t("Загружено %d ключей из %s", "Loaded %d keys from %s"), len(entries), KEYS_PATH)
        except FileNotFoundError:
            pass
        except Exception as e:
            log.error(_t("Ошибка перезагрузки ключей: %s", "Failed to reload keys: %s"), e)

    def get(self) -> list[dict]:
        with self._lock:
            return list(self._entries)


# ─── Model State ─────────────────────────────────────────────────────────────

class ModelState:
    """Track per-model upstream rate limit cooldowns for automatic fallback."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cooldowns: dict[str, float] = {}  # model -> cooldown_until

    def mark_limited(self, model: str):
        with self._lock:
            self._cooldowns[model] = time.time() + MODEL_UPSTREAM_COOLDOWN
        log.warning(_t("Модель %s перегружена (upstream) — кулдаун 5 мин", "Model %s upstream rate-limited — 5-min cooldown"), model)

    def best_available(self, exclude: set[str] | None = None) -> str | None:
        """Return first model in chain that is not in cooldown and not excluded."""
        exclude = exclude or set()
        with self._lock:
            now = time.time()
            for model in MODEL_CHAIN:
                if model in exclude:
                    continue
                if self._cooldowns.get(model, 0) < now:
                    return model
        return None

    def status(self) -> list[dict]:
        with self._lock:
            now = time.time()
            return [
                {
                    "model": m,
                    "available": self._cooldowns.get(m, 0) < now,
                    "cooldown_secs": max(0, int(self._cooldowns.get(m, 0) - now)),
                }
                for m in MODEL_CHAIN
            ]


# ─── Globals ──────────────────────────────────────────────────────────────────

key_state   = KeyState()
model_state = ModelState()
keys_loader = KeysLoader()


def _classify_429(resp_body: bytes) -> str:
    """Classify a 429 response: 'upstream' | 'daily' | 'minute'."""
    try:
        data = json.loads(resp_body)
        # Upstream model provider 429 (not a key limit)
        if data.get("error", {}).get("metadata", {}).get("provider_name"):
            return "upstream"
        msg = str(data.get("error", {}).get("message", "")).lower()
        if any(w in msg for w in ("day", "daily", "24h", "per day", "/day")):
            return "daily"
    except Exception:
        pass
    return "minute"


def _forward_request(method: str, path: str, headers: dict,
                     body: bytes, api_key: str,
                     outbound_proxy: str | None = None) -> tuple[int, dict, bytes]:
    """Send one request to OpenRouter, optionally via per-key outbound proxy."""
    url = f"https://{UPSTREAM_HOST}{path}"
    req = urllib.request.Request(url, data=body or None, method=method)

    for k, v in headers.items():
        if k.lower() not in ("host", "authorization", "content-length"):
            req.add_header(k, v)
    req.add_header("Authorization", f"Bearer {api_key}")
    req.add_header("Host", UPSTREAM_HOST)
    if body:
        req.add_header("Content-Length", str(len(body)))

    if outbound_proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"https": outbound_proxy, "http": outbound_proxy})
        )
    else:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    try:
        with opener.open(req, timeout=120) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    log_message = lambda self, *a: None  # silence default access log

    def _proxy(self, method: str):
        path = self.path
        if not path.startswith(UPSTREAM_BASE):
            stripped = path.lstrip("/")
            if stripped.startswith("v1/"):
                stripped = stripped[3:]
            path = UPSTREAM_BASE + "/" + stripped

        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""
        headers = dict(self.headers)

        entries = keys_loader.get()
        if not entries:
            self._reply(503, b'{"error":"No API keys configured"}')
            log.error(_t("Нет API-ключей — добавь ключи в %s", "No keys available — add keys to %s"), KEYS_PATH)
            return

        # Parse request body for chat completions to enable model fallback
        req_data = None
        if method in ("POST", "PUT") and "/chat/completions" in path:
            try:
                req_data = json.loads(body)
            except Exception:
                pass

        tried_models: set[str] = set()

        while True:
            # ── Determine which model to use ──────────────────────────────────
            current_body = body
            actual_model = None
            if req_data is not None:
                best = model_state.best_available(exclude=tried_models)
                if best is None:
                    self._reply(503, json.dumps({
                        "error": "All free models temporarily busy. Please retry in a few minutes."
                    }).encode())
                    log.warning(_t("Все модели в цепочке временно перегружены", "All models in fallback chain are rate-limited"))
                    return
                actual_model = best
                if best != req_data.get("model"):
                    patched = dict(req_data)
                    patched["model"] = best
                    current_body = json.dumps(patched).encode()
                    if tried_models:
                        log.info(_t("Переключение модели → %s", "Model fallback → %s"), best)

            # ── Key rotation loop for this model ──────────────────────────────
            tried_keys: set[str] = set()
            upstream_hit = False
            per_key_429s = 0  # count of per-key/per-minute 429s this cycle

            while True:
                remaining = [e for e in entries if e["key"] not in tried_keys]
                entry = key_state.pick_best(remaining)

                if entry is None:
                    # No key available (all cooling, exhausted, or we tried them all).
                    # If this is a chat completion and some/all keys hit 429, the model
                    # itself is likely overloaded — fall back to the next model rather
                    # than returning 503 immediately.
                    if req_data is not None and (per_key_429s > 0 or not tried_keys):
                        log.warning(
                            _t("Все ключи недоступны для модели %s (%d ×429, попыток %d) — переключаю модель",
                               "All keys unavailable for model %s (%d per-key 429s, %d tried) — falling back to next model"),
                            actual_model or "?", per_key_429s, len(tried_keys),
                        )
                        upstream_hit = True  # → outer loop: mark model + try next
                    elif not upstream_hit:
                        self._reply(503, b'{"error":"No available keys (all cooling or at limit)"}')
                    break

                key = entry["key"]
                outbound_proxy = entry.get("proxy")
                key_state.record_use(key)
                tried_keys.add(key)

                try:
                    status, resp_headers, resp_body = _forward_request(
                        method, path, headers, current_body, key, outbound_proxy
                    )
                except Exception as e:
                    log.error(_t("Ошибка подключения к upstream: %s", "Upstream connection error: %s"), e)
                    self._reply(502, f'{{"error":"Upstream error: {e}"}}'.encode())
                    return

                if status == 429:
                    kind = _classify_429(resp_body)
                    key_state.record_429(key, upstream=(kind == "upstream"), daily=(kind == "daily"))
                    if kind == "upstream":
                        upstream_hit = True
                        log.info(_t("Upstream лимит на модели %s — пробую резервную",
                                    "Upstream rate limit on model %s — trying fallback"),
                                 actual_model or "?")
                        break  # break key loop → try next model
                    else:
                        per_key_429s += 1
                        log.info(_t("%s 429 на ...%s — пробую следующий ключ", "%s 429 on ...%s — trying next key"), kind, key[-8:])
                        continue

                if status == 401:
                    key_state.record_401(key)
                    log.warning(_t("401 на ключе ...%s — пробую следующий", "401 on key ...%s — trying next"), key[-8:])
                    continue

                # 404 "no endpoints found that support tool use" → skip this model
                if status == 404 and req_data is not None:
                    try:
                        err_body = json.loads(resp_body)
                        err_msg = str(err_body.get("error", {}).get("message", ""))
                    except Exception:
                        err_msg = resp_body.decode(errors="replace")
                    if "tool use" in err_msg.lower() or "tool_use" in err_msg.lower():
                        key_state.record_429(key, upstream=True)  # undo use count
                        upstream_hit = True  # trigger model skip in outer loop
                        log.info(_t("Модель %s не поддерживает tool use — пропускаю",
                                    "Model %s doesn't support tool use — skipping to next"),
                                 actual_model or "?")
                        break  # try next model in chain

                # ── Success ───────────────────────────────────────────────────
                key_state.sync_from_headers(key, resp_headers)
                proxy_label = (f" via {outbound_proxy.split('@')[-1]}"
                               if outbound_proxy else "")
                log.info(_t("%s %s → %d (ключ ...%s модель=%s%s)",
                            "%s %s → %d (key ...%s model=%s%s)"),
                         method, self.path, status, key[-8:],
                         actual_model or "?", proxy_label)

                self.send_response(status)
                skip = {"transfer-encoding", "connection"}
                for h, v in resp_headers.items():
                    if h.lower() not in skip:
                        self.send_header(h, v)
                self.end_headers()
                self.wfile.write(resp_body)
                return

            # Key loop ended — check why
            if upstream_hit and actual_model:
                model_state.mark_limited(actual_model)
                tried_models.add(actual_model)
                continue  # outer loop: pick next model

            return  # no keys available → already replied

    def _reply(self, code: int, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/proxy/status":
            entries = keys_loader.get()
            body = json.dumps({
                "keys": key_state.status(entries),
                "total_keys": len(entries),
                "models": model_state.status(),
            }, indent=2).encode()
            self._reply(200, body)
            return
        self._proxy("GET")

    def do_POST(self):   self._proxy("POST")
    def do_PUT(self):    self._proxy("PUT")
    def do_DELETE(self): self._proxy("DELETE")
    def do_PATCH(self):  self._proxy("PATCH")


# ─── Background threads ───────────────────────────────────────────────────────

def _reload_loop():
    while True:
        keys_loader.reload_if_needed()
        time.sleep(KEYS_RELOAD_INTERVAL)


def _save_state_loop():
    while True:
        time.sleep(STATE_SAVE_INTERVAL)
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            STATE_PATH.write_text(json.dumps(key_state.to_dict(), indent=2))
        except Exception as e:
            log.error(_t("Ошибка сохранения состояния: %s", "Failed to save state: %s"), e)


def _load_state():
    try:
        if STATE_PATH.exists():
            data = json.loads(STATE_PATH.read_text())
            key_state.load_dict(data)
            log.info(_t("Загружено состояние ключей из %s", "Loaded saved key state from %s"), STATE_PATH)
    except Exception as e:
        log.warning(_t("Не удалось загрузить состояние: %s", "Could not load saved state: %s"), e)


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    FREECLAW_DIR.mkdir(parents=True, exist_ok=True)

    # Ensure keys file exists with placeholder if missing
    if not KEYS_PATH.exists():
        KEYS_PATH.write_text(json.dumps(["sk-or-v1-YOUR_KEY_HERE"], indent=2))
        log.info(_t("Создан %s — добавь API-ключи OpenRouter", "Created %s — add your OpenRouter API keys"), KEYS_PATH)

    _load_state()

    # Initial key load
    keys_loader.reload_if_needed()

    # Background threads
    threading.Thread(target=_reload_loop, daemon=True, name="keys-reload").start()
    threading.Thread(target=_save_state_loop, daemon=True, name="state-save").start()

    server = http.server.ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), ProxyHandler)
    log.info(_t("Прокси слушает на http://%s:%d", "OpenRouter proxy listening on http://%s:%d"), LISTEN_HOST, LISTEN_PORT)
    log.info(_t("Файл ключей: %s", "Keys file: %s"), KEYS_PATH)
    log.info(_t("Статус:    http://%s:%d/proxy/status", "Status:    http://%s:%d/proxy/status"), LISTEN_HOST, LISTEN_PORT)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info(_t("Завершение работы прокси", "Shutting down proxy"))
        server.shutdown()


if __name__ == "__main__":
    main()
