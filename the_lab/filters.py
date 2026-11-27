"""Experiment filters: a small expression language plus saved, named filters.

A filter selects experiments. The same expression string works everywhere:
saved under a name by a human in the dashboard, or passed ad hoc by anyone
(``where=`` on the read endpoints).

Expressions
-----------
    meta.MAX_WALL_SECONDS >= 9000
    tag = smoke or tag = bench
    idea under 1169 and status = completed and not meta.SEED in [5, 6]
    metric.score > 20 and description ~ "sampling"
    @long and label != 1050.1

Fields
    meta.<KEY>          experiment settings (exact key; falls back to a
                        case-insensitive match; dots reach into nested dicts)
    metric.<KEY>        final metrics (``metrics.`` also accepted; dotted
                        paths reach nested metrics)
    tag                 the experiment's tags (``tag = x`` means "has tag x")
    idea                idea id; ``idea under N`` = idea N or any descendant
    label, id, status, description, attempt, runtime,
    created_at, started_at, finished_at
Operators
    = (or ==), !=, >, >=, <, <=, ~ (contains, case-insensitive), !~,
    in [a, b, ...], not in [...], exists, missing
Combinators
    and, or, not (also &&, ||, !), parentheses; @name refers to a saved filter.

Comparisons are numeric when both sides are numbers, else string
comparisons. A field the experiment does not have makes every comparison
false (use ``missing`` / ``exists`` to test for it); ``tag != x`` is true
when the experiment lacks tag x.
"""
from __future__ import annotations

import json
import re
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable, Iterable, Mapping
from typing import Literal, TypeAlias, TypedDict, cast

from .jsonio import write_json

MAX_EXPR_LEN = 4000
MAX_REF_DEPTH = 8

# Records are read-only during selection. Metadata and metrics may contain any
# JSON value; their shape is checked when a dotted field is evaluated.
ExperimentRecord: TypeAlias = Mapping[str, object]
LiteralValue: TypeAlias = str | bool | None
ScalarField: TypeAlias = Literal["tag", "idea", "label", "id", "status", "description",
                                 "attempt", "runtime", "created_at", "started_at", "finished_at"]
Field: TypeAlias = tuple[ScalarField] | tuple[Literal["meta", "metric"], str]
CompareOp: TypeAlias = Literal["=", "!=", ">", ">=", "<", "<=", "~", "!~"]
Node: TypeAlias = (
    tuple[Literal["all"]]
    | tuple[Literal["and", "or"], "Node", "Node"]
    | tuple[Literal["not"], "Node"]
    | tuple[Literal["cmp"], Field, CompareOp, LiteralValue]
    | tuple[Literal["in"], Field, list[LiteralValue]]
    | tuple[Literal["exists"], Field]
    | tuple[Literal["under"], int]
    | tuple[Literal["ref"], str]
)


class _FilterIdentity(TypedDict):
    id: str


class SavedFilter(_FilterIdentity, total=False):
    """Persisted filter record; optional keys also cover older saved files."""
    name: str
    expr: str
    exclude: list[str]
    description: str
    owner: str
    shared: bool
    copied_from: str | None
    created_at: str
    updated_at: str
    archived: bool


class IdeaRecord(TypedDict):
    id: int
    parent_ids: list[int]



class FilterError(ValueError):
    """A filter expression that does not parse, or refers to an unknown filter."""

    def __init__(self, message: str, pos: int | None = None) -> None:
        super().__init__(message if pos is None else f"{message} (at position {pos})")
        self.pos = pos


# ── Tokenizer ────────────────────────────────────────────────────────────────

_TOKEN_RE = re.compile(r"""
    (?P<ws>\s+)
  | (?P<str>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
  | (?P<op>==|!=|>=|<=|!~|&&|\|\||[=<>~!()\[\],])
  | (?P<ref>@[A-Za-z0-9_.:-]+)
  | (?P<word>[A-Za-z0-9_.:/+-][A-Za-z0-9_.:/+*-]*)
""", re.VERBOSE)

_KEYWORDS = {"and", "or", "not", "in", "under", "exists", "missing"}


@dataclass
class _Tok:
    kind: str   # str | op | ref | word | kw | end
    value: str
    pos: int


