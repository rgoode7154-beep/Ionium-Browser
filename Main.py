import base64
import csv
import hashlib
import hmac
import html.parser
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import websocket
from cryptography.fernet import Fernet, InvalidToken
from flask import Flask, abort, jsonify, render_template, request, send_from_directory, session


ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("BROWSER_DATA", ROOT / "BrowserData")).resolve()
DOWNLOADS_DIR = DATA_DIR / "downloads"
HISTORY_DB = DATA_DIR / "history.sqlite3"
VAULT_FILE = DATA_DIR / "passwords.enc"
CDP_URL = os.environ.get("CHROMIUM_CDP_URL", "http://127.0.0.1:9222").rstrip("/")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2")
MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_VAULT_ROWS = 5000

DATA_DIR.mkdir(parents=True, exist_ok=True)
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__, template_folder="templates", static_folder="static")
app.config.update(
    MAX_CONTENT_LENGTH=MAX_CSV_BYTES + 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    SESSION_COOKIE_SECURE=False,
)

logger = logging.getLogger("dogey-browser")


def _secret_file(name: str, byte_count: int) -> tuple[str, bool]:
    path = DATA_DIR / name
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return path.read_text(encoding="utf-8").strip(), False
    value = secrets.token_urlsafe(byte_count)
    with os.fdopen(descriptor, "w", encoding="utf-8") as secret_file:
        secret_file.write(value)
    return value, True


SESSION_SECRET = os.environ.get("DOGE_SESSION_SECRET")
if not SESSION_SECRET:
    SESSION_SECRET, _ = _secret_file(".session_secret", 48)
app.secret_key = SESSION_SECRET

ACCESS_TOKEN = os.environ.get("DOGE_ACCESS_TOKEN")
if not ACCESS_TOKEN:
    ACCESS_TOKEN, _ = _secret_file(".access_token", 32)
logger.warning("Web access token: %s", ACCESS_TOKEN)

class BrowserUnavailable(Exception):
    pass


class CDPError(Exception):
    pass


def _request_json(url: str) -> object:
    try:
        with urllib.request.urlopen(url, timeout=4) as response:
            return json.loads(response.read())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        raise BrowserUnavailable("Remote Chromium is not available. Start the Docker Compose services.") from error


def _browser_websocket_url() -> str:
    version = _request_json(f"{CDP_URL}/json/version")
    if not isinstance(version, dict) or not version.get("webSocketDebuggerUrl"):
        raise BrowserUnavailable("Chromium did not provide a DevTools connection.")
    return version["webSocketDebuggerUrl"]


def _cdp_send(websocket_url: str, method: str, params: dict | None = None) -> dict:
    connection = None
    try:
        connection = websocket.create_connection(
            websocket_url,
            timeout=5,
            origin="http://dogey-web:5000",
        )
        connection.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
        while True:
            response = json.loads(connection.recv())
            if response.get("id") != 1:
                continue
            if "error" in response:
                raise CDPError(response["error"].get("message", "Chromium rejected the command."))
            return response.get("result", {})
    except (websocket.WebSocketException, OSError, json.JSONDecodeError) as error:
        raise BrowserUnavailable("Could not communicate with remote Chromium.") from error
    finally:
        if connection is not None:
            connection.close()


def _targets() -> list[dict]:
    targets = _request_json(f"{CDP_URL}/json/list")
    if not isinstance(targets, list):
        raise BrowserUnavailable("Chromium returned an invalid target list.")
    return [
        target
        for target in targets
        if target.get("type") == "page" and target.get("webSocketDebuggerUrl")
    ]


def _target(target_id: str | None) -> dict:
    targets = _targets()
    if target_id:
        for target in targets:
            if target.get("id") == target_id:
                return target
        raise ValueError("That browser tab is no longer open.")
    if not targets:
        raise BrowserUnavailable("Chromium has no open pages.")
    return targets[0]


def _configure_downloads() -> None:
    _cdp_send(
        _browser_websocket_url(),
        "Browser.setDownloadBehavior",
        {
            "behavior": "allow",
            "downloadPath": "/downloads",
            "eventsEnabled": True,
        },
    )


def _selected_target(payload: dict | None = None) -> dict:
    target_id = None
    if payload:
        target_id = payload.get("targetId")
    if not target_id:
        target_id = session.get("target_id")
    target = _target(target_id)
    session["target_id"] = target["id"]
    return target


