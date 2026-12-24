"""
Tests of yoto_sync against a fake Yoto that records every HTTP request.

Nothing here reaches the network: requests is patched, as are ffprobe and the clock.
"""

import base64
import copy
import hashlib
import json
import stat
import struct
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

import yoto_sync

SECRETS = ("access-1", "access-2", "refresh-1", "refresh-2", "SECRETSIG", "AUTHCODE")
SIGNED = "https://storage.example/put/{}?X-Amz-Signature=SECRETSIG"


def reply(status=200, body=None, headers=None):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps({} if body is None else body).encode()
    response.headers.update(headers or {})
    return response


class FakeYoto:
    def __init__(self):
        self.calls = []
        self.cards = {}
        self.queued = {}  # (method, path) -> replies or raisables, used first
        self.tamper = None  # changes a card as it is stored
        self.before_post = None
        self.durations = {}  # file name -> seconds, for the fake ffprobe
        self.albums = {}  # file name -> album tag

    def request(self, session, method, url, **kwargs):
        data = kwargs.get("data")
        if hasattr(data, "read"):
            data = data.read()
        parts = urlsplit(url)
        call = SimpleNamespace(
            method=method.upper(),
            url=url,
            host=parts.netloc,
            path=parts.path,
            headers=dict(kwargs.get("headers") or {}),
            params=kwargs.get("params"),
            data=data,
            json=copy.deepcopy(kwargs.get("json")),
        )
        self.calls.append(call)
        if queued := self.queued.get((call.method, call.path)):
            result = queued.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        return self.route(call)

    def route(self, call):
        key = (call.method, call.path)
        if key == ("POST", "/oauth/token"):
            tokens = {"access_token": "access-2", "refresh_token": "refresh-2"}
            return reply(body={**tokens, "expires_in": 3600})
        if key == ("GET", "/content/mine"):
            cards = [
                {k: v for k, v in card.items() if k != "content"}
                for card in self.cards.values()
            ]
            return reply(body={"cards": cards})
        if key == ("POST", "/content"):
            return self.store(call.json)
        if call.path.startswith("/content/"):
            card = self.cards.get(call.path.rsplit("/", 1)[1])
            return reply(body={"card": card}) if card else reply(404)
        if call.path == yoto_sync.ICON_UPLOAD:
            media_id = "icon-" + hashlib.sha256(call.data).hexdigest()[:8]
            return reply(body={"displayIcon": {"mediaId": media_id}})
        if call.path == "/media/transcode/audio/uploadUrl":
            name = call.params["filename"]
            upload = {"uploadId": name, "uploadUrl": SIGNED.format("x")}
            return reply(body={"upload": upload})
        if call.host == "storage.example":
            return reply()
        if call.path.endswith("/transcoded"):
            name = call.path.split("/")[3]
            info = {"duration": 60, "fileSize": 1000, "format": "aac"}
            done = {"transcodedSha256": f"sha-{name}", "transcodedInfo": info}
            return reply(body={"transcode": done})
        raise AssertionError(f"unexpected request: {key}")

    def store(self, body):
        if self.before_post:
            self.before_post()
        card = copy.deepcopy(body)
        card.setdefault("cardId", "new01")
        card["updatedAt"] = "2026-12-23T12:00:00Z"
        if self.tamper:
            self.tamper(card)
        self.cards[card["cardId"]] = card
        return reply(body={"card": card})

    def ffprobe(self, command, **kwargs):
        name = Path(command[-1]).name
        tags = {"album": self.albums[name]} if name in self.albums else {}
        info = {"format": {"duration": self.durations.get(name, 60), "tags": tags}}
        return subprocess.CompletedProcess(command, 0, json.dumps(info), "")

    def sent(self, method, path=None):
        return [
            c
            for c in self.calls
            if c.method == method and (path is None or c.path == path)
        ]

    def methods(self):
        return {call.method for call in self.calls}


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def blocked(*args, **kwargs):
    raise AssertionError("unmocked network or browser use")


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(requests.Session, "request", blocked)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", blocked)
    monkeypatch.setattr(yoto_sync.webbrowser, "open", blocked)
    monkeypatch.setenv("YOTO_SYNC_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("YOTO_CLIENT_ID", raising=False)


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(yoto_sync, "time", clock)
    return clock


@pytest.fixture
def yoto(monkeypatch, clock):
    fake = FakeYoto()
    monkeypatch.setattr(
        requests.Session, "request", lambda s, *a, **k: fake.request(s, *a, **k)
    )
    monkeypatch.setattr(
        yoto_sync,
        "subprocess",
        SimpleNamespace(run=fake.ffprobe, SubprocessError=subprocess.SubprocessError),
    )
    return fake


@pytest.fixture
def run(capsys):
    def invoke(*argv):
        try:
            yoto_sync.main([str(arg) for arg in argv])
            code = 0
        except SystemExit as e:
            code = e.code
        captured = capsys.readouterr()
        output = captured.out + captured.err
        for secret in SECRETS:
            assert secret not in output
        return code, output

    return invoke


@pytest.fixture
def login(clock):
    def write(expires_in=3600):
        yoto_sync.write_json(
            yoto_sync.config_dir() / "yoto.json",
            {
                "client_id": "client",
                "access_token": "access-1",
                "refresh_token": "refresh-1",
                "expires_at": clock.now + expires_in,
            },
        )

    write()
    return write


def png(marker: str, size=16, colour=6) -> bytes:
    header = struct.pack(">IIBBBBB", size, size, 8, colour, 0, 0, 0)
    prefix = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
    return prefix + header + bytes(4) + marker.encode()


def icon_id(marker: str, **kwargs) -> str:
    return "yoto:#icon-" + hashlib.sha256(png(marker, **kwargs)).hexdigest()[:8]


@pytest.fixture
def stage(tmp_path):
    def make(*titles, name="Card 1 - Fun Mix"):
        folder = tmp_path / name
        icons = tmp_path / f"{name} Icons"
        folder.mkdir()
        icons.mkdir()
        for number, title in enumerate(titles, 1):
            audio = folder / f"{number:02d} {title}.mp3"
            audio.write_bytes(f"audio {title}".encode())
            (icons / f"{number:02d} {title}.png").write_bytes(png(title))
        (folder / "._01 junk.mp3").write_bytes(b"")
        (icons / "._01 junk.png").write_bytes(b"")
        return folder

    return make


def fixture_card() -> dict:
    """A card with fields this tool knows nothing about, which must survive."""
    audio = {"type": "audio", "format": "aac", "duration": 10, "fileSize": 100}
    return {
        "cardId": "abc12",
        "title": "Fun Mix",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
        "userId": "auth0|me",
        "creatorEmail": "me@example.com",
        "slug": "slug",
        "shareLimit": 0,
        "metadata": {
            "category": "music",
            "cover": {"imageL": "https://cdn.example/cover.png"},
            "media": {"duration": 30, "fileSize": 300, "readableFileSize": 0.0},
            "mystery": [1, {"a": None}],
        },
        "content": {
            "activity": "yoto_Player",
            "version": "1",
            "config": {"resumeTimeout": 2592000},
            "chapters": [
                {
                    "key": "a",
                    "title": "Side A",
                    "display": None,
                    "ambient": None,
                    "unknown": {"x": 1},
                    "tracks": [
                        {
                            **audio,
                            "key": "01",
                            "title": "One",
                            "trackUrl": "yoto:#t1",
                            "display": None,
                            "uid": "",
                        },
                        {
                            **audio,
                            "key": "02",
                            "title": "02 Two",
                            "trackUrl": "yoto:#t2",
                            "display": {"icon16x16": "yoto:#old", "other": "keep"},
                        },
                    ],
                },
                {
                    "key": "b",
                    "title": "Radio",
                    "tracks": [
                        {
                            "key": "01",
                            "title": "Three",
                            "type": "stream",
                            "trackUrl": "https://radio.example/live",
                            "events": {"onEnd": {"cmd": "stop"}},
                        }
                    ],
                },
            ],
        },
    }


def expected_with_icons(card: dict) -> dict:
    expected = copy.deepcopy(card)
    first, second = expected["content"]["chapters"]
    first["display"] = {"icon16x16": icon_id("One")}
    first["tracks"][0]["display"] = {"icon16x16": icon_id("One")}
    first["tracks"][1]["display"] = {"icon16x16": icon_id("Two"), "other": "keep"}
    second["display"] = {"icon16x16": icon_id("Three")}
    second["tracks"][0]["display"] = {"icon16x16": icon_id("Three")}
    return expected


@pytest.fixture
def card(yoto):
    yoto.cards["abc12"] = fixture_card()
    return yoto.cards["abc12"]


def config_file(name="yoto.json") -> Path:
    return yoto_sync.config_dir() / name


def backups() -> list[Path]:
    return sorted((yoto_sync.config_dir() / "yoto-backups").glob("*.json"))


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# --- login and tokens ---


def test_authorize_url_uses_pkce():
    verifier, challenge = yoto_sync.pkce_pair()
    digest = hashlib.sha256(verifier.encode()).digest()
    assert challenge == base64.urlsafe_b64encode(digest).decode().rstrip("=")
    assert 43 <= len(verifier) <= 128
    url = urlsplit(yoto_sync.authorize_url("cid", "http://cb", "st", challenge))
    assert url.netloc == "login.yotoplay.com" and url.path == "/authorize"
    assert {k: v[0] for k, v in parse_qs(url.query).items()} == {
        "audience": "https://api.yotoplay.com",
        "scope": yoto_sync.SCOPE,
        "response_type": "code",
        "client_id": "cid",
        "redirect_uri": "http://cb",
        "state": "st",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }


def visit(url: str) -> int:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def callback(*queries: str):
    statuses = []
    with yoto_sync.callback_server(0, "good") as server:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        visitor = threading.Thread(
            target=lambda: statuses.extend(visit(base + q) for q in queries)
        )
        visitor.start()
        try:
            return yoto_sync.wait_for_code(server), statuses
        finally:
            visitor.join()


def test_callback_ignores_other_paths(capsys):
    result = callback("/favicon.ico", "/callback?code=AUTHCODE&state=good")
    assert result == ("AUTHCODE", [404, 200])
    assert "AUTHCODE" not in "".join(capsys.readouterr())


@pytest.mark.parametrize(
    "query, message",
    [
        ("/callback?code=AUTHCODE&state=bad", "state did not match"),
        ("/callback?code=AUTHCODE", "state did not match"),
        ("/callback?error=access_denied&state=good", "access_denied"),
        ("/callback?state=good", "no code"),
    ],
)
def test_callback_rejections(query, message):
    with pytest.raises(yoto_sync.YotoError, match=message):
        callback(query)


def test_callback_server_listens_on_loopback_only():
    with yoto_sync.callback_server(0, "s") as server:
        assert server.server_address[0] == "127.0.0.1"


def test_callback_times_out():
    with yoto_sync.callback_server(0, "s") as server:
        with pytest.raises(yoto_sync.YotoError, match="Timed out"):
            yoto_sync.wait_for_code(server, timeout=0)


def test_login_exchanges_the_code(yoto, run, monkeypatch):
    opened, visitors = [], []

    def browser(url):
        opened.append({k: v[0] for k, v in parse_qs(urlsplit(url).query).items()})
        target = f"{opened[0]['redirect_uri']}?code=AUTHCODE&state={opened[0]['state']}"
        visitors.append(threading.Thread(target=visit, args=(target,)))
        visitors[0].start()

    monkeypatch.setattr(yoto_sync.webbrowser, "open", browser)
    code, output = run("login", "--client-id", "client", "--port", "0")
    visitors[0].join()

    assert code == 0 and "Logged in." in output
    (call,) = yoto.calls
    assert (call.method, call.url) == (
        "POST",
        "https://login.yotoplay.com/oauth/token",
    )
    verifier = call.data.pop("code_verifier")
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    assert opened[0]["code_challenge"] == challenge
    assert call.data == {
        "grant_type": "authorization_code",
        "client_id": "client",
        "code": "AUTHCODE",
        "redirect_uri": opened[0]["redirect_uri"],
    }
    saved = json.loads(config_file().read_text())
    assert saved["client_id"] == "client" and saved["refresh_token"] == "refresh-2"
    assert saved["expires_at"] == 4600
    assert mode(config_file()) == 0o600
    assert mode(yoto_sync.config_dir()) == 0o700


def test_missing_client_id_is_a_usage_error(run):
    for command in (["login"], ["list"]):
        code, output = run(*command)
        assert code == 2 and "dashboard.yoto.dev" in output


def test_expired_token_is_refreshed_and_persisted_first(
    yoto, run, login, card, monkeypatch
):
    login(expires_in=30)
    stored = []

    def listing(session, method, url, **kwargs):
        if url.endswith("/content/mine"):
            stored.append(json.loads(config_file().read_text())["refresh_token"])
        return yoto.request(session, method, url, **kwargs)

    monkeypatch.setattr(requests.Session, "request", listing)
    code, output = run("list")

    assert code == 0 and "abc12  2026-01-01  Fun Mix" in output
    assert stored == ["refresh-2"]
    token, listed = yoto.calls
    assert token.data == {
        "grant_type": "refresh_token",
        "client_id": "client",
        "refresh_token": "refresh-1",
    }
    assert listed.headers["Authorization"] == "Bearer access-2"
    assert mode(config_file()) == 0o600


def test_refresh_without_a_new_token_keeps_the_old_one(yoto, run, login, card):
    login(expires_in=0)
    yoto.queued["POST", "/oauth/token"] = [
        reply(body={"access_token": "access-2", "expires_in": 60})
    ]
    assert run("list")[0] == 0
    assert json.loads(config_file().read_text())["refresh_token"] == "refresh-1"


def test_failed_refresh_asks_for_a_new_login(yoto, run, login):
    login(expires_in=0)
    yoto.queued["POST", "/oauth/token"] = [reply(403, {"error": "invalid_grant"})]
    code, output = run("list")
    assert code == 1 and "invalid_grant" in output and "yoto-sync login" in output


def test_one_refresh_on_401(yoto, run, login, card):
    yoto.queued["GET", "/content/mine"] = [reply(401)]
    assert run("list")[0] == 0
    assert [c.path for c in yoto.calls] == [
        "/content/mine",
        "/oauth/token",
        "/content/mine",
    ]
    yoto.calls.clear()
    yoto.queued["GET", "/content/mine"] = [reply(401), reply(401)]
    code, output = run("list")
    assert code == 1 and "HTTP 401" in output
    assert len(yoto.sent("GET")) == 2


def test_gets_are_retried(yoto, clock, run, login, card):
    yoto.queued["GET", "/content/mine"] = [
        reply(429, headers={"Retry-After": "7"}),
        requests.ConnectionError("down"),
    ]
    assert run("list")[0] == 0
    assert clock.sleeps == [7, 2]

    yoto.calls.clear()
    yoto.queued["GET", "/content/mine"] = [reply(503)] * 5
    assert run("list")[0] == 1
    assert len(yoto.calls) == 4


# --- icons ---


def test_icons_change_only_the_icon_fields(yoto, run, login, card, stage):
    folder = stage("One", "Two", "Three")
    original = copy.deepcopy(card)
    seen = []
    yoto.before_post = lambda: seen.extend(
        json.loads(path.read_text()) for path in backups()
    )

    code, output = run("icons", folder, "--card-id", "abc12")

    assert code == 0, output
    assert "order differs" not in output
    (post,) = yoto.sent("POST", "/content")
    assert post.json == expected_with_icons(original)
    assert post.params is None
    assert seen == [original]  # the backup existed before the write
    assert mode(backups()[0]) == 0o600
    paths = [(c.method, c.path) for c in yoto.calls]
    assert paths[0] == ("GET", "/content/abc12")
    assert paths[-3:] == [
        ("GET", "/content/abc12"),
        ("POST", "/content"),
        ("GET", "/content/abc12"),
    ]
    assert all(c.params is None for c in yoto.sent("GET"))


def test_icon_upload_request(yoto, run, login, card, stage):
    folder = stage("One", "Two", "Three")
    rgb = folder.parent / f"{folder.name} Icons" / "02 Two.png"
    rgb.write_bytes(png("Two", colour=2))

    assert run("icons", folder, "--card-id", "abc12")[0] == 0

    one, two, _ = yoto.sent("POST", yoto_sync.ICON_UPLOAD)
    assert one.url == "https://api.yotoplay.com/media/displayIcons/user/me/upload"
    assert one.data == png("One")
    assert one.headers["Content-Type"] == "image/png"
    assert one.headers["Authorization"] == "Bearer access-1"
    assert one.params == {"autoConvert": "false", "filename": "01 One.png"}
    assert two.params == {"autoConvert": "true", "filename": "02 Two.png"}


def test_second_run_uploads_and_posts_nothing(yoto, run, login, card, stage):
    folder = stage("One", "Two", "Three")
    assert run("icons", folder, "--card-id", "abc12")[0] == 0
    yoto.calls.clear()

    code, output = run("icons", folder, "--card-id", "abc12")

    assert code == 0 and "Nothing would change" in output
    assert yoto.methods() == {"GET"}
    assert len(backups()) == 1


@pytest.mark.parametrize(
    "titles, message",
    [
        (("One", "Two"), "track count"),
        (("One", "Deux", "Three"), "track 2: playlist '02 Two'"),
    ],
)
def test_mismatch_writes_nothing(yoto, run, login, card, stage, titles, message):
    code, output = run("icons", stage(*titles), "--card-id", "abc12")
    assert code == 1 and message in output
    assert yoto.methods() == {"GET"}
    assert not backups()


def test_allow_mismatch_goes_by_position(yoto, run, login, card, stage):
    folder = stage("Uno", "Dos")
    code, output = run("icons", folder, "--card-id", "abc12", "--allow-mismatch")

    assert code == 0 and "Mismatch" in output
    (post,) = yoto.sent("POST", "/content")
    first, second = post.json["content"]["chapters"]
    assert first["display"] == {"icon16x16": icon_id("Uno")}
    assert first["tracks"][1]["display"]["icon16x16"] == icon_id("Dos")
    assert second == fixture_card()["content"]["chapters"][1]


def with_track_icons(card: dict, *markers: str) -> dict:
    """A hand_made_card with the icon of `markers` on each track and its chapter."""
    expected = copy.deepcopy(card)
    for chapter, marker in zip(expected["content"]["chapters"], markers):
        chapter["display"] = {"icon16x16": icon_id(marker)}
        chapter["tracks"][0]["display"] = {"icon16x16": icon_id(marker)}
    return expected


@pytest.mark.parametrize(
    "titles",
    [
        ("03 Marvel's Friends", "01 The Fox (Say?)", "02 Don't Worry, Be Happy"),
        ("Marvel's Friends", "The Fox (Say?)", "Don't Worry, Be Happy"),
        ("17 marvels friends", "The Fox -Say-", "1 Don't Worry Be Happy"),
    ],
)
def test_scrambled_order_is_matched_by_title(yoto, run, login, stage, titles):
    folder = stage("The Fox (Say-)", "Don't Worry, Be Happy", "Marvel's Friends")
    yoto.cards["abc12"] = hand_made_card(*titles)

    code, output = run("icons", folder, "--card-id", "abc12")

    assert code == 0, output
    assert "order differs" in output and "Mismatch" not in output
    (post,) = yoto.sent("POST", "/content")
    assert post.json == with_track_icons(
        hand_made_card(*titles),
        "Marvel's Friends",
        "The Fox (Say-)",
        "Don't Worry, Be Happy",
    )


def test_an_exact_title_settles_a_leading_number(yoto, run, login, stage):
    yoto.cards["abc12"] = hand_made_card("Rings", "7 Rings")

    code, output = run("icons", stage("7 Rings", "Rings"), "--card-id", "abc12")

    assert code == 0, output
    (post,) = yoto.sent("POST", "/content")
    assert post.json == with_track_icons(
        hand_made_card("Rings", "7 Rings"), "Rings", "7 Rings"
    )


def test_scrambled_dry_run_only_reads(yoto, run, login, stage):
    yoto.cards["abc12"] = hand_made_card("02 Two", "01 One")

    code, output = run("icons", stage("One", "Two"), "--card-id", "abc12", "--dry-run")

    assert code == 0, output
    assert "order differs" in output and "POST /content" in output
    assert "  1  02 Two  <-  02 Two.png" in output
    assert "  2  01 One  <-  01 One.png" in output
    assert yoto.methods() == {"GET"}
    assert not config_file("yoto-cache.json").exists() and not backups()


@pytest.mark.parametrize(
    "existing, staged",
    [
        (("Two", "Other"), ("One", "Two")),  # a track without an icon
        (("Two", "Two"), ("One", "Two")),  # two tracks for one icon
        (("Other", "Same", "Same"), ("Same", "Same", "Other")),  # duplicates
        (("02 Same", "01 Same"), ("Same", "Same")),
        (("Two", "One", "Three"), ("One", "Two")),  # more tracks than icons
    ],
)
def test_no_full_title_pairing_writes_nothing(
    yoto, run, login, stage, existing, staged
):
    yoto.cards["abc12"] = hand_made_card(*existing)

    code, output = run("icons", stage(*staged), "--card-id", "abc12")

    assert code == 1, output
    assert "Mismatch" in output and "no title match" in output
    assert "order differs" not in output
    assert yoto.methods() == {"GET"}
    assert not backups()


def test_duplicate_titles_in_folder_order_go_by_position(yoto, run, login, stage):
    folder = stage("Same", "Same", "Other")
    (folder.parent / f"{folder.name} Icons" / "02 Same.png").write_bytes(png("2nd"))
    yoto.cards["abc12"] = hand_made_card("Same", "Same", "Other")

    code, output = run("icons", folder, "--card-id", "abc12")

    assert code == 0, output
    (post,) = yoto.sent("POST", "/content")
    assert post.json == with_track_icons(
        hand_made_card("Same", "Same", "Other"), "Same", "2nd", "Other"
    )


def test_allow_mismatch_ignores_a_partial_title_match(yoto, run, login, stage):
    yoto.cards["abc12"] = hand_made_card("Two", "Other")

    code, output = run(
        "icons", stage("One", "Two"), "--card-id", "abc12", "--allow-mismatch"
    )

    assert code == 0 and "Mismatch" in output
    (post,) = yoto.sent("POST", "/content")
    assert post.json == with_track_icons(hand_made_card("Two", "Other"), "One", "Two")


NUMBERED = ("03 Marvel's Friends", "01 The Fox (Say?)", "02 Don't Worry, Be Happy")
SONGS = ("Marvel's Friends", "The Fox (Say-)", "Don't Worry, Be Happy")
STAGED = ("The Fox (Say-)", "Don't Worry, Be Happy", "Marvel's Friends")


def test_titles_are_kept_without_strip_numbers(yoto, run, login, stage):
    yoto.cards["abc12"] = hand_made_card(*NUMBERED)

    code, output = run("icons", stage(*STAGED), "--card-id", "abc12")

    assert code == 0 and "->" not in output
    changed = yoto_sync.diff_paths(hand_made_card(*NUMBERED), yoto.cards["abc12"])
    assert not [path for path in changed if path.endswith(".title")]


def test_strip_numbers_changes_only_icons_and_titles(yoto, run, login, stage):
    folder = stage(*STAGED)
    yoto.cards["abc12"] = hand_made_card(*NUMBERED)

    code, output = run("icons", folder, "--card-id", "abc12", "--strip-numbers")

    assert code == 0, output
    assert f"  1  {NUMBERED[0]}  ->  {SONGS[0]}  <-  03 {SONGS[0]}.png" in output
    (post,) = yoto.sent("POST", "/content")
    assert post.json == with_track_icons(hand_made_card(*SONGS), *SONGS)
    fields = ["display.icon16x16", "title"]
    fields += [f"tracks[0].{field}" for field in fields]
    assert set(yoto_sync.diff_paths(hand_made_card(*NUMBERED), post.json)) == {
        f"content.chapters[{i}].{field}" for i in range(3) for field in fields
    }

    yoto.calls.clear()
    code, output = run("icons", folder, "--card-id", "abc12", "--strip-numbers")
    assert code == 0 and "Nothing would change" in output and "->" not in output
    assert "Mismatch" not in output
    assert yoto.methods() == {"GET"} and len(backups()) == 1


def test_strip_numbers_dry_run(yoto, run, login, stage):
    folder = stage(*STAGED)
    yoto.cards["abc12"] = hand_made_card(*NUMBERED)
    command = ("icons", folder, "--card-id", "abc12", "--strip-numbers")

    code, output = run(*command, "--dry-run")
    assert code == 0 and "POST /content" in output
    for old, new in zip(NUMBERED, SONGS):
        assert f"{old}  ->  {new}  <-" in output
    assert yoto.methods() == {"GET"} and not backups()

    # With the icons already set, the titles alone still need the write.
    assert run("icons", folder, "--card-id", "abc12")[0] == 0
    yoto.calls.clear()
    code, output = run(*command, "--dry-run")
    assert code == 0 and "[cached]" in output and "POST /content" in output
    assert yoto.methods() == {"GET"}
    assert run(*command)[0] == 0
    stored = yoto.cards["abc12"]["content"]
    assert stored == with_track_icons(hand_made_card(*SONGS), *SONGS)["content"]

    yoto.calls.clear()
    code, output = run(*command, "--dry-run")
    assert code == 0 and "nothing would change" in output
    assert "POST /content" not in output and yoto.methods() == {"GET"}


@pytest.mark.parametrize(
    "chapter_title, expected_title",
    [("Side A", "Side A"), ("02 Two", "Two"), ("One", "One")],
)
def test_strip_numbers_in_a_chapter_of_several_tracks(
    yoto, run, login, card, stage, chapter_title, expected_title
):
    card["content"]["chapters"][0]["title"] = chapter_title
    original = copy.deepcopy(card)
    folder = stage("One", "Two", "Three")

    code, output = run("icons", folder, "--card-id", "abc12", "--strip-numbers")

    assert code == 0, output
    expected = expected_with_icons(original)
    first, second = expected["content"]["chapters"]
    first["title"] = expected_title
    first["tracks"][1]["title"] = "Two"
    second["title"] = "Three"  # its only track names it
    (post,) = yoto.sent("POST", "/content")
    assert post.json == expected


def test_strip_numbers_renames_only_paired_tracks(yoto, run, login, stage):
    existing = ("01 Uno", "02 Dos", "03 Tres")
    yoto.cards["abc12"] = hand_made_card(*existing)

    code, output = run(
        "icons",
        stage("One", "Two"),
        "--card-id",
        "abc12",
        "--allow-mismatch",
        "--strip-numbers",
    )

    assert code == 0 and "Mismatch" in output
    (post,) = yoto.sent("POST", "/content")
    assert post.json == with_track_icons(
        hand_made_card("One", "Two", "03 Tres"), "One", "Two"
    )


def test_an_empty_icon_title_renames_nothing():
    icons = [yoto_sync.Icon(Path("x.png"), "", b"", "", True)]
    card = hand_made_card("01 One")
    assert yoto_sync.with_song_titles(card, icons) == card


def test_titles_are_compared_loosely():
    icons = [yoto_sync.Icon(Path("x.png"), "Cafe  del-Mar!", b"", "", True)]
    assert not yoto_sync.mismatches([{"title": "01 CAFÉ DEL MAR"}], icons)
    rings = [yoto_sync.Icon(Path("x.png"), "7 Rings", b"", "", True)]
    assert not yoto_sync.mismatches([{"title": "7 Rings"}], rings)


def test_signed_track_urls_are_never_posted_back(yoto, run, login, card, stage):
    card["content"]["chapters"][0]["tracks"][0]["trackUrl"] = SIGNED.format("t")
    code, output = run("icons", stage("One", "Two", "Three"), "--card-id", "abc12")
    assert code == 1 and "signed URL" in output
    assert yoto.methods() == {"GET"}


def test_icons_dry_run_only_reads(yoto, run, login, card, stage):
    folder = stage("One", "Two", "Three")
    code, output = run("icons", folder, "--card-id", "abc12", "--dry-run")

    assert code == 0
    assert "01 One.png  [upload]" in output and "POST /content" in output
    assert yoto.methods() == {"GET"}
    assert not config_file("yoto-cache.json").exists() and not backups()


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda icons: (icons / "02 Two.png").unlink(), "names differ"),
        (lambda icons: (icons / "02 Two.png").write_bytes(png("x", 32)), "32x32"),
        (lambda icons: (icons / "02 Two.png").write_bytes(b"GIF89a"), "not a PNG"),
    ],
)
def test_bad_icons_stop_before_any_request(run, login, stage, change, message):
    folder = stage("One", "Two")
    change(folder.parent / f"{folder.name} Icons")
    code, output = run("icons", folder, "--card-id", "abc12")
    assert code == 1 and message in output


