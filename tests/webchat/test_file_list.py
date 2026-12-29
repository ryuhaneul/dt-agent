"""The per-topic and all-topic file lists, and the message facts they remember."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from ductor_bot.chat_log import history as history_module
from ductor_bot.chat_log import prune as prune_module
from ductor_bot.chat_log.history import Entry, HistoryStore
from ductor_bot.chat_log.prune import RetentionPruner
from ductor_bot.infra.file_lock import LockTimeoutError
from ductor_bot.webchat.attachments import AttachmentIndex
from tests.webchat.test_bridge_api import (
    conversation as conversation,  # noqa: PLC0414 -- shared conversation fixture
)
from tests.webchat.test_bridge_api import headers
from tests.webchat.test_downloads import image_bytes, web_client_for, write_file

TID = "-123.7"
OTHER = "-123.8"


def index_of(h):
    return AttachmentIndex(h.paths.webchat_dir / "attachments.jsonl")


def item(path, *, stored=None, provenance="delivered"):
    row = {
        "id": hashlib.sha256(str(path).encode()).hexdigest()[:32],
        "name": path.name,
        "size": 1,
        "mime": "application/octet-stream",
        "path": stored or str(path),
        "inline_allowed": True,
    }
    if provenance:
        row["provenance"] = provenance
    return row


async def message(h, paths, *, tid=TID, role="bot", source="telegram", ts=None):
    entry = Entry(role=role, source=source, text="sent")
    if ts:
        entry = Entry(role=role, source=source, text="sent", ts=ts)
    entry = await h.runtime.history.append(tid, entry)
    index_of(h).append(tid, entry.id, [item(path) for path in paths])
    return entry


async def get(h, path, **params):
    response = await h.client.get("/webchat/v1" + path, params=params, headers=headers())
    return response.status, await response.json()


async def listing(h, tid=None, **params):
    status, body = await get(h, f"/topics/{tid}/attachments" if tid else "/attachments", **params)
    assert status == 200, body
    return body


async def fetch(h, url):
    assert url.startswith("/api/")
    return await h.client.get("/webchat/v1" + url.removeprefix("/api"), headers=headers())


def names(body):
    return [file["name"] for file in body["files"]]


def count_history_reads(monkeypatch):
    reads = []
    original = HistoryStore._read

    def read(path):
        reads.append(path.name)
        return original(path)

    monkeypatch.setattr(HistoryStore, "_read", staticmethod(read))
    return reads


async def test_topic_and_global_lists_fields_and_order(conversation, tmp_path):
    h = conversation
    image = write_file(tmp_path / "files/picture.png", image_bytes())
    first = write_file(tmp_path / "files/first.txt")
    second = write_file(tmp_path / "files/second.txt", b"12345")
    other = write_file(tmp_path / "files/other.txt")
    # Appended oldest-last so file order cannot stand in for message time.
    newest = await message(h, [second, first], ts="2026-03-03T00:00:00.000Z")
    oldest = await message(h, [image], ts="2026-01-01T00:00:00.000Z")
    await message(h, [other], tid=OTHER, ts="2026-02-02T00:00:00.000Z")

    body = await listing(h, TID)
    assert body["total"] == 3
    assert names(body) == ["second.txt", "first.txt", "picture.png"]
    base = f"/api/topics/{TID}/messages/{newest.id}/attachments/{item(second)['id']}"
    assert body["files"][0] == {
        "tid": TID,
        "entry_id": newest.id,
        "id": item(second)["id"],
        "name": "second.txt",
        "size": 5,
        "ts": "2026-03-03T00:00:00.000Z",
        "role": "bot",
        "download_url": base,
        "preview_url": None,
    }
    picture = body["files"][2]
    assert picture["entry_id"] == oldest.id
    assert picture["preview_url"] == picture["download_url"] + "/preview"

    combined = await listing(h)
    assert names(combined) == ["second.txt", "first.txt", "other.txt", "picture.png"]
    assert combined["total"] == 4
    assert [file["topic"] for file in combined["files"]] == [
        "Topic #7",
        "Topic #7",
        "Topic #8",
        "Topic #7",
    ]
    assert str(tmp_path) not in json.dumps([body, combined])


async def test_search_matches_names_and_topic_names(conversation, tmp_path):
    h = conversation
    await message(h, [write_file(tmp_path / "Report.PDF"), write_file(tmp_path / "회의록.txt")])
    await message(h, [write_file(tmp_path / "plain.txt")], tid=OTHER)

    assert names(await listing(h, TID, q="report.pdf")) == ["Report.PDF"]
    assert names(await listing(h, q="회의")) == ["회의록.txt"]
    found = await listing(h, q="TOPIC #8")
    assert (names(found), found["total"]) == (["plain.txt"], 1)
    # A topic list searches file names only.
    assert await listing(h, OTHER, q="topic") == {"files": [], "total": 0}
    assert (await listing(h, q="x" * 200))["total"] == 0


async def test_pages_of_one_hundred(conversation, tmp_path):
    h = conversation
    paths = [write_file(tmp_path / f"many/{number:03}.txt") for number in range(205)]
    await message(h, paths)

    pages = [await listing(h, TID, offset=offset) for offset in (0, 100, 200, 205)]
    assert [len(page["files"]) for page in pages] == [100, 100, 5, 0]
    assert {page["total"] for page in pages} == {205}
    assert [name for page in pages for name in names(page)] == [path.name for path in paths]
    matched = await listing(h, q="1", offset=100)
    assert matched["total"] == len([path for path in paths if "1" in path.stem])


async def test_unservable_files_leave_later_pages_unchanged(conversation, tmp_path):
    h = conversation
    paths = [write_file(tmp_path / f"many/{number:03}.txt") for number in range(150)]
    target = write_file(tmp_path / "target")
    for number in (3, 99):
        paths[number].unlink()
        paths[number].symlink_to(target)
    await message(h, paths)

    first = await listing(h, TID)
    second = await listing(h, TID, offset=100)
    assert (len(first["files"]), first["total"]) == (98, 150)
    assert names(first) + names(second) == [
        path.name for number, path in enumerate(paths) if number not in (3, 99)
    ]


async def test_listed_files_are_exactly_the_downloadable_ones(conversation, tmp_path):
    h = conversation
    workspace = h.paths.workspace
    delivered = write_file(tmp_path / "delivered.txt")
    target = write_file(tmp_path / "target.txt")
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    (tmp_path / "linked-directory").symlink_to(tmp_path, target_is_directory=True)
    through_link = tmp_path / "linked-directory/target.txt"
    directory = tmp_path / "directory.txt"
    directory.mkdir()
    gone = write_file(tmp_path / "gone.txt")
    upload = write_file(workspace / "webchat_files/upload.txt")
    received = write_file(workspace / "telegram_files/received.txt")
    stray = write_file(workspace / "other/stray.txt")
    index = index_of(h)
    cases = []

    async def record(role, source, rows):
        entry = await h.runtime.history.append(TID, Entry(role=role, source=source, text="x"))
        index.append(TID, entry.id, rows)
        cases.extend((entry.id, row) for row in rows)

    await record("bot", "telegram", [item(path) for path in (delivered, link, through_link)])
    await record("bot", "telegram", [item(path) for path in (directory, gone)])
    uploaded = item(upload, stored="webchat_files/upload.txt", provenance=None)
    kept = item(received, stored="telegram_files/received.txt", provenance="received")
    await record("user", "web", [uploaded, item(stray, stored="other/stray.txt", provenance=None)])
    await record("user", "telegram", [kept])
    # Wrong role or source for the provenance.
    await record("user", "web", [item(delivered)])
    await record("bot", "web", [uploaded])
    await record("user", "web", [kept])
    gone.unlink()

    files = (await listing(h, TID))["files"]
    listed = {(file["entry_id"], file["id"]) for file in files}
    assert sorted(file["name"] for file in files) == [
        "delivered.txt",
        "gone.txt",
        "received.txt",
        "upload.txt",
    ]
    for entry_id, row in cases:
        url = f"/api/topics/{TID}/messages/{entry_id}/attachments/{row['id']}"
        status = (await fetch(h, url)).status
        if (entry_id, row["id"]) not in listed:
            assert status == 404, row["name"]
        else:
            assert status == (410 if row["name"] == "gone.txt" else 200), row["name"]
    (expired,) = [file for file in files if file["name"] == "gone.txt"]
    assert (expired["status"], expired["download_url"], expired["preview_url"]) == (
        "expired",
        None,
        None,
    )


async def test_withdrawn_orphaned_and_damaged_index_rows(conversation, tmp_path):
    h = conversation
    index = index_of(h)
    withdrawn = await message(h, [write_file(tmp_path / "withdrawn.txt")])
    index.append(TID, withdrawn.id, [])
    index.append(TID, "no-such-message", [item(write_file(tmp_path / "orphan.txt"))])
    with index.path.open("ab") as stream:
        stream.write(b"{damaged\n")
    await message(h, [write_file(tmp_path / "kept.txt")])

    body = await listing(h, TID)
    assert (names(body), body["total"]) == (["kept.txt"], 1)


async def test_deleted_topic_is_left_out_and_forgotten(conversation, tmp_path):
    h = conversation
    path = write_file(tmp_path / "doomed.txt")
    await message(h, [path])
    await message(h, [write_file(tmp_path / "stays.txt")], tid=OTHER)
    (doomed,) = (await listing(h, TID))["files"]
    assert TID in h.runtime.history._origins

    response = await h.client.delete(
        f"/webchat/v1/topics/{TID}", json={"confirm_name": "Topic #7"}, headers=headers()
    )
    assert response.status == 200
    assert TID not in h.runtime.history._origins
    assert names(await listing(h)) == ["stays.txt"]
    assert await get(h, f"/topics/{TID}/attachments") == (404, {"error": "unknown_topic"})
    assert (await fetch(h, doomed["download_url"])).status == 404


async def test_bad_queries_unknown_topics_and_busy_history(conversation, tmp_path, monkeypatch):
    h = conversation
    await message(h, [write_file(tmp_path / "a.txt")])
    for params in ({"q": "x" * 201}, {"offset": "-1"}, {"offset": "two"}, {"offset": ""}):
        for path in ("/attachments", f"/topics/{TID}/attachments"):
            assert await get(h, path, **params) == (400, {"error": "bad_request"})
    for tid in ("-123.99", "nonsense", "unknown"):
        assert await get(h, f"/topics/{tid}/attachments") == (404, {"error": "unknown_topic"})

    def busy(_path):
        raise LockTimeoutError

    monkeypatch.setattr(history_module, "exclusive_file_lock", busy)
    for path in ("/attachments", f"/topics/{TID}/attachments"):
        assert await get(h, path) == (503, {"error": "history_busy"})


async def test_listing_creates_no_thumbnail_until_preview(conversation, tmp_path):
    h = conversation
    thumbnails = h.paths.webchat_dir / "thumbnails"
    await message(h, [write_file(tmp_path / "picture.png", image_bytes())])

    (file,) = (await listing(h))["files"]
    await listing(h, TID)
    assert not list(thumbnails.glob("*"))
    assert (await fetch(h, file["preview_url"])).status == 200
    assert len(list(thumbnails.glob("*.webp"))) == 1


async def test_history_is_read_only_for_new_ids(conversation, tmp_path, monkeypatch):
    h = conversation
    path = write_file(tmp_path / "a.txt")
    await message(h, [path])
    index_of(h).append(TID, "later", [item(write_file(tmp_path / "late.txt"))])
    reads = count_history_reads(monkeypatch)

    (file,) = (await listing(h, TID))["files"]
    assert len(reads) == 1
    # Neither the remembered id nor the absent one costs another read.
    await listing(h, TID)
    assert (await fetch(h, file["download_url"])).status == 200
    assert len(reads) == 1

    await h.runtime.history.append(TID, Entry(role="user", source="web", text="plain"))
    reads.clear()
    assert (await fetch(h, file["download_url"])).status == 200
    assert not reads

    await h.runtime.history.append(TID, Entry(role="bot", source="telegram", text="x", id="later"))
    reads.clear()
    assert sorted(names(await listing(h, TID))) == ["a.txt", "late.txt"]
    assert len(reads) == 1


async def test_previews_of_different_messages_share_one_read(conversation, tmp_path, monkeypatch):
    h = conversation
    entries = [
        await message(h, [write_file(tmp_path / f"{number}.png", image_bytes())])
        for number in range(3)
    ]
    reads = count_history_reads(monkeypatch)

    # Message cards request previews without any file list having been opened.
    for number, entry in enumerate(entries):
        ident = item(tmp_path / f"{number}.png")["id"]
        url = f"/api/topics/{TID}/messages/{entry.id}/attachments/{ident}/preview"
        assert (await fetch(h, url)).status == 200
    assert len(reads) == 1


async def test_download_of_missing_message_stays_not_found(conversation, tmp_path):
    h = conversation
    row = item(write_file(tmp_path / "a.txt"))
    index_of(h).append(TID, "absent", [row])
    for entry_id in ("absent", "never-indexed"):
        url = f"/topics/{TID}/messages/{entry_id}/attachments/{row['id']}"
        for suffix in ("", "/preview"):
            assert await get(h, url + suffix) == (404, {"error": "unknown_entry"})


async def test_retention_pruning_forgets_removed_messages(conversation, tmp_path):
    h = conversation
    old_ts = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    await message(h, [write_file(tmp_path / "old.txt")], ts=old_ts)
    await message(h, [write_file(tmp_path / "new.txt")])
    files = {file["name"]: file for file in (await listing(h, TID))["files"]}
    assert set(files) == {"old.txt", "new.txt"}

    pruner = RetentionPruner(h.runtime.history, h.runtime.outbox, h.paths.chat_log_dir / "backups")
    assert (await pruner.prune(history_days=30)).entries == 1

    assert (await fetch(h, files["old.txt"]["download_url"])).status == 404
    assert (await fetch(h, files["new.txt"]["download_url"])).status == 200
    assert names(await listing(h, TID)) == ["new.txt"]


async def test_retention_pruning_forgets_messages_when_the_inode_is_reused(
    conversation, tmp_path, monkeypatch
):
    h = conversation
    old_ts = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    await message(h, [write_file(tmp_path / "old.txt")], ts=old_ts)
    (file,) = (await listing(h, TID))["files"]
    path = h.runtime.history._path(TID)
    before = path.stat()

    # Later messages outgrow the removed one, and the rewritten file has the same inode number.
    for _ in range(3):
        await h.runtime.history.append(TID, Entry(role="bot", source="telegram", text="later"))
    monkeypatch.setattr(
        prune_module, "atomic_bytes_save", lambda target, data: target.write_bytes(data)
    )
    pruner = RetentionPruner(h.runtime.history, h.runtime.outbox, h.paths.chat_log_dir / "backups")
    assert (await pruner.prune(history_days=30)).entries == 1
    after = path.stat()
    assert after.st_ino == before.st_ino
    assert after.st_size > before.st_size

    assert (await fetch(h, file["download_url"])).status == 404
    assert await listing(h, TID) == {"files": [], "total": 0}


@pytest.mark.parametrize("external", [False, True])
async def test_import_removal_forgets_removed_messages(conversation, tmp_path, external):
    h = conversation
    imported = Entry(role="bot", source="import", text="x", imported=True, seq=-1)
    await h.runtime.history.append(TID, imported)
    index_of(h).append(TID, imported.id, [item(write_file(tmp_path / "imported.txt"))])
    (file,) = (await listing(h, TID))["files"]

    # The command line removes imports from a second process with its own store.
    store = HistoryStore(h.runtime.history.directory) if external else h.runtime.history
    assert await store.remove_imported() == 1

    assert (await fetch(h, file["download_url"])).status == 404
    assert await listing(h, TID) == {"files": [], "total": 0}


async def test_web_relay_serves_both_lists(conversation, tmp_path):
    h = conversation
    await message(h, [write_file(tmp_path / "relay file.txt", b"relayed")])
    client, cookie = await web_client_for(h, tmp_path)
    try:
        for path in ("/api/attachments", f"/api/topics/{TID}/attachments"):
            assert (await client.get(path)).status == 403
            response = await client.get(path, params={"q": "relay f"}, headers=cookie)
            assert response.status == 200
            assert response.headers["Cache-Control"] == "no-store"
            (file,) = (await response.json())["files"]
        download = await client.get(file["download_url"], headers=cookie)
        assert await download.read() == b"relayed"
    finally:
        await client.close()
