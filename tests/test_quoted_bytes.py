"""The quoted-bytes gate (alias/rea.py check_quoted_bytes): bytes a findings file quotes must be in the
Evidence it cites, and at the address it gives. Built after a step quoted one read's bytes as another's."""

import json

from alias.rea import EVIDENCE_DIR, check_quoted_bytes

RECORDS = ("588a2d084ce13a08f0041608000000002f012f00c400000800000008"                    # @0x0834F1F8, 28 bytes each
           "548b2d08a8e13a08f1041608000000002f013000c400000800000000")
LAYOUT = "0e0000000900000054892d085c892d08"                                          # @0x082D8A58


def workspace(tmp_path):
    ev = tmp_path / EVIDENCE_DIR
    ev.mkdir(parents=True)
    for name, ev_id, addr, hexstr in (("077-read-bytes.json", "ev_" + "a" * 24, "0x82d8a58", LAYOUT),
                                      ("078-read-bytes.json", "ev_" + "b" * 24, "0x834f1f8", RECORDS)):
        (ev / name).write_text(json.dumps({"evidence_id": ev_id, "parameters": {"address": addr},
                                           "normalized_result": {"address": addr, "bytes_hex": hexstr}}), encoding="utf-8")
    (ev / "080-function.json").write_text(json.dumps({"evidence_id": "ev_" + "c" * 24,
                                                      "pseudocode": "int f(int *p) { return p[0]; }"}), encoding="utf-8")
    return tmp_path


def test_correct_quotes_pass(tmp_path):
    ws = workspace(tmp_path)
    text = ("Evidence 077-read-bytes.json at 0x082D8A58: 0E 00 00 00 09 00 00 00 (width, height).\n\n"
            "The records (ev_bbbbbbbb): rec1 @0x0834F214: 54 8B 2D 08 | A8 E1 3A 08\n\n"
            "Unanchored and uncited, but real: 4C E1 3A 08 F0 04 16 08.\n\n"
            "Not byte quotes: 0x082D8A58, 12 34, ev_" + "a" * 24 + ", 2026-12-08.")
    assert check_quoted_bytes(text, ws) == []


def test_bytes_from_another_read_are_caught(tmp_path):
    ws = workspace(tmp_path)
    text = "Evidence 077-read-bytes.json read 0x082D8A58. The words there: 4C E1 3A 08 and F0 04 16 08 (080-function.json)."
    problems = check_quoted_bytes(text, ws, "findings/03.md")
    assert len(problems) == 2
    assert "quotes 4C E1 3A 08 next to 077-read-bytes.json, 080-function.json" in problems[0]
    assert "They are in 078-read-bytes.json" in problems[0]


def test_an_address_anchored_quote_must_match_that_address(tmp_path):
    ws = workspace(tmp_path)
    p = check_quoted_bytes("The first words are 0x082D8A58→ 58 8A 2D 08 (Evidence 077).", ws, "findings/03.md")
    assert p == ["findings/03.md says the bytes at 0x082D8A58 are 58 8A 2D 08, but 077-read-bytes.json holds "
                 "0E 00 00 00 there. Quote bytes exactly as the Evidence shows them."]
    p = check_quoted_bytes("rec1 (0x0834F214): 58 8A 2D 08 / A8 E1 3A 08", ws)        # rec0's word, given for rec1
    assert len(p) == 1 and "holds 54 8B 2D 08" in p[0]
    assert check_quoted_bytes("At 0x08000000: 11 22 33 44 (no read covers it)", ws) != []   # and it is nowhere


def test_made_up_bytes_are_caught_and_problems_are_capped(tmp_path):
    ws = workspace(tmp_path)
    assert "in no saved Evidence" in check_quoted_bytes("Header: DE AD BE EF.", ws)[0]
    many = "\n\n".join(f"Quote {i}: {i:02X} {i:02X} {i:02X} {i:02X}." for i in range(0x30, 0x40))
    p = check_quoted_bytes(many, ws)
    assert len(p) == 5 and p[-1].startswith("(more quoted bytes")
    assert check_quoted_bytes("DE AD BE EF", tmp_path / "empty") == []                 # no Evidence yet: nothing to check
