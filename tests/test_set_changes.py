"""Minerva changing a set that has ticks or sent files: both are about files, not about places in the list."""
from pathlib import Path
from urllib.parse import unquote

import httpx

from hakobiya import minerva as mv
from hakobiya import torrent
from hakobiya.db import DB, SCHEMA

from test_send import FDS, FIX, FakeQBit, make  # noqa: F401 (make is a fixture)

DIR = "Nintendo - Family Computer Disk System (FDS)"
ROOT = f"Minerva_Myrient/No-Intro/{DIR}/"


def bencode(x) -> bytes:
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode()
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(map(bencode, x)) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(x[k]) for k in sorted(x)) + b"e"


def a_set(*games: str) -> bytes:
    return bencode({"info": {"name": "Minerva_Myrient", "piece length": 16384, "pieces": b"\0" * 20,
                             "files": [{"length": 100, "path": ["No-Intro", DIR, f"{g} (Japan).zip"]} for g in games]}})


def change(c, router, data: bytes) -> None:
    """Minerva's index shows a newer date for the set, whose torrent is now `data`."""
    listed = (FIX / "index.html").read_text()
    row = next(r for r in mv.parse_index(listed) if r["name"] == FDS)
    router.get(mv.CDN).mock(return_value=httpx.Response(200, text=listed.replace(row["modified"], "2030-Jan-01 00:00")))
    router.get(url__regex=r".*\(FDS\)\.torrent$").mock(return_value=httpx.Response(200, content=data))
    c.post("/refresh")


def opened(make, fake, data: bytes):
    c, db, router = make(fake)
    router.get(url__regex=r".*\(FDS\)\.torrent$").mock(return_value=httpx.Response(200, content=data))
    assert c.get("/set/" + FDS).status_code == 200
    return c, db, router


def ticked(db) -> list[str]:
    return [r["path"].removeprefix(ROOT) for r in db.all("SELECT path FROM picks JOIN files USING (set_name, idx)")]


def send(c) -> str:
    r = c.post("/send", data={"set": FDS, "back": ""}, follow_redirects=False)
    assert r.status_code == 303
    return unquote(r.headers["location"])


def test_ticks_follow_their_files_when_the_set_changes(make):  # noqa: F811
    new = torrent.parse(a_set("Alpha", "Bravo", "Charlie"))
    fake = FakeQBit(t=new)
    c, db, router = opened(make, fake, a_set("Bravo", "Charlie"))
    c.post("/pick", json={"set": FDS, "idx": [0], "on": True})
    change(c, router, a_set("Alpha", "Bravo", "Charlie"))
    assert "Sent" in send(c)                                    # sent without opening the changed set first
    assert fake.on() == [1]                                     # Bravo, at its new place
    job = db.one("SELECT * FROM jobs")
    assert job["path"] == ROOT + "Bravo (Japan).zip" and job["infohash"] == new.infohash


def test_nothing_is_sent_when_a_ticked_file_left_the_set(make):  # noqa: F811
    fake = FakeQBit(t=torrent.parse(a_set("Alpha", "Charlie")))
    c, db, router = opened(make, fake, a_set("Bravo", "Charlie"))
    c.post("/pick", json={"set": FDS, "idx": [0, 1], "on": True})
    change(c, router, a_set("Alpha", "Charlie"))
    assert "1 ticked file(s) aren't in it any more" in send(c)
    assert not fake.torrents and ticked(db) == ["Charlie (Japan).zip"]
    assert "Sent" in send(c) and fake.on() == [1]


def test_a_page_from_before_the_change_cannot_tick(make):  # noqa: F811
    c, db, router = opened(make, FakeQBit(), a_set("Bravo", "Charlie"))
    old = torrent.parse(a_set("Bravo", "Charlie")).infohash
    assert f'data-torrent="{old}"' in c.get("/set/" + FDS).text
    assert c.post("/pick", json={"set": FDS, "idx": [0], "on": True, "infohash": old}).status_code == 200
    change(c, router, a_set("Alpha", "Bravo", "Charlie"))
    c.get("/set/" + FDS)
    assert c.post("/pick", json={"set": FDS, "idx": [1], "on": True, "infohash": old}).status_code == 409
    assert ticked(db) == ["Bravo (Japan).zip"]


