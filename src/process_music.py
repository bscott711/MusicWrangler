#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
A master script to find, download, and/or convert music in parallel.

This script can use multiple processes to speed up both the download
and conversion phases.
"""

import argparse
import os
import re
import sqlite3
import subprocess
import tempfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import requests

ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")


def _tail(*streams: str | None, limit: int = 300) -> str:
    """Joins process output, strips color codes, and keeps the last `limit` chars."""
    text = ANSI_ESCAPE.sub("", "\n".join(s or "" for s in streams)).strip()
    return text[-limit:] or "no output"


def _non_empty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


# format -> (codec, extension, quality flags, ffmpeg muxer)
CODECS = {
    "mp3": ("libmp3lame", ".mp3", ["-q:a", "2"], "mp3"),
    "flac": ("flac", ".flac", [], "flac"),
    "alac": ("alac", ".m4a", [], "ipod"),
}


def converted_path(m4a_file: Path, audio_format: str) -> Path:
    """Where the file for `m4a_file` ends up in `audio_format`."""
    if audio_format == "m4a":
        return m4a_file
    output_file = m4a_file.with_suffix(CODECS[audio_format][1])
    if output_file == m4a_file:  # ALAC is also .m4a
        if m4a_file.stem.endswith(" (ALAC)"):  # it is its own ALAC output
            return m4a_file
        return m4a_file.with_name(f"{m4a_file.stem} (ALAC).m4a")
    return output_file


@dataclass
class Track:
    """A requested track: a list line, or with --convert-only an .m4a file."""

    name: str
    source: Path | None = None  # its downloaded .m4a
    problem: str | None = None  # why the download didn't succeed


# --- Worker Functions (for parallel execution) ---

def _title_match_score(track_name: str, query: str, whole_words: bool = False) -> int:
    """
    Scores how well a track title matches the query (3 exact, 2 prefix,
    1 substring, 0 none). With whole_words, prefix/substring matches must end
    on a word boundary, so "Change" does not match "Changes".
    """
    a = (track_name or "").strip().lower()
    b = (query or "").strip().lower()
    if not a or not b:
        return 0
    if a == b:
        return 3
    if whole_words:
        short, long_ = sorted((a, b), key=len)
        if long_.startswith(short) and not long_[len(short)].isalnum():
            return 2
        if short is b and re.search(rf"(?<!\w){re.escape(b)}(?!\w)", a):
            return 1
        return 0
    if a.startswith(b) or b.startswith(a):
        return 2
    if b in a:
        return 1
    return 0


def find_track_url(
    artist: str, title: str, clean: bool = False, explicit_fallback: bool = False
) -> str | None:
    """
    Resolves an Artist/Title pair to an Apple Music track URL by searching
    for the artist first, then matching the title within *that artist's*
    own catalog. A plain combined "Artist - Title" search silently returns
    the wrong recording whenever the artist name collides with a common
    word or another artist of the same name — confirmed for real: "Lit -
    My Own Worst Enemy" resolved to Casting Crowns' song of the same title,
    because "Lit" collides with 9+ other artists plus the slang word.
    Mirrors downbeat's apple.service.js searchAppleByArtistAndTrack, which
    fixed the identical problem for Tier 2's own search box.

    With clean=True, tracks Apple flags as explicit are skipped, so a
    "cleaned" or unflagged edition is used instead (or nothing, if none
    exists). The artist lookup is capped at 200 tracks and can miss cleaned
    editions of big catalogs, so a song search is merged in for that case,
    restricted to tracks whose credited artists include `artist` as a word.
    With explicit_fallback too, an explicit version is used when no clean one
    matches, for --censor to clean up after download.
    """
    try:
        artist_resp = requests.get(
            "https://itunes.apple.com/search",
            params={
                "term": artist,
                "entity": "musicArtist",
                "attribute": "artistTerm",
                "limit": 10,
            },
            timeout=15,
        )
        artist_resp.raise_for_status()
        artist_results = artist_resp.json().get("results", [])
    except requests.exceptions.RequestException:
        return None

    normalized_artist = artist.strip().lower()
    exact_matches = [
        a for a in artist_results
        if (a.get("artistName") or "").strip().lower() == normalized_artist
    ]
    candidate_artists = (exact_matches or artist_results)[:3]

    all_tracks = []
    for candidate in candidate_artists:
        artist_id = candidate.get("artistId")
        if not artist_id:
            continue
        try:
            lookup_resp = requests.get(
                "https://itunes.apple.com/lookup",
                params={"id": artist_id, "entity": "song", "limit": 200},
                timeout=15,
            )
            lookup_resp.raise_for_status()
            all_tracks.extend(
                r
                for r in lookup_resp.json().get("results", [])
                if r.get("wrapperType") == "track"
            )
        except requests.exceptions.RequestException:
            continue

    if clean:
        credited = re.compile(rf"(?<!\w){re.escape(normalized_artist)}(?!\w)")
        try:
            search_resp = requests.get(
                "https://itunes.apple.com/search",
                params={
                    "term": f"{artist} {title}",
                    "entity": "song",
                    "media": "music",
                    "limit": 50,
                },
                timeout=15,
            )
            search_resp.raise_for_status()
            all_tracks.extend(
                r for r in search_resp.json().get("results", [])
                if credited.search((r.get("artistName") or "").lower())
            )
        except requests.exceptions.RequestException:
            pass
        clean_tracks = [
            t for t in all_tracks if t.get("trackExplicitness") != "explicit"
        ]
        candidate_sets = (
            [clean_tracks, all_tracks] if explicit_fallback else [clean_tracks]
        )
    else:
        candidate_sets = [all_tracks]

    for tracks in candidate_sets:
        scored = [
            (_title_match_score(t.get("trackName", ""), title, whole_words=clean), t)
            for t in tracks
        ]
        scored = [s for s in scored if s[0] > 0]
        if scored:
            scored.sort(key=lambda s: s[0], reverse=True)
            return scored[0][1].get("trackViewUrl")
    return None


def download_one_song(
    line: str,
    output_dir: Path,
    ignore_gamdl_config: bool = False,
    clean: bool = False,
    explicit_fallback: bool = False,
) -> tuple[str, str, Path | None]:
    """
    Worker task that processes a single line from the song list.
    Searches for the URL and calls gamdl.
    Returns a status, a message and the track's file, if gamdl named one.
    """
    if " - " not in line:
        return "skipped", f"Invalid format: {line}", None

    artist, title = line.split(" - ", 1)
    artist, title = artist.strip(), title.strip()
    search_term = f"{artist} - {title}"

    url = find_track_url(artist, title, clean, explicit_fallback)
    if not url:
        kind = "clean version" if clean else "match"
        message = f"No {kind} of '{search_term}' found on Apple Music."
        return "not_found", message, None

    # gamdl doesn't print where it saved a file, but records it in its database,
    # so each run gets its own.
    with tempfile.TemporaryDirectory() as temp_dir:
        database = Path(temp_dir) / "gamdl.sqlite"
        # ignore_gamdl_config passes --no-config-file, for machines where
        # ~/.gamdl/config.ini was generated with the wrapper enabled.
        try:
            cmd = ["gamdl"]
            if ignore_gamdl_config:
                cmd.append("--no-config-file")
            cmd += [
                "--output-path", str(output_dir),
                "--database-path", str(database),
                "--synced-lyrics-format", "ttml", url,
            ]
            result = subprocess.run(
                cmd, check=True, capture_output=True, text=True,
                stdin=subprocess.DEVNULL,  # gamdl prompts (e.g. missing cookies.txt)
            )
        except subprocess.CalledProcessError as e:
            error = _tail(e.stdout, e.stderr)
            return "fail", f"gamdl failed for '{search_term}'. Error: {error}", None
        except FileNotFoundError:
            message = "gamdl command not found. Please ensure it is installed."
            return "fail", message, None

        # gamdl exits 0 even when a download fails, so check its own summary line.
        output = ANSI_ESCAPE.sub("", result.stdout + result.stderr)
        summary = re.search(r"Finished with (\d+) error\(s\)", output)
        if not summary or int(summary.group(1)) > 0:
            error = _tail(output)
            return "fail", f"gamdl failed for '{search_term}'. Error: {error}", None
        path = _downloaded_path(database, output)

    # Nor are skipped tracks counted as errors, so only the file itself will do.
    if path and _non_empty(path):
        return "success", f"Successfully downloaded '{search_term}'.", path
    if path and path.is_file():
        message = f"Empty file for '{search_term}': delete '{path}' and rerun."
        return "fail", message, path
    expected = f" (expected '{path}')" if path else ""
    return (
        "fail",
        f"gamdl saved no file for '{search_term}'{expected}. "
        f"gamdl said: {_gamdl_reason(output)}",
        path,
    )


def _downloaded_path(database: Path, output: str) -> Path | None:
    """The file gamdl recorded in `database`, or reported as already existing."""
    if database.is_file():
        with closing(sqlite3.connect(database)) as connection:
            row = connection.execute("SELECT path FROM media").fetchone()
        if row:
            return Path(row[0])
    existing = re.search(r"Media file already exists: (.+)", output)
    return Path(existing.group(1).rstrip("\r")) if existing else None


def _gamdl_reason(output: str) -> str:
    """gamdl's skip and error lines, or else the end of its output."""
    reasons = [
        line
        for line in output.splitlines()
        if re.search(r'Skipping "|\[(ERROR|CRITICAL)', line)
    ]
    return _tail("\n".join(reasons) or output)


