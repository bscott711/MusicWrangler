"""
End-to-end tests of process_music.main(): success means the file is on disk.

gamdl, ffmpeg, ffprobe and the censoring models are faked; the fake gamdl records
downloads with gamdl's real Database class.
"""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from gamdl.cli.database import Database

import censor_track
import process_music

TTML = (
    '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
    '<p begin="1.0" end="2.0">oh shit</p>'
    "</div></body></tt>"
)


class FakeAudio:
    def astype(self, _):
        return SimpleNamespace(tobytes=lambda: b"pcm")


class World:
    """A temp music folder plus the fake tools that act on it."""

    def __init__(self, root: Path, capsys):
        self.root = root
        self.capsys = capsys
        self.out = root / "out"
        self.out.mkdir()
        self.gamdl = {}  # title -> behaviour, default "download"
        self.explicit = set()  # titles that get explicit lyrics
        self.convert = {}  # source stem -> behaviour, default "ok"
        self.encode = "ok"
        self.gamdl_root = None  # how gamdl spells the output folder, if not as given
        self.hooks = {}  # ffmpeg stage -> one-off callable run at that point

    def m4a(self, title: str) -> Path:
        return self.out / "Artist" / f"{title}.m4a"

    def put(self, name: str, content: bytes = b"audio") -> Path:
        path = self.out / "Artist" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(content)
        return path

    def run(self, *lines: str, args: tuple = (), output_dir=None):
        song_list = self.root / "songs.txt"
        song_list.write_text("".join(f"{line}\n" for line in lines))
        return self.invoke(
            "-l", str(song_list), "-o", str(output_dir or self.out), *args
        )

    def invoke(self, *argv: str):
        sys.argv = ["process-music", *argv]
        try:
            process_music.main()
            code = 0
        except SystemExit as e:
            code = e.code
        captured = self.capsys.readouterr()
        return code, captured.out + captured.err

    # --- fake tools ---

    def subprocess_run(self, cmd, **kwargs):
        if cmd[0] == "gamdl":
            return self._gamdl(cmd)
        if cmd[0] == "ffprobe":
            info = {"format": {"duration": "10", "tags": {"title": "Song"}}}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(info), "")
        assert cmd[0] == "ffmpeg", cmd
        target = Path(cmd[-1])
        if "pipe:0" in cmd:
            self._ffmpeg(cmd, target, self.encode)
        else:
            source = Path(cmd[cmd.index("-i") + 1])
            self._hook("start")
            if not source.exists():
                error = "No such file or directory"
                raise subprocess.CalledProcessError(1, cmd, stderr=error)
            self._ffmpeg(cmd, target, self.convert.get(source.stem, "ok"))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def _ffmpeg(self, cmd, target: Path, behaviour: str):
        if behaviour == "nothing":
            return
        if behaviour == "crash":
            raise PermissionError("no exec")
        content = {"ok": b"converted", "empty": b""}.get(behaviour, b"partial")
        # Written in two parts through one handle, as ffmpeg does, so truncation by
        # another process leaves a hole.
        with target.open("wb") as output:
            self._hook("opened")
            output.write(content[:4])
            output.flush()
            self._hook("writing")
            output.write(content[4:])
        if behaviour == "fail":
            raise subprocess.CalledProcessError(1, cmd, stderr="boom")
        if behaviour == "interrupt":
            raise KeyboardInterrupt

    def _hook(self, stage: str):
        if hook := self.hooks.pop(stage, None):
            hook()

    def _gamdl(self, cmd):
        title = cmd[-1].rsplit("/", 1)[1]
        behaviour = self.gamdl.get(title, "download")
        out = Path(cmd[cmd.index("--output-path") + 1])
        path = (self.gamdl_root or out) / "Artist" / f"{title}.m4a"
        log = []
        record = False
        if behaviour == "crash":
            raise RuntimeError("worker blew up")
        if behaviour in ("download", "flat_filter", "empty", "no_file"):
            record = True
            if behaviour != "no_file":
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"" if behaviour == "empty" else b"audio")
                if title in self.explicit:
                    path.with_suffix(".ttml").write_text(TTML)
        if behaviour == "flat_filter":
            log.append(
                f'[WARNING  12:00:00] Skipping "{title}": Media is excluded by flat '
                "filter: Registered in database"
            )
        if behaviour == "exists":
            log.append(
                f'\x1b[33m[WARNING  12:00:00]\x1b[0m Skipping "{title}": '
                f"Media file already exists: {path.absolute()}"
            )
        if behaviour == "skip":
            log.append(
                f'[WARNING  12:00:00] Skipping "{title}": Media is not streamable'
            )
        if behaviour == "unsupported":
            log.append(f"[ERROR    12:00:00] Unsupported URL: {cmd[-1]}")
        if record and "--database-path" in cmd:
            database = Database(Path(cmd[cmd.index("--database-path") + 1]), False)
            database.add("1", str(path))
            database.close()
        log.append("[INFO     12:00:00] Finished with 0 error(s)")
        return subprocess.CompletedProcess(cmd, 0, "\n".join(log) + "\n", "")


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    world = World(tmp_path, capsys)

    def find_track_url(artist, title, *_):
        return None if title == "Missing" else f"https://example.invalid/{title}"

    monkeypatch.setattr(sys, "argv", [])
    monkeypatch.setattr(process_music, "ProcessPoolExecutor", ThreadPoolExecutor)
    monkeypatch.setattr(process_music, "find_track_url", find_track_url)
    monkeypatch.setattr(process_music.subprocess, "run", world.subprocess_run)
    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace(float32="float32"))
    monkeypatch.setattr(censor_track, "missing_dependencies", lambda: [])
    monkeypatch.setattr(
        censor_track, "locate_words", lambda *_: ([(1.0, 2.0)], [])
    )
    monkeypatch.setattr(censor_track, "decode", lambda *_: FakeAudio())
    monkeypatch.setattr(censor_track, "remove_vocals", lambda *_: FakeAudio())
    return world