def test_sent_files_stay_known_by_path_and_a_new_one_gets_its_own_row(make):  # noqa: F811
    old, new = torrent.parse(a_set("Bravo", "Charlie")), torrent.parse(a_set("Alpha", "Bravo", "Charlie"))
    c, db, router = opened(make, FakeQBit(t=new), a_set("Bravo", "Charlie"))
    db.execute("INSERT INTO jobs(set_name, idx, path, size, infohash, state, note, created_at, updated_at)"
               " VALUES (?,1,?,100,?,'done','filed','a','a')", (FDS, ROOT + "Charlie (Japan).zip", old.infohash))
    change(c, router, a_set("Alpha", "Bravo", "Charlie"))
    page = c.get("/set/" + FDS).text
    assert 'class="pick" value="1"' in page and 'class="pick" value="2"' not in page      # Charlie was sent, not Bravo
    c.post("/pick", json={"set": FDS, "idx": [1], "on": True})
    assert "Sent" in send(c)
    rows = {r["path"].removeprefix(ROOT): r for r in db.all("SELECT * FROM jobs")}
    assert rows["Bravo (Japan).zip"]["infohash"] == new.infohash and rows["Bravo (Japan).zip"]["state"] == "sent"
    assert rows["Charlie (Japan).zip"]["state"] == "done" and rows["Charlie (Japan).zip"]["infohash"] == old.infohash
    # sent once more from the changed set: the same row, now following the new torrent
    c.post("/pick", json={"set": FDS, "idx": [2], "on": True})
    send(c)
    row = db.one("SELECT * FROM jobs WHERE path LIKE '%Charlie%'")
    assert (row["state"], row["infohash"], row["idx"], row["note"]) == ("sent", new.infohash, 2, None)
    assert db.one("SELECT count(*) n FROM jobs")["n"] == 2


def test_sent_files_survive_the_upgrade(tmp_path, monkeypatch):
    path = tmp_path / "h.db"
    monkeypatch.setattr("hakobiya.db.SCHEMA", SCHEMA[:9])
    db = DB(path)
    for i, (idx, p, state, at) in enumerate([(1, "a.zip", "done", "1"), (2, "b.zip", "failed", "2"),
                                             (3, "a.zip", "sent", "3")], 1):
        db.execute("INSERT INTO jobs(id, set_name, idx, path, size, infohash, state, note, sent_by, created_at, updated_at,"
                   " target) VALUES (?,'s',?,?,5,'h',?,'n','u','c',?,'t')", (i, idx, p, state, at))
    db.conn.close()
    monkeypatch.undo()
    rows = [dict(r) for r in DB(path).all("SELECT * FROM jobs ORDER BY id")]
    assert [(r["id"], r["path"], r["state"]) for r in rows] == [(2, "b.zip", "failed"), (3, "a.zip", "sent")]
    assert rows[0] == {"id": 2, "set_name": "s", "idx": 2, "path": "b.zip", "size": 5, "infohash": "h", "state": "failed",
                       "note": "n", "sent_by": "u", "created_at": "c", "updated_at": "2", "target": "t"}


def test_fetched_packages_survive_the_upgrade(tmp_path, monkeypatch):
    path = tmp_path / "h.db"
    monkeypatch.setattr("hakobiya.db.SCHEMA", SCHEMA[:10])
    db = DB(path)
    for i, (idx, p, at) in enumerate([(1, "a.zip", "1"), (2, "b.zip", "2"), (3, "a.zip", "3")], 1):
        db.execute("INSERT INTO package_manuals(id, set_name, idx, path, size, infohash, state, note, pages, pdf_path,"
                   " asked_by, created_at, updated_at) VALUES (?,'s',?,?,5,'h','ready','n',7,'f.pdf','u','c',?)", (i, idx, p, at))
    db.conn.close()
    monkeypatch.undo()
    rows = [dict(r) for r in DB(path).all("SELECT * FROM package_manuals ORDER BY id")]
    assert [(r["id"], r["path"]) for r in rows] == [(2, "b.zip"), (3, "a.zip")]
    assert rows[0] == {"id": 2, "set_name": "s", "idx": 2, "path": "b.zip", "size": 5, "infohash": "h", "state": "ready",
                       "note": "n", "pages": 7, "pdf_path": "f.pdf", "asked_by": "u", "created_at": "c", "updated_at": "2"}


def test_a_damaged_kept_torrent_is_fetched_again(make):  # noqa: F811
    c, db, router = opened(make, FakeQBit(), a_set("Bravo", "Charlie"))
    c.post("/pick", json={"set": FDS, "idx": [0], "on": True})
    kept = Path(db.one("SELECT torrent_path FROM sets WHERE name=?", (FDS,))["torrent_path"])
    kept.write_bytes(kept.read_bytes()[:40])                    # a write cut short by a full disk
    assert "Bravo (Japan).zip" in c.get("/set/" + FDS).text
    assert kept.read_bytes() == a_set("Bravo", "Charlie") and ticked(db) == ["Bravo (Japan).zip"]
    assert [p.name for p in kept.parent.iterdir()] == [kept.name]