@pytest.mark.parametrize("names", [["01 A", "03 B"], ["01 A", "01 B"], ["A"], []])
def test_bad_numbering(tmp_path, names):
    files = [tmp_path / f"{name}.png" for name in names]
    with pytest.raises(yoto_sync.YotoError):
        yoto_sync.numbered(files, tmp_path)


def test_changed_meanwhile_aborts(yoto, run, login, card, stage):
    later = copy.deepcopy(card)
    later["title"] = "Renamed in the app"
    yoto.queued["GET", "/content/abc12"] = [
        reply(body={"card": card}),
        reply(body={"card": later}),
    ]
    code, output = run("icons", stage("One", "Two", "Three"), "--card-id", "abc12")
    assert code == 1 and "changed meanwhile" in output
    assert not yoto.sent("POST", "/content") and not backups()


def test_verification_difference_exits_3(yoto, run, login, card, stage):
    def drop(stored):
        del stored["content"]["chapters"][0]["unknown"]

    yoto.tamper = drop
    code, output = run("icons", stage("One", "Two", "Three"), "--card-id", "abc12")

    assert code == 3
    assert "content.chapters[0].unknown" in output
    assert f"yoto-sync restore {backups()[0]}" in output


@pytest.mark.parametrize(
    "failure, code, message",
    [
        (requests.ReadTimeout(SIGNED.format("x")), 3, "unknown"),
        (reply(502), 3, "unknown"),
        (reply(400, {"error": {"message": "nope"}}), 1, "nope"),
        (reply(429), 1, "HTTP 429"),
    ],
)
def test_failed_post_is_never_retried(
    yoto, run, login, card, stage, failure, code, message
):
    yoto.queued["POST", "/content"] = [failure]
    result, output = run("icons", stage("One", "Two", "Three"), "--card-id", "abc12")
    assert result == code and message in output
    assert len(yoto.sent("POST", "/content")) == 1


