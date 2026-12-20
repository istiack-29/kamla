"""ballot_fields.py — lets a chair (or feedback-giver) edit a Tabbycat ballot/feedback object fetched from
GET /me/ballots or /me/feedback, WITHOUT this codebase having to hardcode Tabbycat's exact nested JSON shape.

Why: Tabbycat's private-URL ballot/feedback schema can vary with a tournament's own configuration (2-team vs
British Parliamentary, which scoring criteria are enabled, iron-speeches, reply speeches, motion vetoes...).
Guessing at that structure risks either rejecting valid tournaments or — worse — silently mangling a real
ballot. Instead: walk whatever object Tabbycat actually sent, find the editable numeric leaves (scores, points,
ranks — anything Tabbycat already pre-filled with a number, including 0), let the chair type new values for a
handful at a time (Discord modals hold at most 5 fields), and splice those exact values back into an unmodified
deep copy of the original object before POSTing it back. Every other key Tabbycat sent (ids, names, sides,
debate reference, booleans, text) passes through completely untouched.

A boolean leaf (e.g. a "win" flag) is deliberately NOT treated as editable here: there's no safe text-input
rendering of a bool that wouldn't risk a typo flipping a result silently. Tabbycat determines win/loss from the
scores themselves in every format we're aware of, so leaving booleans alone and letting the score edits drive the
outcome is the safer default; if a particular tournament's config truly needs a manual win flag, that is a
follow-up once this has been exercised against a real site.
"""

from __future__ import annotations

import copy
from typing import Any

MAX_FIELDS_PER_MODAL = 5


def find_numeric_leaves(obj: Any, path: tuple = ()) -> list[tuple[tuple, float, str]]:
    """Every (path, value, label) for a number found anywhere in obj. path is a tuple of dict keys / list
    indices that set_by_path can use to write a new value back to the exact same spot. label is built from
    nearby context (a sibling "name"/"speaker"/"side"/"team" field, else the key itself) so the modal makes
    sense to a human without knowing Tabbycat's field names."""
    out: list[tuple[tuple, float, str]] = []
    _walk(obj, path, out)
    return out


def _walk(obj: Any, path: tuple, out: list) -> None:
    if isinstance(obj, bool):
        return                                    # bool is an int subclass in Python — explicitly excluded, see module docstring
    if isinstance(obj, (int, float)):
        if path:
            out.append((path, obj, _label_for(path)))
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            _walk(value, path + (key,), out)
        return
    if isinstance(obj, list):
        for i, value in enumerate(obj):
            _walk(value, path + (i,), out)


def _label_for(path: tuple) -> str:
    """A short human label for a numeric leaf, e.g. ('result','sheets',0,'teams',1,'speeches',2,'score')
    -> 'score (#3)'. Context (an index) is included whenever the same field name repeats at that depth, since
    Tabbycat ballots are full of e.g. multiple 'score' fields (one per speech)."""
    field = str(path[-1])
    index = None
    for part in reversed(path[:-1]):
        if isinstance(part, int):
            index = part
            break
    label = field.replace("_", " ")
    if index is not None:
        label = f"{label} (#{index + 1})"
    return label[:45]


def set_by_path(obj: Any, path: tuple, value: float) -> Any:
    """Returns a NEW object (obj is never mutated) with the number at path replaced by value. path must
    resolve to an existing location (as returned by find_numeric_leaves on this same obj)."""
    new_obj = copy.deepcopy(obj)
    target = new_obj
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return new_obj


def apply_edits(obj: Any, edits: dict[tuple, float]) -> Any:
    """Apply several (path -> new value) edits at once, returning one new object."""
    new_obj = copy.deepcopy(obj)
    for path, value in edits.items():
        target = new_obj
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return new_obj


def chunk_leaves(leaves: list, size: int = MAX_FIELDS_PER_MODAL) -> list[list]:
    return [leaves[i:i + size] for i in range(0, len(leaves), size)]