def _tokenize(text: str) -> list[_Tok]:
    out: list[_Tok] = []
    i = 0
    while i < len(text):
        m = _TOKEN_RE.match(text, i)
        if m is None or m.lastgroup is None:
            raise FilterError(f"unexpected character {text[i]!r}", i)
        kind = m.lastgroup
        val = m.group()
        if kind == "str":
            val = re.sub(r"\\(.)", r"\1", val[1:-1])
        elif kind == "word" and val.lower() in _KEYWORDS:
            kind, val = "kw", val.lower()
        elif kind == "op":
            val = {"&&": "and", "||": "or", "!": "not", "==": "="}.get(val, val)
            if val in ("and", "or", "not"):
                kind = "kw"
        if kind != "ws":
            out.append(_Tok(kind, val, m.start()))
        i = m.end()
    out.append(_Tok("end", "", len(text)))
    return out


# ── Parser → small AST of tuples ─────────────────────────────────────────────
#   ("and", a, b) ("or", a, b) ("not", a) ("cmp", field, op, value)
#   ("in", field, [values]) ("exists", field) ("under", idea_id) ("ref", name) ("all",)

_COMPARE_OPS = {"=", "!=", ">", ">=", "<", "<=", "~", "!~"}
_FIELDS = {"tag", "tags", "idea", "label", "id", "status", "description",
           "attempt", "runtime", "created_at", "started_at", "finished_at"}


class _Parser:
    def __init__(self, text: str) -> None:
        self.toks = _tokenize(text)
        self.i = 0

    def peek(self) -> _Tok:
        return self.toks[self.i]

    def take(self) -> _Tok:
        t = self.toks[self.i]
        self.i += 1
        return t

    def expect(self, kind: str, value: str | None = None) -> _Tok:
        t = self.take()
        if t.kind != kind or (value is not None and t.value != value):
            want = value or kind
            got = t.value or "end of expression"
            raise FilterError(f"expected {want!r}, got {got!r}", t.pos)
        return t

    def parse(self) -> Node:
        if self.peek().kind == "end":
            return ("all",)
        node = self.or_()
        t = self.peek()
        if t.kind != "end":
            raise FilterError(f"unexpected {t.value!r}", t.pos)
        return node

    def or_(self) -> Node:
        node = self.and_()
        while self.peek().kind == "kw" and self.peek().value == "or":
            self.take()
            node = ("or", node, self.and_())
        return node

    def and_(self) -> Node:
        node = self.not_()
        while self.peek().kind == "kw" and self.peek().value == "and":
            self.take()
            node = ("and", node, self.not_())
        return node

    def not_(self) -> Node:
        t = self.peek()
        if t.kind == "kw" and t.value == "not":
            self.take()
            return ("not", self.not_())
        return self.atom()

    def atom(self) -> Node:
        t = self.take()
        if t.kind == "op" and t.value == "(":
            node = self.or_()
            self.expect("op", ")")
            return node
        if t.kind == "ref":
            return ("ref", t.value[1:])
        if t.kind != "word":
            raise FilterError(f"expected a field, '(' or @filter, got {t.value or 'end of expression'!r}", t.pos)
        field = _field(t)
        nxt = self.take()
        if nxt.kind == "kw" and nxt.value in ("exists", "missing"):
            node = ("exists", field)
            return node if nxt.value == "exists" else ("not", node)
        if nxt.kind == "kw" and nxt.value == "under":
            if field != ("idea",):
                raise FilterError("'under' only works with idea (idea under N)", nxt.pos)
            v = self.take()
            if v.kind != "word" or not v.value.isdigit():
                raise FilterError("idea under needs an idea id", v.pos)
            return ("under", int(v.value))
        negate = False
        if nxt.kind == "kw" and nxt.value == "not":
            after = self.take()
            if not (after.kind == "kw" and after.value == "in"):
                raise FilterError("expected 'in' after 'not'", after.pos)
            nxt, negate = after, True
        if nxt.kind == "kw" and nxt.value == "in":
            values = self.value_list()
            node = ("in", field, values)
            return ("not", node) if negate else node
        if nxt.kind == "op" and nxt.value in _COMPARE_OPS:
            return ("cmp", field, cast(CompareOp, nxt.value), self.value())
        raise FilterError(f"expected an operator after {t.value!r}, got {nxt.value or 'end of expression'!r}", nxt.pos)

    def value(self) -> str | bool | None:
        t = self.take()
        if t.kind in ("str", "word"):
            return _literal(t)
        raise FilterError(f"expected a value, got {t.value or 'end of expression'!r}", t.pos)

    def value_list(self) -> list[str | bool | None]:
        self.expect("op", "[")
        values: list[str | bool | None] = []
        if self.peek().kind == "op" and self.peek().value == "]":
            self.take()
            return values
        while True:
            values.append(self.value())
            t = self.take()
            if t.kind == "op" and t.value == "]":
                return values
            if not (t.kind == "op" and t.value == ","):
                raise FilterError("expected ',' or ']' in a list", t.pos)