def _record_visit(target: dict) -> None:
    url = target.get("url", "")
    if not url.startswith(("http://", "https://")):
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(HISTORY_DB) as database:
        database.execute(
            """
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY,
                target_id TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                visited_at TEXT NOT NULL
            )
            """
        )
        previous = database.execute(
            "SELECT url FROM history WHERE target_id = ? ORDER BY id DESC LIMIT 1",
            (target.get("id", ""),),
        ).fetchone()
        if not previous or previous[0] != url:
            database.execute(
                "INSERT INTO history (target_id, title, url, visited_at) VALUES (?, ?, ?, ?)",
                (
                    target.get("id", ""),
                    target.get("title") or url,
                    url,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )


def _normalize_url(value: str) -> str:
    value = value.strip()
    if not value or len(value) > 4096:
        raise ValueError("Enter a URL or search phrase.")
    if any(ord(character) < 32 for character in value):
        raise ValueError("The address contains control characters.")
    scheme = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*)://", value)
    if scheme and scheme.group(1).lower() not in {"http", "https"}:
        raise ValueError("Only HTTP and HTTPS addresses are supported.")
    if re.match(r"^(?:javascript|data|file):", value, re.IGNORECASE):
        raise ValueError("Only HTTP and HTTPS addresses are supported.")
    if re.fullmatch(r"(?:localhost|127(?:\.\d{1,3}){3}):\d+(?:/.*)?", value):
        value = "http://" + value
    if " " in value or ("." not in value and not value.startswith(("http://", "https://"))):
        return "https://www.google.com/search?q=" + urllib.parse.quote_plus(value)
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", value):
        value = "https://" + value
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Only HTTP and HTTPS addresses are supported.")
    if parsed.username or parsed.password:
        raise ValueError("Addresses containing embedded credentials are not allowed.")
    return value


def _derive_vault_key(passphrase: str, salt: bytes) -> bytes:
    if len(passphrase) < 12:
        raise ValueError("Use a vault passphrase of at least 12 characters.")
    key = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, 480_000, 32)
    return base64.urlsafe_b64encode(key)


def _read_vault(passphrase: str) -> list[dict]:
    if not VAULT_FILE.exists():
        return []
    try:
        stored = json.loads(VAULT_FILE.read_text(encoding="utf-8"))
        salt = base64.urlsafe_b64decode(stored["salt"])
        key = _derive_vault_key(passphrase, salt)
        decrypted = Fernet(key).decrypt(stored["data"].encode("ascii"))
        records = json.loads(decrypted)
    except InvalidToken as error:
        raise ValueError("Incorrect vault passphrase.") from error
    except (KeyError, TypeError, json.JSONDecodeError, ValueError) as error:
        if isinstance(error, ValueError) and str(error).startswith("Use a vault passphrase"):
            raise
        raise ValueError("The encrypted password vault could not be read.") from error
    if not isinstance(records, list):
        raise ValueError("The encrypted password vault has an invalid format.")
    return records


def _write_vault(passphrase: str, records: list[dict]) -> None:
    if VAULT_FILE.exists():
        stored = json.loads(VAULT_FILE.read_text(encoding="utf-8"))
        salt = base64.urlsafe_b64decode(stored["salt"])
        existing = _read_vault(passphrase)
    else:
        salt = secrets.token_bytes(16)
        existing = []
    key = _derive_vault_key(passphrase, salt)
    encrypted = Fernet(key).encrypt(json.dumps(existing + records).encode("utf-8"))
    temporary = VAULT_FILE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(
            {
                "salt": base64.urlsafe_b64encode(salt).decode("ascii"),
                "data": encrypted.decode("ascii"),
            }
        ),
        encoding="utf-8",
    )
    os.chmod(temporary, 0o600)
    temporary.replace(VAULT_FILE)


def _validate_origin() -> None:
    origin = request.headers.get("Origin")
    if origin:
        parsed = urllib.parse.urlsplit(origin)
        if parsed.netloc.lower() != request.host.lower():
            abort(403, description="Cross-origin requests are not allowed.")
    if request.method not in {"GET", "HEAD", "OPTIONS"} and not origin:
        abort(403, description="A same-origin request is required.")
    fetch_site = request.headers.get("Sec-Fetch-Site")
    if request.path.startswith("/api/") and fetch_site and fetch_site != "same-origin":
        abort(403, description="Cross-origin requests are not allowed.")


