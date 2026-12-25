"""Aggregate Java conventions without storing comments, literal text or user identifiers."""

import math
from collections import Counter, defaultdict

from . import evidence as lex
from .features import COMMON


def conventions(source):
    source = lex.java_unicode(source)
    rows = []
    last = 0
    for m in lex.JAVA.finditer(source):
        if m.lastgroup == "comment":
            # Retain preceding whitespace, never count words inside comments.
            continue
        w = m.group()
        gap = source[last : m.start()]
        if "/" in gap:
            gap = "\n" + gap.rsplit("\n", 1)[-1] if "\n" in gap else " "
            if "/" in gap:
                gap = "\n" if "\n" in gap else " "
        last = m.end()
        if '"' in w or "'" in w:
            w = "#literal"
        elif w[0].isdigit() or (w[0] == "." and len(w) > 1):
            w = "#number"
        rows.append((w, gap))
    out = {}

    def frac(k, a, b):
        out[k] = a / b if b else -1.0

    def stats(k, seq):
        if not seq:
            return
        n = len(seq)
        mean = sum(seq) / n
        out[k + "mean"] = mean
        out[k + "max"] = max(seq)
        out[k + "sd"] = math.sqrt(sum((x - mean) ** 2 for x in seq) / n)
        frac(k + "mode", max(Counter(seq).values()), n)

    def series(k, seq):
        if seq:
            frac(k, sum(seq), len(seq))

    gaps = defaultdict(list)
    depth = 0
    indent = []
    adjusted = []
    tabs = []
    blank = []
    line = []
    lines = []
    names = Counter()
    by_depth = defaultdict(list)
    statements = []
    verbs = Counter()
    braces = []
    index = []
    for i, (w, s) in enumerate(rows):
        before = rows[i - 1][0] if i else ""
        following, t = rows[i + 1] if i + 1 < len(rows) else ("", "")
        if w == "}":
            depth = max(0, depth - 1)
        if not i or "\n" in s:
            if line:
                lines.append(line)
            line = []
            prefix = s.rsplit("\n", 1)[-1]
            col = len(prefix.expandtabs(4))
            indent.append(col)
            adjusted.append(col - 4 * depth)
            by_depth[depth].append(col)
            tabs.append("\t" in prefix)
            blank.append(s.count("\n") > 1)
        line.append(w)
        if w == "{":
            depth += 1
        if w in (
            "if",
            "for",
            "while",
            "switch",
            "catch",
            "else",
            "return",
            "throws",
            "try",
            "do",
            "new",
        ):
            gaps["control"].append(bool(t))
            verbs[w] += 1
        if w in (
            "{",
            "}",
            ",",
            ";",
            "=",
            "+",
            "-",
            "<",
            ">",
            "==",
            "[",
            "]",
            "(",
            ")",
            "else",
            ":",
            "?",
        ):
            gaps[w + "left"].append(bool(s))
            gaps[w + "right"].append(bool(t))
            gaps[w + "beforeNL"].append("\n" in s)
            gaps[w + "afterNL"].append("\n" in t)
        if w in (
            "=",
            "+",
            "-",
            "/",
            "*",
            "%",
            "<",
            ">",
            "<=",
            ">=",
            "==",
            "!=",
            "&&",
            "||",
            "+=",
            "-=",
            "*=",
        ):
            gaps["binaryBoth"].append(bool(s and t))
            gaps["binaryUneven"].append(bool(s) != bool(t))
        if w == ")":
            braces.append(following == "{")
        if w == ";":
            statements.append(depth)
        if w not in COMMON and (w[0].isalpha() or w[0] in "_$"):
            names[w] += 1
            if before in ("int", "long", "double", "String", "boolean", "]", ","):
                index.append(len(w))
    if line:
        lines.append(line)
    for key, values in gaps.items():
        series("spacing/" + key, values)
        out["mixed/" + key] = float(any(values) and not all(values))
    n = len(rows)
    nl = len(lines)
    stats("indent", indent)
    stats("offset", adjusted)
    stats("statement", statements)
    stats("line", list(map(len, lines)))
    stats("declared", index)
    stats("reuse", list(names.values()))
    stats("unique", list(map(len, names)))
    series("tabs", tabs)
    series("blank", blank)
    series("braces", braces)
    series("multipleStatements", [q.count(";") > 1 and "for" not in q for q in lines])
    series("emptyBlock", [q == ["}"] for q in lines])
    series("compact", [q[-1] == ";" and q[0] in ("if", "for", "while") for q in lines])
    series("sameElse", ["else" in q and "}" in q for q in lines])
    frac("modalIndent", sum(max(Counter(a).values()) for a in by_depth.values()), nl)
    for step in (2, 3, 4, 8):
        series(
            "correct" + str(step),
            [x == step * d for d, a in by_depth.items() for x in a],
        )
    for typ, fn in (
        ("one", lambda w: len(w) == 1),
        ("long", lambda w: len(w) > 5),
        ("camel", lambda w: w[0].islower() and not w.islower()),
        ("upper", str.isupper),
        ("digits", lambda w: any(c.isdigit() for c in w)),
        ("snake", lambda w: "_" in w),
    ):
        series("distinct/" + typ, [fn(w) for w in names])
        frac(
            "weighted/" + typ,
            sum(v for w, v in names.items() if fn(w)),
            sum(names.values()),
        )
    for k in ("if", "for", "while", "return", "throws", "new", "else", "try"):
        frac("uses/" + k, verbs[k], n)
    frac("names", len(names), n)
    frac("statements", len(statements), n)
    counts = Counter(w for w, g in rows)
    vocabulary = (
        "Scanner BufferedReader PrintWriter StringTokenizer StringBuilder "
        "InputStreamReader IOException Exception System Math Arrays ArrayList "
        "HashMap nextInt nextLong next readLine split parseInt println print "
        "append close flush hasNext static public final private void class int "
        "long double String #literal #number"
    )
    for w in vocabulary.split():
        frac("freq/" + w, counts[w], n)
    return out


def tree_margin(row, trees):
    total = 0.0
    for node in trees:
        while isinstance(node, list):
            feature, cut, left, right = node
            node = left if row.get(feature, -1.0) <= cut else right
        total += node
    return math.tanh(total / 4.0)