def test_unreadable_after_post_exits_3(yoto, run, login, card, stage):
    good = reply(body={"card": card})
    yoto.queued["GET", "/content/abc12"] = [good, good, reply(500)]
    code, output = run("icons", stage("One", "Two", "Three"), "--card-id", "abc12")
    assert code == 3 and "could not read it back" in output


def test_401_on_post_refreshes_once_and_resends(yoto, run, login, card, stage):
    yoto.queued["POST", "/content"] = [reply(401)]
    code, output = run("icons", stage("One", "Two", "Three"), "--card-id", "abc12")

    assert code == 0, output
    first, second = yoto.sent("POST", "/content")
    assert first.json == second.json == expected_with_icons(fixture_card())
    assert len(yoto.sent("POST", "/oauth/token")) == 1
    assert second.headers["Authorization"] == "Bearer access-2"


def test_signed_urls_in_error_bodies_are_masked(yoto, run, login, card, stage):
    yoto.queued["POST", "/content"] = [reply(400, {"url": SIGNED.format("x")})]
    code, output = run("icons", stage("One", "Two", "Three"), "--card-id", "abc12")
    assert code == 1 and "HTTP 400" in output and "<url>" in output
    assert "storage.example" not in output


def interrupt_on(yoto, method, path, earlier=()):
    """Ctrl-C arrives during the request that follows the `earlier` replies."""
    yoto.queued[method, path] = [*earlier, KeyboardInterrupt()]