def _field(t: _Tok) -> Field:
    name = t.value
    low = name.lower()
    for prefix, kind in (("meta.", "meta"), ("metric.", "metric"), ("metrics.", "metric")):
        if low.startswith(prefix) and len(name) > len(prefix):
            return (cast(Literal["meta", "metric"], kind), name[len(prefix):])
    if low in _FIELDS:
        return ("tag",) if low == "tags" else (cast(ScalarField, low),)
    raise FilterError(
        f"unknown field {name!r} (use meta.<KEY>, metric.<KEY>, tag, idea, label, status, "
        f"description, attempt, runtime, created_at, started_at, finished_at)", t.pos)


def _literal(t: _Tok) -> str | bool | None:
    if t.kind == "str":
        return t.value
    v = t.value
    low = v.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "none"):
        return None
    return v  # numbers stay strings until compared, so labels like 1050.1 keep their text


def parse(expr: str) -> Node:
    """Parse *expr*; raises FilterError. An empty expression selects everything."""
    if len(expr or "") > MAX_EXPR_LEN:
        raise FilterError(f"expression longer than {MAX_EXPR_LEN} characters")
    return _Parser(expr or "").parse()


def refs(node: Node) -> set[str]:
    """Names of the saved filters an expression refers to."""
    if node[0] == "ref":
        return {node[1]}
    if node[0] in ("and", "or"):
        return refs(node[1]) | refs(node[2])
    if node[0] == "not":
        return refs(node[1])
    return set()


def _uses_ancestry(node: Node) -> bool:
    if node[0] == "under":
        return True
    if node[0] in ("and", "or"):
        return _uses_ancestry(node[1]) or _uses_ancestry(node[2])
    if node[0] == "not":
        return _uses_ancestry(node[1])
    return False


# ── Evaluation ───────────────────────────────────────────────────────────────

_MISSING = object()


def _num(v: object) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip())
        except ValueError:
            return None
    return None


def _dig(obj: object, path: str) -> object:
    """Value at a dotted *path* in nested dicts; exact keys first, then a
    case-insensitive match per segment."""
    if not isinstance(obj, dict):
        return _MISSING
    if path in obj:
        return obj[path]
    head, _, rest = path.partition(".")
    low_head = head.lower()
    for key in (head, *[k for k in obj if isinstance(k, str) and k.lower() == low_head and k != head]):
        if key in obj:
            return obj[key] if not rest else _dig(obj[key], rest)
    # whole-path case-insensitive (keys that themselves contain dots)
    low_path = path.lower()
    for k, v in obj.items():
        if isinstance(k, str) and k.lower() == low_path:
            return v
    return _MISSING


def _get(exp: ExperimentRecord, field: Field) -> object:
    kind = field[0]
    if field[0] == "meta":
        return _dig(exp.get("meta") or {}, field[1])
    if field[0] == "metric":
        return _dig(exp.get("metrics") or {}, field[1])
    if kind == "label":
        return exp.get("label") or str(exp.get("id"))
    if kind == "idea":
        return exp.get("idea_id", _MISSING)
    v = exp.get(kind, _MISSING)
    return _MISSING if v is None else v


def _compare(actual: object, op: CompareOp, expected: LiteralValue) -> bool:
    if actual is _MISSING:
        return False
    if op in ("~", "!~"):
        hit = str(expected).lower() in _text(actual).lower()
        return hit if op == "~" else not hit
    a, e = _num(actual), _num(expected)
    if a is not None and e is not None:
        return {"=": a == e, "!=": a != e, ">": a > e, ">=": a >= e, "<": a < e, "<=": a <= e}[op]
    if isinstance(expected, bool) or isinstance(actual, bool):
        av = actual if isinstance(actual, bool) else str(actual).lower() == "true"
        ev = expected if isinstance(expected, bool) else str(expected).lower() == "true"
        if op in ("=", "!="):
            return (av == ev) if op == "=" else (av != ev)
        return False
    if expected is None:
        return (actual is None) if op == "=" else (actual is not None) if op == "!=" else False
    sa, se = _text(actual), str(expected)
    return {"=": sa == se, "!=": sa != se, ">": sa > se, ">=": sa >= se, "<": sa < se, "<=": sa <= se}[op]


def _text(v: object) -> str:
    if isinstance(v, str):
        return v
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True)
    return str(v)


Predicate: TypeAlias = Callable[[ExperimentRecord], bool]


