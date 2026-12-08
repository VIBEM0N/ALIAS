import time

import pytest

from alias.artifacts import PathError
from alias.brain import PARA, SPECIAL, Brain, find_git, slugify, split_frontmatter


@pytest.fixture
def brain(store, tmp_path):
    return Brain(tmp_path / "vault", store, git_exe=None)


def test_structure_and_profile(brain):
    for folder in PARA + SPECIAL:
        assert (brain.vault / folder).is_dir()
    assert (brain.vault / "00_Inbox" / "Conversations").is_dir()
    assert "About you" in brain.profile_text()
    assert "ALIAS reads this file" in brain.profile_text()
    assert "title:" not in brain.profile_text()                 # frontmatter stripped
    assert not brain.versioned


def test_remember_appends_same_title(brain):
    p1 = brain.remember("first fact", title="Car notes", folder="02_Areas/Cars")
    p2 = brain.remember("second fact", title="Car notes", folder="02_Areas/Cars")
    assert p1 == p2 == "02_Areas/Cars/Car_notes.md"
    text = brain.read(p1)
    assert "first fact" in text and "second fact" in text and text.count("---\n") == 2
    meta, _ = split_frontmatter(text)
    assert meta["ai_written"] == "true" and meta["title"] == "Car notes"


def test_remember_unknown_folder_goes_to_resources(brain):
    assert brain.remember("x", title="t", folder="Random Topic").startswith("03_Resources/Random_Topic/")


def test_search_and_conversation_filter(brain):
    brain.remember("The Siemens MS43 uses a C167 microcontroller.", title="MS43")
    brain.capture_conversation({"id": "c_abcdef123456", "title": "ECU chat", "created_at": time.time()},
                               [{"role": "user", "content": "tell me about the C167", "created_at": time.time(),
                                 "meta": {}}], [])
    hits = brain.search("c167")
    assert {h["path"].split("/")[0] for h in hits} == {"00_Inbox"}
    assert len(hits) == 2 and all("[" in h["snippet"] for h in hits)
    only_notes = brain.search("c167", include_conversations=False)
    assert [h["path"] for h in only_notes] == ["00_Inbox/MS43.md"]
    assert brain.search("   ") == []
    brain.search('" NEAR( * -')            # FTS syntax characters must not raise


def test_write_rules(brain):
    with pytest.raises(PathError):
        brain.write("../escape.md", "x", "m")
    with pytest.raises(PathError):
        brain.write("_sources/raw.md", "x", "m")
    with pytest.raises(PathError):
        brain.write("01_Projects/a.txt", "x", "m")
    with pytest.raises(PathError):
        brain.read("01_Projects/missing.md")
    rel = brain.write("01_Projects/ALIAS/plan.md", "# Plan\nbuild it", "m", ai_written=False, source="user")
    meta, body = split_frontmatter(brain.read(rel))
    assert meta["ai_written"] == "false" and meta["title"] == "Plan" and body.startswith("# Plan")


def test_capture_replaces_old_title(brain):
    conv = {"id": "c_0000aaaa1111", "title": "First title", "created_at": time.time()}
    msgs = [{"role": "user", "content": "hi", "created_at": time.time(), "meta": {}},
            {"role": "assistant", "content": "", "created_at": time.time(),
             "meta": {"error": {"message": "model down"}}}]
    first = brain.capture_conversation(conv, msgs, [])
    assert "_(error: model down)_" in brain.read(first)
    conv["title"] = "Renamed"
    second = brain.capture_conversation(conv, msgs, [{"relpath": "a.py", "status": "verified", "sha256": "f" * 64}])
    assert first != second and not (brain.vault / first).exists()
    assert "`a.py` (verified" in brain.read(second)
    brain.reindex()
    paths = [n["path"] for n in brain.list_notes("00_Inbox/Conversations")]
    assert paths == [second]


def test_reindex_picks_up_external_edits(brain):
    ext = brain.vault / "03_Resources" / "from_obsidian.md"
    ext.write_text("# Obsidian note\nzebra crossing", encoding="utf-8")
    assert brain.reindex()["indexed"] == 1
    assert brain.search("zebra")[0]["title"] == "Obsidian note"
    ext.unlink()
    assert brain.reindex()["removed"] == 1
    assert brain.search("zebra") == []


def test_slugify():
    assert slugify("Hello, World! / test") == "Hello_World_test"
    assert slugify("???") == "note"


@pytest.mark.skipif(find_git() is None, reason="git not installed")
def test_git_versioning(store, tmp_path):
    b = Brain(tmp_path / "vault", store, git_exe="auto")
    assert b.versioned
    b.remember("versioned fact", title="Fact")
    messages = [h["message"] for h in b.history()]
    assert messages[0] == "Remember: Fact" and messages[-1] == "Create vault"
