"""Generative UI for the terminal: a model streams a small declarative
program, this module parses it incrementally and paints it as styled rows.

This is the terminal port of the "Intelligent UI" pattern (see the thesysdev
open-intelligent-ui reference): the model does not answer in prose alone, it
composes an answer out of a fixed catalog of components, binds inputs to
``$variables``, computes everything shown from them with ``@functions``, and
the host renders the result *while it streams*.

The language is OpenUI Lang 1.0 (line-oriented assignments)::

    root = Col([head, controls, total], 2)
    $people = 4
    head = Title("Split for " + $people, "lg")
    controls = Slider($people, 1, 12, 1, "People")
    total = Text("Each pays " + @Format(@Round(96 / @Max([$people, 1]), 2), "currency"))

Terminal adaptations versus the web reference:

* Interactive components are reached with Tab / Shift-Tab (or arrows on
  buttons) and operated with arrows, space and typing, mirroring
  :class:`ctx.term.menu.Menu` and the ``ask_user`` block -- or with the
  mouse, when the host routes mouse reports to :meth:`GenUI.handle_mouse`:
  clicking focuses and applies a widget (sliders take their value from the
  column and drag, choices pick the clicked option, buttons activate),
  moving hovers, and the wheel steps the widget under the pointer. While a
  program is still streaming it is display-only; the host decides when to
  route input to it (``@ToAssistant`` / ``@CopyToClipboard`` / ``@OpenUrl``
  surface as drained actions rather than side effects).
* Width is terminal cells, not pixels. ``Row``/``Grid``/``Card`` allocate
  cells through :mod:`ctx.term.ansi` measurements; ``Chart`` is ASCII bars,
  sparklines or a stacked proportion bar; ``Math`` goes through
  :mod:`ctx.term.latex`; ``Text``/``Markdown`` through
  :mod:`ctx.term.markdown`.
* Components with no honest terminal form degrade instead of failing:
  ``Map`` becomes a numbered place list, ``SearchImage``/``Image`` a labelled
  placeholder, ``Svg`` a caption, ``HtmlView``/``YouTube`` a text stub,
  ``Carousel``/``Popover``/``Flashcard`` flatten to their content.

Hosts normally do not call the parser directly. Wrap a program in a block
whose ``rows(width)`` returns ``GenUI(source).render(width, streaming=...)``
and route keys to ``handle_key`` when the block is focused; feed it from a
fenced ```` ```genui ```` segment (see :func:`extract_segments`) or from a
whole response that is one program, steered by :func:`system_prompt`.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import math
import random
import re
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TypeGuard

from ctx.term import ansi, markdown
from ctx.term import cache as _cache
from ctx.term import theme as _theme

logger = logging.getLogger(__name__)

__all__ = ["GenUI", "Segment", "extract_segments", "parse_mouse_event", "render", "system_prompt"]


# ---------------------------------------------------------------------------
# Tokenizer + parser (one assignment per line, OpenUI Lang 1.0 subset)
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
  | (?P<string>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')
  | (?P<number>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|\.\d+)
  | (?P<var>\$[A-Za-z_]\w*)
  | (?P<func>@[A-Za-z_]\w*)
  | (?P<ident>[A-Za-z_]\w*)
  | (?P<op>==|!=|>=|<=|&&|\|\||[()\[\]{},:?.+\-*/%<>=!])
""",
    re.VERBOSE,
)


@dataclass(frozen=True)
class _Tok:
    kind: str
    text: str


def _tokenize(line: str) -> list[_Tok]:
    tokens: list[_Tok] = []
    pos = 0
    while pos < len(line):
        match = _TOKEN_RE.match(line, pos)
        if match is None:
            raise ValueError(f"bad character {line[pos]!r} at column {pos}")
        pos = match.end()
        kind = match.lastgroup or ""
        if kind == "ws":
            continue
        tokens.append(_Tok(kind, match.group()))
    return tokens


def _unquote(raw: str) -> str:
    body = raw[1:-1]
    return (
        body.replace("\\n", "\n")
        .replace("\\t", "\t")
        .replace("\\r", "\r")
        .replace('\\"', '"')
        .replace("\\'", "'")
        .replace("\\\\", "\\")
    )


class _Parser:
    """Recursive-descent parser for one assignment line's expression."""

    def __init__(self, tokens: list[_Tok]) -> None:
        self._tokens = tokens
        self._pos = 0

    def peek(self) -> _Tok | None:
        return self._tokens[self._pos] if self._pos < len(self._tokens) else None

    def next(self) -> _Tok:
        tok = self.peek()
        if tok is None:
            raise ValueError("unexpected end of statement")
        self._pos += 1
        return tok

    def accept(self, text: str) -> bool:
        tok = self.peek()
        if tok is not None and tok.text == text:
            self._pos += 1
            return True
        return False

    def expect(self, text: str) -> None:
        if not self.accept(text):
            raise ValueError(f"expected {text!r}")

    def at_end(self) -> bool:
        return self._pos >= len(self._tokens)

    def parse_expr(self) -> tuple:
        node = self._parse_or()
        if self.accept("?"):
            yes = self.parse_expr()
            self.expect(":")
            no = self.parse_expr()
            return ("tern", node, yes, no)
        return node

    def _parse_or(self) -> tuple:
        node = self._parse_and()
        while self.accept("||"):
            node = ("bin", "||", node, self._parse_and())
        return node

    def _parse_and(self) -> tuple:
        node = self._parse_cmp()
        while self.accept("&&"):
            node = ("bin", "&&", node, self._parse_cmp())
        return node

    def _parse_cmp(self) -> tuple:
        node = self._parse_add()
        while True:
            tok = self.peek()
            if tok is not None and tok.text in ("==", "!=", ">=", "<=", ">", "<"):
                self._pos += 1
                node = ("bin", tok.text, node, self._parse_add())
            else:
                return node

    def _parse_add(self) -> tuple:
        node = self._parse_mul()
        while True:
            tok = self.peek()
            if tok is not None and tok.text in ("+", "-"):
                self._pos += 1
                node = ("bin", tok.text, node, self._parse_mul())
            else:
                return node

    def _parse_mul(self) -> tuple:
        node = self._parse_unary()
        while True:
            tok = self.peek()
            if tok is not None and tok.text in ("*", "/", "%"):
                self._pos += 1
                node = ("bin", tok.text, node, self._parse_unary())
            else:
                return node

    def _parse_unary(self) -> tuple:
        tok = self.peek()
        if tok is not None and tok.text == "!":
            self._pos += 1
            return ("un", "!", self._parse_unary())
        if tok is not None and tok.text == "-":
            self._pos += 1
            return ("un", "-", self._parse_unary())
        return self._parse_postfix()

    def _parse_postfix(self) -> tuple:
        node = self._parse_primary()
        while True:
            if self.accept("."):
                name = self.next()
                if name.kind != "ident":
                    raise ValueError("expected field name after '.'")
                node = ("get", node, name.text)
            elif self.accept("["):
                index = self.parse_expr()
                self.expect("]")
                node = ("index", node, index)
            else:
                return node

    def _parse_args(self) -> list[tuple]:
        args: list[tuple] = []
        if self.accept(")"):
            return args
        while True:
            args.append(self.parse_expr())
            if self.accept(")"):
                return args
            self.expect(",")

    def _parse_primary(self) -> tuple:
        tok = self.next()
        if tok.kind == "string":
            return ("lit", _unquote(tok.text))
        if tok.kind == "number":
            return ("lit", float(tok.text) if any(c in tok.text for c in ".eE") else int(tok.text))
        if tok.kind == "var":
            return ("var", tok.text[1:])
        if tok.kind == "func":
            self.expect("(")
            return ("func", tok.text[1:], self._parse_args())
        if tok.kind == "ident":
            if tok.text == "true":
                return ("lit", True)
            if tok.text == "false":
                return ("lit", False)
            if tok.text == "null":
                return ("lit", None)
            if self.accept("("):
                return ("comp", tok.text, self._parse_args())
            return ("ref", tok.text)
        if tok.text == "(":
            node = self.parse_expr()
            self.expect(")")
            return node
        if tok.text == "[":
            items: list[tuple] = []
            if self.accept("]"):
                return ("arr", items)
            while True:
                items.append(self.parse_expr())
                if self.accept("]"):
                    return ("arr", items)
                self.expect(",")
        if tok.text == "{":
            pairs: list[tuple[str, tuple]] = []
            if self.accept("}"):
                return ("obj", pairs)
            while True:
                key = self.next()
                if key.kind == "string":
                    name = _unquote(key.text)
                elif key.kind == "ident":
                    name = key.text
                else:
                    raise ValueError("expected object key")
                self.expect(":")
                pairs.append((name, self.parse_expr()))
                if self.accept("}"):
                    return ("obj", pairs)
                self.expect(",")
        raise ValueError(f"unexpected {tok.text!r}")


@dataclass
class _Program:
    defs: dict[str, tuple] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


_ASSIGN_RE = re.compile(r"^\s*(\$?[A-Za-z_]\w*)\s*=\s*(.+)$")


def _parse_line(line: str) -> tuple:
    """Parse one assignment line into ``("skip")``, ``("err", msg)`` or
    ``("ok", name, node)``. Kept line-independent so a streaming host can
    cache results for the stable prefix and only re-parse the tail."""
    stripped = line.strip()
    if not stripped or stripped.startswith("//"):
        return ("skip",)
    match = _ASSIGN_RE.match(line)
    if match is None:
        return ("err", f"not an assignment: {stripped[:40]!r}")
    name, rhs = match.group(1), match.group(2)
    try:
        parser = _Parser(_tokenize(rhs))
        node = parser.parse_expr()
        if not parser.at_end():
            extra = parser.peek()
            raise ValueError(f"trailing tokens: {extra.text if extra else ''!r}")
    except (ValueError, IndexError) as exc:
        return ("err", str(exc))
    return ("ok", name, node)


def _parse_program(source: str, line_cache: dict[str, tuple] | None = None) -> _Program:
    """Parse every complete assignment; incomplete lines are skipped.

    During streaming the last line is routinely half-written (an open string
    or bracket), so skipping it -- instead of failing the whole program --
    is what makes the progressive reveal possible. ``errors`` records the
    skipped lines; it is empty exactly when the program is complete.

    ``line_cache`` (optional) maps a line's text to its :func:`_parse_line`
    result so an unchanged prefix is not re-tokenized on every stream chunk;
    only lines new since the last call are actually parsed.
    """
    program = _Program()
    seen: set[str] = set()
    for lineno, line in enumerate(source.splitlines(), 1):
        if line_cache is not None:
            result = line_cache.get(line)
            if result is None:
                result = _parse_line(line)
                # Only memoize settled outcomes; a half-written streaming tail
                # changes text every frame and would just bloat the cache.
                if result[0] != "err":
                    line_cache[line] = result
        else:
            result = _parse_line(line)
        kind = result[0]
        if kind == "skip":
            continue
        if kind == "err":
            program.errors.append(f"line {lineno}: {result[1]}")
            continue
        name, node = result[1], result[2]
        key = name if not name.startswith("$") else "$" + name[1:]
        program.defs[key] = node
        if key not in seen:
            seen.add(key)
            program.order.append(key)
    return program


# ---------------------------------------------------------------------------
# Evaluation: $state, definitions, expressions and the @function catalog
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Binding:
    """A component argument that is a live ``$variable`` reference."""

    name: str
    value: object


@dataclass(frozen=True)
class _ActionStep:
    name: str
    args: tuple
    locals_snapshot: tuple  # sorted (name, value) pairs captured at render time


_ACTION_FUNCS = ("Set", "Reset", "ToAssistant", "CopyToClipboard", "OpenUrl")

#: Cache marker for a definition currently being evaluated (a cycle reads null).
_IN_PROGRESS = object()


def _is_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _str(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, _Binding):
        return _str(value.value)
    return str(value)


def _truthy(value: object) -> bool:
    if isinstance(value, _Binding):
        value = value.value
    return bool(value)


def _unwrap(value: object) -> object:
    return value.value if isinstance(value, _Binding) else value


class _Evaluator:
    def __init__(self, program: _Program, state: dict) -> None:
        self.program = program
        self.state = state
        self.errors: set[str] = set()

    def eval(self, node: tuple, local: dict | None = None, cache: dict | None = None) -> object:
        local = local or {}
        cache = cache if cache is not None else {}
        kind = node[0]
        if kind == "lit":
            return node[1]
        if kind == "var":
            return self.state.get(node[1])
        if kind == "arr":
            return [self.eval(item, local, cache) for item in node[1]]
        if kind == "obj":
            return {key: self.eval(val, local, cache) for key, val in node[1]}
        if kind == "ref":
            name = node[1]
            if name in local:
                return local[name]
            if name in cache:
                # A completed def (or the in-progress sentinel for a cycle).
                return None if cache[name] is _IN_PROGRESS else cache[name]
            target = self.program.defs.get(name)
            if target is None:
                self.errors.add(f"undefined reference: {name}")
                return None
            cache[name] = _IN_PROGRESS
            result = self.eval(target, {}, cache)
            cache[name] = result
            return result
        if kind == "get":
            return self._field(self.eval(node[1], local, cache), node[2])
        if kind == "index":
            return self._index(self.eval(node[1], local, cache), self.eval(node[2], local, cache))
        if kind == "un":
            value = self.eval(node[2], local, cache)
            if node[1] == "!":
                return not _truthy(value)
            return -value if _is_number(value) else None
        if kind == "tern":
            branch = node[2] if _truthy(self.eval(node[1], local, cache)) else node[3]
            return self.eval(branch, local, cache)
        if kind == "bin":
            return self._binary(node[1], node[2], node[3], local, cache)
        if kind == "comp":
            return ("__comp__", node[1], self._eval_args(node[2], local, cache))
        if kind == "func":
            return self._func(node[1], node[2], local, cache)
        return None

    def _eval_args(self, args: list[tuple], local: dict, cache: dict) -> list:
        out: list = []
        for arg in args:
            if arg[0] == "var":
                out.append(_Binding(arg[1], self.state.get(arg[1])))
            else:
                out.append(self.eval(arg, local, cache))
        return out

    def _func(self, name: str, args: list[tuple], local: dict, cache: dict) -> object:
        if name in _ACTION_FUNCS:
            snapshot = tuple(sorted(local.items(), key=lambda kv: kv[0]))
            return _ActionStep(name, tuple(args), snapshot)
        if name == "Each":
            if len(args) != 3:
                return None
            items = self.eval(args[0], local, cache)
            varname = self.eval(args[1], local, cache)
            if not isinstance(items, list) or not isinstance(varname, str):
                return None
            rows = []
            for item in items:
                inner = {**local, varname: item}
                rows.append(self.eval(args[2], inner, cache))
            return rows
        fn = _FUNCTIONS.get(name)
        if fn is None:
            self.errors.add(f"unknown function: @{name}")
            return None
        values = [self.eval(arg, local, cache) for arg in args]
        try:
            return fn(values)
        except Exception:  # a bad argument makes a call null, as in OpenUI 1.0  # noqa: BLE001
            return None

    def _field(self, obj: object, name: str) -> object:
        obj = _unwrap(obj)
        if isinstance(obj, dict):
            return obj.get(name)
        if isinstance(obj, list):
            return [row.get(name) if isinstance(row, dict) else None for row in obj]
        return None

    def _index(self, obj: object, index: object) -> object:
        obj = _unwrap(obj)
        if isinstance(obj, dict) and isinstance(index, str):
            return obj.get(index)
        if isinstance(obj, (list, str)) and _is_number(index):
            i = int(index)
            if -len(obj) <= i < len(obj):
                return obj[i]
        return None

    def _binary(self, op: str, left: tuple, right: tuple, local: dict, cache: dict) -> object:
        if op == "&&":
            return bool(
                _truthy(self.eval(left, local, cache)) and _truthy(self.eval(right, local, cache))
            )
        if op == "||":
            return bool(
                _truthy(self.eval(left, local, cache)) or _truthy(self.eval(right, local, cache))
            )
        left_v = _unwrap(self.eval(left, local, cache))
        right_v = _unwrap(self.eval(right, local, cache))
        try:
            if op == "+":
                if isinstance(left_v, str) or isinstance(right_v, str):
                    return _str(left_v) + _str(right_v)
                if _is_number(left_v) and _is_number(right_v):
                    return left_v + right_v
                return None
            if op in ("-", "*", "/", "%"):
                if not (_is_number(left_v) and _is_number(right_v)):
                    return None
                if op == "-":
                    return left_v - right_v
                if op == "*":
                    return left_v * right_v
                if op == "/":
                    return None if right_v == 0 else left_v / right_v
                return None if right_v == 0 else left_v % right_v
            if op == "==":
                return left_v == right_v
            if op == "!=":
                return left_v != right_v
            if _is_number(left_v) and _is_number(right_v):
                return _apply_cmp(float(left_v), float(right_v), op)
            if isinstance(left_v, str) and isinstance(right_v, str):
                return _apply_cmp(left_v, right_v, op)
            return None
        except Exception:  # noqa: BLE001
            return None


