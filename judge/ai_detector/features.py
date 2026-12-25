"""Sparse syntax and style representation. No raw names, literal text or comments in features."""

import io
import keyword
import math
import tokenize
import zlib
from collections import Counter

from . import evidence as lex

API = frozenset(
    """cin cout endl cerr scanf printf freopen ios sync_with_stdio tie include using namespace std
vector array set multiset map unordered_map unordered_set queue priority_queue stack deque pair first second make_pair
sort reverse begin end size length push_back emplace_back push pop insert erase find lower_bound upper_bound fill memset
min max swap abs long double true false return continue break else if for while do switch case try catch throw
class public private static const final int void char boolean new struct String main StringBuilder System out in print println
append Scanner BufferedReader BufferedWriter PrintWriter StringTokenizer InputStreamReader next nextInt nextLong
readLine split parseInt Integer Long Math Arrays Collections ArrayList HashMap HashSet List Map add get put flush close
import package implements extends throws IOException define typedef auto nullptr NULL bool unsigned signed""".split()
)


def shape(s):
    if len(s) == 1:
        return "single"
    if s.isupper():
        return "caps"
    if "_" in s:
        return "snake"
    if not s.islower():
        return "camel"
    return "short" if len(s) <= 3 else "word"


RESERVED = API | frozenset(
    """abstract assert byte default enum finally float goto instanceof interface native
protected short strictfp super synchronized this throw transient volatile var record yield StringBuffer
InputStream OutputStream FileInputStream Exception RuntimeException BufferedInputStream OutputStreamWriter
read readInt readLong nextToken hasNext hasNextInt hasMoreTokens parseLong BigInteger Character Double Byte
Queue Stack PriorityQueue LinkedList ArrayDeque StringJoiner StringReader Stream Collectors toString valueOf
charAt toCharArray substring trim replace equals compareTo println printf printf run solve close main args
""".split()
)

DIM = 8192
COMMON = API | RESERVED | frozenset(keyword.kwlist) | frozenset("""
sys stdin stdout readline write readlines splitlines os math itertools collections bisect heapq
defaultdict Counter deque itertools enumerate map input print int range zip len str set list float bool
min max next range abs all any sorted reversed sum tuple ord chr repr round items values keys join
extend remove discard index insert count update read pop lstrip strip rstrip startswith format
args StringBuilder FastScanner FastReader Main solve main def class new else final interface
include define using template std iostream algorithm signed vector priority_queue const ios_base
cin cout endl continue long cin scanf printf memset size exit swap fixed nullptr void
""".split())


def tokens(source, lang):
    if lang == "Python":
        end = (0, 0)
        for t in tokenize.generate_tokens(io.StringIO(source).readline):
            if t.type not in lex.PYTHON_TOKENS:
                continue
            row, col = t.start
            gap = "N" if row > end[0] else "S" if col > end[1] else "J"
            word = (
                t.string
                if t.type in (tokenize.OP, tokenize.NAME)
                else "#num" if t.type == tokenize.NUMBER else "#str"
            )
            yield word, gap, col
            end = t.end
    else:
        if lang == "Java":
            source = lex.java_unicode(source)
        else:
            assert lang == "C++"
        end = 0
        for m in (lex.JAVA if lang == "Java" else lex.CPP).finditer(source):
            if m.lastgroup == "comment":
                continue
            gap = source[end : m.start()]
            newline = not end or "\n" in gap
            word = m.group()
            if '"' in word or "'" in word:
                word = "#str"
            elif word[0].isdigit() or (
                word[0] == "." and len(word) > 1 and word[1].isdigit()
            ):
                word = "#num"
            yield word, ("N" if newline else "S" if gap else "J"), (
                len(gap.rsplit("\n", 1)[-1].expandtabs(4)) if newline else 0
            )
            end = m.end()


def features(code, lang):
    events = [Counter() for _ in range(5)]
    counts = Counter()
    symbols = ["^", "^"]
    gaps = ["^", "^"]
    names = [None, None]
    cols = [0, 0]
    for word, gap, col in tokens(code, lang):
        ident = word not in COMMON and (word[0].isalpha() or word[0] in "_$")
        symbols.append("@" + shape(word) if ident else word)
        gaps.append(gap)
        names.append(word if ident else None)
        cols.append(col)
    symbols.append("$")
    gaps.append("$")
    prev_indent = 0
    nest = 0
    start = 2
    prev_line = "^"
    maxdepth = 0
    head, layout, reuse, blocks, summary = events
    for i in range(2, len(names)):
        a, b, x, y = symbols[i - 2 : i + 2]
        s, t = gaps[i : i + 2]
        if s == "N":
            depth = min(cols[i] // 4, 7) if lang == "Python" else min(nest, 7)
            delta = cols[i] - prev_indent
            layout["indent " + str(max(-5, min(5, delta))) + " " + x] += 1
            prev_indent = cols[i]
            blocks[prev_line + " " + x + " " + str(depth)] += 1
            maxdepth = max(maxdepth, depth)
            prev_line = x
            start = i
        if x == "{":
            nest += 1
        if x == "}":
            nest = max(0, nest - 1)
        head[b + " " + x] += 1
        head[a + " " + b + " " + x + " " + y] += 1
        layout[b + " " + s + " " + x + " " + t] += 1
        if x in (
            "(",
            "=",
            ",",
            "==",
            ";",
            ":",
            "{",
            "}",
            "else",
            "if",
            "for",
            "+",
            "-",
            "*",
            "/",
            "<",
            ">",
            "[",
        ):
            summary[x + s + t] += 1
        w = names[i]
        if w:
            counts[w] += 1
            role = (
                "attr"
                if b == "."
                else (
                    "call"
                    if y == "("
                    else (
                        "array" if y == "[" else "define" if y in ("=", ":=") else "use"
                    )
                )
            )
            reuse[x + " " + role + " " + str(min(4, counts[w]))] += 1
            reuse[
                b + " " + x + " " + y + (" new" if counts[w] == 1 else " repeat")
            ] += 1
        if t in ("N", "$"):
            blocks[prev_line + " " + x + " " + str((i - start + 1).bit_length())] += 1
            blocks["tail " + x + " " + y] += 1
    for name, n in counts.items():
        summary["name " + shape(name) + " " + str(min(5, n))] += 1
    summary["nest " + str(maxdepth)] += max(1, len(counts) // 2)
    result = {}
    for j, bag in enumerate(events):
        vector = Counter()
        for word, n in bag.items():
            h = zlib.crc32(word.encode())
            vector[h % DIM] += (1 if h >> 31 else -1) * math.sqrt(n)
        norm = math.sqrt(math.fsum(v * v for v in vector.values())) or 1.0
        result.update({j * DIM + k: v / norm for k, v in vector.items() if v})
    return result
