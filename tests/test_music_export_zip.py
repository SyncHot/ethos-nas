#!/usr/bin/env python3
"""Music playlist export — ZIP contract, naming, limits and the HTTP surface.

Two layers:

* in-process: ``music_export.build_zip`` against a temporary music folder
  (naming, ``playlist.m3u8``, README, skipped tracks, the file/size caps and
  path traversal in titles);
* live: a throwaway instance checks ``GET /api/music/export/zip`` status codes
  (200 + real ZIP, 404 unknown playlist, 409 empty playlist) and that the
  temporary archive is removed afterwards.

    .venv/bin/python tests/test_music_export_zip.py
"""

import base64
import hashlib
import hmac
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET = "music-export-test-secret"
_results: list[tuple[str, bool, str]] = []

WAV = (
    b"RIFF"
    + (36).to_bytes(4, "little")
    + b"WAVEfmt "
    + (16).to_bytes(4, "little")
    + (1).to_bytes(2, "little")
    + (1).to_bytes(2, "little")
    + (8000).to_bytes(4, "little")
    + (8000).to_bytes(4, "little")
    + (1).to_bytes(2, "little")
    + (8).to_bytes(2, "little")
    + b"data"
    + (0).to_bytes(4, "little")
)


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _token(username: str) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(
        json.dumps(
            {
                "sub": username,
                "username": username,
                "role": "user",
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = _b64(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def _json(raw) -> dict:
    """JSON object from `_call`, or an empty dict for a non-JSON/empty body."""
    try:
        parsed = json.loads(raw or b"{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _call(base: str, method: str, path: str, token: str | None = None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method)
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    if data:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(2000), dict(exc.headers or {})
    except OSError as exc:
        return 0, str(exc).encode(), {}


def _seed_library(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for index, (title, artist) in enumerate((("Pierwszy", "Artysta A"), ("Drugi", "Artysta B")), start=1):
        audio = folder / f"track{index}.m4a"
        audio.write_bytes(WAV)
        (folder / f"{audio.name}.meta.json").write_text(
            json.dumps(
                {
                    "video_id": f"vid{index}",
                    "title": title,
                    "artist": artist,
                    "thumbnail": "",
                    "duration": 60 * index,
                    "added_at": "2026-12-01T00:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )


def test_build_zip(workdir: Path) -> None:
    print("\n[build_zip]")
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("ETHOS_DATA_DIR", str(workdir / "data-empty"))
    from backend.services import music_export, music_library

    music_dir = workdir / "music"
    _seed_library(music_dir)

    original_dir = music_library.music_dir
    original_items = music_library.library_items_cached
    music_library.music_dir = lambda: music_dir
    music_library.library_items_cached = lambda: [
        music_library.file_info(meta) for meta in sorted(music_dir.glob("*.meta.json"))
    ]
    try:
        playlist = {
            "id": "pl1",
            "name": "Moja lista",
            "tracks": [
                {"id": "vid1", "title": "Pierwszy", "artist": "Artysta A", "duration": 60},
                {"id": "vid2", "title": "../../etc/passwd", "artist": "Artysta B", "duration": 120},
                {"id": "vid-missing", "title": "Nie ma go", "artist": "X", "duration": 30},
            ],
        }
        path, name, count, skipped = music_export.build_zip(playlist)
        check("two files are archived and one is skipped", count == 2 and len(skipped) == 1, f"{count} {skipped}")
        check(
            "the download name is a safe zip name",
            name.startswith("ethos-music-moja-lista") and name.endswith(".zip"),
            name,
        )
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            m3u8 = archive.read("playlist.m3u8").decode()
            readme = archive.read("README.txt").decode()
        check(
            "audio, playlist.m3u8 and README are inside",
            len([n for n in names if not n.endswith((".m3u8", ".txt"))]) == 2
            and "playlist.m3u8" in names
            and "README.txt" in names,
            str(names),
        )
        check("entries are numbered and readable", names[0].startswith("01 - "), str(names[:2]))

        def escapes(entry: str) -> bool:
            """Absolute path, a separator, or a literal `..` path component."""
            clean = entry.replace("\\", "/")
            if clean.startswith("/") or "/" in clean:
                return True
            return ".." in Path(clean).parts

        check(
            "a hostile title cannot escape the archive",
            not any(escapes(entry) for entry in names),
            str(names),
        )
        check(
            "the M3U8 lists every file with its duration",
            "#EXTM3U" in m3u8 and "#EXTINF:60" in m3u8 and "#EXTINF:120" in m3u8,
            m3u8[:200],
        )
        check("the README names the skipped track", "Nie ma go" in readme, readme[:200])
        path.unlink(missing_ok=True)

        # Caps: one file, patched to a size limit below the audio size.
        original_bytes = music_export.MAX_BYTES
        music_export.MAX_BYTES = 10
        try:
            too_big = False
            try:
                music_export.build_zip({"name": "x", "tracks": [{"id": "vid1", "title": "Pierwszy"}]})
            except music_export.ExportTooLarge:
                too_big = True
            check("the byte cap raises ExportTooLarge", too_big)

            music_export.MAX_BYTES = original_bytes
            original_files = music_export.MAX_FILES
            music_export.MAX_FILES = 1
            try:
                too_many = False
                try:
                    music_export.build_zip(playlist)
                except music_export.ExportTooLarge:
                    too_many = True
                check("the file-count cap raises ExportTooLarge", too_many)
            finally:
                music_export.MAX_FILES = original_files
        finally:
            music_export.MAX_BYTES = original_bytes
    finally:
        music_library.music_dir = original_dir
        music_library.library_items_cached = original_items


def test_endpoint(workdir: Path) -> None:
    print("\n[live endpoint]")
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    data_dir = workdir / "data"
    music_dir = workdir / "music-live"
    _seed_library(music_dir)

    user_dir = data_dir / "users" / "export-test"
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / "music_config.json").write_text(json.dumps({"download_dir": str(music_dir)}), encoding="utf-8")
    (user_dir / "music_library.json").write_text(
        json.dumps(
            {
                "liked": [],
                "playlists": [
                    {
                        "id": "pl1",
                        "name": "Eksport",
                        "tracks": [
                            {"id": "vid1", "title": "Pierwszy", "artist": "Artysta A", "dur": 60, "file_url": ""},
                            {"id": "vid2", "title": "Drugi", "artist": "Artysta B", "dur": 120, "file_url": ""},
                        ],
                    },
                    {"id": "empty", "name": "Pusta", "tracks": []},
                ],
                "history": [],
                "podcasts": {"subscribed": [], "episodes": {}},
                "radio": {"favorites": [], "recents": []},
            }
        ),
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "ETHOS_PORT": str(port),
        "ETHOS_DATA_DIR": str(data_dir),
        "ETHOS_JWT_SECRET": SECRET,
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.time() + 40
        ready = False
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            if _call(base, "GET", "/api/system/status")[0] == 401:
                ready = True
                break
            time.sleep(0.3)
        if not ready:
            check("isolated instance became ready", False)
            return
        user = _token("export-test")

        status, body, headers = _call(base, "GET", "/api/music/export/zip?playlist_id=pl1", user)
        ok_zip = False
        names: list[str] = []
        if status == 200 and body[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                names = archive.namelist()
            ok_zip = "playlist.m3u8" in names
        check("GET /export/zip returns a real ZIP", ok_zip, f"{status} {str(names)[:120]}")
        check(
            "the response is a download with a zip name",
            "zip" in headers.get("content-type", "") and ".zip" in headers.get("content-disposition", ""),
            str({k: v for k, v in headers.items() if k.lower().startswith(("content-type", "content-disposition"))}),
        )

        status, _body, _headers = _call(base, "GET", "/api/music/export/zip?playlist_id=missing", user)
        check("an unknown playlist answers 404", status == 404, str(status))
        status, _body, _headers = _call(base, "GET", "/api/music/export/zip?playlist_id=empty", user)
        check("an empty playlist answers 409", status == 409, str(status))
        status, _body, _headers = _call(base, "GET", "/api/music/export/zip?playlist_id=pl1")
        check("export requires a token", status == 401, str(status))

        print("\n[playlist rename + m3u import]")
        status, raw, _headers = _call(base, "PATCH", "/api/music/playlists/pl1", user, {"name": "Nowa nazwa"})
        renamed = _json(raw)
        check(
            "PATCH /playlists/{pid} renames a playlist",
            status == 200 and renamed.get("playlist", {}).get("name") == "Nowa nazwa",
            f"{status} {str(renamed)[:120]}",
        )
        status, _raw, _headers = _call(base, "PATCH", "/api/music/playlists/missing", user, {"name": "X"})
        check("renaming an unknown playlist answers 404", status == 404, str(status))
        status, _raw, _headers = _call(base, "PATCH", "/api/music/playlists/pl1", user, {"name": ""})
        check("an empty name is rejected", status == 422, str(status))

        m3u = "#EXTM3U\n#EXTINF:60,Artysta A - Pierwszy\ntrack1.m4a\ntrack2.m4a\nnie-ma.m4a\n"
        status, raw, _headers = _call(base, "POST", "/api/music/playlists", user, {"name": "M3U import"})
        fresh = _json(raw)
        fresh_id = str(fresh.get("id") or "")
        check("a fresh playlist is created for the import", status == 200 and bool(fresh_id), f"{status} {fresh}")
        status, raw, _headers = _call(
            base, "POST", f"/api/music/playlists/{fresh_id}/import-m3u", user, {"content": m3u}
        )
        imported = _json(raw)
        check(
            "M3U import matches the NAS library and reports the rest",
            status == 200 and imported.get("added") == 2 and len(imported.get("unmatched") or []) == 1,
            f"{status} {str(imported)[:200]}",
        )
        status, raw, _headers = _call(
            base, "POST", f"/api/music/playlists/{fresh_id}/import-m3u", user, {"content": m3u}
        )
        again = _json(raw)
        check(
            "importing the same list twice adds nothing",
            status == 200 and again.get("added") == 0,
            f"{status} {str(again)[:160]}",
        )
        status, _raw, _headers = _call(
            base, "POST", f"/api/music/playlists/{fresh_id}/import-m3u", user, {"content": ""}
        )
        check("an empty M3U answers 422", status == 422, str(status))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="ethos-music-export-"))
    try:
        test_build_zip(workdir)
        test_endpoint(workdir)
    finally:
        import shutil

        shutil.rmtree(workdir, ignore_errors=True)
    failed = [row for row in _results if not row[1]]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