# -- @function catalog -------------------------------------------------------


def _list_of(args: list, index: int = 0) -> list | None:
    value = _unwrap(args[index]) if len(args) > index else None
    return value if isinstance(value, list) else None


def _numbers(value: object) -> list | None:
    value = _unwrap(value)
    if not isinstance(value, list) or not all(_is_number(v) for v in value):
        return None
    return value


def _num(value: object) -> float | None:
    value = _unwrap(value)
    return float(value) if _is_number(value) else None


def _rows_of(args: list) -> list | None:
    rows = _list_of(args)
    return rows if rows is not None and all(isinstance(r, dict) for r in rows) else None


def _field_values(rows: list[dict], field_name: str) -> list:
    if field_name == "":
        return list(rows)
    return [row.get(field_name) for row in rows]


def _apply_cmp(left: object, right: object, op: str) -> bool | None:
    if _is_number(left) and _is_number(right):
        a, b = float(left), float(right)
        return {">": a > b, "<": a < b, ">=": a >= b, "<=": a <= b, "==": a == b, "!=": a != b}[op]
    if isinstance(left, str) and isinstance(right, str):
        return {
            ">": left > right,
            "<": left < right,
            ">=": left >= right,
            "<=": left <= right,
            "==": left == right,
            "!=": left != right,
        }[op]
    return None


def _compare(left: object, op: str, right: object) -> bool | None:
    if op == "contains" and isinstance(left, str) and isinstance(right, str):
        return right in left
    return _apply_cmp(left, right, op)


def _each_number(fn: Callable[[float], object]) -> Callable[[list], object]:
    def call(args: list) -> object:
        value = _unwrap(args[0]) if args else None
        if isinstance(value, list):
            nums = _numbers(value)
            return [fn(v) for v in nums] if nums is not None else None
        num = _num(value)
        return fn(num) if num is not None else None

    return call


def _fn_format(args: list) -> str | None:
    value = _num(args[0]) if args else None
    if value is None:
        return None
    kind = _str(args[1]) if len(args) > 1 and args[1] is not None else "number"
    decimals = None
    if len(args) > 2 and _is_number(args[2]):
        decimals = int(args[2])
    currency = _str(args[3]) if len(args) > 3 and args[3] else "USD"
    symbols = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "CHF": "CHF "}
    if kind == "percent":
        places = 0 if decimals is None else decimals
        return f"{value:,.{places}f}%"
    if kind == "compact":
        places = 1 if decimals is None else decimals
        sign = "-" if value < 0 else ""
        magnitude = abs(value)
        for factor, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
            if magnitude >= factor:
                return f"{sign}{magnitude / factor:,.{places}f}{suffix}"
        return f"{value:,.0f}"
    if kind == "currency":
        places = 2 if decimals is None else decimals
        symbol = symbols.get(currency, currency + " ")
        return f"{symbol}{value:,.{places}f}"
    places = 0 if decimals is None else decimals
    return f"{value:,.{places}f}"


def _parse_date(value: object) -> date | datetime | None:
    value = _unwrap(value)
    if _is_number(value):
        return datetime.fromtimestamp(value)
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _as_date(value: object) -> date | None:
    parsed = _parse_date(value)
    if isinstance(parsed, datetime):
        return parsed.date()
    return parsed


def _add_months(day: date, months: int) -> date:
    month = day.month - 1 + months
    year, month = day.year + month // 12, month % 12 + 1
    days_in_month = [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28]
    last = days_in_month[month - 1] if month != 2 else days_in_month[1]
    return date(year, month, min(day.day, last if month != 2 else days_in_month[1]))


def _agg(values: list, agg: str) -> object:
    nums = [v for v in values if _is_number(v)]
    if agg == "count":
        return len(values)
    if not nums:
        return None
    if agg == "sum":
        return sum(nums)
    if agg == "avg":
        return sum(nums) / len(nums)
    if agg == "min":
        return min(nums)
    if agg == "max":
        return max(nums)
    return None


def _fn_groupby(args: list) -> list | None:
    rows = _rows_of(args)
    if rows is None or len(args) < 2:
        return None
    key, field_name = _str(args[1]), _str(args[2]) if len(args) > 2 else None
    agg = _str(args[3]) if len(args) > 3 and args[3] else "sum"
    order: list = []
    groups: dict = {}
    for row in rows:
        bucket = row.get(key)
        if bucket not in groups:
            groups[bucket] = []
            order.append(bucket)
        groups[bucket].append(row.get(field_name) if field_name else row)
    return [{"key": k, "value": _agg(groups[k], agg)} for k in order]


def _fn_pivot(args: list) -> list | None:
    rows = _rows_of(args)
    if rows is None or len(args) < 4:
        return None
    row_key, col_key, field_name = _str(args[1]), _str(args[2]), _str(args[3])
    agg = _str(args[4]) if len(args) > 4 and args[4] else "sum"
    row_order: list = []
    col_order: list = []
    cells: dict = {}
    for row in rows:
        r, c = row.get(row_key), row.get(col_key)
        if r not in row_order:
            row_order.append(r)
        if c not in col_order:
            col_order.append(c)
        cells.setdefault((r, c), []).append(row.get(field_name))
    out = []
    for r in row_order:
        entry = {row_key: r}
        for c in col_order:
            entry[_str(c)] = _agg(cells.get((r, c), []), agg)
        out.append(entry)
    return out


def _fn_bucket(args: list) -> list | None:
    rows = _rows_of(args)
    if rows is None or len(args) < 3:
        return None
    date_field, unit = _str(args[1]), _str(args[2])
    field_name = _str(args[3]) if len(args) > 3 and args[3] is not None else None
    agg = _str(args[4]) if len(args) > 4 and args[4] else "sum"
    buckets: dict[date, list] = {}
    for row in rows:
        day = _as_date(row.get(date_field))
        if day is None:
            continue
        if unit == "week":
            day -= timedelta(days=day.weekday())
        elif unit == "month":
            day = day.replace(day=1)
        buckets.setdefault(day, []).append(row.get(field_name) if field_name else row)
    if not buckets:
        return []
    start, end = min(buckets), max(buckets)
    out: list[dict] = []
    current = start
    while current <= end:
        value = _agg(buckets.get(current, []), agg)
        out.append({"key": current.isoformat(), "value": 0 if value is None else value})
        if unit == "week":
            current += timedelta(days=7)
        elif unit == "month":
            current = _add_months(current, 1)
        else:
            current += timedelta(days=1)
    return out


def _fn_histogram(args: list) -> list | None:
    nums = _numbers(args[0]) if args else None
    if nums is None or len(args) < 2 or not _is_number(args[1]):
        return None
    bins = max(1, int(args[1]))
    lo = float(args[2]) if len(args) > 2 and _is_number(args[2]) else (min(nums) if nums else 0.0)
    hi = float(args[3]) if len(args) > 3 and _is_number(args[3]) else (max(nums) if nums else lo)
    if hi <= lo:
        hi = lo + 1
    width = (hi - lo) / bins
    counts = [0] * bins
    for value in nums:
        index = min(bins - 1, max(0, int((value - lo) / width)))
        counts[index] += 1
    return [{"key": round(lo + i * width, 4), "value": counts[i]} for i in range(bins)]


_UNITS: dict[str, tuple[str, float]] = {}
for _name, _dim, _factor in [
    ("mm", "len", 0.001),
    ("cm", "len", 0.01),
    ("m", "len", 1.0),
    ("km", "len", 1000.0),
    ("in", "len", 0.0254),
    ("ft", "len", 0.3048),
    ("yd", "len", 0.9144),
    ("mi", "len", 1609.344),
    ("mg", "mass", 0.001),
    ("g", "mass", 1.0),
    ("kg", "mass", 1000.0),
    ("oz", "mass", 28.3495),
    ("lb", "mass", 453.592),
    ("st", "mass", 6350.29),
    ("ml", "vol", 1.0),
    ("l", "vol", 1000.0),
    ("tsp", "vol", 4.92892),
    ("tbsp", "vol", 14.7868),
    ("floz", "vol", 29.5735),
    ("cup", "vol", 236.588),
    ("pt", "vol", 473.176),
    ("qt", "vol", 946.353),
    ("gal", "vol", 3785.41),
    ("m/s", "speed", 1.0),
    ("km/h", "speed", 1 / 3.6),
    ("mph", "speed", 0.44704),
    ("kn", "speed", 0.514444),
    ("m2", "area", 1.0),
    ("km2", "area", 1e6),
    ("ft2", "area", 0.092903),
    ("ha", "area", 1e4),
    ("acre", "area", 4046.86),
]:
    _UNITS[_name] = (_dim, _factor)


def _fn_convert(args: list) -> float | None:
    if len(args) < 3:
        return None
    value = _num(args[0])
    if value is None:
        return None
    source, target = _str(args[1]).lower(), _str(args[2]).lower()
    if source in ("c", "f", "k") and target in ("c", "f", "k"):
        celsius = (
            value if source == "c" else (value - 32) * 5 / 9 if source == "f" else value - 273.15
        )
        return (
            celsius
            if target == "c"
            else celsius * 9 / 5 + 32
            if target == "f"
            else celsius + 273.15
        )
    if source not in _UNITS or target not in _UNITS:
        return None
    dim_s, factor_s = _UNITS[source]
    dim_t, factor_t = _UNITS[target]
    return value * factor_s / factor_t if dim_s == dim_t else None


def _fn_allocate(args: list) -> list | None:
    weights = _numbers(args[1]) if len(args) > 1 else None
    total = _num(args[0]) if args else None
    if weights is None or total is None or sum(weights) <= 0:
        return None
    decimals = int(args[2]) if len(args) > 2 and _is_number(args[2]) else 2
    scale = 10**decimals
    units_total = round(total * scale)
    shares = [total * w / sum(weights) for w in weights]
    units = [math.floor(s * scale) for s in shares]
    remainders = sorted(
        range(len(weights)), key=lambda i: shares[i] * scale - units[i], reverse=True
    )
    for i in remainders[: units_total - sum(units)]:
        units[i] += 1
    return [u / scale for u in units]


def _fn_format_date(args: list) -> str | None:
    parsed = _parse_date(args[0]) if args else None
    if parsed is None:
        return None
    style = _str(args[1]) if len(args) > 1 and args[1] else "date"
    day = parsed.date() if isinstance(parsed, datetime) else parsed
    if style == "iso":
        return day.isoformat()
    if style == "weekday":
        return day.strftime("%a")
    if style == "month":
        return day.strftime("%b %Y")
    if style == "short":
        return f"{day.strftime('%b')} {day.day}"
    if style == "long":
        return day.strftime("%A, %B ") + f"{day.day}, {day.year}"
    if style == "date":
        return f"{day.strftime('%b')} {day.day}, {day.year}"
    if style in ("time", "datetime"):
        moment = parsed if isinstance(parsed, datetime) else datetime(day.year, day.month, day.day)
        hour = moment.strftime("%I").lstrip("0") or "12"
        clock = f"{hour}:{moment.minute:02d} {moment.strftime('%p')}"
        return clock if style == "time" else f"{day.strftime('%b')} {day.day}, {day.year} {clock}"
    return None


def _fn_stats(args: list) -> dict | None:
    nums = _numbers(args[0]) if args else None
    if not nums:
        return {"count": 0, "min": 0, "max": 0, "mean": 0, "median": 0, "stdev": 0}
    if nums is None:
        return None
    return {
        "count": len(nums),
        "min": min(nums),
        "max": max(nums),
        "mean": sum(nums) / len(nums),
        "median": statistics.median(nums),
        "stdev": statistics.pstdev(nums) if len(nums) > 1 else 0,
    }


def _fn_count(args: list) -> object:
    values = _list_of(args)
    return len(values) if values is not None else None


def _fn_first(args: list) -> object:
    values = _list_of(args)
    return values[0] if values else None


def _fn_last(args: list) -> object:
    values = _list_of(args)
    return values[-1] if values else None


def _fn_sum(args: list) -> object:
    nums = _numbers(args[0]) if args else None
    return sum(nums) if nums is not None else None


def _fn_avg(args: list) -> object:
    nums = _numbers(args[0]) if args else None
    return sum(nums) / len(nums) if nums else None


def _fn_min(args: list) -> object:
    nums = _numbers(args[0]) if args else None
    return min(nums) if nums else None


def _fn_max(args: list) -> object:
    nums = _numbers(args[0]) if args else None
    return max(nums) if nums else None


def _fn_round(args: list) -> object:
    if not args:
        return None
    decimals_value = _num(args[1]) if len(args) > 1 else None
    decimals = int(decimals_value) if decimals_value is not None else 0
    nums = _numbers(args[0])
    if nums is not None:
        return [round(v, decimals) for v in nums]
    value = _num(args[0])
    return round(value, decimals) if value is not None else None


def _fn_pow(args: list) -> object:
    if len(args) < 2:
        return None
    base, exponent = _num(args[0]), _num(args[1])
    return base**exponent if base is not None and exponent is not None else None


def _fn_clamp(args: list) -> object:
    if len(args) < 3:
        return None
    value, low, high = _num(args[0]), _num(args[1]), _num(args[2])
    if value is None or low is None or high is None:
        return None
    return max(low, min(high, value))


def _fn_percent(args: list) -> object:
    if len(args) < 2:
        return None
    part, total = _num(args[0]), _num(args[1])
    return 100 * part / total if part is not None and total else None


def _fn_lerp(args: list) -> object:
    if len(args) < 3:
        return None
    a, b, t = _num(args[0]), _num(args[1]), _num(args[2])
    if a is None or b is None or t is None:
        return None
    return a + (b - a) * t


def _fn_random(args: list) -> object:
    if len(args) < 2:
        return None
    low, high = _num(args[0]), _num(args[1])
    if low is None or high is None:
        return None
    if len(args) > 2 and _truthy(args[2]):
        return random.randint(math.ceil(low), math.floor(high))
    return random.uniform(low, high)


def _fn_plural(args: list) -> object:
    if len(args) < 2:
        return None
    word = _str(args[1])
    if _num(args[0]) == 1:
        return f"{_str(args[0])} {word}"
    plural = _str(args[2]) if len(args) > 2 and args[2] else word + "s"
    return f"{_str(args[0])} {plural}"


def _fn_duration(args: list) -> object:
    if not args:
        return None
    seconds = _num(args[0])
    if seconds is None:
        return None
    if len(args) > 1 and args[1] == "clock":
        if seconds >= 3600:
            return (
                f"{int(seconds // 3600)}:{int(seconds % 3600 // 60):02d}:{int(seconds % 60):02d}"
            )
        return f"{int(seconds // 60)}:{int(seconds % 60):02d}"
    if seconds >= 3600:
        return f"{int(seconds // 3600)}h {int(seconds % 3600 // 60):02d}m"
    if seconds >= 60:
        return f"{int(seconds // 60)}m {int(seconds % 60):02d}s"
    return f"{int(seconds)}s"


