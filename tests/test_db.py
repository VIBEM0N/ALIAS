from alias import db
from alias.db import MIGRATIONS, Store


def test_migrations_apply_once(tmp_path):
    path = tmp_path / "a.sqlite3"
    s = Store(path)
    assert s.schema_version == len(MIGRATIONS)
    s.close()
    s2 = Store(path)  # reopening must not re-run or fail
    assert s2.schema_version == len(MIGRATIONS)
    s2.close()


def test_upgrade_keeps_old_data(tmp_path, monkeypatch):
    """A database made by an older ALIAS (fewer migrations) upgrades in place."""
    path = tmp_path / "old.sqlite3"
    monkeypatch.setattr(db, "MIGRATIONS", MIGRATIONS[:1])
    old = Store(path)
    cid = old.create_conversation()["id"]
    old.add_message(cid, "user", "from M0")
    old.close()
    monkeypatch.setattr(db, "MIGRATIONS", MIGRATIONS)
    new = Store(path)
    assert new.schema_version == len(MIGRATIONS)
    assert new.list_messages(cid)[0]["content"] == "from M0"
    assert new.create_job("task", {"text": "x"}, cid).startswith("j_")
    new.close()


def test_conversation_and_messages_persist(tmp_path):
    path = tmp_path / "a.sqlite3"
    s = Store(path)
    c = s.create_conversation()
    s.add_message(c["id"], "user", "hi")
    s.add_message(c["id"], "assistant", "hello", {"model": "m"})
    s.close()

    s = Store(path)
    msgs = s.list_messages(c["id"])
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[1]["meta"] == {"model": "m"}
    assert s.list_conversations()[0]["id"] == c["id"]
    s.close()


def test_path_with_spaces(tmp_path):
    d = tmp_path / "folder with spaces"
    d.mkdir()
    s = Store(d / "alias data.sqlite3")
    assert s.create_conversation()["title"] == "New chat"
    s.close()