@pytest.mark.parametrize(
    "method, path, gets",
    [("POST", "/content", 0), ("GET", "/content/abc12", 2)],
)
def test_ctrl_c_during_the_write_exits_3(
    yoto, run, login, card, stage, method, path, gets
):
    interrupt_on(yoto, method, path, [reply(body={"card": card})] * gets)
    code, output = run("icons", stage("One", "Two", "Three"), "--card-id", "abc12")

    assert code == 3 and "state of the playlist is unknown" in output
    assert f"yoto-sync restore {backups()[0]}" in output


def test_ctrl_c_while_creating_exits_3(yoto, run, login, stage):
    interrupt_on(yoto, "POST", "/content")
    code, output = run("upload", stage("One"))
    assert code == 3 and "unknown" in output and "yoto-sync list" in output


@pytest.mark.parametrize("gets", [0, 1])
def test_ctrl_c_before_the_write_exits_1(yoto, run, login, card, stage, gets):
    interrupt_on(yoto, "GET", "/content/abc12", [reply(body={"card": card})] * gets)
    code, output = run("icons", stage("One", "Two", "Three"), "--card-id", "abc12")

    assert code == 1
    assert "Interrupted; the playlist was not written." in output
    assert not yoto.sent("POST", "/content")


# --- restore ---


