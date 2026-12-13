import os
import stat
import zipfile
from pathlib import Path

import httpx
import pytest
import respx

from hakobiya.db import DB
from hakobiya.processor import Processor
from hakobiya.qbit import QBit, QBitError
from hakobiya.worker import Worker

CUE = 'FILE "game.bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n'


@pytest.fixture
def env(tmp_path):
    data = tmp_path / "data"
    lib = data / "media" / "romm_library" / "roms"
    lib.mkdir(parents=True)
    # Stand-in chdman: checks its arguments and writes the output file.
    fake = tmp_path / "chdman"
    fake.write_text('#!/bin/sh\nset -e\nwhile [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift;; esac; shift; done\n'
                    'echo "$0 $*" > /dev/null; printf CHD > "$out"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return data, lib, Processor(data, lib, min_free_tb=0, chdman=str(fake))


def put(data: Path, rel: str, members: dict[str, bytes] | None = None, raw: bytes = b"rom") -> str:
    path = data / "torrents" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if members is None:
        path.write_bytes(raw)
    else:
        with zipfile.ZipFile(path, "w") as z:
            for name, content in members.items():
                z.writestr(name, content)
    return rel


def test_cartridge_zips_are_hardlinked_and_never_overwritten(env):
    data, lib, p = env
    rel = put(data, "Minerva_Myrient/No-Intro/Nintendo - Family Computer Disk System (FDS)/Zelda (Japan).zip")
    out = p.run(1, rel, "fds")
    assert out.state == "done" and Path(out.target) == lib / "fds" / "Zelda (Japan).zip"
    assert os.stat(out.target).st_ino == os.stat(data / "torrents" / rel).st_ino
    assert p.run(2, rel, "fds").state == "exists"


def test_cd_discs_become_chds_in_a_game_folder_with_an_m3u(env):
    data, lib, p = env
    for d in (2, 1):
        rel = put(data, f"Minerva_Myrient/Redump/Sony - PlayStation/Aconcagua (Japan) (Disc {d}).zip",
                  {f"Aconcagua (Japan) (Disc {d}).cue": CUE.encode(), "game.bin": b"\0" * 10})
        out = p.run(10 + d, rel, "psx")
        assert out.state == "done", out
    folder = lib / "psx" / "Aconcagua (Japan)"
    assert sorted(x.name for x in folder.iterdir()) == ["Aconcagua (Japan) (Disc 1).chd", "Aconcagua (Japan) (Disc 2).chd",
                                                         "Aconcagua (Japan).m3u"]
    assert (folder / "Aconcagua (Japan).m3u").read_text() == "Aconcagua (Japan) (Disc 1).chd\nAconcagua (Japan) (Disc 2).chd\n"
    assert not any((data / "torrents" / ".hakobiya-tmp").iterdir())          # temp files cleaned up


def test_lettered_discs_share_a_folder_in_order(env):
    data, lib, p = env
    for i, d in enumerate("CAB"):
        rel = put(data, f"Minerva_Myrient/Redump/Sega - Saturn/Game (Japan) (Disc {d}).zip",
                  {f"Game (Japan) (Disc {d}).cue": CUE.encode(), "game.bin": b"\0" * 10})
        assert p.run(20 + i, rel, "psx").state == "done"
    folder = lib / "psx" / "Game (Japan)"
    assert (folder / "Game (Japan).m3u").read_text() == "".join(f"Game (Japan) (Disc {d}).chd\n" for d in "ABC")

def test_single_disc_and_psp_go_flat(env):
    data, lib, p = env
    rel = put(data, "Minerva_Myrient/Redump/Sony - PlayStation Portable/Clannad (Japan).zip", {"Clannad (Japan).iso": b"iso"})
    out = p.run(3, rel, "psp")
    assert out.state == "done" and Path(out.target) == lib / "psp" / "Clannad (Japan).chd"


@pytest.mark.parametrize("image, command", [("iso", "createdvd"), ("cue", "createcd"), ("CUE", "createcd")])
def test_playstation_2_games_come_on_dvd_or_cd(env, tmp_path, image, command):
    data, lib, p = env
    asked = tmp_path / "asked"
    p.chdman = str(tmp_path / "noting")
    Path(p.chdman).write_text(f'#!/bin/sh\necho "$*" > "{asked}"\nexec "{tmp_path / "chdman"}" "$@"\n')
    Path(p.chdman).chmod(0o755)
    rel = put(data, "Minerva_Myrient/Redump/Sony - PlayStation 2/Fantavision (Japan).zip",
              {f"Fantavision (Japan).{image}": CUE.encode(), "Fantavision (Japan).bin": b"\0" * 10})
    out = p.run(5, rel, "ps2")
    assert out.state == "done" and (lib / "ps2" / "Fantavision (Japan).chd").exists(), out
    assert asked.read_text().split()[0] == command and f"(Japan).{image}" in asked.read_text()


def test_3ds_is_extracted(env):
    data, lib, p = env
    rel = put(data, "Minerva_Myrient/No-Intro/Nintendo - Nintendo 3DS (Decrypted)/Gyakuten Saiban 5 (Japan).zip",
              {"Gyakuten Saiban 5 (Japan).3ds": b"NCSD" * 10})
    out = p.run(4, rel, "3ds")
    assert out.state == "done" and (lib / "3ds" / "Gyakuten Saiban 5 (Japan).3ds").read_bytes() == b"NCSD" * 10


def test_gamecube_rvz_is_extracted(env):
    data, lib, p = env
    base = "Minerva_Myrient/Redump/Nintendo - GameCube - NKit RVZ [zstd-19-128k]"
    rel = put(data, f"{base}/Paper Mario RPG (Japan).zip", {"Paper Mario RPG (Japan).rvz": b"RVZ\x01"})
    out = p.run(6, rel, "ngc")
    assert out.state == "done" and (lib / "ngc" / "Paper Mario RPG (Japan).rvz").read_bytes() == b"RVZ\x01"
    for disc in (1, 2):
        name = f"Tales of Symphonia (Japan) (Disc {disc})"
        assert p.run(6 + disc, put(data, f"{base}/{name}.zip", {f"{name}.rvz": b"RVZ"}), "ngc").state == "done"
    game = lib / "ngc" / "Tales of Symphonia (Japan)"
    assert (game / "Tales of Symphonia (Japan).m3u").read_text().splitlines() == [
        "Tales of Symphonia (Japan) (Disc 1).rvz", "Tales of Symphonia (Japan) (Disc 2).rvz"]


def test_problems_are_reported_not_hidden(env):
    data, lib, p = env
    assert p.run(5, "x.zip", None).state == "needs_rule"
    assert p.run(6, "missing.zip", "psx").state == "failed"
    rel = put(data, "Minerva_Myrient/Redump/Sony - PlayStation/Empty (Japan).zip", {"readme.txt": b"x"})
    out = p.run(7, rel, "psx")
    assert out.state == "failed" and "no .cue" in out.note
    p.min_free_tb = 10 ** 6
    rel = put(data, "Minerva_Myrient/Redump/Sony - PlayStation/Big (Japan).zip", {"Big (Japan).cue": CUE.encode()})
    assert p.run(8, rel, "psx").state == "waiting_space"


def test_a_playlist_is_only_written_for_a_filed_disc_and_never_over_someone_elses(env):
    data, lib, p = env
    folder = lib / "psx" / "Game (Japan)"
    folder.mkdir(parents=True)
    playlist = folder / "Game (Japan).m3u"
    playlist.write_text("Game (Japan) (Disc 1).cue\nGame (Japan) (Disc 2).cue\n")
    rel = [put(data, f"a/Game (Japan) (Disc {d}).zip", {"g.cue": CUE.encode()}) for d in (1, 2)]
    assert p.run(1, rel[0], "psx").state == "done"
    assert playlist.read_text().endswith("(Disc 2).cue\n")
    playlist.unlink()
    good, p.chdman = p.chdman, "false"
    assert p.run(2, rel[1], "psx").state == "failed" and not playlist.exists()
    p.chdman = good
    assert p.run(2, rel[1], "psx").state == "done"
    assert playlist.read_text().splitlines() == ["Game (Japan) (Disc 1).chd", "Game (Japan) (Disc 2).chd"]


def test_a_damaged_or_encrypted_zip_fails_its_job(env):
    data, lib, p = env
    rel = put(data, "a/Bad (Japan).zip")
    path = data / "torrents" / rel
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("g.cue", CUE * 50)
    whole = path.read_bytes()
    damaged = bytearray(whole)
    damaged[36:38] = b"\xff\xff"                                            # inside the packed data
    encrypted = bytearray(whole)
    encrypted[6] |= 1                                                        # the flag, in both of the zip's headers
    encrypted[whole.index(b"PK\x01\x02") + 8] |= 1
    for data_ in (damaged, encrypted):
        path.write_bytes(data_)
        assert p.run(1, rel, "psx").state == "failed"


def test_a_move_cut_short_leaves_nothing_under_the_games_name(env, monkeypatch):
    data, lib, p = env
    rel = put(data, "a/Solo (Japan).zip", {"g.cue": CUE.encode()})

    def cut_short(src, dst, *a, **kw):                                       # another file system: a copy, then killed
        Path(dst).write_bytes(b"C")
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr("hakobiya.processor.shutil.move", cut_short)
        with pytest.raises(KeyboardInterrupt):
            p.run(1, rel, "psx")
    out = p.run(1, rel, "psx")
    assert out.state == "done" and Path(out.target).read_bytes() == b"CHD"
    assert [x.name for x in (lib / "psx").iterdir()] == ["Solo (Japan).chd"]


class FakeQ:
    def __init__(self, files):
        self.files = files

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    async def get(self, path, **kw):
        return self.files


async def test_worker_files_finished_downloads_and_asks_romm_to_scan(env, tmp_path):
    data, lib, p = env
    rel = put(data, "Minerva_Myrient/No-Intro/Nintendo - Family Computer Disk System (FDS)/Zelda (Japan).zip")
    db = DB(":memory:")
    db.execute("INSERT INTO sets(name, href, source, platform) VALUES (?,?,?,?)",
               ("No-Intro - Nintendo - Family Computer Disk System (FDS)", "x", "No-Intro",
                "Nintendo - Family Computer Disk System (FDS)"))
    db.execute("INSERT INTO jobs(set_name, idx, path, size, infohash, state, created_at, updated_at)"
               " VALUES (?,?,?,?,?, 'sent', 'now', 'now')",
               ("No-Intro - Nintendo - Family Computer Disk System (FDS)", 1, rel, 3, "h"))
    files = [{"name": rel, "progress": 0.5, "priority": 1}]
    w = Worker(db, p, lambda: FakeQ(files), "http://romm", "tok")
    with respx.mock() as router:
        scan = router.post("http://romm/api/tasks/scan").mock(return_value=httpx.Response(200, json={}))
        await w.tick()
        assert db.one("SELECT state FROM jobs")["state"] == "downloading" and not scan.called
        files[0]["progress"] = 1
        await w.tick()
        assert db.one("SELECT state FROM jobs")["state"] == "done"
        assert (lib / "fds" / "Zelda (Japan).zip").exists()
        assert scan.calls[0].request.headers["authorization"] == "Bearer tok"
        assert b'"platform_fs_slugs":["fds"]' in scan.calls[0].request.content.replace(b" ", b"")


def test_wii_rvz_is_extracted(env):
    data, lib, p = env
    base = "Minerva_Myrient/Redump/Nintendo - Wii - NKit RVZ [zstd-19-128k]"
    rel = put(data, f"{base}/Made Up Game (Japan).zip", {"Made Up Game (Japan).rvz": b"RVZ\x01"})
    out = p.run(7, rel, "wii")
    assert out.state == "done" and (lib / "wii" / "Made Up Game (Japan).rvz").read_bytes() == b"RVZ\x01"


FDS_SET = "No-Intro - Nintendo - Family Computer Disk System (FDS)"


def worker_db(*jobs) -> DB:
    """A database with jobs (path, infohash, state) of one set."""
    db = DB(":memory:")
    db.execute("INSERT INTO sets(name, href, source, platform) VALUES (?, 'x', 'No-Intro', ?)",
               (FDS_SET, FDS_SET.removeprefix("No-Intro - ")))
    for i, (path, h, state) in enumerate(jobs):
        db.execute("INSERT INTO jobs(set_name, idx, path, size, infohash, state, created_at, updated_at)"
                   " VALUES (?,?,?,3,?,?, 'now', 'now')", (FDS_SET, i, path, h, state))
    return db


def qbit_with(torrents: dict, broken=()):
    """qBittorrent with these torrents (hash -> files), answering 404 for the files of one it doesn't have."""
    def handle(request):
        path, h = request.url.path.removeprefix("/api/v2/"), request.url.params.get("hash") or request.url.params.get("hashes")
        if h in broken:
            return httpx.Response(500)
        if path == "torrents/info":
            return httpx.Response(200, json=[{"hash": x} for x in torrents if h in (None, x)])
        if path == "torrents/files":
            return httpx.Response(200, json=torrents[h]) if h in torrents else httpx.Response(404)
        return httpx.Response(204)
    return lambda: QBit("http://qbit", "u", "p", httpx.AsyncClient(transport=httpx.MockTransport(handle)))


@pytest.mark.parametrize("broken", [(), ("gone",)])
async def test_one_torrent_that_is_gone_or_broken_does_not_stop_the_others(env, broken):
    data, lib, p = env
    rel = put(data, "Minerva_Myrient/Zelda (Japan).zip")
    db = worker_db(("Minerva_Myrient/Gone (Japan).zip", "gone", "downloading"), (rel, "here", "sent"))
    w = Worker(db, p, qbit_with({"here": [{"name": rel, "progress": 1, "priority": 1}]}, broken))
    if broken:
        with pytest.raises(QBitError):                           # still shown on the Sent page
            await w.tick()
    else:
        await w.tick()
    gone, here = db.all("SELECT * FROM jobs ORDER BY idx")
    assert here["state"] == "done" and (lib / "fds" / "Zelda (Japan).zip").exists()
    assert (gone["state"], gone["note"]) == ("downloading", None)             # gone or not, one look decides nothing


async def test_a_scan_romm_missed_is_asked_for_again(env):
    data, lib, p = env
    db = worker_db((put(data, "Minerva_Myrient/Zelda (Japan).zip"), "here", "ready"))
    w = Worker(db, p, qbit_with({}), "http://romm", "tok")
    with respx.mock() as router:
        scan = router.post("http://romm/api/tasks/scan").mock(return_value=httpx.Response(502))
        with pytest.raises(httpx.HTTPStatusError):
            await w.tick()
        scan.mock(return_value=httpx.Response(200, json={}))
        await Worker(db, p, qbit_with({}), "http://romm", "tok").tick()             # also after a restart
        assert scan.call_count == 2 and b'"fds"' in scan.calls[1].request.content
        await w.tick()
        assert scan.call_count == 2                                                 # once answered, not again


async def test_a_job_fails_only_once_its_torrent_has_been_gone_for_a_while(env):
    data, lib, p = env
    path, now = "Minerva_Myrient/Gone (Japan).zip", [0.0]
    mine, other = {"gone": [{"name": path, "progress": 0.5, "priority": 1}]}, {"other": []}
    there: dict = {}
    db = worker_db((path, "gone", "downloading"))
    w = Worker(db, p, qbit_with(there))
    w.clock = lambda: now[0]

    async def look(at_minute: float, torrents: dict) -> str:
        now[0] = at_minute * 60
        there.clear()
        there.update(torrents)
        await w.tick()
        return db.one("SELECT state FROM jobs")["state"]

    for minute in range(0, 40, 5):                               # still loading after its own restart: lists nothing
        assert await look(minute, {}) == "downloading"
    for minute in (40, 40.1, 40.2, 45, 49):                      # many looks, but not over ten minutes
        assert await look(minute, other) == "downloading"
    assert await look(49.5, mine) == "downloading"               # back again, so the count starts over
    assert await look(50, other) == "downloading"
    assert await look(61, other) == "downloading"                # ten minutes, but only two looks
    assert await look(61.5, {}) == "downloading"                 # restarted once more: starts over too
    assert await look(62, {"gone": [], **other}) == "downloading"          # listed, its files not loaded yet
    assert await look(67, other) == "downloading"
    assert await look(72.5, other) == "failed"
    assert db.one("SELECT note FROM jobs")["note"] == "not in qBittorrent any more"
    db.execute("UPDATE jobs SET state='sent'")                   # Retry: a fresh ten minutes
    assert await look(73, other) == "sent"