def assert_incomplete(code, output, *texts, completed="0 of 1"):
    assert code == 3, output
    assert f"{completed} track(s) completed" in output
    assert "All processes complete." not in output
    summary = output[output.index("SUMMARY"):]
    for text in texts:
        assert text in summary


def assert_complete(code, output):
    assert code == 0, output
    assert "All processes complete." in output
    assert "[INCOMPLETE]" not in output


def leftovers(world):
    return list(world.out.rglob("*.part"))


# --- Downloads that leave no file ---


@pytest.mark.parametrize(
    "behaviour, reason",
    [
        ("skip", "Media is not streamable"),
        ("no_file", "saved no file"),
        ("empty", "delete"),
        ("unsupported", "Unsupported URL"),
    ],
)
def test_download_without_a_file_is_not_success(world, behaviour, reason):
    world.gamdl["Song"] = behaviour
    code, output = world.run("Artist - Song")
    assert_incomplete(code, output, "Artist - Song", reason)
    assert "[SUCCESS] Successfully downloaded" not in output


def test_existing_empty_file_says_to_delete_it(world):
    world.put("Song.m4a", b"")
    world.gamdl["Song"] = "exists"
    code, output = world.run("Artist - Song", args=("-f", "m4a"))
    assert_incomplete(code, output, "delete", "rerun")


# --- Conversion ---


@pytest.mark.parametrize("behaviour", ["nothing", "empty"])
def test_ffmpeg_exit_0_without_output_keeps_the_source(world, behaviour):
    world.convert["Song"] = behaviour
    code, output = world.run("Artist - Song", args=("--cleanup",))
    assert world.m4a("Song").read_bytes() == b"audio"
    assert_incomplete(code, output, "Artist - Song")
    assert not world.m4a("Song").with_suffix(".mp3").exists()
    assert not leftovers(world)


def test_existing_empty_output_is_converted_again(world):
    mp3 = world.put("Song.mp3", b"")
    code, output = world.run("Artist - Song")
    assert mp3.read_bytes() == b"converted"
    assert_complete(code, output)