def test_restore_posts_the_backup(yoto, run, login, card, stage):
    original = copy.deepcopy(card)
    assert run("icons", stage("One", "Two", "Three"), "--card-id", "abc12")[0] == 0
    changed = copy.deepcopy(yoto.cards["abc12"])
    (backup,) = backups()

    yoto.calls.clear()
    code, output = run("restore", backup, "--dry-run")
    assert code == 0 and "content.chapters[0].display" in output
    assert yoto.methods() == {"GET"} and backups() == [backup]

    code, output = run("restore", backup)
    assert code == 0, output
    (post,) = yoto.sent("POST", "/content")
    assert post.json == original
    (saved,) = [path for path in backups() if path != backup]
    assert json.loads(saved.read_text()) == changed

    yoto.calls.clear()
    assert "Nothing would change" in run("restore", backup)[1]
    assert yoto.methods() == {"GET"}


def test_backups_are_never_overwritten():
    first = yoto_sync.write_backup({"cardId": "a", "n": 1})
    second = yoto_sync.write_backup({"cardId": "a", "n": 2})
    assert first != second and json.loads(first.read_text())["n"] == 1


# --- upload ---


def new_document(title="Fun Mix") -> dict:
    chapters = []
    for number, name in enumerate(["One", "Two"], 1):
        icon = {"icon16x16": icon_id(name)}
        track = {
            "key": "01",
            "title": name,
            "overlayLabel": str(number),
            "type": "audio",
            "trackUrl": f"yoto:#sha-0{number} {name}.mp3".replace(" ", "%20"),
            "duration": 60,
            "fileSize": 1000,
            "format": "aac",
            "display": icon,
        }
        chapters.append(
            {
                "key": f"0{number}",
                "title": name,
                "overlayLabel": str(number),
                "display": icon,
                "tracks": [track],
            }
        )
    return {
        "title": title,
        "content": {"chapters": chapters},
        "metadata": {"media": {"duration": 120, "fileSize": 2000}},
    }


def test_upload_creates_a_playlist(yoto, run, login, stage):
    folder = stage("One", "Two")
    code, output = run("upload", folder)

    assert code == 0, output
    (post,) = yoto.sent("POST", "/content")
    assert post.json == new_document()
    ask = yoto.sent("GET", "/media/transcode/audio/uploadUrl")[0]
    assert ask.params == {"filename": "01 One.mp3"}
    put = yoto.sent("PUT")[0]
    assert put.url == SIGNED.format("x")
    assert put.data == b"audio One"
    assert put.headers == {"Content-Type": "audio/mpeg"}
    poll = [c for c in yoto.calls if c.path.endswith("/transcoded")][0]
    assert poll.params == {"loudnorm": "false"}
    # Every file is uploaded before the first wait.
    kinds = ["PUT" if c.method == "PUT" else c.path[-10:] for c in yoto.calls]
    assert max(i for i, k in enumerate(kinds) if k == "PUT") < kinds.index(
        "transcoded"
    )
    cache = json.loads(config_file("yoto-cache.json").read_text())
    assert cache["folders"] == {str(folder.resolve()): "new01"}

    yoto.calls.clear()
    code, output = run("upload", folder)
    assert code == 0 and "Nothing would change" in output
    assert yoto.methods() == {"GET"}


def test_channels_are_sent_only_when_known(yoto):
    upload = {
        "transcodedSha256": "s",
        "transcodedInfo": {
            "duration": 1,
            "fileSize": 2,
            "format": "aac",
            "channels": "mono",
        },
    }
    track = yoto_sync.Track(Path("a.mp3"), "A", 1, 1, "")
    (chapter,) = yoto_sync.build_chapters([track], [upload], [], None)
    assert chapter["tracks"][0]["channels"] == "mono"
    assert chapter["display"] == {"icon16x16": None}


@pytest.mark.parametrize(
    "albums, extra, title",
    [
        ({"01 One.mp3": "The Album", "02 Two.mp3": "The Album"}, [], "The Album"),
        ({"01 One.mp3": "The Album"}, [], "Fun Mix"),
        ({"01 One.mp3": "A", "02 Two.mp3": "A"}, ["--title", "Mine"], "Mine"),
    ],
)
def test_upload_title(yoto, run, login, stage, albums, extra, title):
    yoto.albums = albums
    assert run("upload", stage("One", "Two"), *extra)[0] == 0
    assert yoto.cards["new01"]["title"] == title


def two_track_card() -> dict:
    card = fixture_card()
    card["content"]["chapters"] = card["content"]["chapters"][:1]
    return card


