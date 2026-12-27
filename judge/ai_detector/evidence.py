"""Language-specific preprocessing for full programs. Never execute submissions."""

import ast
import io
import re
import textwrap
import tokenize
import warnings

from tree_sitter import Language, Parser
import tree_sitter_cpp
import tree_sitter_java

PYTHON_TOKENS = {tokenize.NAME, tokenize.NUMBER, tokenize.STRING, tokenize.OP}
PYTHON_TOKENS.update(
    getattr(tokenize, name)
    for name in ("FSTRING_START", "FSTRING_MIDDLE", "FSTRING_END")
    if hasattr(tokenize, name)
)
COMMENTS = r"(?P<comment>//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z))"
QUOTED = r""""(?:\\[\s\S]|[^"\\\r\n])*"|'(?:\\[\s\S]|[^'\\\r\n])*' """.strip()
CPP_RAW = r'(?:u8|[uUL])?R"(?P<delimiter>[^\s()\\]{0,16})\([\s\S]*?\)(?P=delimiter)"'
JAVA_BLOCK = r'"""(?:\\[\s\S]|(?!""")[^\\])*"""'
OPERATORS = r"<<=|>>=|<=>|->\*|\.\.\.|::|\.\*|->|\+\+|--|&&|\|\||[+\-*/%&|^!=<>]=|<<|>>"
CPP_NUMBER = r"(?:\d|\.\d)(?:[eEpP][+-]|[\w.]|'\w)*"
JAVA_NUMBER = r"(?:\d|\.\d)(?:[eEpP][+-]|[\w.])*"


def c_like(literal, number, operators):
    return re.compile(
        "|".join(
            (
                COMMENTS,
                literal,
                QUOTED,
                number,
                r"[^\W\d][\w$]*|\$[\w$]*",
                operators,
                r"[^\s]",
            )
        )
    )


CPP = c_like(CPP_RAW + "|(?:u8|[uUL])(?:" + QUOTED + ")", CPP_NUMBER, OPERATORS)
JAVA = c_like(JAVA_BLOCK, JAVA_NUMBER, r">>>=?|" + OPERATORS)
JAVA_UNICODE = re.compile(r"\\u+([0-9a-fA-F]{4})|\\")


def java_unicode(code):
    # Java translates eligible Unicode escapes before recognizing comments and strings.
    backslashes, last, translated = 0, 0, False

    def replace(match):
        nonlocal backslashes, last, translated
        if match.start() != last:
            backslashes, translated = 0, False
        last = match.end()
        if match[1] and (translated or backslashes % 2 == 0):
            value = chr(int(match[1], 16))
            backslashes = backslashes + 1 if value == "\\" else 0
            translated = True
            return value
        backslashes = backslashes + 1 if not match[1] else 0
        translated = False
        return match[0]

    return JAVA_UNICODE.sub(replace, code)


def source_tokens(code, language):
    code = code.replace("\r\n", "\n").replace("\r", "\n")
    if language == "Python":
        tokens = []
        try:
            for item in tokenize.generate_tokens(io.StringIO(code).readline):
                if item.type in PYTHON_TOKENS:
                    tokens.append(item.string)
                elif item.type == tokenize.ERRORTOKEN:
                    return None
        except (tokenize.TokenError, SyntaxError, UnicodeError):
            return None
        return tuple(tokens)
    if language == "C++":
        code = re.sub(r"\\[ \t]*\n", "", code)
        lexer = CPP
    elif language == "Java":
        code = java_unicode(code)
        lexer = JAVA
    else:
        raise ValueError(f"Unsupported evidence language {language}")
    return tuple(
        match[0] for match in lexer.finditer(code) if match.lastgroup != "comment"
    )


def normalize_code(code):
    code = "\n".join(line.rstrip() for line in code.splitlines()).strip("\n")
    fence = re.fullmatch(
        r"```(?:python|py|c\+\+|cpp|java)?\s*\n(.*)\n```",
        code,
        re.DOTALL | re.IGNORECASE,
    )
    if fence:
        code = fence[1]
    return textwrap.dedent(code)


