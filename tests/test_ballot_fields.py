import ballot_fields as bf

SAMPLE = {
    "debate": 11,
    "confirmed": False,
    "result": {
        "sheets": [
            {
                "teams": [
                    {"side": "aff", "win": True, "points": 1,
                     "speeches": [{"speaker": "Alice", "score": 75}, {"speaker": "Bob", "score": 74}]},
                    {"side": "neg", "win": False, "points": 2,
                     "speeches": [{"speaker": "Cy", "score": 73}, {"speaker": "Di", "score": 72}]},
                ]
            }
        ]
    },
}


def test_finds_every_numeric_leaf_and_skips_booleans_and_text():
    leaves = bf.find_numeric_leaves(SAMPLE)
    paths = {p for p, _, _ in leaves}
    assert ("debate",) in paths                                   # top-level numeric id is still a number...
    assert ("confirmed",) not in paths                             # ...but bools are never treated as editable
    assert ("result", "sheets", 0, "teams", 0, "win") not in paths
    assert ("result", "sheets", 0, "teams", 0, "points") in paths
    assert ("result", "sheets", 0, "teams", 0, "speeches", 0, "score") in paths
    assert ("result", "sheets", 0, "teams", 1, "speeches", 1, "score") in paths
    # 1 (debate) + 2 (points) + 4 (speeches) = 7
    assert len(leaves) == 7


def test_labels_disambiguate_repeated_field_names():
    leaves = bf.find_numeric_leaves(SAMPLE)
    labels = {p: label for p, _, label in leaves}
    l0 = labels[("result", "sheets", 0, "teams", 0, "speeches", 0, "score")]
    l1 = labels[("result", "sheets", 0, "teams", 0, "speeches", 1, "score")]
    assert l0 != l1 and "score" in l0 and "score" in l1


def test_set_by_path_does_not_mutate_the_original():
    path = ("result", "sheets", 0, "teams", 0, "speeches", 0, "score")
    edited = bf.set_by_path(SAMPLE, path, 90)
    assert edited["result"]["sheets"][0]["teams"][0]["speeches"][0]["score"] == 90
    assert SAMPLE["result"]["sheets"][0]["teams"][0]["speeches"][0]["score"] == 75   # untouched
    # everything else carried over unchanged
    assert edited["debate"] == 11 and edited["result"]["sheets"][0]["teams"][0]["win"] is True


def test_apply_edits_handles_several_paths_in_one_pass():
    edits = {
        ("result", "sheets", 0, "teams", 0, "speeches", 0, "score"): 80,
        ("result", "sheets", 0, "teams", 1, "points"): 1,
    }
    edited = bf.apply_edits(SAMPLE, edits)
    assert edited["result"]["sheets"][0]["teams"][0]["speeches"][0]["score"] == 80
    assert edited["result"]["sheets"][0]["teams"][1]["points"] == 1
    assert edited["result"]["sheets"][0]["teams"][0]["speeches"][1]["score"] == 74   # untouched sibling
    assert SAMPLE["result"]["sheets"][0]["teams"][1]["points"] == 2                  # original untouched


def test_chunking_respects_the_5_field_discord_modal_limit():
    leaves = bf.find_numeric_leaves(SAMPLE)                        # 7 leaves
    chunks = bf.chunk_leaves(leaves)
    assert [len(c) for c in chunks] == [5, 2]
    flat = [leaf for chunk in chunks for leaf in chunk]
    assert flat == leaves


def test_a_fully_boolean_and_text_only_object_has_no_leaves():
    assert bf.find_numeric_leaves({"confirmed": True, "note": "fine", "flags": [True, False]}) == []


def test_empty_object():
    assert bf.find_numeric_leaves({}) == []
    assert bf.find_numeric_leaves([]) == []