def test_update_keeps_unknown_fields(yoto, run, login, stage):
    yoto.cards["abc12"] = two_track_card()
    original = two_track_card()

    code, output = run("upload", stage("One", "Two"), "--card-id", "abc12")

    assert code == 0, output
    (post,) = yoto.sent("POST", "/content")
    expected = copy.deepcopy(original)
    expected["content"]["chapters"] = new_document()["content"]["chapters"]
    expected["metadata"]["media"] = {
        "duration": 120,
        "fileSize": 2000,
        "readableFileSize": 0.0,
    }
    assert post.json == expected
    assert [json.loads(p.read_text()) for p in backups()] == [original]


def test_update_without_icons_keeps_the_existing_ones(yoto, run, login, stage):
    folder = stage("One", "Two")
    assert run("upload", folder)[0] == 0
    yoto.calls.clear()
    code, output = run("upload", folder, "--no-icons")
    assert code == 0 and "Nothing would change" in output


def hand_made_card(*titles) -> dict:
    """A playlist made elsewhere: other trackUrls, and an icon on everything."""
    card = fixture_card()
    card["content"]["chapters"] = [
        {
            "key": f"{number:02d}",
            "title": title,
            "display": {"icon16x16": f"yoto:#chapter{number}"},
            "tracks": [
                {
                    "key": "01",
                    "title": title,
                    "type": "audio",
                    "trackUrl": f"yoto:#hand{number}",
                    "display": {"icon16x16": f"yoto:#track{number}"},
                }
            ],
        }
        for number, title in enumerate(titles, 1)
    ]
    return card


def displays(card: dict) -> list[tuple]:
    return [
        (chapter["display"], chapter["tracks"][0]["display"])
        for chapter in card["content"]["chapters"]
    ]


@pytest.mark.parametrize(
    "existing, staged",
    [
        (("One", "Two"), ("One", "Two")),
        (("01 ONE", "02 Two!"), ("One", "Two")),
        (("Same", "Same", "Other"), ("Same", "Same", "Other")),
    ],
)
def test_no_icons_pairs_by_title_when_track_urls_differ(
    yoto, run, login, stage, existing, staged
):
    yoto.cards["abc12"] = hand_made_card(*existing)

    code, output = run("upload", stage(*staged), "--card-id", "abc12", "--no-icons")

    assert code == 0, output
    (post,) = yoto.sent("POST", "/content")
    assert displays(post.json) == displays(hand_made_card(*existing))


def test_no_icons_replace_drops_only_the_removed_icons(yoto, run, login, stage):
    yoto.cards["abc12"] = hand_made_card("One", "Two")
    folder = stage("Two", "New")

    code, output = run(
        "upload", folder, "--card-id", "abc12", "--no-icons", "--replace"
    )

    assert code == 0, output
    (post,) = yoto.sent("POST", "/content")
    kept = displays(hand_made_card("One", "Two"))[1]
    blank = {"icon16x16": None}
    assert displays(post.json) == [kept, (blank, blank)]


def test_replace_guard(yoto, run, login, card, stage):
    folder = stage("One", "Two")
    code, output = run("upload", folder, "--card-id", "abc12")
    assert code == 1 and "Three" in output and "--replace" in output
    assert yoto.methods() == {"GET"}

    code, output = run("upload", folder, "--card-id", "abc12", "--replace")
    assert code == 0, output
    assert len(yoto.cards["abc12"]["content"]["chapters"]) == 2
    assert yoto.cards["abc12"]["title"] == "Fun Mix"


def test_duplicate_title_guard(yoto, run, login, card, stage):
    folder = stage("One", "Two")
    code, output = run("upload", folder)
    assert code == 1 and "abc12" in output and "--new" in output
    assert yoto.methods() == {"GET"}

    assert run("upload", folder, "--new")[0] == 0
    assert set(yoto.cards) == {"abc12", "new01"}


def test_remembered_playlist_that_is_gone(yoto, run, login, stage):
    folder = stage("One", "Two")
    assert run("upload", folder)[0] == 0
    yoto.cards.clear()
    yoto.calls.clear()
    code, output = run("upload", folder)
    assert code == 1 and "new01" in output and "--new" in output
    assert yoto.methods() == {"GET"}


def remembered() -> dict:
    return json.loads(config_file("yoto-cache.json").read_text())["folders"]


def test_update_by_card_id_is_remembered(yoto, run, login, stage):
    # Another title, so that forgetting the card would create a second playlist.
    yoto.cards["abc12"] = {**two_track_card(), "title": "Road Trip"}
    folder = stage("One", "Two")
    assert run("upload", folder, "--card-id", "abc12")[0] == 0
    assert remembered() == {str(folder.resolve()): "abc12"}
    yoto.calls.clear()

    code, output = run("upload", folder, "--title", "Renamed")

    assert code == 0, output
    (post,) = yoto.sent("POST", "/content")
    assert post.json["cardId"] == "abc12"
    assert set(yoto.cards) == {"abc12"}


def test_card_id_is_remembered_when_nothing_changes(yoto, run, login, stage):
    folder = stage("One", "Two")
    assert run("upload", folder)[0] == 0
    config_file("yoto-cache.json").unlink()

    code, output = run("upload", folder, "--card-id", "new01")

    assert code == 0 and "Nothing would change" in output
    assert remembered() == {str(folder.resolve()): "new01"}


def test_dry_run_does_not_remember_the_card_id(yoto, run, login, stage):
    yoto.cards["abc12"] = two_track_card()
    folder = stage("One", "Two")
    assert run("upload", folder, "--card-id", "abc12", "--dry-run")[0] == 0
    assert not config_file("yoto-cache.json").exists()


@pytest.mark.parametrize("status, code", [(400, 1), (502, 3)])
def test_failed_update_does_not_remember_the_card_id(
    yoto, run, login, stage, status, code
):
    yoto.cards["abc12"] = two_track_card()
    yoto.queued["POST", "/content"] = [reply(status)]
    assert run("upload", stage("One", "Two"), "--card-id", "abc12")[0] == code
    assert remembered() == {}


def test_lost_create_exits_3(yoto, run, login, stage):
    yoto.queued["POST", "/content"] = [requests.ConnectionError("lost")]
    code, output = run("upload", stage("One", "Two"))
    assert code == 3 and "yoto-sync list" in output
    assert len(yoto.sent("POST", "/content")) == 1


@pytest.mark.parametrize(
    "tracks, size, seconds, title, message",
    [
        (101, 1, 1, "t", "101 tracks"),
        (1, 100 * 10**6 + 1, 1, "t", "over 100 MB"),
        (1, 1, 3601, "t", "over 60 minutes"),
        (6, 90 * 10**6, 1, "t", "over 500 MB"),
        (6, 1, 3100, "t", "over 5 hours"),
        (1, 1, 1, "", "title"),
        (1, 1, 1, "x" * 141, "title"),
    ],
)
def test_limits(tracks, size, seconds, title, message):
    track = yoto_sync.Track(Path("01 a.mp3"), "a", size, seconds, "")
    (violation,) = yoto_sync.limit_violations([track] * tracks, title)
    assert message in violation


def test_limits_are_inclusive():
    track = yoto_sync.Track(Path("a"), "a", 5 * 10**6, 180, "")
    assert not yoto_sync.limit_violations([track] * 100, "x" * 140)


def test_limits_stop_before_any_upload(yoto, run, login, stage):
    yoto.durations = {"01 One.mp3": 3601, "02 Two.mp3": 3601}
    code, output = run("upload", stage("One", "Two"))
    assert code == 1 and "01 One.mp3" in output and "02 Two.mp3" in output
    assert not yoto.calls


@pytest.mark.parametrize(
    "error", [FileNotFoundError(), subprocess.CalledProcessError(1, "ffprobe")]
)
def test_ffprobe_failure_is_an_error(yoto, run, login, stage, monkeypatch, error):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(yoto_sync.subprocess, "run", fail)
    code, output = run("upload", stage("One"))
    assert code == 1 and "ffprobe" in output
    assert not yoto.calls