def _fn_payment(args: list) -> object:
    if len(args) < 3:
        return None
    principal, rate, periods = _num(args[0]), _num(args[1]), _num(args[2])
    if principal is None or rate is None or not periods:
        return None
    if rate == 0:
        return principal / periods
    monthly = rate / 100
    return principal * monthly / (1 - (1 + monthly) ** (-periods))


def _fn_add_days(args: list) -> object:
    if len(args) < 2:
        return None
    day, amount = _as_date(args[0]), _num(args[1])
    if day is None or amount is None:
        return None
    return (day + timedelta(days=int(amount))).isoformat()


def _fn_add_months(args: list) -> object:
    if len(args) < 2:
        return None
    day, amount = _as_date(args[0]), _num(args[1])
    if day is None or amount is None:
        return None
    return _add_months(day, int(amount)).isoformat()


def _fn_days_between(args: list) -> object:
    if len(args) < 2:
        return None
    start, end = _as_date(args[0]), _as_date(args[1])
    return (end - start).days if start is not None and end is not None else None


def _fn_months_between(args: list) -> object:
    if len(args) < 2:
        return None
    start, end = _as_date(args[0]), _as_date(args[1])
    if start is None or end is None:
        return None
    return (end.year - start.year) * 12 + end.month - start.month


def _fn_append(args: list) -> object:
    values = _list_of(args)
    return [*values, args[1]] if values is not None and len(args) > 1 else None


def _fn_prepend(args: list) -> object:
    values = _list_of(args)
    return [args[1], *values] if values is not None and len(args) > 1 else None


def _fn_concat(args: list) -> object:
    out: list = []
    for value in args:
        unwrapped = _unwrap(value)
        if isinstance(unwrapped, list):
            out.extend(unwrapped)
    return out


def _fn_toggle(args: list) -> object:
    values = _list_of(args)
    if values is None or len(args) < 2:
        return None
    return [v for v in values if v != args[1]] if args[1] in values else [*values, args[1]]


def _fn_includes(args: list) -> object:
    if len(args) < 2:
        return None
    haystack = _unwrap(args[0])
    if isinstance(haystack, str):
        return _str(args[1]) in haystack
    values = _list_of(args)
    return args[1] in values if values is not None else None


def _fn_index_of(args: list) -> object:
    values = _list_of(args)
    if values is None or len(args) < 2:
        return None
    return values.index(args[1]) if args[1] in values else -1


def _fn_take(args: list) -> object:
    values = _list_of(args)
    count = _num(args[1]) if len(args) > 1 else None
    if values is None or count is None:
        return None
    index = int(count)
    return values[:index] if index >= 0 else values[index:]


def _fn_unique(args: list) -> object:
    values = _list_of(args)
    return list(dict.fromkeys(values)) if values is not None else None


def _fn_reverse(args: list) -> object:
    values = _list_of(args)
    return list(reversed(values)) if values is not None else None


def _fn_shuffle(args: list) -> object:
    values = _list_of(args)
    return random.sample(values, len(values)) if values is not None else None


def _fn_pick(args: list) -> object:
    values = _list_of(args)
    return random.choice(values) if values else None


def _fn_flatten(args: list) -> object:
    values = _list_of(args)
    if values is None:
        return None
    return [v for lst in values if isinstance(lst, list) for v in lst]


def _fn_chunk(args: list) -> object:
    values = _list_of(args)
    size = _num(args[1]) if len(args) > 1 else None
    if values is None or size is None or int(size) <= 0:
        return None
    step = int(size)
    return [values[i : i + step] for i in range(0, len(values), step)]


def _fn_change(args: list) -> object:
    if len(args) < 2:
        return None
    current, previous = _num(args[0]), _num(args[1])
    return 100 * (current - previous) / previous if current is not None and previous else None


_FUNCTIONS: dict[str, Callable[[list], object]] = {
    "Count": _fn_count,
    "First": _fn_first,
    "Last": _fn_last,
    "Sum": _fn_sum,
    "Avg": _fn_avg,
    "Min": _fn_min,
    "Max": _fn_max,
    "Abs": _each_number(abs),
    "Floor": _each_number(math.floor),
    "Ceil": _each_number(math.ceil),
    "Round": _fn_round,
    "Pow": _fn_pow,
    "Sqrt": _each_number(lambda v: math.sqrt(v) if v >= 0 else None),
    "Clamp": _fn_clamp,
    "Percent": _fn_percent,
    "Lerp": _fn_lerp,
    "Random": _fn_random,
    "Format": _fn_format,
    "Plural": _fn_plural,
    "Pad": lambda a: (
        _str(a[0]).rjust(int(a[1]), _str(a[2])[:1] or "0")
        if len(a) > 1 and _is_number(a[1])
        else None
    ),
    "Upper": lambda a: _str(a[0]).upper() if a else None,
    "Lower": lambda a: _str(a[0]).lower() if a else None,
    "Trim": lambda a: _str(a[0]).strip() if a else None,
    "Capitalize": lambda a: _str(a[0]).title() if a else None,
    "Join": lambda a: (
        (_str(a[1]) if len(a) > 1 and a[1] is not None else ", ").join(
            _str(r.get(_str(a[2])) if len(a) > 2 and a[2] and isinstance(r, dict) else r)
            for r in _list_of(a) or []
            if r is not None
        )
        if _list_of(a) is not None
        else None
    ),
    "Split": lambda a: (
        [
            p.strip()
            for p in _str(a[0]).split(_str(a[1]) if len(a) > 1 and a[1] else ",")
            if p.strip()
        ]
        if a
        else None
    ),
    "Replace": lambda a: _str(a[0]).replace(_str(a[1]), _str(a[2])) if len(a) > 2 else None,
    "Duration": _fn_duration,
    "Default": lambda a: (
        a[1]
        if len(a) > 1
        and (a[0] is None or a[0] == "" or (isinstance(a[0], float) and math.isnan(a[0])))
        else (a[0] if a else None)
    ),
    "MixColor": lambda a: _mix_color(a),
    "Allocate": _fn_allocate,
    "Payment": _fn_payment,
    "Convert": _fn_convert,
    "Now": lambda a: datetime.now().isoformat(timespec="seconds"),
    "Today": lambda a: date.today().isoformat(),
    "FormatDate": _fn_format_date,
    "AddDays": _fn_add_days,
    "AddMonths": _fn_add_months,
    "DaysBetween": _fn_days_between,
    "MonthsBetween": _fn_months_between,
    "StartOf": lambda a: _start_of(a),
    "Range": lambda a: _range_list(a),
    "Append": _fn_append,
    "Prepend": _fn_prepend,
    "Concat": _fn_concat,
    "Remove": lambda a: _remove(a),
    "RemoveAt": lambda a: _remove_at(a),
    "Update": lambda a: _update(a),
    "Toggle": _fn_toggle,
    "Includes": _fn_includes,
    "Find": lambda a: _find(a),
    "IndexOf": _fn_index_of,
    "Take": _fn_take,
    "Slice": lambda a: _slice(a),
    "Unique": _fn_unique,
    "Reverse": _fn_reverse,
    "Shuffle": _fn_shuffle,
    "Pick": _fn_pick,
    "Flatten": _fn_flatten,
    "Chunk": _fn_chunk,
    "Sort": lambda a: _sort(a),
    "Filter": lambda a: _filter(a),
    "GroupBy": _fn_groupby,
    "Pivot": _fn_pivot,
    "Top": lambda a: _top(a),
    "Between": lambda a: _between(a),
    "Bucket": _fn_bucket,
    "Cumulative": lambda a: _cumulative(a),
    "MovingAvg": lambda a: _moving_avg(a),
    "Change": _fn_change,
    "Histogram": _fn_histogram,
    "Stats": _fn_stats,
}


def _mix_color(args: list) -> str | None:
    if len(args) < 3:
        return None
    try:
        start = [_int_hex(_str(args[0])[i : i + 2]) for i in (1, 3, 5)]
        end = [_int_hex(_str(args[1])[i : i + 2]) for i in (1, 3, 5)]
        t = max(0.0, min(1.0, _num(args[2]) or 0))
    except (ValueError, TypeError):
        return None
    return "#" + "".join(f"{round(s + (e - s) * t):02x}" for s, e in zip(start, end, strict=True))


def _int_hex(text: str) -> int:
    return int(text, 16)


def _start_of(args: list) -> str | None:
    if len(args) < 2:
        return None
    day = _as_date(args[0])
    if day is None:
        return None
    unit = _str(args[1])
    if unit == "week":
        day -= timedelta(days=day.weekday())
    elif unit == "month":
        day = day.replace(day=1)
    elif unit == "year":
        day = day.replace(month=1, day=1)
    else:
        return None
    return day.isoformat()


def _range_list(args: list) -> list | None:
    if len(args) < 2 or not all(_is_number(args[i]) for i in range(min(3, len(args)))):
        return None
    start, end = args[0], args[1]
    step = args[2] if len(args) > 2 else 1
    if step == 0:
        return None
    out: list = []
    value = start
    guard = 0
    while (value < end if step > 0 else value > end) and guard < 100000:
        out.append(value)
        value += step
        guard += 1
    return out


def _remove(args: list) -> list | None:
    rows = _list_of(args)
    if rows is None or len(args) < 3:
        return None
    field_name, value = _str(args[1]), args[2]
    if field_name == "":
        return [row for row in rows if row != value]
    return [row for row in rows if not (isinstance(row, dict) and row.get(field_name) == value)]


def _remove_at(args: list) -> list | None:
    rows = _list_of(args)
    if rows is None or len(args) < 2 or not _is_number(args[1]):
        return None
    rows = list(rows)
    index = int(args[1])
    if -len(rows) <= index < len(rows):
        del rows[index]
    return rows


def _update(args: list) -> list | None:
    rows = _rows_of(args)
    if rows is None or len(args) < 5:
        return None
    field_name, value, set_field, set_value = _str(args[1]), args[2], _str(args[3]), args[4]
    return [
        {**row, set_field: set_value} if row.get(field_name) == value else dict(row)
        for row in rows
    ]


def _find(args: list) -> object:
    rows = _list_of(args)
    if rows is None or len(args) < 3:
        return None
    field_name, value = _str(args[1]), args[2]
    if field_name == "":
        return next((row for row in rows if row == value), None)
    return next(
        (row for row in rows if isinstance(row, dict) and row.get(field_name) == value), None
    )


def _slice(args: list) -> object:
    if not args or len(args) < 2:
        return None
    value = _unwrap(args[0])
    if not isinstance(value, (list, str)) or not _is_number(args[1]):
        return None
    start = int(args[1])
    end = int(args[2]) if len(args) > 2 and _is_number(args[2]) else None
    return value[start:end]


def _sort(args: list) -> list | None:
    rows = _list_of(args)
    if rows is None or len(args) < 2:
        return None
    field_name = _str(args[1])
    descending = len(args) > 2 and _str(args[2]) == "desc"

    def key(row: object) -> tuple:
        value = row.get(field_name) if isinstance(row, dict) else row
        return (value is None, value if isinstance(value, (int, float, str)) else _str(value))

    return sorted(rows, key=key, reverse=descending)


def _filter(args: list) -> list | None:
    rows = _list_of(args)
    if rows is None or len(args) < 4:
        return None
    field_name, op, value = _str(args[1]), _str(args[2]), args[3]
    out = []
    for row in rows:
        cell = row if field_name == "" else row.get(field_name) if isinstance(row, dict) else None
        if _truthy(_compare(cell, op, value)):
            out.append(row)
    return out


def _top(args: list) -> list | None:
    rows = _list_of(args)
    if rows is None or len(args) < 3 or not _is_number(args[2]):
        return None
    field_name = _str(args[1])
    descending = not (len(args) > 3 and _str(args[3]) == "asc")

    def key(row: object) -> float:
        value = row.get(field_name) if isinstance(row, dict) else row
        return float(value) if _is_number(value) else float("-inf")

    return sorted(rows, key=key, reverse=descending)[: int(args[2])]


def _between(args: list) -> list | None:
    rows = _list_of(args)
    if rows is None or len(args) < 2:
        return None
    field_name = _str(args[1])
    low = args[2] if len(args) > 2 else None
    high = args[3] if len(args) > 3 else None

    def inside(cell: object) -> bool:
        if low is not None and cell is not None:
            # Dates compare by day; other values compare directly.
            lo, hi = (
                _compare(cell, ">=", low),
                _compare(cell, "<=", high if high is not None else cell),
            )
            if lo is None:
                lo = (_as_date(cell) or date.min) >= (_as_date(low) or date.min)
            if not lo:
                return False
        if high is not None and cell is not None:
            hi = _compare(cell, "<=", high)
            if hi is None:
                hi = (_as_date(cell) or date.max) <= (_as_date(high) or date.max)
            if not hi:
                return False
        return True

    return [row for row in rows if inside(row.get(field_name) if isinstance(row, dict) else row)]


def _cumulative(args: list) -> list | None:
    rows = _list_of(args)
    if rows is None or len(args) < 2:
        return None
    field_name = _str(args[1])
    out: list = []
    total: float = 0
    for row in rows:
        if field_name == "":
            if not _is_number(row):
                return None
            total += row
            out.append(total)
        elif isinstance(row, dict):
            value = row.get(field_name)
            if not _is_number(value):
                return None
            total += value
            out.append({**row, field_name: total})
        else:
            return None
    return out


def _moving_avg(args: list) -> list | None:
    rows = _list_of(args)
    if rows is None:
        return None
    if len(args) > 2 and isinstance(_unwrap(args[1]), str) and _is_number(args[2]):
        if not all(isinstance(r, dict) for r in rows):
            return None
        field_name, window = _str(args[1]), max(1, int(args[2]))
        out = []
        for index, row in enumerate(rows):
            window_values = [
                r.get(field_name) for r in rows[max(0, index - window + 1) : index + 1]
            ]
            nums = [v for v in window_values if _is_number(v)]
            out.append({**row, field_name: sum(nums) / len(nums) if nums else None})
        return out
    if len(args) > 1 and _is_number(args[1]):
        window = max(1, int(args[1]))
        nums = _numbers(rows)
        if nums is None:
            return None
        return [
            sum(nums[max(0, i - window + 1) : i + 1]) / len(nums[max(0, i - window + 1) : i + 1])
            for i in range(len(nums))
        ]
    return None


# ---------------------------------------------------------------------------
# Rendering evaluated values to terminal rows
# ---------------------------------------------------------------------------

_ICONS = {
    "check": "✓",
    "check-circle": "✓",
    "x": "✗",
    "x-circle": "✗",
    "plus": "+",
    "minus": "−",
    "arrow-right": "→",
    "arrow-left": "←",
    "arrow-up": "↑",
    "arrow-down": "↓",
    "clock": "◷",
    "calendar": "▦",
    "copy": "⧉",
    "info": "i",
    "alert-triangle": "!",
    "map-pin": "◎",
    "search": "⌕",
    "star": "★",
    "heart": "♥",
    "circle": "○",
    "dot": "•",
    "trash-2": "✕",
    "user": "◉",
    "user-plus": "+",
    "rotate-ccw": "↺",
    "shuffle": "⇄",
    "dices": "⚄",
    "shield-check": "✓",
    "lightbulb": "✦",
    "navigation": "➤",
    "hourglass": "◔",
    "party-popper": "✦",
    "calendar-plus": "+",
    "dollar-sign": "$",
    "percent": "%",
    "settings": "⚙",
    "menu": "☰",
    "chevron-down": "▾",
    "chevron-right": "▸",
    "external-link": "↗",
    "download": "↓",
    "upload": "↑",
    "edit": "✎",
    "file": "▤",
    "image": "▣",
    "video": "▷",
    "music": "♪",
    "home": "⌂",
    "lock": "⚿",
    "eye": "◉",
    "sun": "☀",
    "moon": "☾",
}