def python_syntax(code):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        try:
            return ast.parse(code, type_comments=True)
        except (ValueError, SyntaxError, RecursionError):
            return None


DELIMITERS = {"(": ")", "[": "]", "{": "}"}


def same_statements(left, right):
    return len(left) == len(right) and all(
        ast.dump(a) == ast.dump(b) for a, b in zip(left, right, strict=True)
    )


def python_authored_source(source, starter):
    prefix = python_syntax(starter)
    if prefix is None:
        return None
    if not prefix.body:
        return source
    submission = python_syntax(source)
    if submission is None:
        return None
    size = len(prefix.body)
    try:
        inherited = submission.body[:size]
        if not same_statements(prefix.body, inherited):
            return None
        authored = "\n".join(source.split("\n")[inherited[-1].end_lineno :])
        remaining = python_syntax(authored)
        if remaining is not None and same_statements(
            submission.body[size:], remaining.body
        ):
            return authored
    except RecursionError:
        return None
    return None


def separate_lexical_prelude(source, starter, language):
    if source == starter:
        return ""
    if not source.startswith(starter + "\n") or starter.rstrip().endswith("\\"):
        return None
    authored = source[len(starter) + 1 :].lstrip("\r\n")
    inherited = source_tokens(starter, language)
    tail = source_tokens(authored, language)
    if (
        inherited is None
        or tail is None
        or source_tokens(source, language) != inherited + tail
    ):
        return None
    if inherited and inherited[-1] not in (";", "}"):
        if language != "C++" or not starter.split("\n")[-1].lstrip().startswith("#"):
            return None
    balance = []
    for token in inherited:
        if token in DELIMITERS:
            balance.append(DELIMITERS[token])
        elif token in DELIMITERS.values() and (not balance or balance.pop() != token):
            return None
    return authored if not balance else None


PY_CONTROLS = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.IfExp,
    ast.Match,
    ast.ExceptHandler,
    ast.comprehension,
)
BRANCHES = {
    "if_statement",
    "switch_statement",
    "for_statement",
    "while_statement",
    "do_statement",
    "catch_clause",
}
EXTRA = {
    "Java": {"switch_expression", "enhanced_for_statement", "ternary_expression"},
    "C++": {"for_range_loop", "conditional_expression"},
}
GRAMMARS = {
    "Java": Language(tree_sitter_java.language()),
    "C++": Language(tree_sitter_cpp.language()),
}


def program(code, lang):
    if lang == "Python":
        tree = python_syntax(code)
        if (
            tree is None
            or sum(isinstance(node, PY_CONTROLS) for node in ast.walk(tree)) < 3
        ):
            return
        return code
    root = Parser(GRAMMARS[lang]).parse(code.encode()).root_node
    if root.has_error:
        return
    stack = [root]
    count = 0
    selected = BRANCHES | EXTRA[lang]
    while stack:
        node = stack.pop()
        count += node.type in selected
        if count >= 3:
            return code
        stack.extend(node.named_children)


def normalized_inputs(source, starter):
    """Check raw byte limits before normalizing either input for scoring or reuse."""
    if not source or max(len(source.encode()), len((starter or "").encode())) > 32000:
        return None
    return normalize_code(source), normalize_code(starter or "")


def authored_program(source, language, starter=None):
    """Fail closed for uncertain starter boundaries and insufficient evidence."""
    inputs = normalized_inputs(source, starter)
    if inputs is None:
        return None
    code, template = inputs
    if template:
        if language == "Python":
            code = python_authored_source(code, template)
        else:
            code = separate_lexical_prelude(code, template, language)
        if not code:
            return None
    tokens = source_tokens(code, language)
    if tokens is None or len(tokens) < 192:
        return None
    return program(code, language)