@pytest.mark.parametrize("behaviour", ["fail", "interrupt"])
def test_bad_ffmpeg_leaves_nothing_for_a_rerun_to_trust(world, behaviour):
    mp3 = world.m4a("Song").with_suffix(".mp3")
    world.convert["Song"] = behaviour
    if behaviour == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            world.run("Artist - Song")
    else:
        code, output = world.run("Artist - Song")
        assert_incomplete(code, output, "boom")
    assert not mp3.exists()
    assert not leftovers(world)

    world.convert.clear()
    code, output = world.run("Artist - Song")
    assert mp3.read_bytes() == b"converted"
    assert_complete(code, output)


def test_missing_ffmpeg_is_reported(world):
    def missing():
        raise FileNotFoundError("ffmpeg")

    world.hooks["start"] = missing
    code, output = world.run("Artist - Song")
    assert_incomplete(code, output, "ffmpeg command not found")


def test_other_missing_file_is_not_blamed_on_ffmpeg(world, monkeypatch):
    def replace(*_):
        raise FileNotFoundError("gone")

    monkeypatch.setattr(process_music.os, "replace", replace)
    code, output = world.run("Artist - Song")
    assert_incomplete(code, output, "gone")
    assert "command not found" not in output


# --- Overlapping runs ---


def as_other_process(monkeypatch, run, killed=False):
    """Calls `run` as a second run would: the same code under another pid."""
    with monkeypatch.context() as patch:
        patch.setattr(process_music.os, "getpid", lambda: 1)
        if killed:  # SIGKILL: nothing gets cleaned up
            patch.setattr(Path, "unlink", lambda *_, **__: None)
        return run()


@pytest.mark.parametrize("killed", [False, True])
def test_second_run_during_a_conversion(world, monkeypatch, killed):
    source = world.put("Song.m4a")
    second = []

    def convert():
        return process_music.convert_one_file(source, world.out, "mp3", True)

    def die():
        raise KeyboardInterrupt

    def start_second_run():
        if not killed:
            second.append(as_other_process(monkeypatch, convert)[0])
            return
        world.hooks["opened"] = die
        with pytest.raises(KeyboardInterrupt):
            as_other_process(monkeypatch, convert, killed=True)

    world.hooks["writing"] = start_second_run
    code, output = world.invoke("--convert-only", "--cleanup", "-o", str(world.out))
    assert_complete(code, output)
    assert source.with_suffix(".mp3").read_bytes() == b"converted"
    assert not source.exists()
    assert second == ([] if killed else ["success"])


def test_source_converted_and_removed_by_another_run(world, monkeypatch):
    source = world.put("Song.m4a")

    def convert():
        return process_music.convert_one_file(source, world.out, "mp3", True)

    world.hooks["start"] = lambda: as_other_process(monkeypatch, convert)
    code, output = world.invoke("--convert-only", "--cleanup", "-o", str(world.out))
    assert_complete(code, output)
    assert "[SKIPPED] 'Artist/Song.m4a' already converted." in output
    assert source.with_suffix(".mp3").read_bytes() == b"converted"


def test_overlapping_clean_edits_of_one_file(world, monkeypatch):
    source = world.put("Song.m4a")
    edit = world.m4a("Song (Clean Edit)")

    def encode():
        probe = censor_track.Probe({}, False, 10.0)
        rx = censor_track.explicit_regex()
        censor_track.encode(FakeAudio(), source, edit, probe, rx, False)

    world.hooks["writing"] = lambda: as_other_process(monkeypatch, encode)
    encode()
    assert edit.read_bytes() == b"converted"
    assert not leftovers(world)


# --- Removing the source ---


def test_cleanup_of_a_source_that_is_already_gone(world):
    source = world.put("Song.m4a")
    world.hooks["writing"] = source.unlink
    code, output = world.invoke("--convert-only", "--cleanup", "-o", str(world.out))
    assert_complete(code, output)
    assert source.with_suffix(".mp3").read_bytes() == b"converted"