def _icon(name: object) -> str:
    return _ICONS.get(_str(name), "•")


def _color_style(color: object, theme) -> str:
    if not isinstance(color, str) or not color:
        return ""
    named = {
        "ink": theme.hint_style,
        "muted": theme.dim_style,
        "faint": theme.dim_style,
        "surface": theme.dim_style,
        "info": theme.link_style,
        "success": theme.green_style,
        "warning": theme.warning_style,
        "danger": theme.red_style,
        "primary": theme.selected_completion_style,
        "neutral": theme.dim_style,
        "purple": theme.swarm.people[3] if len(theme.swarm.people) > 3 else theme.hint_style,
        "pink": theme.swarm.people[4] if len(theme.swarm.people) > 4 else theme.hint_style,
    }
    if color in named:
        return named[color]
    if re.fullmatch(r"chart(\d+)", color):
        index = int(color[5:]) - 1
        people = theme.swarm.people
        return people[index % len(people)] if people else theme.hint_style
    if re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        r, g, b = (int(color[i : i + 2], 16) for i in (1, 3, 5))
        return f"\x1b[38;2;{r};{g};{b}m"
    if re.fullmatch(r"#[0-9a-fA-F]{3}", color):
        r, g, b = (int(c * 2, 16) for c in color[1:])
        return f"\x1b[38;2;{r};{g};{b}m"
    return ""


@dataclass
class _Focusable:
    kind: str
    binding: str | None = None
    action: object = None
    label: str = ""
    options: list = field(default_factory=list)  # (value, label, description)
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    input_type: str = "text"
    disabled: bool = False
    # Hit region in the rendered frame: filled from the render origin when
    # registered, sized by set_rect once the widget's rows are known.
    rect_row: int = 0
    rect_col: int = 0
    rect_height: int = 1
    rect_width: int = 0
    track: tuple[int, int] | None = None  # slider: (start_col, width)
    segments: list = field(default_factory=list)  # (col_start, col_end, value)
    segment_row: int = -1  # the frame row those segments sit on
    option_rows: list = field(default_factory=list)  # (row_start, row_end, value)


@dataclass
class _Ctx:
    width: int
    interactive: bool = False
    focus_index: int = 0
    focusables: list = field(default_factory=list)
    errors: set = field(default_factory=set)
    hover_index: int = -1
    # Origin (row, col) in the final frame of the component now rendering.
    # Containers set it per child as they walk; widgets register against it.
    org_row: int = 0
    org_col: int = 0

    def register(self, item: _Focusable) -> int:
        item.rect_row = self.org_row
        item.rect_col = self.org_col
        self.focusables.append(item)
        return len(self.focusables) - 1

    def set_rect(self, index: int, height: int, width: int) -> None:
        item = self.focusables[index]
        item.rect_height = max(1, height)
        item.rect_width = max(0, width)

    def shift_rects(self, start: int, end: int, dy: int) -> None:
        if not dy:
            return
        for item in self.focusables[start:end]:
            item.rect_row += dy
            if item.segment_row >= 0:
                item.segment_row += dy
            item.option_rows = [(r + dy, e + dy, v) for r, e, v in item.option_rows]

    def is_focused(self, index: int) -> bool:
        return self.interactive and index == self.focus_index

    def is_hovered(self, index: int) -> bool:
        return self.interactive and index == self.hover_index

    def is_highlighted(self, index: int) -> bool:
        return self.is_focused(index) or self.is_hovered(index)


def _is_comp(value: object, name: str | None = None) -> TypeGuard[tuple[str, str, list]]:
    return (
        isinstance(value, tuple)
        and len(value) == 3
        and value[0] == "__comp__"
        and (name is None or value[1] == name)
    )


def _arg(args: list, index: int, default: object = None) -> object:
    if index >= len(args):
        return default
    return _unwrap(args[index])


def _kids_of(value: object) -> list:
    value = _unwrap(value)
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _binding_name(value: object) -> str | None:
    return value.name if isinstance(value, _Binding) else None


def _plain(value: object) -> str:
    """One-line plain text for measuring and inline slots."""
    if value is None:
        return ""
    if isinstance(value, _Binding):
        return _plain(value.value)
    if isinstance(value, list):
        return " ".join(p for p in (_plain(v) for v in value) if p)
    if _is_comp(value):
        name, args = value[1], value[2]
        if name == "Icon":
            return _icon(_arg(args, 0))
        if name == "Badge":
            return f"[{_plain(_arg(args, 0))}]"
        if name in ("Text", "Title", "Caption", "Label", "Button", "Quote"):
            return _plain(_arg(args, 0))
        if name == "IconButton":
            return _icon(_arg(args, 0))
        return " ".join(p for p in (_plain(_arg(args, 0)),) if p)
    return _str(value)


def _options_of(value: object) -> list[tuple]:
    out: list[tuple] = []
    for item in _kids_of(value):
        if isinstance(item, dict):
            out.append(
                (
                    item.get("value", item.get("label")),
                    _str(item.get("label", item.get("value"))),
                    _str(item.get("description")),
                )
            )
        elif not _is_comp(item):
            out.append((item, _plain(item), ""))
    return out


_MD_CODE_RE = re.compile(r"`([^`\n]+)`")
_MD_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*|__([^_]+)__")
_MD_ITALIC_RE = re.compile(r"(?<!\w)\*([^*\n]+)\*(?!\w)|(?<!\w)_([^_\n]+)_(?!\w)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)\s]+\)")


def _inline_markup(text: str) -> str:
    """Markdown inline (``**bold**``, ``code``, links) -> ctx markup tags.

    Links degrade to their text: an OSC 8 target cannot survive wrapping
    inside a paragraph the way the standalone Link component can.
    """
    text = _MD_CODE_RE.sub(r"[term-code]\1[/term-code]", text)
    text = _MD_BOLD_RE.sub(lambda m: f"[bold]{m.group(1) or m.group(2)}[/bold]", text)
    text = _MD_ITALIC_RE.sub(lambda m: f"[italic]{m.group(1) or m.group(2)}[/italic]", text)
    return _MD_LINK_RE.sub(r"\1", text)


def _wrap_styled(
    text: str, cols: int, style: str = "", *, max_lines: int | None = None
) -> list[str]:
    cols = max(1, cols)
    if not text:
        return []
    rendered = ansi.wrap(ansi.markup_to_ansi(_inline_markup(text)), cols) or [""]
    if style:
        rendered = [f"{style}{row}{ansi.RESET}" if row else row for row in rendered]
    if max_lines is not None:
        rendered = rendered[:max_lines]
    return rendered


def _col_rows(children: list, width: int, ctx: _Ctx, gap: object, render) -> list[str]:
    if not children:
        return []
    gap_n = int(gap) if _is_number(gap) else None
    blanks = 1 if gap_n is None else 0 if gap_n <= 0 else 1 if gap_n <= 2 else 2
    rows: list[str] = []
    base_row, base_col = ctx.org_row, ctx.org_col
    for child in children:
        ctx.org_row = base_row + len(rows) + (blanks if rows else 0)
        ctx.org_col = base_col
        child_rows = render(child, width)
        if not child_rows:
            continue
        if rows and blanks:
            rows.extend([""] * blanks)
        rows.extend(child_rows)
    ctx.org_row, ctx.org_col = base_row, base_col
    return rows


def _natural_width(value: object) -> int:
    if value is None:
        return 0
    if isinstance(value, _Binding):
        return _natural_width(value.value)
    if isinstance(value, list):
        return max((_natural_width(v) for v in value), default=0)
    if _is_comp(value):
        name, args = value[1], value[2]
        if name == "Spacer":
            return 0
        if name == "Divider":
            return 10
        if name in ("Title", "Text", "Caption", "Label", "Quote"):
            return ansi.width(ansi.strip_ansi(ansi.markup_to_ansi(_plain(_arg(args, 0)))))
        if name == "Badge":
            return ansi.width(_plain(value)) + 1
        if name == "Button":
            # label + padding + focus-marker/icon reserve the renderer spends
            return ansi.width(_plain(_arg(args, 0))) + 6
        if name == "IconButton":
            return 1 + ansi.width(_plain(_arg(args, 2))) + 5
        if name == "Icon":
            return 1
        if name in ("Row",):
            kids = _kids_of(_arg(args, 0))
            gap_value = _arg(args, 1)
            gap = int(gap_value) if _is_number(gap_value) else 2
            return sum(_natural_width(k) for k in kids) + gap * max(0, len(kids) - 1)
        if name in ("Col", "Card", "Box", "Form", "Grid", "Carousel", "Pressable"):
            kids = _kids_of(_arg(args, 0))
            inner = max((_natural_width(k) for k in kids), default=0)
            return inner + (4 if name in ("Card", "Box") else 0)
        if name == "Checkbox":
            return ansi.width(_plain(_arg(args, 1))) + 6
        if name == "Timer":
            return ansi.width(_plain(_arg(args, 1))) + 8
        if name in (
            "Slider",
            "Select",
            "SegmentedControl",
            "RadioGroup",
            "Input",
            "TextArea",
            "DatePicker",
        ):
            label = _plain(_arg(args, 3)) or _plain(_arg(args, 1))
            return max(18, ansi.width(label) + 10)
        if name in ("Chart", "Table", "Map"):
            return 36
        if name in ("SearchImage", "Image"):
            return 20
        if name == "List":
            return max((_natural_width(i) for i in _kids_of(_arg(args, 0))), default=10) + 3
        return _natural_width(_arg(args, 0))
    return ansi.width(_plain(value))


def _zip_row(
    cells: list[list[str]], widths: list[int], gap_cells: int, align: object
) -> list[str]:
    height = max((len(c) for c in cells), default=0)
    if height == 0:
        return []
    mode = _str(align) if isinstance(_unwrap(align), str) else "start"
    gap_text = " " * gap_cells
    rows: list[str] = []
    for row_idx in range(height):
        parts: list[str] = []
        for cell, cell_width in zip(cells, widths, strict=True):
            if mode == "center":
                at = (height - len(cell)) // 2 + row_idx
            elif mode == "end":
                at = height - len(cell) + row_idx
            else:
                at = row_idx
            text = cell[at] if 0 <= at < len(cell) else ""
            parts.append(ansi.pad(text, cell_width) if text else " " * cell_width)
        rows.append(gap_text.join(parts).rstrip())
    return rows