def convert_one_file(
    m4a_file: Path, base_dir: Path, audio_format: str, cleanup: bool
) -> tuple[str, str]:
    """
    Worker task that converts a single M4A file to the target format.
    Returns a status and a message.
    """
    codec, _, quality_flags, muxer = CODECS[audio_format]
    output_file = converted_path(m4a_file, audio_format)
    name = m4a_file.relative_to(base_dir)

    if _non_empty(output_file):
        return "skipped", f"'{name}' already converted."

    # ffmpeg writes to a .part file, so a failed or interrupted run never leaves
    # something that looks converted. The pid keeps overlapping runs apart.
    part_file = output_file.with_name(f"{output_file.name}.{os.getpid()}.part")
    command = [
        "ffmpeg", "-nostdin", "-y", "-i", str(m4a_file), "-c:v", "copy",
        "-c:a", codec, *quality_flags, "-hide_banner", "-loglevel", "error",
        "-f", muxer, str(part_file),
    ]
    try:
        try:
            subprocess.run(command, check=True, capture_output=True, text=True)
        except FileNotFoundError:
            return "fail", "ffmpeg command not found. Please ensure it is installed."
        if not _non_empty(part_file):
            return "fail", f"ffmpeg wrote no output for '{name}'."
        os.replace(part_file, output_file)
    except subprocess.CalledProcessError as e:
        # Another run may have converted and removed the source in the meantime.
        if not m4a_file.exists() and _non_empty(output_file):
            return "skipped", f"'{name}' already converted."
        return "fail", f"ffmpeg failed for '{name}'. Error: {e.stderr}"
    finally:
        part_file.unlink(missing_ok=True)

    if cleanup:
        try:
            m4a_file.unlink(missing_ok=True)
        except OSError as e:
            message = f"Converted '{name}', but couldn't remove the original: {e}"
            return "success", message
        return "success", f"Converted '{name}' and removed original."
    return "success", f"Converted '{name}'."