def test_source_that_cannot_be_removed_is_still_converted(world, monkeypatch):
    source = world.put("Song.m4a")
    unlink = Path.unlink

    def refuse(path, **kwargs):
        if path == source:
            raise PermissionError("not permitted")
        unlink(path, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse)
    code, output = world.invoke("--convert-only", "--cleanup", "-o", str(world.out))
    assert_complete(code, output)
    assert "couldn't remove the original: not permitted" in output
    assert source.with_suffix(".mp3").read_bytes() == b"converted"


# --- Censoring ---


@pytest.mark.parametrize("audio_format", ["mp3", "m4a"])
def test_censor_failure_is_incomplete_despite_older_output(
    world, monkeypatch, audio_format
):
    def fail(*_):
        raise censor_track.CensorError("no words located")

    monkeypatch.setattr(censor_track, "locate_words", fail)
    world.explicit.add("Song")
    world.put("Song (Clean Edit).mp3", b"older")
    code, output = world.run("Artist - Song", args=("--censor", "-f", audio_format))
    assert_incomplete(code, output, "Artist - Song", "no words located")
    assert world.m4a("Song").exists()
    assert not world.m4a("Song").with_suffix(".mp3").exists()


@pytest.mark.parametrize("audio_format", ["mp3", "m4a"])
@pytest.mark.parametrize("behaviour", ["nothing", "empty", "fail"])
def test_bad_clean_edit_keeps_the_original(world, behaviour, audio_format):
    world.encode = behaviour
    world.explicit.add("Song")
    code, output = world.run("Artist - Song", args=("--censor", "-f", audio_format))
    assert world.m4a("Song").read_bytes() == b"audio"
    assert not world.m4a("Song (Clean Edit)").exists()
    assert not world.m4a("Song").with_name("Song (Clean Edit).mp3").exists()
    assert not leftovers(world)
    assert_incomplete(code, output, "Artist - Song", "censored")


@pytest.mark.parametrize("behaviour", ["fail", "interrupt"])
def test_failed_encode_keeps_an_earlier_clean_edit(world, behaviour):
    world.encode = behaviour
    world.explicit.add("Song")
    earlier = world.put("Song (Clean Edit).m4a", b"good edit")
    if behaviour == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            world.run("Artist - Song", args=("--censor", "-f", "m4a"))
    else:
        code, output = world.run("Artist - Song", args=("--censor", "-f", "m4a"))
        assert_incomplete(code, output, "Artist - Song", "censored")
    assert earlier.read_bytes() == b"good edit"
    assert world.m4a("Song").exists()
    assert not leftovers(world)


def test_gamdl_spelling_a_path_differently(world):
    """The censor failure must still be tied to the line that downloaded it."""
    alias = world.root / "alias"
    alias.symlink_to(world.out, target_is_directory=True)
    world.gamdl_root = alias
    world.encode = "fail"
    world.explicit.add("Song")
    world.put("Song.mp3", b"older")
    code, output = world.run("Artist - Song", args=("--censor",))
    assert_incomplete(code, output, "Artist - Song", "censored")


# --- Lines, crashes, files already in the folder ---


def test_missing_list_file_stops_before_any_work(world):
    world.put("Old.m4a")
    missing = str(world.root / "nope.txt")
    code, output = world.invoke("-l", missing, "-o", str(world.out))
    assert code == 2, output
    assert not (world.out / "Artist" / "Old.mp3").exists()


def test_not_found_and_invalid_lines_count(world):
    code, output = world.run("Artist - Missing", "nonsense", "Artist - Song")
    assert_incomplete(
        code, output, "Artist - Missing", "nonsense", completed="1 of 3"
    )


def test_download_worker_crash_does_not_hide_the_others(world):
    world.gamdl["Bad"] = "crash"
    code, output = world.run("Artist - Bad", "Artist - Song")
    assert_incomplete(code, output, "worker blew up", completed="1 of 2")
    assert world.m4a("Song").with_suffix(".mp3").exists()


