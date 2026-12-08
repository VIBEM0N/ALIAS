import pytest

from alias.artifacts import ArtifactRegistry, PathError, safe_join, verify_file


@pytest.mark.parametrize("bad", ["", "../x.txt", "a/../../x.txt", "/etc/passwd", "C:/Windows/x", "C:x", "\\\\server\\share"])
def test_safe_join_refuses_escapes(tmp_path, bad):
    with pytest.raises(PathError):
        safe_join(tmp_path, bad)


def test_safe_join_accepts_nested(tmp_path):
    assert safe_join(tmp_path, "a\\b/c.txt") == (tmp_path / "a" / "b" / "c.txt").resolve()


def _write(tmp_path, name, data):
    p = tmp_path / name
    p.write_bytes(data if isinstance(data, bytes) else data.encode())
    return verify_file(p)


@pytest.mark.parametrize("name,data,status,kind", [
    ("ok.py", "print(1)\n", "verified", "python"),
    ("bad.py", "def x(:\n", "failed", "python"),
    ("ok.json", '{"a": 1}', "verified", "json"),
    ("bad.json", "{a:1}", "failed", "json"),
    ("page.html", "<h1>x</h1>", "verified", "html"),
    ("notes.md", "# hi", "verified", "markdown"),
    ("blank.txt", "   \n", "failed", "text"),
    ("empty.txt", b"", "failed", "txt"),
    ("img.png", b"\x89PNG\r\n\x1a\n" + b"0" * 20, "verified", "image"),
    ("fake.png", b"not a png at all", "failed", "image"),
    ("doc.pdf", b"%PDF-1.7\n...", "verified", "pdf"),
    ("bin.txt", b"\xff\xfe\x00bad", "failed", "text"),
    ("data.bin", b"\x00\x01", "unverified", "bin"),
])
def test_verify_kinds(tmp_path, name, data, status, kind):
    v = _write(tmp_path, name, data)
    assert (v.status, v.kind) == (status, kind), v.detail


def test_verify_pe(tmp_path):
    dos = bytearray(64)
    dos[:2] = b"MZ"
    dos[60:64] = (64).to_bytes(4, "little")
    assert _write(tmp_path, "ok.exe", bytes(dos) + b"PE\x00\x00" + b"\x00" * 20).status == "verified"
    assert _write(tmp_path, "bad.exe", b"MZ" + b"\x00" * 70).status == "failed"
    assert _write(tmp_path, "txt.exe", b"hello world, not a program" * 4).status == "failed"


def test_registry_versions_and_ownership(store, tmp_path):
    reg = ArtifactRegistry(store, tmp_path)
    ws = reg.workspace("c_one")
    f = ws / "sub" / "a.txt"
    f.parent.mkdir()
    f.write_text("one", encoding="utf-8")
    a1 = reg.register("c_one", f)
    assert a1["relpath"] == "sub/a.txt" and a1["version"] == 1 and a1["mime"] == "text/plain"
    assert reg.register("c_one", f)["version"] == 1          # same content, same version
    f.write_text("two", encoding="utf-8")
    a2 = reg.register("c_one", f)
    assert a2["id"] == a1["id"] and a2["version"] == 2

    other = reg.workspace("c_two") / "b.txt"
    other.write_text("x", encoding="utf-8")
    with pytest.raises(PathError):
        reg.register("c_one", other)                          # not in c_one's workspace
    assert [a["id"] for a in reg.list_for("c_one")] == [a1["id"]]


def test_download_reverifies_changed_file_and_handles_deletion(store, tmp_path):
    reg = ArtifactRegistry(store, tmp_path)
    f = reg.workspace("c_one") / "x.json"
    f.write_text('{"ok": true}', encoding="utf-8")
    aid = reg.register("c_one", f)["id"]
    f.write_text("{broken", encoding="utf-8")
    path, meta = reg.file_for_download(aid)
    assert meta["status"] == "failed" and meta["version"] == 2
    f.unlink()
    assert reg.file_for_download(aid) is None
    assert reg.file_for_download("a_missing") is None