# --- Main Orchestration Functions ---

def read_song_list(file_path: Path) -> list[str]:
    with file_path.open("r", encoding="utf-8") as f:
        return [
            line.strip()
            for line in f
            if line.strip() and not line.strip().startswith("#")
        ]


def download_phase(
    lines: list[str],
    output_dir: Path,
    num_workers: int,
    ignore_gamdl_config: bool = False,
    clean: bool = False,
    explicit_fallback: bool = False,
) -> list[Track]:
    """Phase 1: Downloads songs in parallel. Returns a Track per line."""
    print("=" * 50)
    print(f"PHASE 1: DOWNLOADING SONGS (using up to {num_workers} workers)")
    print("=" * 50)

    with ProcessPoolExecutor(max_workers=num_workers) as executor:
        # Submit all tasks to the executor
        future_to_line = {
            executor.submit(
                download_one_song,
                line,
                output_dir,
                ignore_gamdl_config,
                clean,
                explicit_fallback,
            ): line
            for line in lines
        }
        tracks = {}
        for future in as_completed(future_to_line):
            line = future_to_line[future]
            try:
                status, message, path = future.result()
            except Exception as e:
                status, path = "fail", None
                message = f"Download of '{line}' crashed: {e!r}"
            print(f"[{status.upper()}] {message}")
            problem = None if status == "success" else message
            tracks[future] = Track(line, path, problem)
    ordered = [tracks[future] for future in future_to_line]
    _use_directory_paths(ordered, output_dir)
    return ordered