def test_upload_dry_run_only_reads(yoto, run, login, stage):
    yoto.cards["abc12"] = two_track_card()
    folder = stage("One", "Two")
    code, output = run("upload", folder, "--card-id", "abc12", "--dry-run")

    assert code == 0
    assert "Updating playlist abc12" in output and "PUT 01 One.mp3" in output
    assert yoto.methods() == {"GET"}
    assert not config_file("yoto-cache.json").exists() and not backups()


def test_upload_dry_run_without_login(yoto, run, stage):
    code, output = run("upload", stage("One", "Two"), "--dry-run")
    assert code == 0 and "online checks skipped" in output
    assert "PUT 02 Two.mp3" in output
    assert not yoto.calls


def test_upload_needs_a_login(yoto, run, stage, monkeypatch):
    monkeypatch.setenv("YOTO_CLIENT_ID", "client")
    code, output = run("upload", stage("One"))
    assert code == 1 and "yoto-sync login" in output


def test_put_errors_hide_the_signed_url(yoto, run, login, stage):
    folder = stage("One")
    yoto.queued["PUT", "/put/x"] = [requests.ConnectionError(SIGNED.format("x"))]
    code, output = run("upload", folder)
    assert code == 1 and "ConnectionError" in output
    yoto.queued["PUT", "/put/x"] = [reply(403, {"url": SIGNED.format("x")})]
    code, output = run("upload", folder)
    assert code == 1 and "HTTP 403" in output
    assert "uploadId" not in config_file("yoto-cache.json").read_text()


def test_known_file_is_not_put_again(yoto, run, login, stage):
    upload = {"uploadId": "01 One.mp3", "uploadUrl": None}
    yoto.queued["GET", "/media/transcode/audio/uploadUrl"] = [
        reply(body={"upload": upload})
    ]
    assert run("upload", stage("One"))[0] == 0
    assert not yoto.sent("PUT")


def test_slow_transcode_resumes_then_starts_over(yoto, clock, run, login, stage):
    folder = stage("One")
    poll = ("GET", "/media/upload/01%20One.mp3/transcoded")
    pending = [reply(404)] + [reply(202, {"transcode": {}})] * 1000

    yoto.queued[poll] = list(pending)
    code, output = run("upload", folder)
    assert code == 1 and "Run again to resume" in output
    assert sum(clock.sleeps) == 600 and set(clock.sleeps) == {2}
    assert "uploadId" in config_file("yoto-cache.json").read_text()

    yoto.queued[poll] = list(pending[1:])
    yoto.calls.clear()
    code, output = run("upload", folder)
    assert code == 1 and "upload it again" in output
    assert not yoto.sent("PUT")
    assert "uploadId" not in config_file("yoto-cache.json").read_text()

    yoto.queued[poll] = []
    yoto.calls.clear()
    assert run("upload", folder)[0] == 0
    assert len(yoto.sent("PUT")) == 1


def test_resumed_upload_that_is_gone_is_dropped(yoto, run, login, stage):
    folder = stage("One")
    poll = ("GET", "/media/upload/01%20One.mp3/transcoded")
    yoto.queued[poll] = [reply(403)]
    assert run("upload", folder)[0] == 1
    yoto.queued[poll] = [reply(404)]
    code, output = run("upload", folder)
    assert code == 1 and "upload it again" in output
    assert "uploadId" not in config_file("yoto-cache.json").read_text()


def test_login_requests_every_scope_the_commands_need():
    # Reading a playlist needs user:content:view and uploading icons needs
    # user:icons:manage; user:content:manage alone gets HTTP 403 on GET /content.
    assert set(yoto_sync.SCOPE.split()) == {
        "user:content:view",
        "user:content:manage",
        "user:icons:manage",
        "offline_access",
    }


def _icon(name):
    title = name.split(" ", 1)[1]
    return yoto_sync.Icon(Path(name + ".png"), title, b"", name, True)


def test_pairing_ignores_icons_for_songs_removed_from_the_playlist(capsys):
    icons = [_icon("01 Gone"), _icon("02 Alpha"), _icon("03 Beta")]
    tracks = [{"title": "03 Beta"}, {"title": "02 Alpha"}]
    paired = yoto_sync.match_icons(tracks, icons, allow=False)
    assert [icon.title for icon in paired] == ["Beta", "Alpha"]
    assert "01 Gone.png" in capsys.readouterr().out


def test_pairing_still_refuses_a_track_with_no_icon():
    icons = [_icon("01 Alpha"), _icon("02 Beta")]
    tracks = [{"title": "01 Alpha"}, {"title": "02 Beta"}, {"title": "03 Gamma"}]
    assert yoto_sync.pair_by_title(tracks, icons) is None


# --- add ---

NEW = "New Song"


@pytest.fixture
def song(stage):
    return stage(NEW) / f"01 {NEW}.mp3"


def added(number: int, icon: str | None) -> dict:
    display = {"icon16x16": icon}
    common = {
        "key": f"{number:02d}",
        "title": NEW,
        "overlayLabel": str(number),
        "display": display,
    }
    track = {
        **common,
        "type": "audio",
        "trackUrl": "yoto:#sha-01%20New%20Song.mp3",
        "duration": 60,
        "fileSize": 1000,
        "format": "aac",
    }
    return {**common, "tracks": [track]}


def assert_only_added(original: dict, body: dict, position: int) -> dict:
    """Checks that only a chapter and the totals are new; returns the chapter."""
    rest = copy.deepcopy(body)
    chapter = rest["content"]["chapters"].pop(position - 1)
    assert set(yoto_sync.diff_paths(original, rest)) <= {
        "metadata",
        "metadata.media.duration",
        "metadata.media.fileSize",
        "metadata.media.readableFileSize",
    }
    old, kept = original["content"]["chapters"], rest["content"]["chapters"]
    assert json.dumps(kept) == json.dumps(old)
    return chapter


def test_add_at_the_end(yoto, run, login, card, song):
    original = copy.deepcopy(card)

    code, output = run("add", song, "--card-id", "abc12")

    assert code == 0, output
    (post,) = yoto.sent("POST", "/content")
    assert assert_only_added(original, post.json, 3) == added(3, icon_id(NEW))
    assert post.json["metadata"]["media"] == {
        "duration": 90,
        "fileSize": 1300,
        "readableFileSize": 0.0,
    }
    assert [json.loads(path.read_text()) for path in backups()] == [original]
    assert len(yoto.sent("PUT")) == 1
    assert not config_file("yoto-cache.json").read_text().count(str(song.parent))


def test_add_first_does_not_renumber(yoto, run, login, song):
    yoto.cards["abc12"] = hand_made_card("One", "Two")

    code, output = run("add", song, "--card-id", "abc12", "--position", "1")

    assert code == 0, output
    (post,) = yoto.sent("POST", "/content")
    chapter = assert_only_added(hand_made_card("One", "Two"), post.json, 1)
    assert chapter == added(3, icon_id(NEW))


def test_add_picks_an_unused_key_and_label(yoto, run, login, card, song):
    first, second = card["content"]["chapters"]
    first["key"] = "03"
    second["tracks"][0]["overlayLabel"] = "4"
    original = copy.deepcopy(card)

    code, output = run("add", song, "--card-id", "abc12")

    assert code == 0, output
    (post,) = yoto.sent("POST", "/content")
    assert assert_only_added(original, post.json, 3) == added(5, icon_id(NEW))


def test_add_without_an_icon(yoto, run, login, card, song):
    (song.parent.parent / f"{song.parent.name} Icons" / f"01 {NEW}.png").unlink()

    code, output = run("add", song, "--card-id", "abc12")

    assert code == 0 and "without one" in output
    assert not yoto.sent("POST", yoto_sync.ICON_UPLOAD)
    (post,) = yoto.sent("POST", "/content")
    assert post.json["content"]["chapters"][-1] == added(3, None)