@app.before_request
def enforce_local_access():
    host = request.host.split(":", 1)[0].strip("[]").lower()
    is_local = host in {"localhost", "127.0.0.1", "::1"}
    is_codespaces = bool(re.fullmatch(r"[a-z0-9-]+-5000\.app\.github\.dev", host))
    if not (is_local or is_codespaces):
        abort(403, description="Use this browser from localhost or its private Codespaces port.")
    _validate_origin()

    if request.endpoint in {"home", "login", "static"}:
        return None
    if not session.get("authenticated"):
        if request.path.startswith("/api/"):
            return jsonify(error="Login required."), 401
        abort(401)
    return None


@app.after_request
def set_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "img-src 'self' data:; "
        "frame-src 'self' http://127.0.0.1:3000 http://localhost:3000 https://*.app.github.dev; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'"
    )
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response


@app.get("/")
def home():
    return render_template("index.html", authenticated=bool(session.get("authenticated")))


@app.post("/login")
def login():
    token = request.form.get("token", "").strip()
    if not hmac.compare_digest(token, ACCESS_TOKEN):
        return jsonify(error="That access token is incorrect."), 401
    session.clear()
    session.permanent = True
    session["authenticated"] = True
    return jsonify(ok=True)


@app.post("/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@app.get("/api/config")
def api_config():
    host = request.host.split(":", 1)[0].strip("[]").lower()
    match = re.fullmatch(r"(.+)-5000\.app\.github\.dev", host)
    if match:
        browser_url = f"https://{match.group(1)}-3000.app.github.dev"
    else:
        browser_url = f"{request.scheme}://{host}:3000"
    return jsonify(browserUrl=browser_url)


@app.get("/api/status")
def api_status():
    version = _request_json(f"{CDP_URL}/json/version")
    return jsonify(online=True, browser=version.get("Browser", "Chromium"))


@app.get("/api/tabs")
def api_tabs():
    targets = _targets()
    _configure_downloads()
    for target in targets:
        _record_visit(target)
    if targets and session.get("target_id") not in {target["id"] for target in targets}:
        session["target_id"] = targets[0]["id"]
    visible_tabs = [
        {
            "id": target["id"],
            "title": target.get("title", ""),
            "url": target.get("url", ""),
        }
        for target in targets
    ]
    return jsonify(tabs=visible_tabs, selected=session.get("target_id"))


@app.post("/api/tabs")
def api_new_tab():
    result = _cdp_send(_browser_websocket_url(), "Target.createTarget", {"url": "about:blank"})
    target_id = result.get("targetId")
    if not target_id:
        raise BrowserUnavailable("Chromium did not create a new tab.")
    session["target_id"] = target_id
    return jsonify(targetId=target_id)


@app.post("/api/tabs/select")
def api_select_tab():
    payload = request.get_json(silent=True) or {}
    target = _target(payload.get("targetId"))
    _cdp_send(
        _browser_websocket_url(),
        "Target.activateTarget",
        {"targetId": target["id"]},
    )
    session["target_id"] = target["id"]
    return jsonify(ok=True)


@app.delete("/api/tabs/<target_id>")
def api_close_tab(target_id: str):
    if len(_targets()) < 2:
        return jsonify(error="Keep at least one browser tab open."), 409
    _target(target_id)
    _cdp_send(
        _browser_websocket_url(),
        "Target.closeTarget",
        {"targetId": target_id},
    )
    if session.get("target_id") == target_id:
        session.pop("target_id", None)
    return jsonify(ok=True)


@app.post("/api/navigate")
def api_navigate():
    payload = request.get_json(silent=True) or {}
    try:
        url = _normalize_url(str(payload.get("url", "")))
        target = _selected_target(payload)
        result = _cdp_send(
            target["webSocketDebuggerUrl"],
            "Page.navigate",
            {"url": url},
        )
        _record_visit({"id": target["id"], "url": url, "title": url})
    except ValueError as error:
        return jsonify(error=str(error)), 400
    return jsonify(url=url, result=result)


@app.post("/api/action")
def api_action():
    payload = request.get_json(silent=True) or {}
    action = payload.get("action")
    if action not in {"back", "forward", "reload"}:
        return jsonify(error="Unsupported browser action."), 400
    target = _selected_target(payload)
    if action == "reload":
        _cdp_send(target["webSocketDebuggerUrl"], "Page.reload", {"ignoreCache": False})
    else:
        history = _cdp_send(target["webSocketDebuggerUrl"], "Page.getNavigationHistory")
        entries = history.get("entries", [])
        index = history.get("currentIndex", -1) + (-1 if action == "back" else 1)
        if 0 <= index < len(entries):
            _cdp_send(
                target["webSocketDebuggerUrl"],
                "Page.navigateToHistoryEntry",
                {"entryId": entries[index]["id"]},
            )
    return jsonify(ok=True)


@app.post("/api/feature")
def api_feature():
    payload = request.get_json(silent=True) or {}
    feature = payload.get("feature")
    if feature not in {"eraser", "scroll"}:
        return jsonify(error="Unsupported browser feature."), 400
    target = _selected_target(payload)
    scripts = {
        "eraser": """(() => {
          if (window.__dogeEraser) {
            document.removeEventListener('mouseover', window.__dogeEraser.hover, true);
            document.removeEventListener('mouseout', window.__dogeEraser.out, true);
            document.removeEventListener('click', window.__dogeEraser.click, true);
            document.documentElement.style.cursor = '';
            delete window.__dogeEraser;
            return 'DOM eraser off';
          }
          const hover = event => { event.target.dataset.dogeOutline = event.target.style.outline; event.target.style.outline = '2px solid #ff5252'; };
          const out = event => { event.target.style.outline = event.target.dataset.dogeOutline || ''; };
          const click = event => {
            if (event.target === document.body || event.target === document.documentElement) return;
            event.preventDefault(); event.stopPropagation(); event.target.remove();
          };
          window.__dogeEraser = {hover, out, click};
          document.documentElement.style.cursor = 'crosshair';
          document.addEventListener('mouseover', hover, true);
          document.addEventListener('mouseout', out, true);
          document.addEventListener('click', click, true);
          return 'DOM eraser on';
        })()""",
        "scroll": """(() => {
          if (window.__dogeScroll) {
            clearInterval(window.__dogeScroll);
            window.__dogeScroll = null;
            return 'Auto-scroll off';
          }
          window.__dogeScroll = setInterval(() => window.scrollBy(0, 1), 15);
          return 'Auto-scroll on';
        })()""",
    }
    result = _cdp_send(
        target["webSocketDebuggerUrl"],
        "Runtime.evaluate",
        {"expression": scripts[feature], "returnByValue": True},
    )
    return jsonify(message=result.get("result", {}).get("value", "Feature updated."))


@app.get("/api/history")
def api_history():
    if not HISTORY_DB.exists():
        return jsonify(history=[])
    with sqlite3.connect(HISTORY_DB) as database:
        database.row_factory = sqlite3.Row
        rows = database.execute(
            "SELECT title, url, visited_at FROM history ORDER BY id DESC LIMIT 200"
        ).fetchall()
    return jsonify(history=[dict(row) for row in rows])


@app.get("/api/downloads")
def api_downloads():
    files = []
    for path in sorted(DOWNLOADS_DIR.iterdir(), key=lambda item: item.stat().st_mtime, reverse=True):
        if path.is_file():
            info = path.stat()
            files.append(
                {
                    "name": path.name,
                    "size": info.st_size,
                    "modified": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(timespec="seconds"),
                }
            )
    return jsonify(downloads=files)


@app.get("/api/downloads/<path:filename>")
def api_download_file(filename: str):
    return send_from_directory(DOWNLOADS_DIR, filename, as_attachment=True)


@app.post("/api/passwords/import")
def api_import_passwords():
    upload = request.files.get("file")
    passphrase = request.form.get("passphrase", "")
    if not upload or not upload.filename:
        return jsonify(error="Choose a password CSV file first."), 400
    if len(upload.read(MAX_CSV_BYTES + 1)) > MAX_CSV_BYTES:
        return jsonify(error="The CSV file exceeds the 2 MB limit."), 413
    upload.stream.seek(0)
    try:
        text = upload.stream.read().decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text))
        fieldnames = {name.strip().lower() for name in reader.fieldnames or []}
        if not {"url", "password"}.issubset(fieldnames):
            return jsonify(error="CSV headers must include url and password."), 400
        entries = []
        for row in reader:
            normalized = {key.strip().lower(): value or "" for key, value in row.items() if key}
            if normalized.get("url") and normalized.get("password"):
                entries.append(
                    {
                        "url": normalized["url"],
                        "username": normalized.get("username", ""),
                        "password": normalized["password"],
                    }
                )
                if len(entries) > MAX_VAULT_ROWS:
                    return jsonify(error=f"A single import may contain at most {MAX_VAULT_ROWS} entries."), 413
        _write_vault(passphrase, entries)
    except UnicodeDecodeError:
        return jsonify(error="The CSV must be UTF-8 encoded."), 400
    except (ValueError, InvalidToken) as error:
        return jsonify(error=str(error)), 400
    except OSError as error:
        logger.exception("Could not save the encrypted password vault")
        return jsonify(error="Could not save the encrypted password vault."), 500
    return jsonify(imported=len(entries))


