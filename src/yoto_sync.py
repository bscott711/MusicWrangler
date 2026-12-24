"""
Sets per-track icons on Yoto Make Your Own (MYO) playlists, uploads a staged
folder ('NN Name.mp3' files, with icons in '<folder> Icons') as a playlist,
adds one song to a playlist without touching the tracks already on it, and
renumbers a playlist's labels.

A playlist is backed up before it is changed, and read back afterwards.

Exit codes: 0 ok, 1 error with nothing written to the playlist, 2 usage,
3 the write was sent but could not be verified.
"""

import argparse
import base64
import copy
import hashlib
import itertools
import json
import os
import re
import secrets
import shlex
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata
import webbrowser
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import requests

API = "https://api.yotoplay.com"
AUTH = "https://login.yotoplay.com"
SCOPE = (
    "user:content:view user:content:manage user:icons:manage offline_access"
)
DASHBOARD = "https://dashboard.yoto.dev/"

TIMEOUT = (10, 60)
UPLOAD_TIMEOUT = (10, 600)
LOGIN_TIMEOUT = 300
POLL_INTERVAL = 2
POLL_TIMEOUT = 600
MAX_RETRIES = 3
RETRY_STATUS = {429, 502, 503, 504}

# Card limits from Yoto's support pages (1 MB is 10^6 bytes).
MAX_TRACKS = 100
MAX_TRACK_BYTES = 100 * 10**6
MAX_TRACK_SECONDS = 60 * 60
MAX_CARD_BYTES = 500 * 10**6
MAX_CARD_SECONDS = 5 * 60 * 60
MAX_TITLE = 140

AUDIO_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".aiff": "audio/aiff",
}
NO_ICON = {"icon16x16": None}
ICON_UPLOAD = "/media/displayIcons/user/me/upload"