def test_add_with_a_given_icon_and_title(yoto, run, login, card, song, tmp_path):
    other = tmp_path / "other.png"
    other.write_bytes(png("other"))

    code, output = run(
        "add", song, "--card-id", "abc12", "--icon", other, "--title", "07 Mine"
    )

    assert code == 0, output
    chapter = yoto.cards["abc12"]["content"]["chapters"][-1]
    assert chapter["title"] == chapter["tracks"][0]["title"] == "07 Mine"
    assert chapter["display"] == {"icon16x16": icon_id("other")}
    assert chapter["tracks"][0]["display"] == {"icon16x16": icon_id("other")}


@pytest.mark.parametrize(
    "extra, message",
    [(["--icon", "missing.png"], "No icon at"), ([], "32x32")],
)
def test_add_bad_icon_sends_nothing(yoto, run, login, card, song, extra, message):
    icon = song.parent.parent / f"{song.parent.name} Icons" / f"01 {NEW}.png"
    icon.write_bytes(png("x", 32))

    code, output = run("add", song, "--card-id", "abc12", *extra)

    assert code == 1 and message in output
    assert not yoto.calls


@pytest.mark.parametrize("existing", [NEW, "07 new song!", "new-song"])
def test_add_refuses_a_title_already_there(yoto, run, login, song, existing):
    yoto.cards["abc12"] = hand_made_card("One", existing)

    code, output = run("add", song, "--card-id", "abc12")

    assert code == 1 and "already on the playlist" in output
    assert yoto.methods() == {"GET"}
    assert not config_file("yoto-cache.json").exists() and not backups()


def test_add_dry_run_only_reads(yoto, run, login, card, song):
    code, output = run(
        "add", song, "--card-id", "abc12", "--position", "2", "--dry-run"
    )

    assert code == 0, output
    assert f"Position 2 of 3: {NEW}" in output and f"01 {NEW}.png" in output
    assert f"PUT 01 {NEW}.mp3" in output and "POST /content" in output
    assert f"POST {yoto_sync.ICON_UPLOAD}" in output
    assert yoto.methods() == {"GET"}
    assert not config_file("yoto-cache.json").exists() and not backups()


@pytest.mark.parametrize(
    "tracks, media, seconds, message",
    [
        (100, {}, 60, "101 tracks"),
        (1, {"fileSize": 500 * 10**6}, 60, "over 500 MB"),
        (1, {"duration": 5 * 60 * 60}, 60, "over 5 hours"),
        (1, {}, 3601, "over 60 minutes"),
    ],
)
def test_add_over_a_limit_writes_nothing(
    yoto, run, login, song, tracks, media, seconds, message
):
    yoto.cards["abc12"] = hand_made_card(*map(str, range(tracks)))
    yoto.cards["abc12"]["metadata"]["media"].update(media)
    yoto.durations = {f"01 {NEW}.mp3": seconds}

    code, output = run("add", song, "--card-id", "abc12")

    assert code == 1 and message in output
    assert yoto.methods() == {"GET"}
    assert not config_file("yoto-cache.json").exists() and not backups()


@pytest.mark.parametrize("position", ["0", "-1", "4"])
def test_add_position_out_of_range(yoto, run, login, card, song, position):
    code, output = run("add", song, "--card-id", "abc12", "--position", position)

    assert code == 2 and "from 1 to 3" in output
    assert yoto.methods() == {"GET"}
    assert not backups()


@pytest.mark.parametrize("position, hint", [("1", True), ("3", False)])
def test_add_hints_at_renumbering_only_when_needed(
    yoto, run, login, song, position, hint
):
    yoto.cards["abc12"] = yoto_sync.renumbered(hand_made_card("One", "Two"))

    code, output = run("add", song, "--card-id", "abc12", "--position", position)

    assert code == 0, output
    assert ("yoto-sync renumber --card-id abc12" in output) is hint


# --- renumber ---


def labelled_card() -> dict:
    """A hand-made playlist of 42 songs after one was added at the front."""
    card = hand_made_card(*(f"Song {n}" for n in range(43)))
    first, *rest = card["content"]["chapters"]
    first["key"] = first["overlayLabel"] = first["tracks"][0]["key"] = "43"
    first["tracks"][0]["overlayLabel"] = "43"
    for number, chapter in enumerate(rest, 1):
        chapter["key"] = f"{number:03d}"
        chapter["overlayLabel"] = chapter["tracks"][0]["overlayLabel"] = str(number)
    return card


def labels(card: dict) -> list[tuple]:
    return [
        (c.get("overlayLabel"), [t.get("overlayLabel") for t in c["tracks"]])
        for c in card["content"]["chapters"]
    ]


def test_renumber_changes_only_labels(yoto, run, login):
    yoto.cards["abc12"] = labelled_card()

    code, output = run("renumber", "--card-id", "abc12")

    assert code == 0, output
    assert "  1  Song 0  43 -> 1\n" in output
    assert " 43  Song 42  42 -> 43\n" in output
    (post,) = yoto.sent("POST", "/content")
    assert labels(post.json) == [(str(n), [str(n)]) for n in range(1, 44)]
    paths = yoto_sync.diff_paths(labelled_card(), post.json)
    assert len(paths) == 86
    assert all(path.endswith(".overlayLabel") for path in paths)
    assert [json.loads(path.read_text()) for path in backups()] == [labelled_card()]


def test_renumber_when_already_numbered_posts_nothing(yoto, run, login):
    yoto.cards["abc12"] = yoto_sync.renumbered(labelled_card())

    code, output = run("renumber", "--card-id", "abc12")

    assert code == 0 and "nothing would change" in output
    assert yoto.methods() == {"GET"}
    assert not backups()


def test_renumber_dry_run_only_reads(yoto, run, login):
    yoto.cards["abc12"] = labelled_card()

    code, output = run("renumber", "--card-id", "abc12", "--dry-run")

    assert code == 0, output
    assert "  1  Song 0  43 -> 1\n" in output and "POST /content" in output
    assert yoto.methods() == {"GET"}
    assert not backups()


def test_renumber_leaves_labels_of_several_tracks(yoto, run, login, card):
    first, second = card["content"]["chapters"]
    first["overlayLabel"] = "9"
    for number, track in enumerate(first["tracks"], 7):
        track["overlayLabel"] = str(number)
    original = copy.deepcopy(card)

    code, output = run("renumber", "--card-id", "abc12")

    assert code == 0, output
    (post,) = yoto.sent("POST", "/content")
    # The second chapter's track has no label, and doesn't get one.
    assert labels(post.json) == [("1", ["7", "8"]), ("2", [None])]
    assert yoto_sync.diff_paths(original, post.json) == [
        "content.chapters[0].overlayLabel",
        "content.chapters[1].overlayLabel",
    ]


def test_fields_yoto_fills_with_null_are_not_differences():
    sent = {"chapters": [{"title": "A", "tracks": [{"title": "A"}]}]}
    stored = {
        "chapters": [
            {"title": "A", "ambient": None, "tracks": [{"title": "A", "ambient": None}]}
        ],
        "availableFrom": None,
    }
    assert yoto_sync.without_filled_nulls(sent, stored) == sent


def test_real_differences_survive_the_null_filter():
    sent = {"title": "A", "icon": None, "tracks": [{"title": "A"}]}
    stored = {"title": "B", "icon": "x", "extra": 1, "tracks": []}
    cleaned = yoto_sync.without_filled_nulls(sent, stored)
    assert yoto_sync.changed_paths(sent, cleaned) == [
        "extra",
        "icon",
        "title",
        "tracks",
    ]
