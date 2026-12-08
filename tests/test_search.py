"""B2: chunking, embeddings, hybrid search, the router index and wikilinks."""

import time

import pytest

from alias.artifacts import PathError
from alias.brain import INDEX_NOTE, Brain, chunk_text
from tests.conftest import FakeEmbedder


@pytest.fixture
def emb():
    return FakeEmbedder()


@pytest.fixture
def brain(store, tmp_path, emb):
    return Brain(tmp_path / "vault", store, git_exe=None, embedder=emb)


def capture(brain, cid, title, text):
    return brain.capture_conversation({"id": cid, "title": title, "created_at": time.time()},
                                      [{"role": "user", "content": text, "created_at": time.time(), "meta": {}}], [])


def test_chunk_text_packs_paragraphs_and_splits_headings():
    body = "# A\n\n" + "\n\n".join(["word " * 50] * 6) + "\n\n# B\n\nshort"
    chunks = chunk_text(body, size=600)
    assert all(len(c) <= 600 for c in chunks)
    assert chunks[-1].startswith("# B")
    assert len(chunk_text("x" * 5000, size=1000)) == 5
    assert len(chunk_text("\n\n".join(["p"] * 500), size=1, max_chunks=7)) == 7


def test_meaning_search_finds_paraphrase_and_ranks_curated_first(brain, emb):
    note = brain.remember("My BMW E46 uses the MS43 ECU. Flash it with a K+DCAN cable.", title="Car setup",
                          folder="01_Projects/BMW_E46")
    capture(brain, "c_aaaaaa111111", "car chat", "talking about my bmw e46 and the ms43 ecu and the dcan cable")
    brain.remember("Tomato plants need sun.", title="Garden")
    assert brain.embed_pending() > 0
    assert brain.embed_pending() == 0                     # nothing left

    hits = brain.search("which automobile controller do I have")   # no keyword overlap with the note
    paths = [h["path"] for h in hits]
    assert paths[0] == note
    assert any(p.startswith("00_Inbox/Conversations/") for p in paths[1:])
    assert "Garden" not in [h["title"] for h in hits]       # unrelated meaning is filtered out
    assert hits[0]["match"] == "meaning" and hits[0]["snippet"]

    both = brain.search("BMW controller")      # (the default profile note mentions MS43 too)
    assert both[0]["path"] == note and both[0]["match"] == "keyword+meaning"


def test_keyword_search_still_works_when_embeddings_fail(store, tmp_path):
    down = FakeEmbedder(fail=True)
    b = Brain(tmp_path / "vault", store, git_exe=None, embedder=down)
    b.remember("The Juno-106 has a chorus.", title="Synth")
    hits = b.search("juno chorus")
    assert hits and hits[0]["title"] == "Synth" and hits[0]["match"] == "keyword"
    with pytest.raises(Exception):
        b.embed_pending()


def test_changing_the_embedding_model_reembeds(store, tmp_path):
    e = FakeEmbedder("model-a")
    b = Brain(tmp_path / "vault", store, git_exe=None, embedder=e)
    first = b.embed_pending(limit=500)
    assert first > 0 and b.embedding_status()["embedded"] == b.embedding_status()["chunks"]
    e.name = "model-b"
    assert b.embedding_status()["embedded"] == 0
    assert b.embed_pending(limit=500) == first


def test_notes_from_before_chunking_get_chunked(brain, store):
    path = brain.remember("old fact about the juno", title="Old")
    store.run("DELETE FROM note_chunks")                     # as if indexed by an M1-era ALIAS
    assert brain.reindex()["indexed"] >= 1
    assert store.rows("SELECT COUNT(*) AS n FROM note_chunks WHERE path=?", (path,))[0]["n"] == 1


def test_router_index(brain):
    brain.remember("x", title="Plan", folder="01_Projects/ALIAS")
    brain.remember("y", title="Wiring", folder="02_Areas/Cars")
    text = (brain.vault / INDEX_NOTE).read_text(encoding="utf-8")
    assert "ALIAS/ (1)" in text and "Cars/ (1)" in text
    assert "**01_Projects**" in brain.index_text()
    assert INDEX_NOTE not in [n["path"] for n in brain.list_notes()]
    with pytest.raises(PathError):
        brain.write(INDEX_NOTE, "# mine", "m")


def test_wikilinks_are_recorded(brain, store):
    target = brain.remember("C167 details", title="MS43 hardware", folder="03_Resources")
    src = brain.write("02_Areas/Cars/Car.md", "# Car\nSee [[MS43_hardware]] and [docs](../../03_Resources/MS43_hardware.md).",
                      "m", ai_written=False)
    refs = store.rows("SELECT dst_id FROM links WHERE src_type='note' AND src_id=? AND kind='links_to'", (src,))
    assert {r["dst_id"] for r in refs} == {"ms43_hardware", "../../03_resources/ms43_hardware"}
    from alias.graph import MapBuilder
    edges = MapBuilder(store).neighbors(f"note:{target}")
    assert (f"note:{src}", f"note:{target}", "links_to") in edges


def test_embeddings_over_http(store, settings_box, tmp_path):
    """The real Embedder + ModelClient against the fake LM Studio /embeddings endpoint."""
    from fastapi.testclient import TestClient
    from tests.conftest import fake_lmstudio, make_app
    transport, _ = fake_lmstudio(embeddings=True)
    app = make_app(store, settings_box, transport, tmp_path)
    brain = app.state.core.brain
    brain.remember("I flash the car through a K+DCAN cable.", title="Flashing", folder="02_Areas/Cars")
    assert brain.embed_pending(limit=500) > 0
    hits = TestClient(app).get("/api/brain/search", params={"q": "which adapter for the vehicle"}).json()
    assert hits[0]["title"] == "Flashing"
    status = TestClient(app).get("/api/status").json()["search"]
    assert status["model"] and status["embedded"] == status["chunks"]