def test_conversion_worker_crash_does_not_hide_the_others(world):
    world.convert["Bad"] = "crash"
    code, output = world.run("Artist - Bad", "Artist - Song")
    assert_incomplete(code, output, "no exec", completed="1 of 2")
    assert world.m4a("Song").with_suffix(".mp3").exists()


def test_failing_file_already_in_the_folder_is_listed(world):
    world.put("Old.m4a")
    world.convert["Old"] = "fail"
    code, output = world.run("Artist - Song")
    assert_incomplete(code, output, "Old.m4a", completed="1 of 2")


def test_convert_only_failure(world):
    world.put("Old.m4a")
    world.convert["Old"] = "fail"
    code, output = world.invoke("--convert-only", "-o", str(world.out))
    assert_incomplete(code, output, "Old.m4a")


def test_lines_resolving_to_one_file_are_noted(world):
    code, output = world.run("Artist - Song", "ARTIST - Song")
    assert_complete(code, output)
    assert "resolved to the same file" in output


# --- Success ---


@pytest.mark.parametrize(
    "args, expected",
    [
        ((), ["Song.m4a", "Song.mp3"]),
        (("--cleanup",), ["Song.mp3"]),
        (("-f", "m4a"), ["Song.m4a"]),
        (("-f", "flac"), ["Song.flac", "Song.m4a"]),
        (("-f", "alac"), ["Song (ALAC).m4a", "Song.m4a"]),
    ],
)
def test_success(world, args, expected):
    code, output = world.run("Artist - Song", args=args)
    assert_complete(code, output)
    assert sorted(p.name for p in (world.out / "Artist").iterdir()) == expected


@pytest.mark.parametrize(
    "audio_format, expected",
    [("mp3", "Song (Clean Edit).mp3"), ("m4a", "Song (Clean Edit).m4a")],
)
def test_success_with_clean_edit(world, audio_format, expected):
    world.explicit.add("Song")
    code, output = world.run(
        "Artist - Song", args=("--censor", "--cleanup", "-f", audio_format)
    )
    assert_complete(code, output)
    assert (world.out / "Artist" / expected).stat().st_size
    assert not world.m4a("Song").exists()


def test_success_when_already_present(world):
    world.put("Song.m4a")
    world.put("Song.mp3", b"older")
    world.gamdl["Song"] = "exists"
    code, output = world.run("Artist - Song")
    assert_complete(code, output)


def test_skipping_line_after_a_good_download_is_success(world):
    world.gamdl["Song"] = "flat_filter"
    code, output = world.run("Artist - Song")
    assert_complete(code, output)


def test_success_convert_only(world):
    world.put("Old.m4a")
    code, output = world.invoke("--convert-only", "-o", str(world.out))
    assert_complete(code, output)
    assert (world.out / "Artist" / "Old.mp3").exists()


@pytest.mark.parametrize("convert_only", [False, True])
def test_alac_rerun_leaves_the_alac_file_alone(world, convert_only):
    args = ("-f", "alac", "--cleanup")
    assert_complete(*world.run("Artist - Song", args=args))
    alac = world.m4a("Song (ALAC)")
    alac.write_bytes(b"first run")
    if convert_only:
        code, output = world.invoke("--convert-only", "-o", str(world.out), *args)
    else:
        code, output = world.run("Artist - Song", args=args)
    assert_complete(code, output)
    assert alac.read_bytes() == b"first run"
    assert not list(world.out.rglob("*(ALAC) (ALAC)*"))


def test_nothing_to_do(world):
    code, output = world.run("# just a comment")
    assert_complete(code, output)


def test_reads_a_database_written_by_gamdl(world, monkeypatch):
    """Contract: gamdl's Database records an absolute path, even for a relative root."""
    monkeypatch.chdir(world.root)
    code, output = world.run("Artist - Song", output_dir="out")
    assert_complete(code, output)
    assert world.m4a("Song").with_suffix(".mp3").exists()