@app.post("/api/passwords")
def api_passwords():
    payload = request.get_json(silent=True) or {}
    try:
        records = _read_vault(str(payload.get("passphrase", "")))
    except ValueError as error:
        return jsonify(error=str(error)), 400
    return jsonify(passwords=records)


class SearchResultsParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.snippets: list[str] = []
        self._capture = False
        self._parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        classes = dict(attrs).get("class", "").split()
        if "result-snippet" in classes:
            self._capture = True
            self._parts = []

    def handle_data(self, data):
        if self._capture:
            self._parts.append(data)

    def handle_endtag(self, tag):
        if self._capture:
            snippet = " ".join(" ".join(self._parts).split())
            if snippet:
                self.snippets.append(snippet)
            self._capture = False
            if len(self.snippets) >= 3:
                raise StopIteration


def _live_search(query: str) -> str:
    request_data = urllib.parse.urlencode({"q": query}).encode("utf-8")
    web_request = urllib.request.Request(
        "https://lite.duckduckgo.com/lite/",
        data=request_data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "DogeyBrowser/1.0",
        },
    )
    try:
        with urllib.request.urlopen(web_request, timeout=10) as response:
            page = response.read(2_000_000).decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError) as error:
        raise RuntimeError("Live web search is unavailable. Check network access and try again.") from error
    parser = SearchResultsParser()
    try:
        parser.feed(page)
    except StopIteration:
        pass
    if not parser.snippets:
        return ""
    return "LIVE WEB SEARCH RESULTS:\n- " + "\n- ".join(parser.snippets)