def _file_id(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino


def _use_directory_paths(tracks: list[Track], directory: Path) -> None:
    """
    gamdl may spell a path differently (symlinks, letter case, Unicode form), so
    swaps each for the one later phases get from globbing `directory`.
    """
    found = {_file_id(f): f for f in directory.glob("**/*.m4a") if f.exists()}
    for track in tracks:
        if track.source and track.source.exists():
            track.source = found.get(_file_id(track.source), track.source)


def censor_phase(
    directory: Path, converting: bool
) -> tuple[dict[Path, str], dict[Path, Path]]:
    """
    Makes clean edits of downloaded tracks with explicit lyrics (see
    censor_track), one at a time since the models are large. Returns the files
    that couldn't be censored (with why), so they're kept out of conversion
    instead of reaching the library explicit, and the clean edit of each
    censored file.
    """
    from censor_track import (
        CLEAN_SUFFIX,
        Models,
        censor_file,
        describe_windows,
        explicit_regex,
    )

    print("\n" + "=" * 50)
    print("CENSORING EXPLICIT LYRICS")
    print("=" * 50)

    m4a_files = sorted(
        f
        for f in directory.glob("**/*.m4a")
        if not f.stem.endswith(CLEAN_SUFFIX.strip())
    )
    rx, models, failed, edits = explicit_regex(), Models(), {}, {}
    for m4a_file in m4a_files:
        name = m4a_file.relative_to(directory)
        try:
            # Lossless intermediate when a conversion follows, to avoid a second
            # lossy generation.
            result = censor_file(
                m4a_file, rx=rx, models=models, replace=True, lossless=converting
            )
        except Exception as e:
            failed[m4a_file] = f"couldn't be censored: {e}"
            outcome = (
                "leaving it unconverted"
                if converting
                else "the explicit original is still in place"
            )
            print(f"[FAIL] Couldn't censor '{name}'; {outcome}. Error: {e}")
            continue
        if result.status == "censored":
            edits[m4a_file] = result.output
            print(
                f"[CENSORED] '{name}' -> '{result.output.name}' "
                f"(vocals removed at {describe_windows(result.windows)})"
            )
        for note in result.notes:
            print(f"[NOTE] '{name}': {note}")
    print(f"Checked {len(m4a_files)} file(s); censored {len(edits)}.")
    return failed, edits


def conversion_phase(
    directory: Path,
    audio_format: str,
    cleanup: bool,
    num_workers: int,
    skip: set[Path] = frozenset(),
) -> dict[Path, str]:
    """Phase 2: Converts M4A files in parallel. Returns the failures, with why."""
    print("\n" + "=" * 50)
    print(
        f"PHASE 2: CONVERTING TO {audio_format.upper()} "
        f"(using up to {num_workers} workers)"
    )
    print("=" * 50)

    if audio_format == "m4a":
        print("Target format is M4A, no conversion necessary.")
        return {}

    m4a_files = [f for f in directory.glob("**/*.m4a") if f not in skip]
    if skip:
        print(f"Not converting {len(skip)} file(s) that couldn't be censored.")
    if not m4a_files:
        print(f"No .m4a files found in '{directory.resolve()}' to convert.")
        return {}

    print(f"Found {len(m4a_files)} .m4a file(s) for conversion.")
    with ProcessPoolExecutor(max_workers=num_workers) as executor:
        future_to_file = {
            executor.submit(
                convert_one_file, m4a_file, directory, audio_format, cleanup
            ): m4a_file
            for m4a_file in m4a_files
        }
        failed = {}
        for future in as_completed(future_to_file):
            m4a_file = future_to_file[future]
            try:
                status, message = future.result()
            except Exception as e:
                name = m4a_file.relative_to(directory)
                status, message = "fail", f"Conversion of '{name}' crashed: {e!r}"
            print(f"[{status.upper()}] {message}")
            if status == "fail":
                failed[m4a_file] = message
    return failed


# --- Final check ---

def check_track(
    track: Track,
    audio_format: str,
    censor_failed: dict[Path, str],
    edits: dict[Path, Path],
    conversion_failed: dict[Path, str],
) -> str | None:
    """Why `track` isn't complete, or None if its final file is on disk."""
    if track.problem:
        return track.problem
    if track.source in censor_failed:
        return censor_failed[track.source]
    source = edits.get(track.source, track.source)
    if source in conversion_failed:
        return conversion_failed[source]
    output_file = converted_path(source, audio_format)
    return None if _non_empty(output_file) else f"No output file at '{output_file}'."


def print_summary(
    tracks: list[Track],
    directory: Path,
    audio_format: str,
    censor_failed: dict[Path, str],
    edits: dict[Path, Path],
    conversion_failed: dict[Path, str],
) -> bool:
    """Lists what didn't complete. Returns True if everything did."""
    print("\n" + "=" * 50)
    print("SUMMARY")
    print("=" * 50)

    incomplete, names_by_file, claimed = [], {}, set()
    for track in tracks:
        problem = check_track(
            track, audio_format, censor_failed, edits, conversion_failed
        )
        if problem:
            incomplete.append((track.name, problem))
        if track.source:
            claimed |= {track.source, edits.get(track.source)}
            names_by_file.setdefault(track.source, []).append(track.name)

    # Files that were already in the folder belong to no track; list failures too.
    others = [
        (str(path.relative_to(directory)), problem)
        for path, problem in {**censor_failed, **conversion_failed}.items()
        if path not in claimed
    ]
    total = len(tracks) + len(others)
    incomplete += others

    print(f"{total - len(incomplete)} of {total} track(s) completed.")
    for name, problem in incomplete:
        print(f"[INCOMPLETE] {name}: {' '.join(problem.splitlines())}")
    for path, names in names_by_file.items():
        if len(names) > 1:
            quoted = ", ".join(f"'{name}'" for name in names)
            print(f"[NOTE] {quoted} resolved to the same file: '{path}'")
    return not incomplete


def main():
    """Parses arguments and orchestrates the process."""
    # Default worker counts
    cpu_count = os.cpu_count() or 1
    default_dl_workers = 4

    parser = argparse.ArgumentParser(
        description=(
            "A master script to find, download, and/or convert music in parallel."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument(
        "-l",
        "--list-file",
        help="Path to the text file with 'Artist - Title' per line.",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        default=".",
        help="Directory to download and/or convert music in.",
    )
    parser.add_argument(
        "-f",
        "--format",
        default="mp3",
        choices=["mp3", "flac", "alac", "m4a"],
        help="Target audio format. 'm4a' skips conversion.",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="Delete original M4A files after successful conversion.",
    )
    parser.add_argument(
        "--convert-only",
        action="store_true",
        help="Skip the download phase and only convert existing files.",
    )
    parser.add_argument(
        "--download-workers",
        type=int,
        default=default_dl_workers,
        help="Number of parallel download processes.",
    )
    parser.add_argument(
        "--convert-workers",
        type=int,
        default=cpu_count,
        help="Number of parallel conversion processes.",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help=(
            "Only download non-explicit (clean/cleaned) versions; songs with none are "
            "reported as not found."
        ),
    )
    parser.add_argument(
        "--censor",
        action="store_true",
        help=(
            "Make clean edits of tracks with explicit lyrics by removing the vocals "
            "under each explicit word (needs: uv sync --extra censor). With --clean, "
            "falls back to the explicit version when no clean one exists."
        ),
    )
    parser.add_argument(
        "--ignore-gamdl-config",
        action="store_true",
        help=(
            "Run gamdl with --no-config-file, ignoring ~/.gamdl/config.ini (use if it "
            "was generated with the wrapper enabled)."
        ),
    )
    args = parser.parse_args()

    if args.censor:
        from censor_track import missing_dependencies
        if missing := missing_dependencies():
            parser.error(
                f"--censor needs {', '.join(missing)}; "
                "install with: uv sync --extra censor"
            )

    lines = []
    if not args.convert_only:
        if not args.list_file:
            parser.error("--list-file is required unless --convert-only is used.")
        try:
            lines = read_song_list(Path(args.list_file))
        except OSError as e:
            parser.error(f"can't read the list file: {e}")

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if args.convert_only:
        tracks = [
            Track(str(f.relative_to(output_dir)), f)
            for f in sorted(output_dir.glob("**/*.m4a"))
        ]
    else:
        tracks = download_phase(
            lines,
            output_dir,
            args.download_workers,
            args.ignore_gamdl_config,
            args.clean,
            args.censor,
        )

    censor_failed, edits = (
        censor_phase(output_dir, converting=args.format != "m4a")
        if args.censor
        else ({}, {})
    )
    conversion_failed = conversion_phase(
        output_dir,
        args.format,
        args.cleanup,
        args.convert_workers,
        set(censor_failed),
    )

    if not print_summary(
        tracks, output_dir, args.format, censor_failed, edits, conversion_failed
    ):
        raise SystemExit(3)

    print("\n" + "=" * 50)
    print("All processes complete.")
    print("=" * 50)


if __name__ == "__main__":
    main()
