"""Optional, local contest screening. No source execution, network or grading."""

from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import tokenize

from .evidence import authored_program
from .features import DIM, features
from .java_style import conventions, tree_margin

LANGUAGES = ("C++", "Python", "Java")


def _check_language(name, state):
    heads = state["heads"]
    scalars = [
        state["offset"],
        state["low"],
        state["high"],
        state["threshold"],
        *state["center"],
        *state["spread"],
        *state["mix"],
    ]
    if (
        len(heads) != 3
        or len(state["center"]) != 3
        or len(state["spread"]) != 3
        or min(state["spread"]) <= 0
        or len(state["mix"]) != 4
        or state["low"] >= state["high"]
        or state["threshold"] <= 0
    ):
        raise ValueError
    if name != "Python":
        heads = [*heads, state["screen"]]
        scalars.append(state["minimum"])
    if name == "Java":
        scalars.extend([state["weight"], state["floor"]])
        if not state["trees"] or state["weight"] < 0 or state["floor"] < 0:
            raise ValueError
        for tree in state["trees"]:
            _check_tree(tree)
    if not all(map(math.isfinite, scalars)):
        raise ValueError
    for head in heads:
        if (
            len(head["coef"]) != 5 * DIM
            or not math.isfinite(head["bias"])
            or not all(map(math.isfinite, head["coef"]))
        ):
            raise ValueError


def _check_tree(node):
    if isinstance(node, list):
        feature, cut, left, right = node
        if not isinstance(feature, str) or not math.isfinite(cut):
            raise ValueError
        _check_tree(left)
        _check_tree(right)
    elif not math.isfinite(node):
        raise ValueError


@lru_cache(maxsize=1)
def load_model(path):
    """Cache one immutable release per worker. Restart workers after replacing it."""
    try:
        raw = Path(path).read_bytes()
        artifact = json.loads(raw)
        states = artifact["languages"]
        if artifact["schema"] != 1 or set(states) != set(LANGUAGES):
            raise ValueError
        for name, state in states.items():
            _check_language(name, state)
        return hashlib.sha256(raw).hexdigest(), states
    except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise RuntimeError("Contest AI model is missing or invalid.") from None


def _linear(row, head):
    return head["bias"] + math.fsum(v * head["coef"][i] for i, v in row.items())


def _score(row, state):
    # Standardize three linear classifier margins and combine with a smooth maximum.
    z = [
        (_linear(row, head) - center) / spread
        for head, center, spread in zip(
            state["heads"], state["center"], state["spread"], strict=True
        )
    ]
    top = max(z)
    pooled = top + 0.5 * math.log(
        math.fsum(math.exp(2 * (u - top)) for u in z) / len(z)
    )
    value = state["offset"] + math.fsum(
        a * b for a, b in zip(state["mix"], [*z, pooled], strict=True)
    )
    return (value - state["low"]) / (state["high"] - state["low"])


def predict(states, source, language, starter=None):
    """Return a category, never an authorship probability or a verdict."""
    if language not in LANGUAGES:
        return "insufficient_evidence"
    try:
        code = authored_program(source, language, starter)
        if not code:
            return "insufficient_evidence"
        row = features(code, language)
    except (
        SyntaxError,
        tokenize.TokenError,
        UnicodeError,
        RecursionError,
        OverflowError,
    ):
        return "insufficient_evidence"

    state = states[language]
    margin = _score(row, state)
    if margin <= 0:
        return "historical_like"
    if "screen" in state and _linear(row, state["screen"]) <= state["minimum"]:
        return "uncertain"
    if language == "Java":
        if margin <= state["floor"]:
            return "uncertain"
        margin += state["weight"] * tree_margin(conventions(code), state["trees"])
    return "ai_like" if margin > state["threshold"] else "uncertain"