def _row_rows(children: list, width: int, ctx: _Ctx, args: list, render) -> list[str]:
    if not children:
        return []
    gap_arg = _arg(args, 1)
    gap_cells = int(gap_arg) if _is_number(gap_arg) else 2
    gap_cells = max(0, min(gap_cells, 8))
    justify = _arg(args, 3)
    wrap = _truthy(_arg(args, 4))
    align = _arg(args, 2)
    naturals = [_natural_width(k) for k in children]
    total = sum(naturals) + gap_cells * (len(children) - 1)
    if wrap and total > width:
        lines: list[list] = []
        current: list = []
        current_width = 0
        for child, natural in zip(children, naturals, strict=True):
            needed = natural if not current else current_width + gap_cells + natural
            if current and needed > width:
                lines.append(current)
                current, current_width = [child], natural
            else:
                current.append(child)
                current_width = needed
        if current:
            lines.append(current)
        rows: list[str] = []
        base_row, base_col = ctx.org_row, ctx.org_col
        for line in lines:
            if rows:
                rows.append("")
            ctx.org_row = base_row + len(rows)
            ctx.org_col = base_col
            if len(line) == 1:
                # A lone too-wide child renders at full width; recursing with
                # wrap=True here would loop on the same single-child line.
                rows.extend(render(line[0], width))
            else:
                rows.extend(_row_rows(line, width, ctx, args, render))
        ctx.org_row, ctx.org_col = base_row, base_col
        return rows
    available = max(1, width - gap_cells * (len(children) - 1))
    widths = list(naturals)
    spacers = [i for i, k in enumerate(children) if _is_comp(k, "Spacer")]
    if sum(widths) > available:
        scale = available / max(1, sum(widths))
        widths = [max(1, int(w * scale)) for w in widths]
        short = available - sum(widths)
        idx = 0
        while short > 0 and widths:
            widths[idx % len(widths)] += 1
            short -= 1
            idx += 1
    else:
        leftover = available - sum(widths)
        if spacers and leftover > 0:
            share, extra = divmod(leftover, len(spacers))
            for pos, idx in enumerate(spacers):
                widths[idx] += share + (1 if pos < extra else 0)
        elif justify == "end" and leftover > 0:
            widths = [leftover, *widths]
            children = [("__comp__", "Spacer", []), *children]  # type: ignore[assignment]
        elif justify == "center" and leftover > 0:
            widths = [leftover // 2, *widths, leftover - leftover // 2]
            children = [("__comp__", "Spacer", []), *children, ("__comp__", "Spacer", [])]  # type: ignore[assignment]
        elif justify == "between" and leftover > 0 and len(children) > 1:
            bonus = leftover // (len(children) - 1)
            widths = [w + bonus for w in widths]
            widths[-1] += leftover - bonus * (len(children) - 1)
    base_row, base_col = ctx.org_row, ctx.org_col
    cells: list[list[str]] = []
    spans: list[tuple[int, int, int]] = []
    x = base_col
    for child, w in zip(children, widths, strict=True):
        before = len(ctx.focusables)
        ctx.org_row, ctx.org_col = base_row, x
        cell = render(child, w)
        spans.append((before, len(ctx.focusables), len(cell)))
        cells.append(cell)
        x += w + gap_cells
    ctx.org_row, ctx.org_col = base_row, base_col
    zipped = _zip_row(cells, widths, gap_cells, align)
    height = max((len(c) for c in cells), default=0)
    mode = _str(align) if isinstance(_unwrap(align), str) else "start"
    for start, end, cell_height in spans:
        if mode == "center":
            dy = (height - cell_height) // 2
        elif mode == "end":
            dy = height - cell_height
        else:
            dy = 0
        ctx.shift_rects(start, end, dy)
    return zipped


class _Renderer:
    def __init__(self, ctx: _Ctx) -> None:
        self.ctx = ctx

    def render(self, value: object, width: int) -> list[str]:
        width = max(1, width)
        value = _unwrap(value)
        if value is None:
            return []
        if isinstance(value, list):
            rows: list[str] = []
            base_row, base_col = self.ctx.org_row, self.ctx.org_col
            for item in value:
                self.ctx.org_row = base_row + len(rows)
                self.ctx.org_col = base_col
                rows.extend(self.render(item, width))
            self.ctx.org_row, self.ctx.org_col = base_row, base_col
            return rows
        if _is_comp(value):
            return self.component(value[1], value[2], width)
        if isinstance(value, dict):
            return []
        if isinstance(value, bool):
            return _wrap_styled(_str(value), width)
        if _is_number(value):
            return _wrap_styled(_str(value), width)
        if isinstance(value, str):
            return _wrap_styled(value, width)
        return _wrap_styled(_str(value), width)

    # -- layout --------------------------------------------------------------

    def _card(
        self, args: list, width: int, *, bordered: bool, padding: object = None
    ) -> list[str]:
        theme = _theme.current()
        pad = int(padding) if _is_number(padding) else 1
        side = max(0, min(pad, 4))
        inner = max(1, width - (2 * side + (2 if bordered else 0)))
        base_row, base_col = self.ctx.org_row, self.ctx.org_col
        self.ctx.org_row = base_row + (1 if bordered else 0)
        self.ctx.org_col = base_col + (1 if bordered else 0) + side
        body = _col_rows(
            _kids_of(_arg(args, 0)),
            inner,
            self.ctx,
            _arg(args, 1) if len(args) > 1 else None,
            self.render,
        )
        self.ctx.org_row, self.ctx.org_col = base_row, base_col
        if side:
            body = [(" " * side + row) if row else row for row in body]
        if not bordered:
            return body
        frame_w = max(2, width)
        top = f"{theme.dim_style}╭{'─' * max(0, frame_w - 2)}╮{ansi.RESET}"
        bottom = f"{theme.dim_style}╰{'─' * max(0, frame_w - 2)}╯{ansi.RESET}"
        rail = f"{theme.dim_style}│{ansi.RESET}"
        middle = [
            f"{rail}{ansi.pad(row, frame_w - 2)}{rail}"
            if row
            else f"{theme.dim_style}│{' ' * (frame_w - 2)}│{ansi.RESET}"
            for row in body
        ]
        return [top, *middle, bottom] if body else [top, bottom]

    # -- inputs --------------------------------------------------------------

    def _focus_marker(self, index: int) -> str:
        return "▸ " if self.ctx.is_focused(index) else ""

    def _button(self, args: list, width: int, *, icon_only: bool = False) -> list[str]:
        theme = _theme.current()
        if icon_only:
            label = _icon(_arg(args, 0))
            action = _arg(args, 1)
            disabled = False
        else:
            label = _plain(_arg(args, 0)) or "Button"
            action = _arg(args, 1)
            disabled = _truthy(_arg(args, 6))
            if action is None and not disabled:
                action = _ActionStep("ToAssistant", (("lit", label),), ())
        focusable = _Focusable(
            kind="button", action=None if disabled else action, label=label, disabled=disabled
        )
        index = self.ctx.register(focusable)
        variant = _str(_arg(args, 2)) if not icon_only else _str(_arg(args, 3))
        color = _str(_arg(args, 3)) if not icon_only else ""
        if disabled:
            style = theme.dim_style
        elif color == "danger":
            style = theme.red_style
        elif color == "success":
            style = theme.green_style
        elif variant == "solid":
            style = theme.approval_button_active_style
        elif variant == "ghost":
            style = theme.dim_style
        else:
            style = theme.approval_button_inactive_style
        if self.ctx.is_highlighted(index):
            style = theme.selected_completion_style
        icon_name = _arg(args, 5) if not icon_only else None
        prefix = f"{_icon(icon_name)} " if icon_name else ""
        text = (
            f" {self._focus_marker(index)}{prefix}{ansi.clip_ellipsis(label, max(1, width - 6))} "
        )
        rows = [ansi.clip(f"{style}{text}{ansi.RESET}", width)]
        if icon_only and _arg(args, 2):
            rows = [
                ansi.clip(
                    f"{style} {self._focus_marker(index)}{label} "
                    f"{_plain(_arg(args, 2))} {ansi.RESET}",
                    width,
                )
            ]
        self.ctx.set_rect(index, len(rows), width)
        return rows

    def _input_like(self, args: list, width: int, *, kind: str) -> list[str]:
        theme = _theme.current()
        binding = _binding_name(args[0]) if args else None
        value = _arg(args, 0)
        label = _plain(_arg(args, 1))
        input_type = _str(_arg(args, 2)) if kind == "input" else "text"
        placeholder = _plain(_arg(args, 3)) if kind == "input" else _plain(_arg(args, 2))
        index = self.ctx.register(
            _Focusable(kind=kind, binding=binding, label=label, input_type=input_type)
        )
        rows: list[str] = []
        if label:
            rows.extend(_wrap_styled(label, width, theme.dim_style))
        shown = _str(value) if value is not None else ""
        caret = "▌" if self.ctx.is_focused(index) else ""
        if shown:
            body = shown + caret
            style = (
                theme.selected_completion_style
                if self.ctx.is_highlighted(index)
                else theme.hint_style
            )
        else:
            body = (placeholder or "…") + caret
            style = theme.dim_style
        marker = self._focus_marker(index)
        clipped = ansi.clip_ellipsis(body, max(1, width - ansi.width(marker)))
        line = f"{marker}{style}{clipped}{ansi.RESET}"
        rows.extend(ansi.wrap(line, width) or [line])
        self.ctx.set_rect(index, len(rows), width)
        return rows

    def _choice_line(self, args: list, width: int, *, kind: str) -> list[str]:
        theme = _theme.current()
        binding = _binding_name(args[0]) if args else None
        current = _arg(args, 0)
        options = _options_of(_arg(args, 1))
        label = _plain(_arg(args, 2)) if kind == "select" else ""
        if kind == "radiogroup":
            label = _plain(_arg(args, 2))
        index = self.ctx.register(
            _Focusable(kind=kind, binding=binding, label=label, options=options)
        )
        rows: list[str] = []
        if label:
            rows.extend(_wrap_styled(label, width, theme.dim_style))
        marker = self._focus_marker(index)
        if kind == "segmented" or (kind == "radiogroup" and _str(_arg(args, 3)) == "pills"):
            parts: list[str] = []
            segments: list = []
            seg_col = self.ctx.org_col + ansi.width(marker)
            for value, text, _desc in options:
                selected = value == current
                style = theme.selected_completion_style if selected else theme.dim_style
                shown = f"[{text}]" if selected else text
                parts.append(f"{style}{shown}{ansi.RESET}")
                segments.append((seg_col, seg_col + ansi.width(shown), value))
                seg_col += ansi.width(shown) + 3
            self.ctx.focusables[index].segment_row = self.ctx.org_row + len(rows)
            rows.append(ansi.clip(marker + " │ ".join(parts), width))
            self.ctx.set_rect(index, len(rows), width)
            self.ctx.focusables[index].segments = segments
            return rows
        if kind == "radiogroup":
            option_rows: list = []
            for value, text, desc in options:
                glyph = "◉" if value == current else "○"
                style = theme.selected_completion_style if value == current else theme.hint_style
                lead = marker if not rows or len(rows) == (1 if label else 0) else "  "
                row = f"{lead}{style}{glyph} {text}{ansi.RESET}"
                start_row = self.ctx.org_row + len(rows)
                rows.append(ansi.clip(row, width))
                if desc:
                    rows.extend(
                        "    " + r if r else r
                        for r in _wrap_styled(desc, max(1, width - 4), theme.dim_style)
                    )
                option_rows.append((start_row, self.ctx.org_row + len(rows), value))
            self.ctx.set_rect(index, len(rows), width)
            self.ctx.focusables[index].option_rows = option_rows
            return rows
        # select
        current_label = next(
            (text for value, text, _d in options if value == current), _plain(current) or "…"
        )
        hint = "  (←→ choose)" if self.ctx.is_focused(index) else "  ▾"
        rows.append(
            ansi.clip(
                f"{marker}{theme.hint_style}{current_label}{ansi.RESET}{theme.dim_style}{hint}{ansi.RESET}",
                width,
            )
        )
        segments = []
        if self.ctx.is_focused(index) and options:
            parts = []
            seg_col = self.ctx.org_col + 2
            for value, text, _d in options:
                style = theme.selected_completion_style if value == current else theme.dim_style
                shown = f"[{text}]" if value == current else text
                parts.append(f"{style}{shown}{ansi.RESET}")
                segments.append((seg_col, seg_col + ansi.width(shown), value))
                seg_col += ansi.width(shown) + 3
            self.ctx.focusables[index].segment_row = self.ctx.org_row + len(rows)
            rows.append(ansi.clip("  " + " · ".join(parts), width))
        self.ctx.set_rect(index, len(rows), width)
        self.ctx.focusables[index].segments = segments
        return rows

    def _slider(self, args: list, width: int) -> list[str]:
        theme = _theme.current()
        binding = _binding_name(args[0]) if args else None
        value = _num(_arg(args, 0)) or 0.0
        minimum = _num(_arg(args, 1))
        maximum = _num(_arg(args, 2))
        step_arg = _arg(args, 3)
        step = float(step_arg) if _is_number(step_arg) else None
        label = _plain(_arg(args, 3)) if len(args) > 3 and isinstance(_arg(args, 3), str) else ""
        # Slider(label) is positional arg 3 in the spec; step is arg 3 too in
        # some call sites -- detect: a string in arg3 means no step.
        if isinstance(_arg(args, 3), str):
            label = _plain(_arg(args, 3))
            step = None
            unit = _plain(_arg(args, 4))
        else:
            label = _plain(_arg(args, 4))
            unit = _plain(_arg(args, 5))
        index = self.ctx.register(
            _Focusable(
                kind="slider",
                binding=binding,
                label=label,
                minimum=minimum,
                maximum=maximum,
                step=step,
            )
        )
        lo = minimum if minimum is not None else 0.0
        hi = maximum if maximum is not None else max(lo + 1, value)
        span = hi - lo or 1.0
        ratio = max(0.0, min(1.0, (value - lo) / span))
        amount = f"{int(value) if float(value).is_integer() else value:g}"
        shown_value = f"{unit}{amount}" if unit in ("$", "€", "£", "¥") else f"{amount}{unit}"
        head = f"{label}: {shown_value}" if label else shown_value
        rows = _wrap_styled(
            head,
            width,
            theme.selected_completion_style
            if self.ctx.is_highlighted(index)
            else theme.hint_style,
        )
        track_width = max(8, min(40, width - ansi.width(self._focus_marker(index))))
        filled = round(ratio * (track_width - 1))
        track = "━" * filled + "●" + "─" * max(0, track_width - 1 - filled)
        style = (
            theme.selected_completion_style if self.ctx.is_highlighted(index) else theme.dim_style
        )
        rows.append(f"{self._focus_marker(index)}{style}{track}{ansi.RESET}")
        self.ctx.set_rect(index, len(rows), width)
        self.ctx.focusables[index].track = (
            self.ctx.org_col + ansi.width(self._focus_marker(index)),
            track_width,
        )
        return rows

    # -- data ----------------------------------------------------------------

    def _table(self, args: list, width: int) -> list[str]:
        theme = _theme.current()
        columns = [_plain(c) for c in _kids_of(_arg(args, 0))]
        raw_rows = _kids_of(_arg(args, 1))
        if not columns:
            return []
        cells: list[list[str]] = []
        for row in raw_rows:
            values = _kids_of(row)
            cells.append(
                [_plain(values[i]) if i < len(values) else "" for i in range(len(columns))]
            )
        naturals = []
        for idx, col in enumerate(columns):
            naturals.append(max([ansi.width(col)] + [ansi.width(r[idx]) for r in cells]))
        available = max(3, width - 2 * (len(columns) - 1))
        fitted = ansi.fit_widths(naturals, available) or naturals

        def emit(values: list[str], style: str) -> list[str]:
            per_cell = [
                ansi.wrap(ansi.markup_to_ansi(v), w) or [""]
                for v, w in zip(values, fitted, strict=True)
            ]
            height = max((len(c) for c in per_cell), default=1)
            out = []
            for line_idx in range(height):
                parts = [
                    ansi.pad(
                        f"{style}{cell[line_idx]}{ansi.RESET}"
                        if line_idx < len(cell) and cell[line_idx]
                        else "",
                        w,
                    )
                    for cell, w in zip(per_cell, fitted, strict=True)
                ]
                out.append("  ".join(parts).rstrip())
            return out

        rows = emit(columns, ansi.BOLD)
        rows.append(theme.dim_style + "  ".join("─" * w for w in fitted) + ansi.RESET)
        for cell_row in cells:
            rows.extend(emit(cell_row, ""))
        return rows

    def _chart(self, args: list, width: int) -> list[str]:
        theme = _theme.current()
        chart_type = _str(_arg(args, 0)) or "bar"
        data = _kids_of(_arg(args, 1))
        rows_data = [r for r in data if isinstance(r, dict)]
        if not rows_data:
            return [f"{theme.dim_style}(no data){ansi.RESET}"]
        x_key = _arg(args, 2)
        series_arg = _kids_of(_arg(args, 3))
        if not series_arg:
            numeric = [k for k, v in rows_data[0].items() if _is_number(v) and k != x_key]
            series_arg = numeric[:3]
        series = [_str(s) for s in series_arg]
        if not series:
            return []
        fmt = _str(_arg(args, 4))
        if chart_type in ("bar", "column"):
            return self._bar_chart(rows_data, x_key, series, width, fmt)
        if chart_type in ("line", "area"):
            return self._spark_chart(rows_data, series, width)
        if chart_type == "scatter":
            return self._scatter_chart(rows_data, x_key, series, width)
        if chart_type in ("pie", "donut"):
            return self._proportion_chart(rows_data, x_key, series, width)
        return self._bar_chart(rows_data, x_key, series, width, fmt)

    def _cat_label(self, row: dict, x_key: object) -> str:
        if isinstance(x_key, str) and x_key in row:
            return _str(row[x_key])
        for value in row.values():
            if not _is_number(value):
                return _str(value)
        return "·"

    def _value_text(self, value: float, fmt: str) -> str:
        if fmt == "percent":
            return f"{value:.0f}%"
        if abs(value) >= 1000:
            return f"{value:,.0f}"
        if isinstance(value, float) and not float(value).is_integer():
            return f"{value:g}"
        return _str(value)

    def _bar_chart(
        self, rows_data: list[dict], x_key: object, series: list[str], width: int, fmt: str
    ) -> list[str]:
        theme = _theme.current()
        entries: list[tuple[str, str, float]] = []
        for row in rows_data:
            category = self._cat_label(row, x_key)
            for name in series:
                value = _num(row.get(name))
                if value is None:
                    continue
                label = category if len(series) == 1 else f"{category} · {name}"
                entries.append((label, name, value))
        if not entries:
            return []
        max_abs = max((abs(v) for _l, _n, v in entries), default=1) or 1
        label_w = max(ansi.width(label) for label, _n, _v in entries)
        value_texts = [self._value_text(v, fmt) for _l, _n, v in entries]
        value_w = max(ansi.width(t) for t in value_texts)
        label_w = min(label_w, max(8, width // 2))
        bar_w = max(4, width - label_w - value_w - 3)
        glyphs = "█▓▒░"
        rows: list[str] = []
        for (label, name, value), value_text in list(zip(entries, value_texts, strict=True))[:24]:
            filled = round(abs(value) / max_abs * bar_w)
            glyph = glyphs[series.index(name) % len(glyphs)] if name in series else "█"
            style = _color_style(f"chart{series.index(name) + 1}", theme) if name in series else ""
            sign = "-" if value < 0 else ""
            bar = glyph * filled
            rows.append(
                f"{ansi.pad(ansi.clip_ellipsis(label, label_w), label_w)} "
                f"{sign}{style}{bar}{ansi.RESET} {value_text}"
            )
        if len(entries) > 24:
            rows.append(f"{theme.dim_style}… {len(entries) - 24} more{ansi.RESET}")
        return rows

    def _spark_chart(self, rows_data: list[dict], series: list[str], width: int) -> list[str]:
        theme = _theme.current()
        blocks = "▁▂▃▄▅▆▇█"
        rows: list[str] = []
        for idx, name in enumerate(series):
            values = [v for v in (_num(r.get(name)) for r in rows_data) if v is not None]
            if not values:
                continue
            lo, hi = min(values), max(values)
            span = (hi - lo) or 1
            spark = "".join(blocks[min(7, int((v - lo) / span * 8))] for v in values)
            style = _color_style(f"chart{idx + 1}", theme)
            label = name if len(series) > 1 else ""
            rows.append(
                ansi.clip(
                    f"{style}{label + ': ' if label else ''}{spark}{ansi.RESET}  "
                    f"{theme.dim_style}{self._value_text(lo, 'number')}"
                    f"–{self._value_text(hi, 'number')}{ansi.RESET}",
                    width,
                )
            )
        return rows

    def _scatter_chart(
        self, rows_data: list[dict], x_key: object, series: list[str], width: int
    ) -> list[str]:
        theme = _theme.current()
        y_key = series[0]
        points = []
        for row in rows_data:
            x = _num(row.get(x_key)) if isinstance(x_key, str) else None
            y = _num(row.get(y_key))
            if x is not None and y is not None:
                points.append((x, y))
        if not points:
            return []
        plot_w = max(12, min(48, width - 4))
        plot_h = 8
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        x_span = (max(xs) - min(xs)) or 1
        y_span = (max(ys) - min(ys)) or 1
        grid = [[" "] * plot_w for _ in range(plot_h)]
        for x, y in points:
            col = min(plot_w - 1, int((x - min(xs)) / x_span * plot_w))
            row_idx = plot_h - 1 - min(plot_h - 1, int((y - min(ys)) / y_span * plot_h))
            grid[row_idx][col] = "*"
        return [f"{theme.dim_style}{''.join(line).rstrip()}{ansi.RESET}" for line in grid]

    def _proportion_chart(
        self, rows_data: list[dict], x_key: object, series: list[str], width: int
    ) -> list[str]:
        theme = _theme.current()
        entries: list[tuple[str, float]] = []
        for row in rows_data:
            value = _num(row.get(series[0]))
            if value is not None:
                entries.append((self._cat_label(row, x_key), value))
        total = sum(v for _l, v in entries)
        if total <= 0 or not entries:
            return []
        glyphs = "█▓▒░▚▞"
        bar_w = max(10, min(48, width - 2))
        bar = ""
        for idx, (_label, value) in enumerate(entries):
            bar += glyphs[idx % len(glyphs)] * round(value / total * bar_w)
        rows = [ansi.clip(bar[:bar_w], width)]
        for idx, (label, value) in enumerate(entries):
            pct = 100 * value / total
            rows.append(
                f"{theme.dim_style}{glyphs[idx % len(glyphs)]} {label} · "
                f"{self._value_text(value, 'number')} ({pct:.0f}%){ansi.RESET}"
            )
        return rows

    # -- component dispatch ----------------------------------------------------

    def component(self, name: str, args: list, width: int) -> list[str]:
        theme = _theme.current()
        if name == "Col":
            align = _arg(args, 2)
            rows = _col_rows(_kids_of(_arg(args, 0)), width, self.ctx, _arg(args, 1), self.render)
            if align == "center":
                return [
                    ansi.pad(" " * max(0, (width - ansi.width(r)) // 2) + r, width).rstrip()
                    if r
                    else r
                    for r in rows
                ]
            return rows
        if name == "Row":
            return _row_rows(_kids_of(_arg(args, 0)), width, self.ctx, args, self.render)
        if name == "Box":
            direction = _str(_arg(args, 1)) if _arg(args, 1) else "col"
            border = _arg(args, 6)
            width_arg = _arg(args, 7)
            height_arg = _arg(args, 8)
            target = width
            if _is_number(width_arg):
                target = max(1, min(width, int(width_arg)))
            elif isinstance(width_arg, str) and width_arg.endswith("%"):
                with contextlib.suppress(ValueError):
                    target = max(1, int(width * float(width_arg[:-1]) / 100))
            base_row, base_col = self.ctx.org_row, self.ctx.org_col
            if _truthy(border) and target > 2:
                self.ctx.org_row += 1
                self.ctx.org_col += 1
            if direction == "row":
                # Reuse the Row path with a Box-shaped arg list.
                row_args: list = [
                    args[0] if args else [],
                    _arg(args, 2),
                    _arg(args, 10),
                    _arg(args, 11),
                    _arg(args, 12),
                ]
                body = _row_rows(_kids_of(_arg(args, 0)), target, self.ctx, row_args, self.render)
            else:
                body = _col_rows(
                    _kids_of(_arg(args, 0)), target, self.ctx, _arg(args, 2), self.render
                )
            self.ctx.org_row, self.ctx.org_col = base_row, base_col
            if not body and _arg(args, 4):
                # An empty coloured Box is the web's progress-bar idiom
                # (width "37%", height 6px): one row of blocks in terminal.
                style = _color_style(_arg(args, 4), theme)
                return [ansi.clip(f"{style}{'█' * target}{ansi.RESET}", width)]
            if _truthy(border) and target > 2:
                body = self._frame(body, target)
            elif _is_number(height_arg):
                # Height is pixels on the web; a terminal row is ~16px, and
                # padding past a screenful of rows helps nobody.
                wanted = min(12, int(height_arg) // 16)
                if wanted > len(body):
                    body = [*body, *[""] * (wanted - len(body))]
            return body
        if name == "Grid":
            columns_arg = _arg(args, 1)
            columns = int(columns_arg) if _is_number(columns_arg) and int(columns_arg) > 0 else 2
            min_width = _arg(args, 2)
            if not _is_number(columns_arg) and _is_number(min_width):
                # minChildWidth is pixels on the web; ~8px per terminal cell.
                columns = max(1, min(12, width // max(4, int(min_width) // 8)))
            gap_arg = _arg(args, 3)
            gap_cells = int(gap_arg) if _is_number(gap_arg) else 2
            gap_cells = max(0, min(gap_cells, 8))
            kids = _kids_of(_arg(args, 0))
            if not kids:
                return []
            cell_w = max(1, (width - gap_cells * (columns - 1)) // columns)
            rows: list[str] = []
            base_row, base_col = self.ctx.org_row, self.ctx.org_col
            for start in range(0, len(kids), columns):
                chunk = kids[start : start + columns]
                if rows:
                    rows.append("")
                cells = []
                for col_idx, kid in enumerate(chunk):
                    self.ctx.org_row = base_row + len(rows)
                    self.ctx.org_col = base_col + col_idx * (cell_w + gap_cells)
                    cells.append(self.render(kid, cell_w))
                rows.extend(_zip_row(cells, [cell_w] * len(chunk), gap_cells, "start"))
            self.ctx.org_row, self.ctx.org_col = base_row, base_col
            return rows
        if name == "Card":
            variant = _str(_arg(args, 1))
            bordered = variant != "soft"
            return self._card(args, width, bordered=bordered, padding=_arg(args, 3))
        if name == "Carousel":
            return _col_rows(_kids_of(_arg(args, 0)), width, self.ctx, 1, self.render)
        if name == "Popover":
            base_row, base_col = self.ctx.org_row, self.ctx.org_col
            rows = self.render(_arg(args, 0), width)
            self.ctx.org_row = base_row + len(rows)
            self.ctx.org_col = base_col + 2
            rows.extend(
                "  " + r if r else r for r in self.render(_arg(args, 1), max(1, width - 2))
            )
            self.ctx.org_row, self.ctx.org_col = base_row, base_col
            return rows
        if name == "Divider":
            return [f"{theme.divider_style}{'─' * width}{ansi.RESET}"]
        if name == "Spacer":
            return []
        if name == "Title":
            size = _str(_arg(args, 1))
            style = (ansi.BOLD if size not in ("sm",) else "") + _color_style(_arg(args, 2), theme)
            return _wrap_styled(_plain(_arg(args, 0)), width, style)
        if name == "Text":
            text_value = _arg(args, 0)
            plain = _plain(text_value) if isinstance(text_value, list) else _str(text_value)
            style = _color_style(_arg(args, 2), theme)
            weight = _str(_arg(args, 3))
            if weight in ("semibold", "bold", "medium"):
                style += ansi.BOLD
            if _truthy(_arg(args, 4)):
                style += ansi.ITALIC
            if _truthy(_arg(args, 5)):
                style += "\x1b[9m"
            max_lines = _arg(args, 7)
            limit = int(max_lines) if _is_number(max_lines) else None
            return _wrap_styled(plain, width, style, max_lines=limit)
        if name == "Caption":
            return _wrap_styled(
                _plain(_arg(args, 0)), width, _color_style(_arg(args, 1), theme) or theme.dim_style
            )
        if name == "Label":
            return _wrap_styled(_plain(_arg(args, 0)), width, theme.hint_style)
        if name == "Badge":
            color = _str(_arg(args, 1))
            style = _color_style(color, theme) or theme.dim_style
            icon = _arg(args, 2)
            prefix = f"{_icon(icon)} " if icon else ""
            return [ansi.clip(f"{style}[{prefix}{_plain(_arg(args, 0))}]{ansi.RESET}", width)]
        if name == "Link":
            text = _plain(_arg(args, 0))
            url = _str(_arg(args, 1))
            body = f"{theme.link_style}{text}{ansi.RESET}"
            return [
                ansi.clip(
                    ansi.osc8(url, body) if url.startswith(("http://", "https://")) else body,
                    width,
                )
            ]
        if name == "List":
            marker_kind = _str(_arg(args, 1)) or "bullet"
            timeline = _truthy(_arg(args, 2))
            rows = []
            list_base_row = self.ctx.org_row
            for idx, item in enumerate(_kids_of(_arg(args, 0))):
                self.ctx.org_row = list_base_row + len(rows)
                if _is_comp(item, "ListItem"):
                    rows.extend(self.component("ListItem", item[2], width))
                    continue
                marker = (
                    "• "
                    if marker_kind == "bullet"
                    else f"{idx + 1}. "
                    if marker_kind == "number"
                    else ""
                )
                wrapped = _wrap_styled(_plain(item), max(1, width - ansi.width(marker)))
                for line_idx, line in enumerate(wrapped):
                    lead = marker if line_idx == 0 else " " * ansi.width(marker)
                    if timeline:
                        lead = "│ " if line_idx else "● "
                    rows.append(lead + line)
            return rows
        if name == "ListItem":
            marker = _str(_arg(args, 2))
            lead = f"{marker} " if marker else "• "
            rows = []
            for line_idx, line in enumerate(
                _wrap_styled(_plain(_arg(args, 0)), max(1, width - ansi.width(lead)))
            ):
                rows.append((lead if line_idx == 0 else " " * ansi.width(lead)) + line)
            if _arg(args, 1):
                rows.extend(
                    "  " + r if r else r
                    for r in _wrap_styled(
                        _plain(_arg(args, 1)), max(1, width - 2), theme.dim_style
                    )
                )
            self.ctx.org_row += len(rows)
            rows.extend(self.render(_arg(args, 3), width))
            return rows
        if name == "Markdown":
            return markdown.render(_str(_arg(args, 0)), width)
        if name == "Quote":
            rows = [
                f"{theme.dim_style}│{ansi.RESET} {row}" if row else row
                for row in _wrap_styled(_plain(_arg(args, 0)), max(1, width - 2))
            ]
            if _arg(args, 1):
                rows.extend(_wrap_styled(_plain(_arg(args, 1)), width, theme.dim_style))
            return rows
        if name == "Code":
            language = _str(_arg(args, 1))
            return markdown.code_panel(_str(_arg(args, 0)).splitlines(), language, width)
        if name == "Math":
            from ctx.term import latex

            return latex.render(_str(_arg(args, 0)), width)
        if name == "Button":
            return self._button(args, width)
        if name == "IconButton":
            return self._button(args, width, icon_only=True)
        if name == "Pressable":
            base_row, base_col = self.ctx.org_row, self.ctx.org_col
            rows = _col_rows(_kids_of(_arg(args, 0)), width, self.ctx, 0, self.render)
            self.ctx.org_row, self.ctx.org_col = base_row, base_col
            selected = _truthy(_arg(args, 2))
            index = self.ctx.register(
                _Focusable(
                    kind="pressable", action=_arg(args, 1), label=_plain(_arg(args, 0))[:40]
                )
            )
            self.ctx.set_rect(index, max(1, len(rows)), width)
            if selected or self.ctx.is_highlighted(index):
                rows = [
                    f"{theme.selected_completion_style}{row}{ansi.RESET}" if row else row
                    for row in rows
                ]
            if self.ctx.is_focused(index) and rows:
                rows[0] = ansi.clip("▸ " + rows[0], width)
            return rows
        if name == "Input":
            return self._input_like(args, width, kind="input")
        if name == "TextArea":
            return self._input_like(args, width, kind="textarea")
        if name == "DatePicker":
            # A text field in ISO form; the host validates on submit.
            picker_args = [
                args[0] if args else None,
                _arg(args, 1),
                "text",
                _str(_arg(args, 1)) or "YYYY-MM-DD",
            ]
            return self._input_like(picker_args, width, kind="input")
        if name == "Select":
            return self._choice_line(args, width, kind="select")
        if name == "SegmentedControl":
            return self._choice_line(args, width, kind="segmented")
        if name == "RadioGroup":
            return self._choice_line(args, width, kind="radiogroup")
        if name == "Slider":
            return self._slider(args, width)
        if name == "Checkbox":
            binding = _binding_name(args[0]) if args else None
            checked = _truthy(_arg(args, 0))
            label = _plain(_arg(args, 1))
            index = self.ctx.register(_Focusable(kind="checkbox", binding=binding, label=label))
            glyph = "[x]" if checked else "[ ]"
            style = (
                theme.selected_completion_style
                if self.ctx.is_highlighted(index)
                else theme.hint_style
            )
            if checked and _truthy(_arg(args, 2)):
                style += "\x1b[9m"
            self.ctx.set_rect(index, 1, width)
            return [
                ansi.clip(f"{self._focus_marker(index)}{style}{glyph} {label}{ansi.RESET}", width)
            ]
        if name == "Timer":
            seconds = _num(_arg(args, 0)) or 0
            label = _plain(_arg(args, 1))
            text = f"{label}: " if label else ""
            text += f"{int(seconds // 60)}:{int(seconds % 60):02d}"
            return _wrap_styled(text, width, theme.dim_style)
        if name == "Form":
            return _col_rows(_kids_of(_arg(args, 0)), width, self.ctx, 1, self.render)
        if name in ("Image", "SearchImage"):
            query = _plain(_arg(args, 1)) if name == "Image" else _plain(_arg(args, 0))
            subject = query or _plain(_arg(args, 0))
            return [ansi.clip(f"{theme.dim_style}[image: {subject}]{ansi.RESET}", width)]
        if name == "Icon":
            return [
                ansi.clip(
                    f"{_color_style(_arg(args, 2), theme)}{_icon(_arg(args, 0))}{ansi.RESET}",
                    width,
                )
            ]
        if name == "Table":
            return self._table(args, width)
        if name == "Chart":
            return self._chart(args, width)
        if name == "YouTube":
            return [
                ansi.clip(
                    f"{theme.dim_style}[video: "
                    f"{_plain(_arg(args, 1)) or _plain(_arg(args, 0))}]{ansi.RESET}",
                    width,
                )
            ]
        if name == "Map":
            markers = [m for m in _kids_of(_arg(args, 0)) if _is_comp(m)]
            rows = []
            for idx, marker in enumerate(markers, 1):
                m_args = marker[2]
                rows.append(
                    ansi.clip(
                        f"{theme.dim_style}{idx}.{ansi.RESET} {_plain(_arg(m_args, 0))} "
                        f"({_str(_arg(m_args, 1))}, {_str(_arg(m_args, 2))})",
                        width,
                    )
                )
            if _truthy(_arg(args, 1)) and markers:
                route = " → ".join(_plain(_arg(m[2], 0)) for m in markers)
                rows.extend(_wrap_styled(route, width, theme.dim_style))
            return rows
        if name == "MapMarker":
            return _wrap_styled(
                f"{_plain(_arg(args, 0))} ({_str(_arg(args, 1))}, {_str(_arg(args, 2))})", width
            )
        if name == "Flashcard":
            base_row, base_col = self.ctx.org_row, self.ctx.org_col
            rows = self.render(_arg(args, 0), width)
            self.ctx.org_row = base_row + len(rows)
            self.ctx.org_col = base_col + 2
            back = self.render(_arg(args, 1), max(1, width - 2))
            self.ctx.org_row, self.ctx.org_col = base_row, base_col
            rows.extend(f"{theme.dim_style}  {row}{ansi.RESET}" if row else row for row in back)
            return rows
        if name == "Celebration":
            if _truthy(_arg(args, 0)):
                return [f"{theme.green_style}✦ ✦ ✦{ansi.RESET}"]
            return []
        if name == "Svg":
            label = _plain(_arg(args, 2)) or "drawing"
            return [ansi.clip(f"{theme.dim_style}[drawing: {label}]{ansi.RESET}", width)]
        if name in (
            "G",
            "Circle",
            "Ellipse",
            "Rect",
            "Line",
            "Path",
            "Polyline",
            "Polygon",
            "SvgText",
        ):
            return []
        if name == "HtmlView":
            title = _plain(_arg(args, 2)) or "html"
            return [
                ansi.clip(
                    f"{theme.dim_style}[{title}: "
                    f"interactive content not available in the terminal]{ansi.RESET}",
                    width,
                )
            ]
        if name == "Query":
            fallback = _arg(args, 2)
            return (
                self.render(fallback, width)
                if fallback is not None
                else [f"{theme.dim_style}[query: {_plain(_arg(args, 0))}]{ansi.RESET}"]
            )
        if name == "Action":
            return []
        # Unknown component: degrade to its first content argument.
        self.ctx.errors.add(f"unknown component: {name}")
        for candidate in args:
            if isinstance(candidate, list) and candidate:
                return self.render(candidate, width)
            if isinstance(candidate, str) and candidate:
                return _wrap_styled(candidate, width)
        return []

    def _frame(self, body: list[str], width: int) -> list[str]:
        theme = _theme.current()
        top = f"{theme.dim_style}╭{'─' * max(0, width - 2)}╮{ansi.RESET}"
        bottom = f"{theme.dim_style}╰{'─' * max(0, width - 2)}╯{ansi.RESET}"
        rail = f"{theme.dim_style}│{ansi.RESET}"
        middle = [
            f"{rail}{ansi.pad(row, width - 2)}{rail}"
            if row
            else f"{theme.dim_style}│{' ' * (width - 2)}│{ansi.RESET}"
            for row in body
        ]
        return [top, *middle, bottom]


# ---------------------------------------------------------------------------
# The interactive runtime a host drives
# ---------------------------------------------------------------------------


def parse_mouse_event(event: str) -> tuple[str, int, int] | None:
    """``mouse:wheelup:10:5`` -> ``("wheelup", row, col)``, 0-based.

    The inverse of ``ctx.term.keys`` mouse reports (1-based x/y on the
    wire). Returns ``None`` for anything that is not a mouse event.
    """
    parts = event.split(":")
    if len(parts) != 4 or parts[0] != "mouse":
        return None
    try:
        col, row = int(parts[2]) - 1, int(parts[3]) - 1
    except ValueError:
        return None
    return parts[1], row, col


@dataclass
class GenUI:
    """One streamed program: source buffer, ``$state``, focus and actions.

    Feed it chunks with :meth:`feed` while the model streams, paint it with
    :meth:`render` (``streaming=True`` until the stream ends), then -- if the
    host wants the answer to stay interactive -- route keys to
    :meth:`handle_key` and drain :meth:`drain_actions` after each key. The
    host owns the event loop; this object only holds plain state, like the
    rest of ``ctx.term``.
    """

    source: str = ""
    state: dict = field(default_factory=dict)
    focus_index: int = 0
    _hover_index: int = field(default=-1, repr=False)
    _mouse_down: bool = field(default=False, repr=False)
    _defaults: dict = field(default_factory=dict, repr=False)
    _program: _Program | None = field(default=None, repr=False)
    _parsed_source: str = field(default="", repr=False)
    _line_cache: dict[str, tuple] = field(default_factory=dict, repr=False)
    _tree_sig: tuple | None = field(default=None, repr=False)
    _tree_version: int = field(default=0, repr=False)
    _focusables: list = field(default_factory=list, repr=False)
    _pending: list = field(default_factory=list, repr=False)
    _last_width: int = field(default=80, repr=False)
    _render_key: tuple | None = field(default=None, repr=False)
    _render_cache: list[str] = field(default_factory=list, repr=False)
    _focus_cache: list = field(default_factory=list, repr=False)

    # -- source --------------------------------------------------------------

    def set_source(self, source: str) -> None:
        """Replace the program (a finished answer, a replay, a new turn)."""
        self.source = source
        self.state = {}
        self._defaults = {}
        self.focus_index = 0
        self._parsed_source = ""
        self._program = None
        self._line_cache.clear()
        self._tree_sig = None
        self._tree_version += 1

    def feed(self, chunk: str) -> None:
        """Append a streamed chunk; already-declared ``$defaults`` are kept."""
        self.source += chunk

    @property
    def errors(self) -> list[str]:
        self._ensure_parsed()
        return list(self._program.errors) if self._program else []

    @property
    def is_complete(self) -> bool:
        """True once ``root`` parses cleanly and every reference resolves."""
        self._ensure_parsed()
        if not self._program or self._program.errors or "root" not in self._program.defs:
            return False
        defined = {k for k in self._program.defs if not k.startswith("$")}
        return _collect_refs(self._program.defs["root"], self._program.defs) <= defined

    @property
    def pending_actions(self) -> list[dict]:
        return list(self._pending)

    def drain_actions(self) -> list[dict]:
        """``@ToAssistant`` / ``@CopyToClipboard`` / ``@OpenUrl`` results, in order.

        Each item is ``{"kind": "assistant"|"copy"|"open_url", "text": str,
        "context": object}``. ``copy`` is also applied to the terminal
        clipboard immediately; the host acts on the rest (send a turn, open
        a browser) because only it knows how.
        """
        drained, self._pending = self._pending, []
        return drained

    def _ensure_parsed(self) -> None:
        if self._parsed_source == self.source and self._program is not None:
            return
        program = _parse_program(self.source, self._line_cache)
        # A stream chunk that only grows an unfinished line (or adds a comment)
        # leaves the definition tree identical; ``_tree_version`` only bumps
        # when the parsed nodes actually change so ``render`` can reuse its
        # previous rows instead of re-evaluating and repainting the whole page.
        sig = (tuple(program.order), tuple(id(program.defs[k]) for k in program.order))
        changed = sig != self._tree_sig
        self._program = program
        self._parsed_source = self.source
        self._tree_sig = sig
        if changed:
            self._tree_version += 1
            self._init_state()

    def _init_state(self) -> None:
        assert self._program is not None
        evaluator = _Evaluator(self._program, self.state)
        for key, node in self._program.defs.items():
            if not key.startswith("$"):
                continue
            name = key[1:]
            if name in self._defaults:
                continue
            value = evaluator.eval(node, {}, {})
            self._defaults[name] = copy.deepcopy(value)
            if name not in self.state:
                self.state[name] = copy.deepcopy(value)
        # A $variable the model reads but never declares starts as null.
        for node in self._program.defs.values():
            for var in _collect_vars(node):
                self.state.setdefault(var, None)
                self._defaults.setdefault(var, None)

    def reset_state(self) -> None:
        for name, default in self._defaults.items():
            self.state[name] = copy.deepcopy(default)

    # -- painting --------------------------------------------------------------

    def render(
        self, width: int, *, streaming: bool = False, interactive: bool = False
    ) -> list[str]:
        width = max(1, int(width))
        self._last_width = width
        self._ensure_parsed()
        assert self._program is not None
        if "root" not in self._program.defs:
            return []
        cache_key = (
            self._tree_version,
            tuple(sorted((k, repr(v)) for k, v in self.state.items())),
            width,
            streaming,
            interactive,
            self.focus_index,
            self._hover_index,
            _theme.current().name,
            _cache.generation(),
        )
        if cache_key == self._render_key:
            self._focusables = list(self._focus_cache)
            return list(self._render_cache)
        evaluator = _Evaluator(self._program, self.state)
        root_value = evaluator.eval(("ref", "root"), {}, {})
        ctx = _Ctx(
            width=width,
            interactive=interactive,
            focus_index=self.focus_index,
            hover_index=self._hover_index,
        )
        renderer = _Renderer(ctx)
        rows = renderer.render(root_value, width)
        self._focusables = ctx.focusables
        if self.focus_index >= len(self._focusables):
            self.focus_index = max(0, len(self._focusables) - 1)
        if self._hover_index >= len(self._focusables):
            self._hover_index = -1
        # Undefined references mid-stream are expected (definitions arrive
        # later), so evaluator/renderer errors are not surfaced here; parse
        # errors in ``self.errors`` are the host's completion signal.
        _ = streaming, ctx.errors, evaluator.errors
        while rows and not rows[-1]:
            rows.pop()
        self._render_key = cache_key
        self._render_cache = list(rows)
        self._focus_cache = list(ctx.focusables)
        return rows

    @property
    def focusables(self) -> list:
        """The focusable widgets from the most recent :meth:`render`."""
        return list(self._focusables)

    # -- actions ---------------------------------------------------------------

    def _execute(self, action: object) -> None:
        if action is None:
            return
        if isinstance(action, _ActionStep):
            self._execute_step(action)
            return
        if _is_comp(action, "Action"):
            steps = _kids_of(_arg(action[2], 0) if action[2] else [])
            for step in steps:
                self._execute(step)
            return
        if isinstance(action, list):
            for step in action:
                self._execute(step)

    def _execute_step(self, step: _ActionStep) -> None:
        self._ensure_parsed()
        assert self._program is not None
        evaluator = _Evaluator(self._program, self.state)
        local = dict(step.locals_snapshot)
        cache: dict = {}
        args = step.args
        if step.name == "Set":
            if args and args[0][0] == "var" and len(args) > 1:
                self.state[args[0][1]] = evaluator.eval(args[1], local, cache)
        elif step.name == "Reset":
            for arg in args:
                if arg[0] == "var":
                    self.state[arg[1]] = copy.deepcopy(self._defaults.get(arg[1]))
        elif step.name == "ToAssistant":
            text = _str(evaluator.eval(args[0], local, cache)) if args else ""
            context = evaluator.eval(args[1], local, cache) if len(args) > 1 else None
            self._pending.append({"kind": "assistant", "text": text, "context": _unwrap(context)})
        elif step.name == "CopyToClipboard":
            text = _str(evaluator.eval(args[0], local, cache)) if args else ""
            self._pending.append({"kind": "copy", "text": text, "context": None})
            try:
                from ctx.term import clipboard

                clipboard.copy_text(text)
            except Exception:  # noqa: BLE001
                logger.debug("clipboard copy failed", exc_info=True)
        elif step.name == "OpenUrl":
            url = _str(evaluator.eval(args[0], local, cache)) if args else ""
            if url.startswith(("http://", "https://")):
                self._pending.append({"kind": "open_url", "text": url, "context": None})

    def activate(self) -> bool:
        """Run the focused widget's action; True when it was consumed."""
        if not self._focusables:
            self.render(self._last_width, interactive=True)
        if not self._focusables:
            return False
        self.focus_index = max(0, min(self.focus_index, len(self._focusables) - 1))
        item = self._focusables[self.focus_index]
        if item.disabled:
            return True
        if item.kind in ("button", "pressable"):
            self._execute(item.action)
            return True
        if item.kind == "checkbox" and item.binding:
            self.state[item.binding] = not _truthy(self.state.get(item.binding))
            return True
        return True

    # -- keys --------------------------------------------------------------------

    def handle_key(self, key: str) -> bool:
        """Route one ``ctx.term.keys`` event; True when the widget consumed it."""
        if not self._focusables:
            self.render(self._last_width, interactive=True)
        if not self._focusables:
            return False
        count = len(self._focusables)
        self.focus_index = max(0, min(self.focus_index, count - 1))
        item = self._focusables[self.focus_index]

        def cycle(delta: int) -> bool:
            self.focus_index = (self.focus_index + delta) % count
            return True

        if key in ("tab", "ctrl+n"):
            return cycle(1)
        if key == "shift+tab" or key == "ctrl+p":
            return cycle(-1)
        if item.kind in ("button", "pressable", "checkbox") and key in ("down", "right"):
            if item.kind == "checkbox" and key == "right":
                pass  # fall through to activation kinds below
            else:
                return cycle(1)
        if (
            item.kind in ("button", "pressable", "checkbox")
            and key in ("up", "left")
            and item.kind != "checkbox"
        ):
            return cycle(-1)

        if item.kind == "slider" and item.binding:
            if key not in ("left", "right", "up", "down"):
                return False
            current = _num(self.state.get(item.binding)) or 0.0
            step = item.step or _default_step(item)
            delta = step if key in ("right", "up") else -step
            value = current + delta
            if item.minimum is not None:
                value = max(item.minimum, value)
            if item.maximum is not None:
                value = min(item.maximum, value)
            self.state[item.binding] = _tidy_number(value)
            return True

        if item.kind in ("select", "segmented", "radiogroup") and item.binding:
            if key not in ("left", "right", "up", "down"):
                return False
            if not item.options:
                return True
            current = self.state.get(item.binding)
            index = next((i for i, (v, _t, _d) in enumerate(item.options) if v == current), 0)
            delta = 1 if key in ("right", "down") else -1
            self.state[item.binding] = item.options[(index + delta) % len(item.options)][0]
            return True

        if item.kind in ("input", "textarea"):
            if key == "backspace":
                if item.binding:
                    text = _str(self.state.get(item.binding))
                    self._set_input(item, text[:-1])
                return True
            if key in ("enter", "down"):
                return cycle(1)
            if key == "up":
                return cycle(-1)
            if len(key) == 1:
                if item.input_type == "number" and key not in "0123456789.-":
                    return True
                if item.binding:
                    self._set_input(item, _str(self.state.get(item.binding)) + key)
                return True
            return False

        if key in ("enter", " "):
            return self.activate()
        return False

    # -- mouse -----------------------------------------------------------------

    def _widget_at(self, row: int, col: int) -> int | None:
        """The innermost widget under a cell: last registered wins."""
        for index in range(len(self._focusables) - 1, -1, -1):
            item = self._focusables[index]
            if not (item.rect_row <= row < item.rect_row + item.rect_height):
                continue
            if item.rect_width <= 0 or item.rect_col <= col < item.rect_col + item.rect_width:
                return index
        return None

    def _set_slider_col(self, item: _Focusable, col: int) -> bool:
        if item.binding is None or item.track is None:
            return False
        current = _num(self.state.get(item.binding)) or 0.0
        low = item.minimum if item.minimum is not None else 0.0
        high = item.maximum if item.maximum is not None else max(low + 1, current)
        start, track_width = item.track
        ratio = 0.0 if track_width <= 1 else (col - start) / (track_width - 1)
        ratio = max(0.0, min(1.0, ratio))
        value = low + ratio * (high - low)
        step = item.step or _default_step(item)
        if step:
            value = low + round((value - low) / step) * step
        new_value = _tidy_number(max(low, min(high, value)))
        changed = new_value != self.state.get(item.binding)
        self.state[item.binding] = new_value
        return changed

    def _cycle_choice(self, item: _Focusable, delta: int) -> bool:
        if item.binding is None or not item.options:
            return False
        current = self.state.get(item.binding)
        index = next(
            (i for i, (value, _text, _desc) in enumerate(item.options) if value == current), 0
        )
        self.state[item.binding] = item.options[(index + delta) % len(item.options)][0]
        return True

    def _step_slider(self, item: _Focusable, delta: int) -> bool:
        if item.binding is None:
            return False
        current = _num(self.state.get(item.binding)) or 0.0
        value = current + delta * (item.step or _default_step(item))
        if item.minimum is not None:
            value = max(item.minimum, value)
        if item.maximum is not None:
            value = min(item.maximum, value)
        new_value = _tidy_number(value)
        changed = new_value != self.state.get(item.binding)
        self.state[item.binding] = new_value
        return changed

    def handle_mouse(self, action: str, row: int, col: int) -> bool:
        """Route one mouse report (0-based row/col in the rendered frame).

        ``action`` is a ``ctx.term.keys`` mouse verb: ``left``/``middle``/
        ``right`` (press), ``release``, ``move``, ``wheelup``/``wheeldown``
        -- see :func:`parse_mouse_event`. Pressing a widget focuses it and
        applies it: sliders take their value from the column (and drag via
        ``move`` while held), segmented/radio/select pick the clicked
        option, buttons and checkboxes activate. Wheel over a widget steps
        it. Returns whether the widget consumed the event.
        """
        if not self._focusables:
            self.render(self._last_width, interactive=True)
        if not self._focusables:
            return False
        index = self._widget_at(row, col)
        if action == "move":
            if self._mouse_down and 0 <= self.focus_index < len(self._focusables):
                focused = self._focusables[self.focus_index]
                if focused.kind == "slider":
                    # Dragging follows the column even off the track row.
                    return self._set_slider_col(focused, col)
            hover = index if index is not None else -1
            changed = hover != self._hover_index
            self._hover_index = hover
            return changed
        if action == "release":
            self._mouse_down = False
            return False
        if action in ("wheelup", "wheeldown"):
            if index is None:
                return False
            item = self._focusables[index]
            delta = 1 if action == "wheelup" else -1
            self.focus_index = index
            self._hover_index = index
            if item.kind == "slider":
                return self._step_slider(item, delta)
            if item.kind in ("select", "segmented", "radiogroup"):
                return self._cycle_choice(item, delta)
            return False
        if action != "left":
            if index is not None:
                self._hover_index = index
            return False
        if index is None:
            self._hover_index = -1
            self._mouse_down = False
            return False
        self._hover_index = index
        self.focus_index = index
        self._mouse_down = True
        item = self._focusables[index]
        if item.disabled:
            return True
        if item.kind == "slider":
            return self._set_slider_col(item, col)
        if item.segments and row == item.segment_row:
            for start, end, value in item.segments:
                if start <= col < end and item.binding is not None:
                    self.state[item.binding] = value
                    return True
            return True
        if item.segments and item.kind != "select":
            return True  # segmented/pills: clicked the widget, missed a segment
        if item.kind == "radiogroup" and item.option_rows:
            for row_start, row_end, value in item.option_rows:
                if row_start <= row < row_end and item.binding is not None:
                    self.state[item.binding] = value
                    return True
            return True
        if item.kind == "select":
            return self._cycle_choice(item, 1)
        if item.kind in ("button", "pressable", "checkbox"):
            return self.activate()
        return True  # input/textarea: the click only focuses

    def _set_input(self, item: _Focusable, text: str) -> None:
        if item.binding is None:
            return
        if item.input_type != "number":
            self.state[item.binding] = text
            return
        if text in ("", "-", "."):
            self.state[item.binding] = None if text == "" else text
            return
        try:
            self.state[item.binding] = int(text)
        except ValueError:
            try:
                self.state[item.binding] = float(text)
            except ValueError:
                self.state[item.binding] = text

    def reset_focus(self) -> None:
        self.focus_index = 0


def _collect_vars(node: tuple, out: set | None = None) -> set:
    out = set() if out is None else out
    if isinstance(node, tuple):
        if node and node[0] == "var" and len(node) > 1 and isinstance(node[1], str):
            out.add(node[1])
        for part in node[1:]:
            _collect_vars(part, out)
    elif isinstance(node, list):
        for part in node:
            _collect_vars(part, out)
    return out


def _collect_refs(node: tuple, defs: dict, bound: frozenset = frozenset()) -> set:
    """Names reachable from *node* through definitions (``@Each`` vars excluded)."""
    found: set = set()
    seen: set = set()

    def walk(item: object, active: frozenset) -> None:
        if isinstance(item, list):
            for part in item:
                walk(part, active)
            return
        if not isinstance(item, tuple) or not item:
            return
        if item[0] == "func" and len(item) > 2 and item[1] == "Each" and len(item[2]) == 3:
            walk(item[2][0], active)
            varname = item[2][1]
            inner = active | {varname[1]} if varname[0] == "lit" else active
            walk(item[2][2], inner)
            return
        if item[0] == "ref" and len(item) > 1 and item[1] not in active:
            found.add(item[1])
            if item[1] not in seen and item[1] in defs:
                seen.add(item[1])
                walk(defs[item[1]], active)
            return
        for part in item[1:]:
            walk(part, active)

    walk(node, bound)
    return found


def _default_step(item: _Focusable) -> float:
    if item.minimum is not None and item.maximum is not None and item.maximum > item.minimum:
        span = item.maximum - item.minimum
        for candidate in (100, 50, 20, 10, 5, 2, 1, 0.5, 0.1):
            if span / candidate >= 5:
                return candidate if span / candidate < 200 else 1.0
        return 1.0
    return 1.0


def _tidy_number(value: float) -> object:
    return int(value) if float(value).is_integer() else round(value, 6)


# ---------------------------------------------------------------------------
# Fenced segments in a markdown reply + the system prompt a host sends
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Segment:
    """One slice of a reply: prose, or a (possibly still-streaming) program."""

    kind: str  # "text" | "genui"
    text: str
    closed: bool = True


_FENCE_RE = re.compile(r"^```(?P<lang>oui|genui|intelligent-ui|openui)?[ \t]*$", re.IGNORECASE)


def extract_segments(text: str) -> list[Segment]:
    """Split a reply into markdown text and fenced ```` ```genui ```` programs.

    An unclosed fence at the end is a program still streaming (``closed`` is
    False); the host renders it with ``streaming=True`` and re-extracts on
    every chunk. Plain fences (code blocks) stay text.
    """
    segments: list[Segment] = []
    text_lines: list[str] = []
    ui_lines: list[str] | None = None

    def flush_text() -> None:
        if text_lines:
            segments.append(Segment("text", "\n".join(text_lines)))
            text_lines.clear()

    for line in text.splitlines():
        fence = _FENCE_RE.match(line.strip())
        if ui_lines is None:
            if fence and fence.group("lang"):
                flush_text()
                ui_lines = []
            else:
                text_lines.append(line)
        elif fence and not fence.group("lang"):
            segments.append(Segment("genui", "\n".join(ui_lines), closed=True))
            ui_lines = None
        else:
            ui_lines.append(line)
    if ui_lines is not None:
        segments.append(Segment("genui", "\n".join(ui_lines), closed=False))
    else:
        flush_text()
    return segments


def render(source: str, cols: int, *, streaming: bool = False) -> list[str]:
    """Render one program to rows with no interaction (tests, previews)."""
    ui = GenUI(source)
    return ui.render(cols, streaming=streaming)


# Component signatures the terminal prompt advertises. Kept next to the
# renderer so the prompt and the implementation cannot drift silently: a
# name listed here must be handled in ``_Renderer.component``.
_SIGNATURES = [
    ('Col(children: Node[], gap?: number, align?: "start" | "center" | "end" | "stretch")'),
    (
        'Row(children: Node[], gap?: number, align?: "start" | "center" | "end" | '
        '"stretch", justify?: "start" | "center" | "end" | "between", wrap?: boolean)'
    ),
    (
        'Box(children?: Node[], direction?: "row" | "col", gap?: number, padding?: '
        "number, background?: Color, radius?: Radius, border?: boolean, width?: Length, "
        "height?: Length)"
    ),
    "Grid(children: Node[], columns?: number, minChildWidth?: number, gap?: number)",
    ('Card(children: Node[], variant?: "outline" | "soft", gap?: number, padding?: number)'),
    "Divider()",
    "Spacer()",
    ('Title(text: string, size?: "sm" | "md" | "lg" | "xl" | "2xl" | "3xl", color?: Color)'),
    (
        'Text(text: string | Node[], size?: "xs" | "sm" | "md" | "lg", color?: Color, '
        'weight?: "normal" | "medium" | "semibold", italic?: boolean, lineThrough?: '
        "boolean, tabularNums?: boolean, maxLines?: number)"
    ),
    "Caption(text: string, color?: Color)",
    "Label(text: string)",
    (
        'Badge(text: string, color?: "neutral" | "info" | "success" | "warning" | '
        '"danger" | "purple" | "pink", icon?: string)'
    ),
    "Link(text: string, url: string)",
    (
        'List(items: (string | ListItem)[], marker?: "bullet" | "number" | "none", '
        "timeline?: boolean)"
    ),
    ("ListItem(title: string, description?: string, marker?: string, children?: Node[])"),
    "Markdown(text: string)",
    "Quote(text: string, cite?: string)",
    "Code(code: string, language?: string)",
    "Math(tex: string, inline?: boolean)",
    (
        'Button(label: string, action?: ActionExpression, variant?: "solid" | "outline" | '
        '"soft" | "ghost", color?: "primary" | "danger" | "success", size?: "sm" | "md" | '
        '"lg", icon?: string, disabled?: boolean, block?: boolean)'
    ),
    (
        "IconButton(icon: string, action?: ActionExpression, label?: string, variant?: "
        '"outline" | "ghost" | "solid")'
    ),
    (
        "Pressable(children: Node[], action?: ActionExpression, selected?: boolean, "
        "padding?: number, background?: Color, radius?: Radius)"
    ),
    (
        'Input(value: $binding<string | number>, label?: string, type?: "text" | '
        '"number", placeholder?: string)'
    ),
    (
        "Select(value: $binding<string>, options: (string | {value: string, label: "
        "string})[], label?: string, placeholder?: string)"
    ),
    (
        "SegmentedControl(value: $binding<string>, options: (string | {value: string, "
        "label: string})[], block?: boolean)"
    ),
    (
        "Slider(value: $binding<number>, min: number, max: number, step?: number, label?: "
        "string, unit?: string)"
    ),
    "Checkbox(checked: $binding<boolean>, label: string, lineThrough?: boolean)",
    (
        "RadioGroup(value: $binding<string>, options: (string | {value: string, label: "
        'string, description?: string})[], label?: string, variant?: "list" | "pills" | '
        '"cards")'
    ),
    "DatePicker(value: $binding<string>, label?: string, min?: string, max?: string)",
    "Form(children: Node[])",
    "Table(columns: string[], rows: any[][])",
    (
        'Chart(type: "bar" | "line" | "area" | "pie" | "donut" | "scatter", data: '
        "Record<string, string | number>[], x?: string, series?: string[], format?: "
        '"number" | "percent", stacked?: boolean, height?: number)'
    ),
    'Icon(name: string, size?: "sm" | "md" | "lg", color?: Color)',
]

_EXAMPLE = (
    "root = Card([title, stepper, list, copy])\n$guests = 4\n$got = []\ntitle = "
    'Title("Pasta night for " + @Plural($guests, "guest"), "lg")\nstepper = '
    'Row([IconButton("minus", @Set($guests, @Clamp($guests - 1, 1, 20)), "Fewer"), '
    'Text($guests + "", "lg", null, "semibold"), IconButton("plus", @Set($guests, '
    '@Clamp($guests + 1, 1, 20)), "More")], 3)\nlines = @Each(base, "i", {name: '
    'i.name, qty: @Round(i.qty * $guests / 4) + i.unit})\nlist = Col(@Each(lines, "l", '
    'Pressable([Row([Text(@Includes($got, l.name) ? "[x] " : "[ ] ", "sm"), '
    'Text(l.qty + " " + l.name, "sm", null, null, false, @Includes($got, l.name))], '
    "2)], @Set($got, @Toggle($got, l.name)), @Includes($got, l.name), 2)), 1)\ncopy = "
    'Button("Copy list", @CopyToClipboard(@Join(@Each(lines, "l", "- " + l.amount), '
    '"\\n")), "outline", null, "sm", "copy")\nbase = [{name: "spaghetti", qty: 400, '
    'unit: " g"}, {name: "tomatoes", qty: 6, unit: ""}, {name: "parmesan", qty: 80, '
    'unit: " g"}]'
)

_RULES = [
    (
        "Answer with a working tool whenever the request involves numbers, choices, lists "
        "or steps: keep inputs and lists in $variables, compute everything shown from "
        "them with expressions and @functions, and change them with @Set. The page must "
        "work on its own, without another message."
    ),
    (
        "The display is a terminal about 80 cells wide: keep Rows to a few short items, "
        "Tables to a few columns, and never rely on pixel sizes, images, maps, video, "
        "hover or scrolling. There are no photos in a terminal; describe, list or chart "
        "instead."
    ),
    (
        "Write root first, then $variable declarations, then component definitions; data "
        "literals may come last (references resolve either way, and this order streams "
        "best)."
    ),
    (
        "Every variable except root must be reachable from root, and every $binding must "
        "appear in an input. $variable defaults are literals, never expressions or "
        "@calls."
    ),
    (
        "Use @ToAssistant only for what the page cannot compute, with a short "
        "first-person message. Never use @Each's loop variable outside its template "
        "expression."
    ),
    (
        "Format money, percentages and big numbers with @Format, counts with @Plural; "
        "read numeric inputs through @Default and @Clamp so empty or zero cannot divide "
        "by zero."
    ),
    (
        "A plain knowledge question gets a plain Markdown/Text answer; add a Chart, Table "
        "or tool only where it beats prose."
    ),
]


def system_prompt(*, extra_rules: list[str] | None = None) -> str:
    """The full-program prompt: the model's entire reply is one program.

    Hosts that prefer prose with an occasional UI block should send
    :func:`fence_prompt` instead and extract programs with
    :func:`extract_segments`.
    """
    rules = "\n".join(f"- {rule}" for rule in [*(extra_rules or []), *_RULES])
    return (
        "You are an AI assistant that responds using genui-lang, a declarative "
        "terminal UI language. Your ENTIRE response must be valid genui-lang "
        "code: one assignment per line, `root` first, no markdown, no explanations.\n\n"
        + _SYNTAX
        + _catalog_text()
        + f"## Rules\n{rules}\n\n"
        + f"## Example\n{_EXAMPLE}\n"
    )


_SYNTAX = (
    "Syntax: `name = Expression` per line; expressions are strings, numbers, "
    "booleans, null, arrays, objects or component calls; `$name = literal` "
    "declares mutable state; operators + - * / % == != > < >= <= && || ! and "
    "`cond ? a : b`; dot access extracts a field from every row of a list.\n\n"
)

_FUNCTIONS_TEXT = (
    "## Functions\n"
    "Use only @-functions: @Count @First @Last @Sum @Avg @Min @Max @Abs @Floor "
    "@Ceil @Round @Pow @Sqrt @Clamp @Percent @Lerp @Format @Plural @Pad @Upper "
    "@Lower @Trim @Capitalize @Join @Split @Replace @Duration @Default @Each "
    "@Range @Append @Prepend @Concat @Remove @RemoveAt @Update @Toggle "
    "@Includes @Find @IndexOf @Take @Slice @Unique @Reverse @Shuffle @Pick "
    "@Flatten @Chunk @Random @Allocate @Payment @Convert @MixColor @Now "
    "@Today @FormatDate @AddDays @AddMonths @DaysBetween @MonthsBetween "
    "@StartOf @GroupBy @Pivot @Top @Between @Bucket @Cumulative "
    "@MovingAvg @Change @Histogram @Stats @Sort @Filter. A bad argument "
    "makes a call evaluate to null.\n\n"
)

_ACTIONS_TEXT = (
    "## Actions\n"
    "Button actions: @Set($var, value), @Reset($vars...), "
    "@ToAssistant(message, context?), @CopyToClipboard(text), @OpenUrl(url); "
    "several steps go in Action([@Set(...), @Set(...)]). A Button with no "
    "action sends its label to the assistant.\n\n"
)


def _catalog_text() -> str:
    signatures = "\n".join(f"- {line}" for line in _SIGNATURES)
    return (
        f"## Components (positional arguments only)\n{signatures}\n\n"
        + _FUNCTIONS_TEXT
        + _ACTIONS_TEXT
    )


def fence_prompt() -> str:
    """The snippet for hosts that let the model mix prose and UI blocks.

    The model writes normal markdown and, when a visual or interactive
    answer beats prose, a fenced block tagged ``genui`` whose body is one
    program in the language :func:`system_prompt` describes.
    """
    rules = "\n".join(
        f"- {rule}"
        for rule in [
            "Use a genui block only when a visual or interactive answer clearly "
            "beats prose or code; otherwise answer normally (prose, code, tables).",
            *_RULES[1:],
        ]
    )
    return (
        "When an answer would work better as a table, chart, calculator, "
        "checklist or other interactive tool than as prose, you may also "
        "emit ONE fenced block tagged ```genui containing a single "
        "genui-lang program. Keep prose outside the fence and the program "
        "the only thing inside it. The full genui-lang reference follows.\n\n"
        + _SYNTAX
        + _catalog_text()
        + f"## Rules\n{rules}\n\n"
        + f"## Example (the program inside the fence)\n{_EXAMPLE}\n"
    )