@app.post("/api/ai")
def api_ai():
    payload = request.get_json(silent=True) or {}
    prompt = str(payload.get("message", "")).strip()
    if not prompt or len(prompt) > 8000:
        return jsonify(error="Enter a message of at most 8,000 characters."), 400
    try:
        live_context = _live_search(prompt)
    except RuntimeError as error:
        return jsonify(error=str(error)), 502

    persona = str(payload.get("persona", "")).strip()
    system_prompt = persona or (
        "You are Doge AI, a helpful assistant built into DogeyBrowser. "
        "The browser includes tabs, DOM eraser, auto-scroll, downloads, history, "
        "and an encrypted password CSV vault."
    )
    if live_context:
        system_prompt += "\n\n" + live_context
    messages = [{"role": "system", "content": system_prompt}]
    for item in payload.get("messages", [])[-20:]:
        if isinstance(item, dict) and item.get("role") in {"user", "assistant"}:
            content = str(item.get("content", ""))[:8000]
            messages.append({"role": item["role"], "content": content})
    messages.append({"role": "user", "content": prompt})

    body = json.dumps(
        {"model": OLLAMA_MODEL, "messages": messages, "stream": False}
    ).encode("utf-8")
    ai_request = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(ai_request, timeout=120) as response:
            result = json.loads(response.read())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        return jsonify(error="Ollama is unavailable. Start it with `ollama run llama3.2` and retry."), 502
    answer = result.get("message", {}).get("content")
    if not isinstance(answer, str) or not answer:
        return jsonify(error="Ollama returned an empty response."), 502
    return jsonify(response=answer)


@app.errorhandler(BrowserUnavailable)
def handle_browser_unavailable(error):
    return jsonify(error=str(error)), 503


@app.errorhandler(CDPError)
def handle_cdp_error(error):
    logger.warning("Chromium command failed: %s", error)
    return jsonify(error=str(error)), 502


@app.errorhandler(ValueError)
def handle_invalid_request(error):
    return jsonify(error=str(error)), 400


if __name__ == "__main__":
    host = os.environ.get("DOGE_BIND_HOST", "127.0.0.1")
    app.run(host=host, port=int(os.environ.get("PORT", "5000")), threaded=True)