class YotoError(Exception):
    """Anything that stops a command. `code` is the exit code."""

    def __init__(self, message, status=None, code=1, unknown=False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.unknown = unknown  # the server may or may not have acted on the request


@dataclass
class Icon:
    path: Path
    title: str
    data: bytes
    sha: str
    rgba: bool  # 8-bit RGBA, which Yoto accepts without converting


@dataclass
class Track:
    path: Path
    title: str
    size: int
    duration: float
    album: str


# --- local state ---


def config_dir() -> Path:
    default = Path.home() / ".config" / "music-wrangler"
    path = Path(os.environ.get("YOTO_SYNC_CONFIG_DIR") or default)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        raise YotoError(f"'{path}' is not valid JSON; fix or delete it.") from None
    if not isinstance(data, dict):
        raise YotoError(f"'{path}' is not a JSON object; fix or delete it.")
    return data


def write_json(path: Path, data: dict):
    """Writes atomically; the file is only ever readable by its owner."""
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def load_config() -> dict:
    return read_json(config_dir() / "yoto.json")


def client_id_for(config: dict, flag: str | None = None) -> str:
    client_id = flag or os.environ.get("YOTO_CLIENT_ID") or config.get("client_id")
    if not client_id:
        raise YotoError(
            f"No client ID. Create a public client at {DASHBOARD} and run "
            "`yoto-sync login --client-id <ID>`.",
            code=2,
        )
    return client_id


def has_session(config: dict) -> bool:
    return bool(config.get("refresh_token") or config.get("access_token"))


def logged_in() -> bool:
    config = load_config()
    client_id = os.environ.get("YOTO_CLIENT_ID") or config.get("client_id")
    return bool(client_id) and has_session(config)


class Cache:
    """Remembers uploads by file hash, and the playlist of each folder."""

    def __init__(self):
        self.path = config_dir() / "yoto-cache.json"
        data = read_json(self.path)
        self.icons = data.get("icons") or {}
        self.audio = data.get("audio") or {}
        self.folders = data.get("folders") or {}

    def save(self):
        data = {"icons": self.icons, "audio": self.audio, "folders": self.folders}
        write_json(self.path, data)


def write_backup(card: dict) -> Path:
    directory = config_dir() / "yoto-backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    name = re.sub(r"\W", "_", str(card.get("cardId")))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for number in itertools.count(1):
        suffix = f"-{number}" if number > 1 else ""
        path = directory / f"{name}-{stamp}{suffix}.json"
        try:
            handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(card, stream, indent=2)
        return path


# --- HTTP ---


def mask(text: str) -> str:
    """Hides URLs with a query string: signed upload URLs carry credentials."""
    return re.sub(r"https?://[^\s\"'<>]*\?[^\s\"'<>]*", "<url>", text)


def http_error(what: str, response) -> str:
    body = mask(response.text)[:500]
    return f"{what} failed: HTTP {response.status_code} {body}"


def reply_field(response, what: str, *keys):
    try:
        value = response.json()
        for key in keys:
            value = value[key]
    except (ValueError, KeyError, TypeError):
        name = ".".join(keys)
        raise YotoError(f"{what}: the response has no '{name}'.") from None
    return value


def token_request(fields: dict, what: str) -> dict:
    try:
        response = requests.post(f"{AUTH}/oauth/token", data=fields, timeout=TIMEOUT)
    except requests.RequestException as error:
        raise YotoError(f"{what}: {mask(str(error))}") from None
    if not response.ok:
        raise YotoError(http_error(what, response), response.status_code)
    # A good response holds tokens, so its body is never shown.
    reply_field(response, what, "access_token")
    return response.json()


def save_tokens(config: dict, reply: dict):
    config["access_token"] = reply["access_token"]
    if reply.get("refresh_token"):
        config["refresh_token"] = reply["refresh_token"]
    config["expires_at"] = time.time() + (reply.get("expires_in") or 3600)
    write_json(config_dir() / "yoto.json", config)


def retry_delay(response, attempt: int) -> float:
    header = response.headers.get("Retry-After") if response is not None else None
    try:
        return min(max(float(header), 0), 60)
    except (TypeError, ValueError):
        return 2**attempt


class Client:
    """Talks to the Yoto API, keeping the access token fresh."""

    def __init__(self):
        self.config = load_config()
        self.client_id = client_id_for(self.config)
        if not has_session(self.config):
            raise YotoError("Not logged in. Run `yoto-sync login`.")
        self.session = requests.Session()

    def refresh(self):
        hint = "Run `yoto-sync login`."
        if not self.config.get("refresh_token"):
            raise YotoError(f"The session has expired. {hint}")
        fields = {
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "refresh_token": self.config["refresh_token"],
        }
        try:
            reply = token_request(fields, "Session refresh")
        except YotoError as error:
            raise YotoError(f"{error}\n{hint}", error.status) from None
        # Refresh tokens work once: save the new one before anything else.
        save_tokens(self.config, reply)

    def request(self, method, path, retry=None, headers=None, **kwargs):
        """Sends an API request. Only GETs are retried unless `retry` says so."""
        if time.time() >= self.config.get("expires_at", 0) - 60:
            self.refresh()
        retry = method == "GET" if retry is None else retry
        attempts = MAX_RETRIES + 1 if retry else 1
        response = self._send(method, path, attempts, headers, kwargs)
        if response.status_code == 401:
            self.refresh()
            response = self._send(method, path, attempts, headers, kwargs)
        if not response.ok:
            status = response.status_code
            message = http_error(f"{method} {path}", response)
            raise YotoError(message, status, unknown=status >= 500)
        return response

    def _send(self, method, path, attempts, headers, kwargs):
        headers = {
            "Authorization": f"Bearer {self.config['access_token']}",
            "Accept": "application/json",
            **(headers or {}),
        }
        for attempt in range(attempts):
            last = attempt == attempts - 1
            response = None
            try:
                response = self.session.request(
                    method, API + path, headers=headers, timeout=TIMEOUT, **kwargs
                )
            except requests.RequestException as error:
                if last:
                    message = f"{method} {path} failed: {mask(str(error))}"
                    raise YotoError(message, unknown=True) from None
            if response is not None:
                if last or response.status_code not in RETRY_STATUS:
                    return response
            time.sleep(retry_delay(response, attempt))


def put_file(url: str, path: Path):
    """Uploads to a signed URL, which must get neither our token nor be printed."""
    headers = {"Content-Type": AUDIO_TYPES[path.suffix.lower()]}
    what = f"Upload of '{path.name}' failed"
    try:
        with path.open("rb") as stream:
            response = requests.put(
                url, data=stream, headers=headers, timeout=UPLOAD_TIMEOUT
            )
    except requests.RequestException as error:
        raise YotoError(f"{what}: {type(error).__name__}") from None
    if not response.ok:
        raise YotoError(f"{what}: HTTP {response.status_code}", response.status_code)


# --- login ---


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def authorize_url(client_id, redirect_uri, state, challenge) -> str:
    query = {
        "audience": API,
        "scope": SCOPE,
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{AUTH}/authorize?{urlencode(query)}"


class CallbackHandler(BaseHTTPRequestHandler):
    timeout = 10  # an idle browser connection must not block the callback

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path != "/callback":
            self.send_error(404)
            return
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        if "error" in query:
            detail = f"{query['error']} {query.get('error_description', '')}"
            self.server.error = f"Login was refused: {detail[:300].strip()}"
        elif query.get("state") != self.server.state:
            self.server.error = "Login rejected: the state did not match. Try again."
        elif not query.get("code"):
            self.server.error = "Login failed: no code in the callback."
        else:
            self.server.code = query["code"]
        message = self.server.error or "Logged in. You can close this tab."
        body = message.encode()
        self.send_response(400 if self.server.error else 200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass  # the request line holds the auth code


def callback_server(port: int, state: str) -> HTTPServer:
    try:
        server = HTTPServer(("127.0.0.1", port), CallbackHandler)
    except OSError as error:
        raise YotoError(f"Can't listen on 127.0.0.1:{port}: {error}") from None
    server.state, server.code, server.error = state, None, None
    return server


def wait_for_code(server: HTTPServer, timeout: float = LOGIN_TIMEOUT) -> str:
    deadline = time.monotonic() + timeout
    while not (server.code or server.error):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise YotoError("Timed out waiting for the login in the browser.")
        server.timeout = remaining
        server.handle_request()
    if server.error:
        raise YotoError(server.error)
    return server.code


def cmd_login(args):
    client_id = client_id_for(load_config(), args.client_id)
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)
    with callback_server(args.port, state) as server:
        redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/callback"
        url = authorize_url(client_id, redirect_uri, state, challenge)
        print(f"Open this address to log in:\n\n{url}\n", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        code = wait_for_code(server)
    fields = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": redirect_uri,
    }
    reply = token_request(fields, "Login")
    save_tokens({"client_id": client_id}, reply)
    print("Logged in.")
    if not reply.get("refresh_token"):
        print("Warning: no refresh token was issued, so this login will expire.")


# --- playlists ---


def list_cards(client: Client) -> list[dict]:
    response = client.request("GET", "/content/mine")
    cards = reply_field(response, "Listing playlists", "cards")
    return [card for card in cards if not card.get("deleted")]


def get_card(client: Client, card_id: str) -> dict:
    """The whole playlist, as is: it is posted back, so no query parameters."""
    response = client.request("GET", f"/content/{quote(card_id, safe='')}")
    card = reply_field(response, f"Reading playlist {card_id}", "card")
    # Posting a document without its cardId would create a duplicate.
    if not isinstance(card, dict) or card.get("cardId") != card_id:
        raise YotoError(f"Reading playlist {card_id}: unexpected response.")
    return card


def playlist_tracks(card: dict) -> list[dict]:
    chapters = (card.get("content") or {}).get("chapters") or []
    return [track for chapter in chapters for track in chapter.get("tracks") or []]


def refuse_signed_urls(card: dict):
    for track in playlist_tracks(card):
        url = str(track.get("trackUrl") or "")
        if track.get("type") == "audio" and url.lower().startswith("http"):
            raise YotoError(
                f"Track '{track.get('title')}' has a temporary signed URL, which "
                "can't be posted back. Nothing was written."
            )


def diff_paths(old, new, path="") -> list[str]:
    """JSON paths at which two documents differ."""
    if isinstance(old, dict) and isinstance(new, dict):
        found = []
        for key in sorted(old.keys() | new.keys()):
            name = f"{path}.{key}" if path else key
            if key in old and key in new:
                found += diff_paths(old[key], new[key], name)
            else:
                found.append(name)
        return found
    if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        pairs = enumerate(zip(old, new))
        return [p for i, (a, b) in pairs for p in diff_paths(a, b, f"{path}[{i}]")]
    return [] if old == new else [path]


def changed_paths(old: dict, new: dict) -> list[str]:
    return [path for path in diff_paths(old, new) if path != "updatedAt"]


def without_filled_nulls(sent, stored):
    """`stored` without the empty fields Yoto adds to what was sent.

    Yoto stores a new chapter or track with fields such as `ambient: null`
    that the request left out; those are not differences.
    """
    if isinstance(sent, dict) and isinstance(stored, dict):
        return {
            key: without_filled_nulls(sent.get(key), value)
            for key, value in stored.items()
            if key in sent or value is not None
        }
    if isinstance(sent, list) and isinstance(stored, list) and len(sent) == len(stored):
        return [without_filled_nulls(a, b) for a, b in zip(sent, stored)]
    return stored


def post_content(client: Client, body: dict, hint: str):
    """Writes a playlist. Never retried: a lost reply leaves the outcome unknown."""
    try:
        return client.request("POST", "/content", json=body)
    except YotoError as error:
        if not error.unknown:
            raise
        message = f"{error}\nThe state of the playlist is unknown. {hint}"
        raise YotoError(message, code=3) from None


@contextmanager
def writing(hint: str):
    """Ctrl-C from the POST until the result is checked leaves the state unknown."""
    try:
        yield
    except KeyboardInterrupt:
        message = f"Interrupted. The state of the playlist is unknown. {hint}"
        raise YotoError(message, code=3) from None


def commit(client: Client, before: dict, body: dict):
    """Replaces the playlist `before` with `body`: backup, write, read back."""
    card_id = before["cardId"]
    refuse_signed_urls(body)
    if get_card(client, card_id) != before:
        raise YotoError(
            "The playlist changed meanwhile. Nothing was written; run again."
        )
    if not changed_paths(before, body):
        print("Nothing would change; nothing was written.")
        return
    backup = write_backup(before)
    print(f"Backup: {backup}")
    hint = f"To put it back: yoto-sync restore {shlex.quote(str(backup))}"
    with writing(hint):
        post_content(client, body, hint)
        verify(client, body, hint)
    print(f"Updated playlist {card_id} and verified it.")


def verify(client: Client, sent: dict, hint: str):
    try:
        stored = get_card(client, sent["cardId"])
    except (YotoError, OSError) as error:
        message = f"Sent the update but could not read it back: {error}\n{hint}"
        raise YotoError(message, code=3) from None
    if differences := changed_paths(sent, without_filled_nulls(sent, stored)):
        listed = "\n".join(f"  {path}" for path in differences)
        message = f"The stored playlist differs from what was sent:\n{listed}\n{hint}"
        raise YotoError(message, code=3)


def cmd_list(args):
    for card in list_cards(Client()):
        updated = str(card.get("updatedAt") or "")[:10]
        print(f"{card.get('cardId')}  {updated:10}  {card.get('title')}")


# --- staged folders ---


def staged_folder(name: str) -> Path:
    folder = Path(name).expanduser().resolve()
    if not folder.is_dir():
        raise YotoError(f"'{name}' is not a folder.")
    return folder


def visible_files(folder: Path, suffixes) -> list[Path]:
    """Files of the given types, ignoring dotfiles such as macOS's '._x'."""
    return sorted(
        path
        for path in folder.iterdir()
        if path.is_file()
        and not path.name.startswith(".")
        and path.suffix.lower() in suffixes
    )


def numbered(files: list[Path], folder: Path) -> list[tuple[str, Path]]:
    """(title, path) in track order, for 'NN Name.ext' files numbered 1..N."""
    found = []
    for path in files:
        match = re.fullmatch(r"(\d+) (.+)", path.stem)
        if not match:
            raise YotoError(f"'{path.name}' is not named like 'NN Name'.")
        found.append((int(match[1]), match[2], path))
    found.sort()
    numbers = [number for number, _, _ in found]
    if not numbers or numbers != list(range(1, len(numbers) + 1)):
        raise YotoError(
            f"Files in '{folder}' must be numbered 1..N without gaps or repeats; "
            f"found: {numbers or 'none'}"
        )
    return [(title, path) for _, title, path in found]


def read_icon(title: str, path: Path) -> Icon:
    data = path.read_bytes()
    if len(data) < 26 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise YotoError(f"'{path.name}' is not a PNG.")
    width, height, depth, colour = struct.unpack(">IIBB", data[16:26])
    if (width, height) != (16, 16):
        raise YotoError(f"'{path.name}' is {width}x{height}; icons must be 16x16.")
    sha = hashlib.sha256(data).hexdigest()
    return Icon(path, title, data, sha, (depth, colour) == (8, 6))


def stems(paths) -> set[str]:
    return {unicodedata.normalize("NFC", path.stem) for path in paths}


def default_icons_dir(folder: Path) -> Path:
    return folder.parent / f"{folder.name} Icons"


def load_icons(folder: Path, icons_dir: str | None) -> list[Icon]:
    default = default_icons_dir(folder)
    directory = Path(icons_dir).expanduser() if icons_dir else default
    if not directory.is_dir():
        raise YotoError(f"No icons folder at '{directory}'.")
    files = numbered(visible_files(directory, {".png"}), directory)
    audio = stems(visible_files(folder, AUDIO_TYPES))
    icons = stems(path for _, path in files)
    if audio and audio != icons:
        unmatched = ", ".join(sorted(audio ^ icons))
        raise YotoError(f"Audio and icon names differ: {unmatched}")
    return [read_icon(title, path) for title, path in files]


def icon_status(icon: Icon, cache: Cache) -> str:
    return "cached" if icon.sha in cache.icons else "upload"


def new_icons(icons: list[Icon], cache: Cache) -> list[Icon]:
    """One icon per distinct image that hasn't been uploaded yet."""
    return list({i.sha: i for i in icons if i.sha not in cache.icons}.values())


def icon_params(icon: Icon) -> dict:
    convert = "false" if icon.rgba else "true"
    return {"autoConvert": convert, "filename": icon.path.name}


def upload_icons(client: Client, icons: list[Icon], cache: Cache) -> list[str]:
    for icon in new_icons(icons, cache):
        response = client.request(
            "POST",
            ICON_UPLOAD,
            retry=True,
            params=icon_params(icon),
            data=icon.data,
            headers={"Content-Type": "image/png"},
        )
        what = f"Uploading '{icon.path.name}'"
        media_id = reply_field(response, what, "displayIcon", "mediaId")
        if not isinstance(media_id, str) or not media_id:
            raise YotoError(f"{what}: invalid mediaId.")
        cache.icons[icon.sha] = media_id
        cache.save()
        print(f"Uploaded icon {icon.path.name}")
    return [cache.icons[icon.sha] for icon in icons]


def print_icon_uploads(icons: list[Icon], cache: Cache):
    for icon in new_icons(icons, cache):
        print(f"  POST {ICON_UPLOAD} {urlencode(icon_params(icon))}")


# --- icons ---


def normalise(title: str) -> str:
    text = unicodedata.normalize("NFKD", title).casefold()
    return "".join(char for char in text if char.isalnum())


def title_keys(title: str, position: int) -> list[str]:
    """Ways to compare a playlist title, which may repeat its own 'NN ' number."""
    keys = [normalise(title)]
    match = re.match(r"\s*(\d+)\s+(.*)", title)
    if match and int(match[1]) == position:
        keys.append(normalise(match[2]))
    return keys


def mismatches(tracks: list[dict], icons: list[Icon]) -> list[str]:
    problems = []
    if len(tracks) != len(icons):
        problems.append(
            f"track count: the playlist has {len(tracks)}, the icons folder "
            f"{len(icons)}"
        )
    for position, (track, icon) in enumerate(zip(tracks, icons), 1):
        title = str(track.get("title") or "")
        if normalise(icon.title) not in title_keys(title, position):
            problems.append(
                f"track {position}: playlist '{title}', icon '{icon.path.name}'"
            )
    return problems


def title_matches(title: str, icon: Icon) -> bool:
    """Whether a playlist title names this icon, wherever either one comes."""
    name = normalise(icon.title)
    if normalise(title) in (name, normalise(icon.path.stem)):
        return True
    match = re.match(r"\s*\d+\s+(.*)", title)
    return bool(match) and normalise(match[1]) == name


def pair_by_title(tracks: list[dict], icons: list[Icon]) -> list[Icon] | None:
    """The icons in playlist order, if the titles pair them in exactly one way.

    The folder may hold icons for songs since removed from the playlist; every
    playlist track still needs an icon of its own.
    """
    if len(tracks) > len(icons):
        return None
    titles = [str(track.get("title") or "") for track in tracks]
    candidates = [
        {index for index, icon in enumerate(icons) if title_matches(title, icon)}
        for title in titles
    ]
    pairs = {}
    # A single way to pair them always leaves some track with one icon to take.
    while len(pairs) < len(tracks):
        taken = set(pairs.values())
        for track, options in enumerate(candidates):
            if track not in pairs and len(options - taken) == 1:
                pairs[track] = min(options - taken)
                break
        else:
            return None
    return [icons[pairs[track]] for track in range(len(tracks))]


def set_icon(node: dict, media_id: str):
    node["display"] = {**(node.get("display") or {}), "icon16x16": f"yoto:#{media_id}"}


def with_icons(card: dict, media_ids: list[str]) -> dict:
    """A copy of the card with icons set by track position, and nothing else."""
    updated = copy.deepcopy(card)
    remaining = iter(media_ids)
    for chapter in (updated.get("content") or {}).get("chapters") or []:
        used = []
        for track, media_id in zip(chapter.get("tracks") or [], remaining):
            set_icon(track, media_id)
            used.append(media_id)
        if used:
            set_icon(chapter, used[0])
    return updated


def with_song_titles(card: dict, icons: list[Icon]) -> dict:
    """A copy of the card with paired tracks, and their chapters, titled by song."""
    updated = copy.deepcopy(card)
    remaining = iter(icons)
    for chapter in (updated.get("content") or {}).get("chapters") or []:
        tracks = chapter.get("tracks") or []
        renamed = []  # (old title, new title)
        for track, icon in zip(tracks, remaining):
            if icon.title:
                renamed.append((track.get("title"), icon.title))
                track["title"] = icon.title
        if len(tracks) == 1 and renamed:
            chapter["title"] = renamed[0][1]
        elif title := chapter.get("title"):
            # A chapter of several tracks has its own name, unless it is a track's.
            chapter["title"] = next((n for old, n in renamed if old == title), title)
    return updated


def icon_update(card: dict, icons, media_ids, strip_numbers: bool) -> dict:
    """What `icons` posts back: new icons and, if asked, titles without numbers."""
    updated = with_icons(card, media_ids)
    return with_song_titles(updated, icons) if strip_numbers else updated


def match_icons(tracks: list[dict], icons: list[Icon], allow: bool) -> list[Icon]:
    """The icon for each playlist track: by title, else by position."""
    if paired := pair_by_title(tracks, icons):
        unused = [icon.path.name for icon in icons if icon not in paired]
        if unused:
            print(
                f"Note: {len(unused)} icon(s) have no track on the playlist and "
                f"are not used: {', '.join(unused)}"
            )
        elif paired != icons:
            print(
                "Note: the playlist's track order differs from the folder; icons "
                "were matched by title (the order on the card is not changed)."
            )
        return paired
    problems = mismatches(tracks, icons)
    for problem in problems:
        print(f"Mismatch: {problem}")
    if problems and not allow:
        raise YotoError(
            "The playlist and the icons have no title match; nothing was written. "
            "Use --allow-mismatch to match by position."
        )
    return icons[: len(tracks)]


def plan_icons(card: dict, icons: list[Icon], cache: Cache, strip_numbers: bool):
    print("Dry run. Planned calls:")
    cached = all(icon.sha in cache.icons for icon in icons)
    if cached:
        media_ids = [cache.icons[icon.sha] for icon in icons]
        updated = icon_update(card, icons, media_ids, strip_numbers)
        if not changed_paths(card, updated):
            print("  none: nothing would change")
            return
    print_icon_uploads(icons, cache)
    path = f"/content/{card['cardId']}"
    print(f"  GET {path}\n  POST /content\n  GET {path}")


def cmd_icons(args):
    folder = staged_folder(args.folder)
    icons = load_icons(folder, args.icons_dir)
    client, cache = Client(), Cache()
    card = get_card(client, args.card_id)
    refuse_signed_urls(card)
    tracks = playlist_tracks(card)
    used = match_icons(tracks, icons, args.allow_mismatch)
    for position, (track, icon) in enumerate(zip(tracks, used), 1):
        status = icon_status(icon, cache)
        title = track.get("title")
        if args.strip_numbers and icon.title and title != icon.title:
            title = f"{title}  ->  {icon.title}"
        print(f"{position:3}  {title}  <-  {icon.path.name}  [{status}]")
    if args.dry_run:
        plan_icons(card, used, cache, args.strip_numbers)
        return
    media_ids = upload_icons(client, used, cache)
    commit(client, card, icon_update(card, used, media_ids, args.strip_numbers))


# --- restore ---


def cmd_restore(args):
    path = Path(args.backup).expanduser()
    if not path.is_file():
        raise YotoError(f"No backup at '{args.backup}'.")
    backup = read_json(path)
    card_id = backup.get("cardId")
    if not isinstance(card_id, str) or not isinstance(backup.get("content"), dict):
        raise YotoError(f"'{args.backup}' is not a playlist backup.")
    client = Client()
    current = get_card(client, card_id)
    if not args.dry_run:
        commit(client, current, backup)
        return
    differences = changed_paths(current, backup)
    print(f"Dry run. Restoring {card_id} would change:")
    for name in differences or ["nothing"]:
        print(f"  {name}")
    if differences:
        path = f"/content/{card_id}"
        print(f"Planned calls:\n  GET {path}\n  POST /content\n  GET {path}")


# --- upload ---


def probe(title: str, path: Path) -> Track:
    command = ["ffprobe", "-v", "error", "-print_format", "json"]
    command += ["-show_format", "-show_streams", str(path)]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=True, timeout=60
        )
        info = json.loads(result.stdout)
        duration = float(info["format"]["duration"])
    except FileNotFoundError:
        raise YotoError("ffprobe was not found; install FFmpeg.") from None
    except (subprocess.SubprocessError, ValueError, KeyError, TypeError):
        raise YotoError(f"ffprobe could not read '{path.name}'.") from None
    # Ogg and Opus keep their tags on the stream, other formats on the container.
    tags = {}
    for source in [*info.get("streams", []), info["format"]]:
        tags.update({k.lower(): v for k, v in (source.get("tags") or {}).items()})
    return Track(path, title, path.stat().st_size, duration, tags.get("album", ""))


def load_tracks(folder: Path) -> list[Track]:
    files = numbered(visible_files(folder, AUDIO_TYPES), folder)
    return [probe(title, path) for title, path in files]


def default_title(folder: Path, tracks: list[Track]) -> str:
    albums = {track.album for track in tracks}
    if len(albums) == 1 and (album := albums.pop()):
        return album
    return re.sub(r"^Card \d+ - ", "", folder.name)


def limit_violations(tracks, title: str, on_card=(0, 0, 0)) -> list[str]:
    """`on_card` is (tracks, bytes, seconds) of what the playlist already holds."""
    count, size, seconds = on_card
    found = []
    if count + len(tracks) > MAX_TRACKS:
        found.append(f"{count + len(tracks)} tracks; the limit is {MAX_TRACKS}")
    for track in tracks:
        if track.size > MAX_TRACK_BYTES:
            found.append(f"'{track.path.name}' is over 100 MB")
        if track.duration > MAX_TRACK_SECONDS:
            found.append(f"'{track.path.name}' is over 60 minutes")
    if size + sum(track.size for track in tracks) > MAX_CARD_BYTES:
        found.append("the tracks total over 500 MB")
    if seconds + sum(track.duration for track in tracks) > MAX_CARD_SECONDS:
        found.append("the tracks total over 5 hours")
    if not 1 <= len(title) <= MAX_TITLE:
        found.append(f"the title must have 1 to {MAX_TITLE} characters")
    return found


def refuse_duplicate(client: Client, title: str):
    wanted = normalise(title)
    ids = [
        str(card.get("cardId"))
        for card in list_cards(client)
        if normalise(str(card.get("title") or "")) == wanted
    ]
    if ids:
        raise YotoError(
            f"A playlist titled '{title}' already exists ({', '.join(ids)}). "
            "Use --card-id to update it, or --new to create another."
        )


def refuse_dropped_tracks(card: dict, tracks: list[Track], replace: bool):
    available = Counter(normalise(track.title) for track in tracks)
    dropped = []
    for position, track in enumerate(playlist_tracks(card), 1):
        title = str(track.get("title") or "")
        key = next((k for k in title_keys(title, position) if available[k] > 0), None)
        if key is None:
            dropped.append(title)
        else:
            available[key] -= 1
    if dropped and not replace:
        listed = "\n".join(f"  {title}" for title in dropped)
        raise YotoError(
            f"These tracks of the playlist are not in the folder:\n{listed}\n"
            "Nothing was written. Use --replace to remove them."
        )


def find_target(client, args, folder: Path, title: str, tracks, cache) -> dict | None:
    """The playlist to update, or None to create one."""
    if args.new:
        return None
    card_id = args.card_id or cache.folders.get(str(folder))
    if not card_id:
        refuse_duplicate(client, title)
        return None
    try:
        card = get_card(client, card_id)
    except YotoError as error:
        if error.status != 404 or args.card_id:
            raise
        raise YotoError(
            f"The playlist {card_id} remembered for this folder was not found. "
            "Use --new to create another."
        ) from None
    refuse_signed_urls(card)
    refuse_dropped_tracks(card, tracks, args.replace)
    return card


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def send_audio(client: Client, path: Path) -> str:
    response = client.request(
        "GET", "/media/transcode/audio/uploadUrl", params={"filename": path.name}
    )
    what = f"Uploading '{path.name}'"
    upload_id = reply_field(response, what, "upload", "uploadId")
    # No URL means Yoto already has this file.
    if url := reply_field(response, what, "upload").get("uploadUrl"):
        put_file(url, path)
    return upload_id


def poll_once(client: Client, upload_id: str) -> dict:
    response = client.request(
        "GET",
        f"/media/upload/{quote(upload_id, safe='')}/transcoded",
        params={"loudnorm": "false"},
    )
    return reply_field(response, "Checking the transcode", "transcode") or {}


def wait_for_transcode(client, upload_id: str, name: str, resumed: bool):
    """The finished transcode, or None if the upload has to be done again."""
    deadline = time.monotonic() + POLL_TIMEOUT
    while time.monotonic() < deadline:
        try:
            transcode = poll_once(client, upload_id)
        except YotoError as error:
            if error.status != 404:
                raise
            if resumed:
                return None
            transcode = {}
        if transcode.get("transcodedSha256"):
            info = transcode.get("transcodedInfo") or {}
            if not {"duration", "fileSize", "format"} <= info.keys():
                raise YotoError(f"The transcode of '{name}' is incomplete.")
            return {
                "transcodedSha256": transcode["transcodedSha256"],
                "transcodedInfo": info,
            }
        time.sleep(POLL_INTERVAL)
    if resumed:
        return None
    raise YotoError(f"Yoto is still processing '{name}'. Run again to resume.")


def upload_audio(client: Client, tracks: list[Track], cache: Cache) -> list[dict]:
    """Uploads every file first, then waits for Yoto to transcode them."""
    shas = [file_sha256(track.path) for track in tracks]
    resumed = {sha for sha in shas if "uploadId" in cache.audio.get(sha, {})}
    for track, sha in zip(tracks, shas):
        if sha not in cache.audio:
            print(f"Uploading {track.path.name}")
            cache.audio[sha] = {"uploadId": send_audio(client, track.path)}
            cache.save()
    for track, sha in zip(tracks, shas):
        entry = cache.audio.get(sha, {})
        if "transcodedSha256" in entry:
            continue
        print(f"Waiting for {track.path.name}")
        result = None
        if upload_id := entry.get("uploadId"):
            name = track.path.name
            result = wait_for_transcode(client, upload_id, name, sha in resumed)
        if result is None:
            cache.audio.pop(sha, None)
            cache.save()
            raise YotoError(
                f"The earlier upload of '{track.path.name}' did not finish. "
                "Run again to upload it again."
            )
        cache.audio[sha] = result
        cache.save()
    return [cache.audio[sha] for sha in shas]


def pair_tracks(old: list[dict], titles: list[str], urls: list[str]) -> dict:
    """New index -> old index: by trackUrl, else by title, each used once."""
    names = [normalise(title) for title in titles]
    old_urls = [[track.get("trackUrl")] for track in old]
    old_names = [
        title_keys(str(track.get("title") or ""), position)
        for position, track in enumerate(old, 1)
    ]
    pairs = {}
    for values, wanted in ((urls, old_urls), (names, old_names)):
        for index, keys in enumerate(wanted):
            if index in pairs.values():
                continue
            for new, value in enumerate(values):
                if new not in pairs and value in keys:
                    pairs[new] = index
                    break
    return pairs


def kept_displays(card: dict | None, tracks, urls: list[str]) -> list[tuple]:
    """(chapter display, track display) per new track, to keep with --no-icons."""
    chapters = ((card or {}).get("content") or {}).get("chapters") or []
    old = [(c, t) for c in chapters for t in c.get("tracks") or []]
    pairs = pair_tracks([t for _, t in old], [t.title for t in tracks], urls)
    kept = [(NO_ICON, NO_ICON)] * len(urls)
    for new, index in pairs.items():
        chapter, track = old[index]
        kept[new] = (chapter.get("display"), track.get("display"))
    return kept


def build_chapters(tracks, uploads, media_ids, card: dict | None) -> list[dict]:
    """One chapter per track. `media_ids` is empty without icons."""
    urls = [f"yoto:#{upload['transcodedSha256']}" for upload in uploads]
    kept = kept_displays(card, tracks, urls)
    chapters = []
    for number, (track, upload) in enumerate(zip(tracks, uploads), 1):
        info = upload["transcodedInfo"]
        url = urls[number - 1]
        if media_ids:
            icon = {"icon16x16": f"yoto:#{media_ids[number - 1]}"}
            displays = (icon, icon)
        else:
            displays = kept[number - 1]
        chapter_display, track_display = copy.deepcopy(displays)
        entry = {
            "key": "01",
            "title": track.title,
            "overlayLabel": str(number),
            "type": "audio",
            "trackUrl": url,
            "duration": info["duration"],
            "fileSize": info["fileSize"],
            "format": info["format"],
            "display": track_display,
        }
        if info.get("channels") is not None:
            entry["channels"] = info["channels"]
        chapters.append(
            {
                "key": f"{number:02d}",
                "title": track.title,
                "overlayLabel": str(number),
                "display": chapter_display,
                "tracks": [entry],
            }
        )
    return chapters


def media_totals(chapters: list[dict]) -> dict:
    tracks = [track for chapter in chapters for track in chapter["tracks"]]
    return {key: sum(t[key] for t in tracks) for key in ("duration", "fileSize")}


def set_totals(body: dict, totals: dict) -> dict:
    """Records media totals on the body; returns its 'media' metadata."""
    metadata = dict(body.get("metadata") or {})
    media = {**(metadata.get("media") or {}), **totals}
    if "readableFileSize" in media:
        media["readableFileSize"] = round(media["fileSize"] / 10**6, 1)
    body["metadata"] = {**metadata, "media": media}
    return media


def update_body(card: dict, chapters: list[dict], title: str | None) -> dict:
    """The card with new chapters; every other field is kept."""
    body = copy.deepcopy(card)
    body["content"] = {**(body.get("content") or {}), "chapters": chapters}
    media = set_totals(body, media_totals(chapters))
    if "hasStreams" in media:
        media["hasStreams"] = False
    if title is not None:
        body["title"] = title
    return body


def create_card(client: Client, title: str, chapters: list[dict]) -> str:
    body = {
        "title": title,
        "content": {"chapters": chapters},
        "metadata": {"media": media_totals(chapters)},
    }
    hint = "Check `yoto-sync list` before running again."
    with writing(hint):
        response = post_content(client, body, hint)
        try:
            return reply_field(response, "Creating the playlist", "card", "cardId")
        except YotoError as error:
            raise YotoError(f"{error}\n{hint}", code=3) from None


def print_media_uploads(tracks, entries, icons, cache: Cache):
    print_icon_uploads(icons, cache)
    for track, entry in zip(tracks, entries):
        if not entry:
            print(f"  GET /media/transcode/audio/uploadUrl, PUT {track.path.name}")
        if "transcodedSha256" not in entry:
            print(f"  GET /media/upload/<id>/transcoded ({track.path.name})")


def audio_status(entry: dict) -> str:
    if "transcodedSha256" in entry:
        return "cached"
    return "resume" if "uploadId" in entry else "upload"


def plan_upload(tracks, icons, cache: Cache, card: dict | None, args):
    entries = [cache.audio.get(file_sha256(track.path), {}) for track in tracks]
    for position, (track, entry) in enumerate(zip(tracks, entries), 1):
        status = audio_status(entry)
        icon = ""
        if icons:
            chosen = icons[position - 1]
            icon = f"  icon {icon_status(chosen, cache)}"
        print(f"{position:3}  {track.title}  [audio {status}{icon}]")
    print("Dry run. Planned calls:")
    print_media_uploads(tracks, entries, icons, cache)
    if card:
        plan_update(tracks, entries, icons, cache, card, args.title)
    else:
        # Offline we can't tell whether the playlist already exists.
        print(f"  POST /content ({'create' if logged_in() else 'create or update'})")


def plan_update(tracks, uploads, icons, cache: Cache, card: dict, title: str | None):
    ready = all("transcodedSha256" in upload for upload in uploads)
    if ready and all(icon.sha in cache.icons for icon in icons):
        media_ids = [cache.icons[icon.sha] for icon in icons]
        chapters = build_chapters(tracks, uploads, media_ids, card)
        if not changed_paths(card, update_body(card, chapters, title)):
            print("  no POST: nothing would change")
            return
    path = f"/content/{card['cardId']}"
    print(f"  GET {path}\n  POST /content (update)\n  GET {path}")


def cmd_upload(args):
    folder = staged_folder(args.folder)
    tracks = load_tracks(folder)
    icons = [] if args.no_icons else load_icons(folder, args.icons_dir)
    title = default_title(folder, tracks) if args.title is None else args.title
    if violations := limit_violations(tracks, title):
        raise YotoError("Over Yoto's limits:\n  " + "\n  ".join(violations))
    cache = Cache()
    online = not args.dry_run or logged_in()
    client = Client() if online else None
    card = find_target(client, args, folder, title, tracks, cache) if online else None
    if card:
        print(f"Updating playlist {card['cardId']}: {card.get('title')}")
    elif online:
        print(f"Creating a new playlist: {title}")
    else:
        print(f"Playlist title: {title}")
        print(
            "Not logged in: online checks skipped (target playlist, duplicate "
            "titles, existing tracks)."
        )
    if args.dry_run:
        plan_upload(tracks, icons, cache, card, args)
        return
    media_ids = upload_icons(client, icons, cache)
    uploads = upload_audio(client, tracks, cache)
    chapters = build_chapters(tracks, uploads, media_ids, card)
    if card:
        commit(client, card, update_body(card, chapters, args.title))
        card_id = card["cardId"]
    else:
        card_id = create_card(client, title, chapters)
        print(f"Created playlist {card_id}: {title}")
    cache.folders[str(folder)] = card_id
    cache.save()


# --- add ---


def file_title(path: Path) -> str:
    """The file's name, without the 'NN ' of a staged file."""
    match = re.fullmatch(r"(\d+) (.+)", path.stem)
    return match[2] if match else path.stem


def song_icon(path: Path, title: str, name: str | None) -> Icon | None:
    """The given icon, else the one of the same name beside the staged folder."""
    if name:
        icon = Path(name).expanduser()
        if not icon.is_file():
            raise YotoError(f"No icon at '{name}'.")
    else:
        directory = default_icons_dir(path.parent)
        files = visible_files(directory, {".png"}) if directory.is_dir() else []
        icon = next((f for f in files if stems([f]) == stems([path])), None)
    return read_icon(title, icon) if icon else None


def card_chapters(card: dict) -> list[dict]:
    return (card.get("content") or {}).get("chapters") or []


def refuse_same_title(card: dict, title: str):
    wanted = normalise(title)
    for track in playlist_tracks(card):
        existing = str(track.get("title") or "")
        unnumbered = re.sub(r"^\s*\d+\s+", "", existing)
        if wanted in (normalise(existing), normalise(unnumbered)):
            raise YotoError(
                f"'{existing}' is already on the playlist. Nothing was written."
            )


def recorded_total(card: dict, key: str):
    """The card's total 'fileSize' or 'duration', as far as it records it."""
    media = (card.get("metadata") or {}).get("media") or {}
    tracks = sum(track.get(key) or 0 for track in playlist_tracks(card))
    return max(tracks, media.get(key) or 0)


def added_chapter(card: dict, track: Track, upload: dict, media_ids) -> dict:
    """The chapter `upload` makes for a new track, with a key and label unused here."""
    (chapter,) = build_chapters([track], [upload], media_ids, None)
    chapters = card_chapters(card)
    used = {
        str(node.get(field))
        for node in [*chapters, *playlist_tracks(card)]
        for field in ("key", "overlayLabel")
    }
    number = next(
        n for n in itertools.count(len(chapters) + 1) if not {str(n), f"{n:02d}"} & used
    )
    for node in (chapter, *chapter["tracks"]):
        node["key"] = f"{number:02d}"
        node["overlayLabel"] = str(number)
    return chapter


def with_chapter(card: dict, chapter: dict, position: int) -> dict:
    """A copy of the card with the chapter inserted and counted in the totals."""
    body = copy.deepcopy(card)
    chapters = list(card_chapters(body))
    chapters.insert(position - 1, chapter)
    body["content"] = {**(body.get("content") or {}), "chapters": chapters}
    added = media_totals([chapter])
    set_totals(body, {k: recorded_total(card, k) + v for k, v in added.items()})
    return body


def plan_add(track: Track, icons: list[Icon], cache: Cache, card: dict):
    entry = cache.audio.get(file_sha256(track.path), {})
    icon = f"  icon {icon_status(icons[0], cache)}" if icons else ""
    print(f"Audio and icon: [audio {audio_status(entry)}{icon}]")
    print("Dry run. Planned calls:")
    print_media_uploads([track], [entry], icons, cache)
    path = f"/content/{card['cardId']}"
    print(f"  GET {path}\n  POST /content (update)\n  GET {path}")


def cmd_add(args):
    given = Path(args.file).expanduser()
    path = given.parent.resolve() / given.name
    if not path.is_file() or path.suffix.lower() not in AUDIO_TYPES:
        raise YotoError(f"'{args.file}' is not an audio file.")
    title = file_title(path) if args.title is None else args.title
    icon = song_icon(path, title, args.icon)
    icons = [icon] if icon else []
    track = probe(title, path)
    client, cache = Client(), Cache()
    card = get_card(client, args.card_id)
    refuse_signed_urls(card)
    refuse_same_title(card, title)
    chapters = card_chapters(card)
    end = len(chapters) + 1
    position = end if args.position is None else args.position
    if not 1 <= position <= end:
        raise YotoError(f"--position must be from 1 to {end}.", code=2)
    on_card = (
        len(playlist_tracks(card)),
        recorded_total(card, "fileSize"),
        recorded_total(card, "duration"),
    )
    if violations := limit_violations([track], title, on_card):
        raise YotoError("Over Yoto's limits:\n  " + "\n  ".join(violations))
    print(f"Adding to playlist {card['cardId']}: {card.get('title')}")
    print(f"Position {position} of {end}: {title}")
    if icon:
        print(f"Icon: {icon.path}")
    else:
        print("No icon found; the song is added without one.")
    if args.dry_run:
        plan_add(track, icons, cache, card)
        return
    media_ids = upload_icons(client, icons, cache)
    (upload,) = upload_audio(client, [track], cache)
    chapter = added_chapter(card, track, upload, media_ids)
    body = with_chapter(card, chapter, position)
    commit(client, card, body)
    if changed_paths(body, renumbered(body)):
        card_id = shlex.quote(card["cardId"])
        print(
            "The labels are no longer 1..N in order; run "
            f"yoto-sync renumber --card-id {card_id} to renumber."
        )


# --- renumber ---


def renumbered(card: dict) -> dict:
    """A copy of the card with labels 1..N in chapter order, and nothing else.

    A chapter of several tracks keeps its track labels.
    """
    updated = copy.deepcopy(card)
    for number, chapter in enumerate(card_chapters(updated), 1):
        chapter["overlayLabel"] = str(number)
        tracks = chapter.get("tracks") or []
        if len(tracks) == 1 and "overlayLabel" in tracks[0]:
            tracks[0]["overlayLabel"] = str(number)
    return updated


def print_relabels(card: dict, updated: dict):
    pairs = zip(card_chapters(card), card_chapters(updated))
    for number, (old, new) in enumerate(pairs, 1):
        if old == new:
            continue
        label = old.get("overlayLabel")
        if label == new["overlayLabel"]:  # only the track's label differs
            label = old["tracks"][0]["overlayLabel"]
        label = "none" if label is None else label
        print(f"{number:3}  {old.get('title')}  {label} -> {number}")


def cmd_renumber(args):
    client = Client()
    card = get_card(client, args.card_id)
    refuse_signed_urls(card)
    updated = renumbered(card)
    if not changed_paths(card, updated):
        print("The labels already run 1..N; nothing would change.")
        return
    print_relabels(card, updated)
    if args.dry_run:
        path = f"/content/{card['cardId']}"
        print("Dry run. Planned calls:")
        print(f"  GET {path}\n  POST /content (update)\n  GET {path}")
        return
    commit(client, card, updated)


# --- command line ---


def add_login_parser(commands):
    login = commands.add_parser("login", help="Log in to your Yoto account.")
    login.add_argument("--client-id", help="Your Yoto client ID; it is saved.")
    login.add_argument(
        "--port",
        type=int,
        default=8787,
        help="Callback port, as registered for the client (default: 8787).",
    )
    login.add_argument(
        "--no-browser", action="store_true", help="Only print the login address."
    )
    login.set_defaults(run=cmd_login)


def add_icons_parser(commands):
    icons = commands.add_parser("icons", help="Set the track icons of a playlist.")
    icons.add_argument("folder", help="Staged folder; icons are in '<folder> Icons'.")
    icons.add_argument("--card-id", required=True, help="Playlist ID (see list).")
    icons.add_argument("--icons-dir", help="Folder of 'NN Name.png' icons.")
    icons.add_argument(
        "--allow-mismatch",
        action="store_true",
        help="If there is no title match, match by position.",
    )
    icons.add_argument(
        "--strip-numbers",
        action="store_true",
        help="Also title tracks by song name, without the leading number.",
    )
    icons.add_argument("--dry-run", action="store_true", help="Change nothing.")
    icons.set_defaults(run=cmd_icons)


def add_upload_parser(commands):
    upload = commands.add_parser("upload", help="Upload a staged folder.")
    upload.add_argument("folder", help="Folder of 'NN Name.mp3' (or m4a...) files.")
    target = upload.add_mutually_exclusive_group()
    target.add_argument("--card-id", help="Update this playlist.")
    target.add_argument("--new", action="store_true", help="Create a new playlist.")
    upload.add_argument("--title", help="Playlist title.")
    upload.add_argument("--icons-dir", help="Folder of 'NN Name.png' icons.")
    upload.add_argument("--no-icons", action="store_true", help="Don't set icons.")
    upload.add_argument(
        "--replace",
        action="store_true",
        help="Remove playlist tracks that are not in the folder.",
    )
    upload.add_argument("--dry-run", action="store_true", help="Change nothing.")
    upload.set_defaults(run=cmd_upload)


def add_add_parser(commands):
    add = commands.add_parser("add", help="Add one song to a playlist.")
    add.add_argument("file", help="An audio file.")
    add.add_argument("--card-id", required=True, help="Playlist ID (see list).")
    add.add_argument("--icon", help="16x16 PNG (default: from '<folder> Icons').")
    add.add_argument("--title", help="Track title (default: the file name).")
    add.add_argument("--position", type=int, help="From 1 (default: the end).")
    add.add_argument("--dry-run", action="store_true", help="Change nothing.")
    add.set_defaults(run=cmd_add)


def add_renumber_parser(commands):
    renumber = commands.add_parser("renumber", help="Number a playlist's labels 1..N.")
    renumber.add_argument("--card-id", required=True, help="Playlist ID (see list).")
    renumber.add_argument("--dry-run", action="store_true", help="Change nothing.")
    renumber.set_defaults(run=cmd_renumber)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="yoto-sync",
        description="Set icons on, and upload, Yoto Make Your Own playlists.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    add_login_parser(commands)
    listing = commands.add_parser("list", help="List your playlists.")
    listing.set_defaults(run=cmd_list)
    add_icons_parser(commands)
    add_upload_parser(commands)
    add_add_parser(commands)
    add_renumber_parser(commands)
    restore = commands.add_parser("restore", help="Put back a playlist backup.")
    restore.add_argument("backup", help="A JSON file from the backups folder.")
    restore.add_argument("--dry-run", action="store_true", help="Change nothing.")
    restore.set_defaults(run=cmd_restore)
    return parser


def main(argv: list[str] | None = None):
    args = build_parser().parse_args(argv)
    try:
        args.run(args)
    except YotoError as error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(error.code) from None
    except OSError as error:
        print(f"Error: {mask(str(error))}", file=sys.stderr)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        print("Interrupted; the playlist was not written.", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