@dataclass
class Context:
    """What evaluation needs beyond the experiment itself."""
    children: dict[int, list[int]] | Callable[[], dict[int, list[int]]]
    saved: Callable[[str], SavedFilter | None]

    def idea_children(self) -> dict[int, list[int]]:
        """Resolve ancestry once, while compiling an ``idea under`` filter."""
        if callable(self.children):
            self.children = self.children()
        return self.children


def compile_expr(expr: str, ctx: Context, *, exclude: list[str] | None = None,
                 _depth: int = 0, _seen: tuple[str, ...] = ()) -> Predicate:
    """A predicate for *expr* (and an optional list of excluded labels)."""
    if _depth > MAX_REF_DEPTH:
        raise FilterError("saved filters refer to each other too deeply")
    node = parse(expr)
    # Capture ancestry while the caller's services are bound. Predicates can
    # outlive that binding and must keep selecting from the original graph.
    if _uses_ancestry(node):
        ctx.idea_children()
    under_cache: dict[int, set[int]] = {}

    def descendants(root: int) -> set[int]:
        if root not in under_cache:
            seen, stack = {root}, [root]
            children = ctx.idea_children()
            while stack:
                for c in children.get(stack.pop(), []):
                    if c not in seen:
                        seen.add(c)
                        stack.append(c)
            under_cache[root] = seen
        return under_cache[root]

    ref_preds: dict[str, Predicate] = {}
    for name in refs(node):
        rec = ctx.saved(name)
        if rec is None:
            raise FilterError(f"unknown saved filter @{name}")
        key = rec["id"]
        if key in _seen:
            raise FilterError(f"saved filter @{name} refers to itself")
        ref_preds[name] = compile_expr(rec.get("expr") or "", ctx, exclude=rec.get("exclude"),
                                       _depth=_depth + 1, _seen=(*_seen, key))

    def build(n: Node) -> Predicate:
        # Resolve AST shape once; selecting each experiment only invokes the
        # operations the expression needs, with normal boolean short-circuiting.
        if n[0] == "all":
            return lambda exp: True
        if n[0] == "and":
            left, right = build(n[1]), build(n[2])
            return lambda exp: left(exp) and right(exp)
        if n[0] == "or":
            left, right = build(n[1]), build(n[2])
            return lambda exp: left(exp) or right(exp)
        if n[0] == "not":
            inner = build(n[1])
            return lambda exp: not inner(exp)
        if n[0] == "ref":
            return ref_preds[n[1]]
        if n[0] == "under":
            root = n[1]
            return lambda exp: exp.get("idea_id") in descendants(root)
        field = n[1]
        if n[0] == "exists":
            if field == ("tag",):
                return lambda exp: bool(exp.get("tags"))
            return lambda exp: _get(exp, field) is not _MISSING
        if n[0] == "in":
            values = n[2]
            if field == ("tag",):
                expected_tags = tuple(str(value) for value in values)
                def tags_in(exp: ExperimentRecord) -> bool:
                    tags = [str(t) for t in cast(Iterable[object], exp.get("tags") or [])]
                    return any(value in tags for value in expected_tags)
                return tags_in
            def in_values(exp: ExperimentRecord) -> bool:
                actual = _get(exp, field)
                return any(_compare(actual, "=", value) for value in values)
            return in_values
        cmp_op, value = n[2], n[3]
        if field == ("tag",):
            expected_tag = str(value)
            def tag_compare(exp: ExperimentRecord) -> bool:
                tags = [str(t) for t in cast(Iterable[object], exp.get("tags") or [])]
                if cmp_op == "=":
                    return expected_tag in tags
                if cmp_op == "!=":
                    return expected_tag not in tags
                return any(_compare(tag, cmp_op, value) for tag in tags)
            return tag_compare
        return lambda exp: _compare(_get(exp, field), cmp_op, value)

    evaluate = build(node)
    excluded = {str(x) for x in (exclude or [])}
    if not excluded:
        return evaluate

    def pred(exp: ExperimentRecord) -> bool:
        if str(exp.get("label") or exp.get("id")) in excluded:
            return False
        return evaluate(exp)

    return pred


def idea_children(ideas: Iterable[IdeaRecord]) -> dict[int, list[int]]:
    out: dict[int, list[int]] = {}
    for idea in ideas:
        for pid in idea.get("parent_ids") or []:
            out.setdefault(pid, []).append(idea["id"])
    return out


# ── Saved filters ────────────────────────────────────────────────────────────

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.:+-]{0,63}$")
_lock = threading.Lock()


def _path(repo_dir: Path) -> Path:
    return Path(repo_dir) / ".the_lab" / "filters.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load(repo_dir: Path) -> list[SavedFilter]:
    p = _path(repo_dir)
    if not p.exists():
        return []
    data: object = json.loads(p.read_text() or "{}")
    if not isinstance(data, dict):
        raise ValueError("saved filters file must contain an object")
    records = data.get("filters") or []
    if not isinstance(records, list):
        raise ValueError("saved filters must be a list")
    return [_saved_filter(record) for record in records]


