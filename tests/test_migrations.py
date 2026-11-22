"""Schema versions: a new database starts current, an old one is upgraded with
a backup taken first, a failing migration changes nothing, and memories say
where they came from."""

import sqlite3

import pytest

from anexis.memory import migrations
from anexis.memory.learn import Learner
from anexis.memory.store import SCHEMA, Memory
from tests.fakes import FakeRouter


def tables(db) -> set[str]:
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_a_new_database_starts_at_the_latest_version_without_a_backup(tmp_path):
    m = Memory(tmp_path / "anexis.db")
    assert migrations.version(m.db) == migrations.LATEST
    assert {"tasks", "task_steps", "model_usage", "audit_log"} <= tables(m.db)
    assert m.migration["backup"] == "" and not list(tmp_path.glob("*.bak"))
    m.close()


def test_a_database_from_before_migrations_is_upgraded_after_a_backup(tmp_path):
    path = tmp_path / "anexis.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    old.execute("INSERT INTO memories (kind, text, confidence, importance, source, created_at, updated_at) "
                "VALUES ('fact', 'Plays bass', 0.8, 0.5, 'told', 1, 1)")
    old.commit()
    old.close()

    m = Memory(path)
    assert m.migration["from"] == 0 and m.migration["to"] == migrations.LATEST
    assert [r.text for r in m.search("bass")] == ["Plays bass"]
    assert "origin" in {r[1] for r in m.db.execute("PRAGMA table_info(memories)")}
    copy = sqlite3.connect(m.migration["backup"])
    assert copy.execute("SELECT text FROM memories").fetchall() == [("Plays bass",)]
    assert copy.execute("PRAGMA user_version").fetchone()[0] == 0
    copy.close()
    m.close()
    again = Memory(path)
    assert again.migration["applied"] == []  # nothing to do the second time
    again.close()


def test_a_migration_that_fails_changes_nothing(tmp_path, monkeypatch):
    m = Memory(tmp_path / "anexis.db")

    def broken(db):
        db.execute("CREATE TABLE half_done (x)")
        raise RuntimeError("bad migration")

    monkeypatch.setattr(migrations, "MIGRATIONS", [*migrations.MIGRATIONS, (99, "broken", broken)])
    monkeypatch.setattr(migrations, "LATEST", 99)
    with pytest.raises(RuntimeError):
        migrations.migrate(m.db, m.path)
    assert migrations.version(m.db) == 2 and "half_done" not in tables(m.db)
    m.close()


def test_only_the_newest_backups_are_kept(tmp_path):
    m = Memory(tmp_path / "anexis.db")
    m.add("fact", "something")
    for i in range(migrations.KEEP_BACKUPS + 2):
        made = migrations.backup(m.db, m.path, "pre-v2")
        made.rename(made.with_name(f"anexis.db.pre-v2-2026010{i}.bak"))
    migrations.backup(m.db, m.path, "pre-v2")
    assert len(list(tmp_path.glob("anexis.db.pre-v*.bak"))) == migrations.KEEP_BACKUPS
    m.close()


async def test_a_learned_memory_remembers_the_conversation_it_came_from(memory):
    sid = memory.ensure_session("chat-1")
    said = memory.add_message(sid, "user", "I play bass guitar in a band now")
    learner = Learner(memory, FakeRouter({"ops": [{"op": "add", "kind": "fact", "text": "Plays bass guitar in a band"}]}))
    changes = await learner.learn("I play bass guitar in a band now", "Cool", origin={"session": sid, "message": said})
    why = memory.provenance(changes[0]["id"])
    assert why["origin"]["session"] == "chat-1"
    assert why["said"]["text"] == "I play bass guitar in a band now"


def test_a_replaced_memory_keeps_its_history(memory):
    old = memory.add("fact", "Lives in Austin", source="told")
    new = memory.supersede(old, "Lives in Denver", origin={"session": "s"})
    why = memory.provenance(new)
    assert why["origin"]["replaces"] == old and [h["text"] for h in why["history"]] == ["Lives in Austin"]
    assert memory.provenance(old) is not None
    assert memory.provenance(memory.add("fact", "x", source="about_me"))["origin"] == {"via": "About Me"}