def _saved_filter(value: object) -> SavedFilter:
    """Check the fields we consume while retaining older and unknown keys."""
    if not isinstance(value, dict) or not isinstance(value.get("id"), str):
        raise ValueError("saved filter must have a string id")
    for key in ("name", "expr", "description", "owner", "created_at", "updated_at"):
        if key in value and not isinstance(value[key], str):
            raise ValueError(f"saved filter {key} must be a string")
    for key in ("shared", "archived"):
        if key in value and not isinstance(value[key], bool):
            raise ValueError(f"saved filter {key} must be a boolean")
    if "copied_from" in value and value["copied_from"] is not None and not isinstance(value["copied_from"], str):
        raise ValueError("saved filter copied_from must be a string or null")
    if "exclude" in value:
        excluded = value["exclude"]
        if not isinstance(excluded, list) or not all(isinstance(item, str) for item in excluded):
            raise ValueError("saved filter exclude must be a list of strings")
    return cast(SavedFilter, value)


def _save(repo_dir: Path, filters: list[SavedFilter]) -> None:
    p = _path(repo_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    write_json(p, {"filters": filters})


def list_filters(repo_dir: Path, *, include_archived: bool = False) -> list[SavedFilter]:
    with _lock:
        out = _load(repo_dir)
    if not include_archived:
        out = [f for f in out if not f.get("archived")]
    return sorted(out, key=lambda f: (not f.get("shared"), f.get("name", "").lower()))


def get_filter(repo_dir: Path, ref: str, *, include_archived: bool = False) -> SavedFilter | None:
    """A saved filter by id or (case-insensitive) name."""
    ref = (ref or "").strip().lstrip("@")
    # In expressions a name can't contain spaces: @legacy_hidden finds "legacy hidden".
    loose = ref.lower().replace("_", " ")
    for f in list_filters(repo_dir, include_archived=include_archived):
        name = f.get("name", "").lower()
        if f["id"] == ref or name == ref.lower() or name.replace("_", " ") == loose:
            return f
    return None


def validate_name(name: str) -> str:
    name = (name or "").strip()
    if not _NAME_RE.match(name):
        raise FilterError("name: 1-64 characters, letters, digits, space, _ . : + -, starting with a letter or digit")
    return name


def create_filter(repo_dir: Path, *, name: str, expr: str, owner: str, description: str = "",
                  shared: bool = False, exclude: list[str] | None = None,
                  copied_from: str | None = None) -> SavedFilter:
    name = validate_name(name)
    parse(expr)
    with _lock:
        filters = _load(repo_dir)
        if any(f.get("name", "").lower() == name.lower() and not f.get("archived") for f in filters):
            raise FilterError(f"a filter named {name!r} already exists")
        rec: SavedFilter = {
            "id": "f_" + uuid.uuid4().hex[:8],
            "name": name,
            "expr": expr or "",
            "exclude": sorted({str(x) for x in (exclude or [])}),
            "description": (description or "").strip(),
            "owner": owner,
            "shared": bool(shared),
            "copied_from": copied_from,
            "created_at": _now(),
            "updated_at": _now(),
            "archived": False,
        }
        filters.append(rec)
        _save(repo_dir, filters)
    return rec


def update_filter(repo_dir: Path, filter_id: str, *, name: str | None = None,
                  expr: str | None = None, description: str | None = None,
                  shared: bool | None = None, exclude: list[str] | None = None,
                  archived: bool | None = None, **_unknown: object) -> SavedFilter:
    with _lock:
        filters = _load(repo_dir)
        for i, f in enumerate(filters):
            if f["id"] != filter_id:
                continue
            rec = f.copy()
            if name is not None:
                name = validate_name(name)
                if any(o["id"] != filter_id and o.get("name", "").lower() == name.lower()
                       and not o.get("archived") for o in filters):
                    raise FilterError(f"a filter named {name!r} already exists")
                rec["name"] = name
            if expr is not None:
                parse(expr)
                rec["expr"] = expr
            if description is not None:
                rec["description"] = description
            if shared is not None:
                rec["shared"] = shared
            if exclude is not None:
                rec["exclude"] = sorted({str(x) for x in exclude})
            if archived is not None:
                rec["archived"] = archived
            rec["updated_at"] = _now()
            filters[i] = rec
            _save(repo_dir, filters)
            return rec
    raise KeyError(filter_id)
