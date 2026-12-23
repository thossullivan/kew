"""A small, strict prompt template renderer built on the standard library.

The syntax is a subset of Jinja's. Text outside a tag renders verbatim: a tag
never eats the newline after it, and a template's trailing newline is kept.

``{{ expr }}``
    Names, ``a.b``, ``a["b"]``, ``a[0]`` and ``a[:12]``; string, number,
    ``true``/``false``/``none``, list and tuple literals; ``and``, ``or``,
    ``not``, comparisons, ``in`` and ``not in``; ``+ - * / // %`` on numbers;
    the ``join`` and ``length`` filters; ``is [not] defined``, ``undefined`` and
    ``none``; and ``.items()``, ``.keys()`` and ``.values()`` on a mapping.
``{% if %}``, ``{% elif %}``, ``{% else %}``, ``{% endif %}``
    The first branch whose condition is true.
``{% for a, b in expr %}``, ``{% else %}``, ``{% endfor %}``
    ``loop.index``, ``index0``, ``first``, ``last`` and ``length`` describe the
    iteration; the ``else`` body renders when there is none.
``{% include "name" %}``
    A file inside the template directory, rendered with the current variables.
``{# comment #}``
    Dropped.

``{%-`` and ``-%}`` (likewise on the other tags) strip the whitespace on that
side. Everything else is a :class:`PromptTemplateError`. No part of a template is
ever run as Python: a name starting with ``_`` is refused as an attribute or a
string key, so is any method, and only the three mapping views are ever called.
"""

from __future__ import annotations

import operator
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import (
    AsyncGeneratorType,
    CodeType,
    CoroutineType,
    FrameType,
    GeneratorType,
    MappingProxyType,
    ModuleType,
    TracebackType,
)
from typing import Any, NoReturn, Protocol

Scope = Mapping[str, Any]
Finalize = Callable[[Any], Any]
Expression = Callable[[Scope], Any]


class PromptTemplateError(Exception):
    """A template is malformed, missing, or uses something unsupported."""


class _Undefined:
    """What a missing name, attribute or key evaluates to.

    It renders as nothing, is false and iterates as empty. Reading a field of
    it, ordering it or doing arithmetic with it raises *message*.
    """

    __slots__ = ("message",)

    def __init__(self, message: str) -> None:
        self.message = message

    def __str__(self) -> str:
        return ""

    def __len__(self) -> int:
        return 0

    def __iter__(self) -> Iterator[Any]:
        return iter(())

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Undefined)

    def __hash__(self) -> int:
        return hash(_Undefined)


@dataclass(frozen=True)
class _Loop:
    """The ``loop`` variable of one iteration."""

    index0: int
    length: int

    @property
    def index(self) -> int:
        return self.index0 + 1

    @property
    def first(self) -> bool:
        return self.index0 == 0

    @property
    def last(self) -> bool:
        return self.index == self.length


_INTERPRETER_TYPES = (
    AsyncGeneratorType,
    CodeType,
    CoroutineType,
    FrameType,
    GeneratorType,
    ModuleType,
    TracebackType,
)


def _defined(value: Any) -> Any:
    """*value*, or the error an undefined one stands for."""
    if isinstance(value, _Undefined):
        raise PromptTemplateError(value.message)
    return value


def _refuse_private(name: str) -> None:
    if name.startswith("_"):
        raise PromptTemplateError(f"access to private name {name!r} is refused")


def _attribute(value: Any, name: str) -> Any:
    """``value.name``: a mapping's key, else a public data attribute."""
    _refuse_private(name)
    if isinstance(_defined(value), Mapping) and name in value:
        return value[name]
    kind = type(value).__name__
    if isinstance(value, _INTERPRETER_TYPES):
        raise PromptTemplateError(f"access to {name!r} of a {kind} is refused")
    missing = _Undefined(f"{kind!r} has no attribute {name!r}")
    found = getattr(value, name, missing)
    if isinstance(value, _Loop) and found is missing:
        raise PromptTemplateError(f"unsupported loop variable 'loop.{name}'")
    if callable(found):
        raise PromptTemplateError(f"access to method {name!r} of a {kind} is refused")
    return found


def _item(value: Any, key: Any) -> Any:
    """``value[key]``, falling back to the attribute a string *key* names."""
    if isinstance(key, str):
        _refuse_private(key)
    try:
        return _defined(value)[key]
    except (AttributeError, TypeError, LookupError):
        if isinstance(key, str):
            return _attribute(value, key)
        return _Undefined(f"{type(value).__name__!r} has no element {key!r}")


def _mapping_view(value: Any, method: str) -> Iterable[Any]:
    """``value.items()``, ``.keys()`` or ``.values()`` of a mapping."""
    if not isinstance(_defined(value), Mapping):
        raise PromptTemplateError(f"{method}() needs a mapping")
    views: dict[str, Callable[[], Iterable[Any]]] = {
        "items": value.items,
        "keys": value.keys,
        "values": value.values,
    }
    return views[method]()


def _number(value: Any) -> int | float:
    if not isinstance(_defined(value), (int, float)):
        raise PromptTemplateError(
            f"arithmetic needs numbers, not {type(value).__name__!r}"
        )
    return value  # type: ignore[no-any-return]


def _join(value: Any, separator: Any = "") -> str:
    return str(separator).join(map(str, value))


def _ordering(compare: Callable[[Any, Any], Any]) -> Callable[[Any, Any], Any]:
    return lambda left, right: compare(_defined(left), _defined(right))


_VIEWS = frozenset({"items", "keys", "values"})
_RESERVED = frozenset({"and", "or", "not", "in", "is", "if", "else"})
_CONSTANTS: Mapping[str, Any] = MappingProxyType(
    {
        "true": True,
        "True": True,
        "false": False,
        "False": False,
        "none": None,
        "None": None,
    }
)
_COMPARISONS: Mapping[str, Callable[[Any, Any], Any]] = MappingProxyType(
    {
        "==": operator.eq,
        "!=": operator.ne,
        "<": _ordering(operator.lt),
        "<=": _ordering(operator.le),
        ">": _ordering(operator.gt),
        ">=": _ordering(operator.ge),
        "in": lambda left, right: left in right,
        "not in": lambda left, right: left not in right,
    }
)
_SUMS: Mapping[str, Callable[[Any, Any], Any]] = MappingProxyType(
    {"+": operator.add, "-": operator.sub}
)
_PRODUCTS: Mapping[str, Callable[[Any, Any], Any]] = MappingProxyType(
    {
        "*": operator.mul,
        "/": operator.truediv,
        "//": operator.floordiv,
        "%": operator.mod,
    }
)
_TESTS: Mapping[str, Callable[[Any], bool]] = MappingProxyType(
    {
        "defined": lambda value: not isinstance(value, _Undefined),
        "undefined": lambda value: isinstance(value, _Undefined),
        "none": lambda value: value is None,
    }
)
_FILTERS: Mapping[str, tuple[Callable[..., Any], int]] = MappingProxyType(
    {"join": (_join, 1), "length": (len, 0)}
)
"""Each filter and how many arguments it takes at most."""

_BEGIN = re.compile(r"\{([{%#])([-+]?)")
_END = MappingProxyType(
    {
        "{": re.compile(r"-\}\}\s*|\}\}"),
        "%": re.compile(r"-%\}\s*|\+?%\}"),
        "#": re.compile(r"-#\}\s*|\+?#\}"),
    }
)
_SPACE = re.compile(r"\s*")
_TOKEN = re.compile(
    r"""(?P<string>'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")
    |(?P<number>[0-9]+(?:\.[0-9]+)?)
    |(?P<name>[^\W\d]\w*)
    |(?P<symbol>==|!=|<=|>=|//|[-+*/%<>()\[\].,:|])""",
    re.VERBOSE | re.DOTALL,
)


@dataclass(frozen=True)
class _Token:
    kind: str
    text: str


_END_OF_TAG = _Token("end", "end of tag")


def _constant(value: Any) -> Expression:
    return lambda scope: value


def _any_of(left: Expression, right: Expression) -> Expression:
    return lambda scope: left(scope) or right(scope)


def _all_of(left: Expression, right: Expression) -> Expression:
    return lambda scope: left(scope) and right(scope)


def _arithmetic(
    apply: Callable[[Any, Any], Any], left: Expression, right: Expression
) -> Expression:
    return lambda scope: apply(_number(left(scope)), _number(right(scope)))


def _comparison(
    first: Expression, rest: Sequence[tuple[str, Expression]]
) -> Expression:
    """A chain such as ``a < b < c``: true when every adjacent pair holds."""

    def evaluate(scope: Scope) -> Any:
        left, result = first(scope), True
        for name, operand in rest:
            right = operand(scope)
            result = _COMPARISONS[name](left, right)
            if not result:
                break
            left = right
        return result

    return evaluate


def _slice(value: Expression, start: Expression, stop: Expression) -> Expression:
    return lambda scope: _defined(value(scope))[start(scope) : stop(scope)]


@dataclass
class _Tag:
    """One ``{{ }}`` or ``{% %}`` tag, and the expression parser over it."""

    template: str
    line: int
    kind: str
    keyword: str = ""
    tokens: list[_Token] = field(default_factory=list)
    position: int = 0

    def fail(self, message: str) -> NoReturn:
        raise PromptTemplateError(f"{self.template}:{self.line}: {message}")

    @property
    def current(self) -> _Token:
        return self._peek(0)

    def _peek(self, ahead: int) -> _Token:
        index = self.position + ahead
        return self.tokens[index] if index < len(self.tokens) else _END_OF_TAG

    def _at(self, text: str, ahead: int = 0) -> bool:
        return self._peek(ahead).text == text

    def _advance(self) -> _Token:
        token = self.current
        self.position += 1
        return token

    def accept(self, text: str) -> bool:
        if not self._at(text):
            return False
        self._advance()
        return True

    def expect(self, text: str) -> None:
        if not self.accept(text):
            self.fail(f"expected {text!r}, got {self.current.text!r}")

    def identifier(self) -> str:
        """The next token, which must be a name."""
        if self.current.kind != "name":
            self.fail(f"expected a name, got {self.current.text!r}")
        return self._advance().text

    def variable(self) -> str:
        """The next token, which must be a name a loop may assign."""
        name = self.identifier()
        if name in _RESERVED or name in _CONSTANTS or name == "loop":
            self.fail(f"cannot assign to {name!r}")
        return name

    def string(self) -> str:
        """The next token, which must be a string literal."""
        if self.current.kind != "string":
            self.fail(f"expected a quoted string, got {self.current.text!r}")
        body = self._advance().text[1:-1]
        try:
            return body.encode("ascii", "backslashreplace").decode("unicode-escape")
        except UnicodeDecodeError as exc:
            self.fail(f"malformed string literal: {exc.reason}")

    def finish(self) -> None:
        """Require that the whole tag has been read."""
        if self.current is not _END_OF_TAG:
            self.fail(f"unexpected {self.current.text!r}")

    def expression(self) -> Expression:
        left = self._conjunction()
        while self.accept("or"):
            left = _any_of(left, self._conjunction())
        return left

    def _conjunction(self) -> Expression:
        left = self._negation()
        while self.accept("and"):
            left = _all_of(left, self._negation())
        return left

    def _negation(self) -> Expression:
        if self.accept("not"):
            operand = self._negation()
            return lambda scope: not operand(scope)
        return self._compared()

    def _compared(self) -> Expression:
        first = self._sum()
        rest: list[tuple[str, Expression]] = []
        while name := self._comparison_name():
            rest.append((name, self._sum()))
        return _comparison(first, rest) if rest else first

    def _comparison_name(self) -> str:
        """Consume a comparison operator; ``""`` when there is none."""
        if self._at("not") and self._at("in", 1):
            self.position += 2
            return "not in"
        if self.current.text in _COMPARISONS:
            return self._advance().text
        return ""

    def _sum(self) -> Expression:
        return self._binary(_SUMS, self._product)

    def _product(self) -> Expression:
        return self._binary(_PRODUCTS, self._unary)

    def _binary(
        self,
        operators: Mapping[str, Callable[[Any, Any], Any]],
        operand: Callable[[], Expression],
    ) -> Expression:
        left = operand()
        while self.current.text in operators:
            left = _arithmetic(operators[self._advance().text], left, operand())
        return left

    def _unary(self) -> Expression:
        """An operand; a filter or test applies to it after its minus sign."""
        value = self._negative()
        while self._at("|") or self._at("is"):
            value = self._filter(value) if self.accept("|") else self._test(value)
        if self._at("("):
            self.fail("calls are not supported")
        return value

    def _negative(self) -> Expression:
        if self.accept("-"):
            operand = self._negative()
            return lambda scope: -_number(operand(scope))
        value = self._primary()
        while self._at(".") or self._at("["):
            value = self._member(value) if self.accept(".") else self._subscript(value)
        return value

    def _primary(self) -> Expression:
        if self.current.kind == "string":
            return _constant(self.string())
        if self.current.kind == "number":
            return _constant(self._numeral())
        if self.accept("("):
            return self._parenthesized()
        if self.accept("["):
            return self._sequence([], "]", list)
        if self.current.kind != "name" or self.current.text in _RESERVED:
            self.fail(f"expected an expression, got {self.current.text!r}")
        return self._name()

    def _numeral(self) -> int | float:
        text = self._advance().text
        try:
            return float(text) if "." in text else int(text)
        except ValueError as exc:
            self.fail(f"malformed number: {exc}")

    def _name(self) -> Expression:
        name = self.identifier()
        if name in _CONSTANTS:
            return _constant(_CONSTANTS[name])
        missing = _Undefined(f"{name!r} is undefined")
        return lambda scope: scope.get(name, missing)

    def _parenthesized(self) -> Expression:
        """A grouped expression, or the tuple a comma makes it."""
        if self.accept(")"):
            return _constant(())
        first = self.expression()
        if self.accept(","):
            return self._sequence([first], ")", tuple)
        self.expect(")")
        return first

    def _sequence(
        self, items: list[Expression], close: str, build: Callable[..., Any]
    ) -> Expression:
        """The rest of a list or tuple literal, through *close*."""
        while not self.accept(close):
            items.append(self.expression())
            if not self._at(close):
                self.expect(",")
        return lambda scope: build(item(scope) for item in items)

    def _member(self, value: Expression) -> Expression:
        name = self.identifier()
        if name.startswith("_"):
            self.fail(f"access to private name {name!r} is refused")
        if not self.accept("("):
            return lambda scope: _attribute(value(scope), name)
        if name not in _VIEWS or not self.accept(")"):
            self.fail(f"unsupported call to {name!r}")
        return lambda scope: _mapping_view(value(scope), name)

    def _subscript(self, value: Expression) -> Expression:
        self.expect("[")
        start = _constant(None) if self._at(":") else self.expression()
        if not self.accept(":"):
            self.expect("]")
            return lambda scope: _item(value(scope), start(scope))
        stop = _constant(None) if self._at("]") else self.expression()
        self.expect("]")
        return _slice(value, start, stop)

    def _filter(self, value: Expression) -> Expression:
        name = self.identifier()
        if name not in _FILTERS:
            self.fail(f"unsupported filter {name!r}")
        apply, most = _FILTERS[name]
        arguments: list[Expression] = []
        if self.accept("("):
            while not self.accept(")"):
                arguments.append(self.expression())
                if not self._at(")"):
                    self.expect(",")
        if len(arguments) > most:
            self.fail(f"filter {name!r} takes at most {most} argument(s)")
        return lambda scope: apply(value(scope), *(a(scope) for a in arguments))

    def _test(self, value: Expression) -> Expression:
        self.expect("is")
        negated = self.accept("not")
        name = self.identifier()
        if name not in _TESTS:
            self.fail(f"unsupported test {name!r}")
        if self._at("is"):
            self.fail("tests cannot be chained")
        check = _TESTS[name]
        return lambda scope: check(value(scope)) is not negated


def _scan(template: str, source: str) -> Iterator[str | _Tag]:
    """Split *source* into literal text and tags, applying whitespace control."""
    position = 0
    while begin := _BEGIN.search(source, position):
        text = source[position : begin.start()]
        yield text.rstrip() if begin[2] == "-" else text
        tag = _Tag(template, source.count("\n", 0, begin.start()) + 1, begin[1])
        if tag.kind == "#":
            end = _END["#"].search(source, begin.end())
            if end is None:
                tag.fail("comment is never closed")
            position = end.end()
        else:
            position = _scan_tag(tag, source, begin.end())
            yield tag
    yield source[position:]


def _scan_tag(tag: _Tag, source: str, position: int) -> int:
    """Read *tag*'s tokens from *position*; return where the tag ends."""
    while True:
        space = _SPACE.match(source, position)
        position = space.end() if space else position
        if end := _END[tag.kind].match(source, position):
            return end.end()
        token = _TOKEN.match(source, position)
        if token is None:
            if position >= len(source):
                tag.fail("tag is never closed")
            tag.fail(f"unexpected character {source[position]!r}")
        tag.tokens.append(_Token(str(token.lastgroup), token[0]))
        position = token.end()


class _Node(Protocol):
    """One rendered piece of a template."""

    def render(self, renderer: _Renderer, scope: Scope) -> Iterator[str]: ...


_Body = tuple[_Node, ...]


@dataclass(frozen=True)
class _Renderer:
    """Renders templates of one directory through one ``finalize``."""

    directory: Path
    finalize: Finalize

    def template(self, name: str, scope: Scope) -> Iterator[str]:
        """Render the file *name*, which the caller vouches for."""
        path = self.directory / name
        if not path.is_file():
            raise PromptTemplateError(
                f"{name!r} not found in search path: {str(self.directory)!r}"
            )
        source = path.read_text(encoding="utf-8")
        return self.body(_Parser(name, source).parse(), scope)

    def include(self, name: str, scope: Scope) -> Iterator[str]:
        """Render the file *name*, which must resolve inside the directory."""
        path = self.directory / name
        if path.is_file() and not path.resolve().is_relative_to(
            self.directory.resolve()
        ):
            raise PromptTemplateError(
                f"include {name!r} resolves outside the template directory"
            )
        return self.template(name, scope)

    def body(self, nodes: _Body, scope: Scope) -> Iterator[str]:
        for node in nodes:
            yield from node.render(self, scope)


@dataclass(frozen=True)
class _Text:
    text: str

    def render(self, renderer: _Renderer, scope: Scope) -> Iterator[str]:
        yield self.text


@dataclass(frozen=True)
class _Output:
    value: Expression

    def render(self, renderer: _Renderer, scope: Scope) -> Iterator[str]:
        yield str(renderer.finalize(self.value(scope)))


@dataclass(frozen=True)
class _If:
    branches: tuple[tuple[Expression, _Body], ...]

    def render(self, renderer: _Renderer, scope: Scope) -> Iterator[str]:
        for condition, body in self.branches:
            if condition(scope):
                yield from renderer.body(body, scope)
                return


@dataclass(frozen=True)
class _For:
    names: tuple[str, ...]
    iterable: Expression
    body: _Body
    otherwise: _Body

    def render(self, renderer: _Renderer, scope: Scope) -> Iterator[str]:
        items = list(self.iterable(scope))
        for index, item in enumerate(items):
            inner = {**scope, **self._bind(item), "loop": _Loop(index, len(items))}
            yield from renderer.body(self.body, inner)
        if not items:
            yield from renderer.body(self.otherwise, scope)

    def _bind(self, item: Any) -> dict[str, Any]:
        """The loop variables for *item*, unpacked when there are several."""
        if len(self.names) == 1:
            return {self.names[0]: item}
        values = tuple(item)
        if len(values) != len(self.names):
            raise PromptTemplateError(
                f"cannot unpack {len(values)} value(s) into {', '.join(self.names)}"
            )
        return dict(zip(self.names, values, strict=True))


@dataclass(frozen=True)
class _Include:
    name: str

    def render(self, renderer: _Renderer, scope: Scope) -> Iterator[str]:
        return renderer.include(self.name, scope)


class _Parser:
    """Turns one template's source into the nodes that render it."""

    def __init__(self, template: str, source: str) -> None:
        self._pieces = _scan(template, source)

    def parse(self) -> _Body:
        nodes, _ = self._nodes(())
        return nodes

    def _block(self, opener: _Tag, *ends: str) -> tuple[_Body, _Tag]:
        """The body *opener* starts, and the tag named in *ends* closing it."""
        nodes, closer = self._nodes(ends)
        if closer is None:
            opener.fail(f"block is never closed: expected {' or '.join(ends)}")
        return nodes, closer

    def _nodes(self, ends: tuple[str, ...]) -> tuple[_Body, _Tag | None]:
        """Nodes up to a tag named in *ends*, or to the end of the source."""
        nodes: list[_Node] = []
        for piece in self._pieces:
            if isinstance(piece, str):
                nodes.append(_Text(piece))
                continue
            if piece.kind == "{":
                nodes.append(_Output(piece.expression()))
                piece.finish()
                continue
            piece.keyword = piece.identifier()
            if piece.keyword in ends:
                return tuple(nodes), piece
            nodes.append(self._statement(piece))
        return tuple(nodes), None

    def _statement(self, tag: _Tag) -> _Node:
        statements: dict[str, Callable[[_Tag], _Node]] = {
            "if": self._if,
            "for": self._for,
            "include": self._include,
        }
        if tag.keyword not in statements:
            tag.fail(f"unexpected or unsupported tag {tag.keyword!r}")
        return statements[tag.keyword](tag)

    def _if(self, tag: _Tag) -> _Node:
        branches: list[tuple[Expression, _Body]] = []
        closer = tag
        while closer.keyword in ("if", "elif"):
            condition = closer.expression()
            closer.finish()
            body, closer = self._block(tag, "elif", "else", "endif")
            branches.append((condition, body))
        branches.append((_constant(True), self._otherwise(tag, closer, "endif")))
        return _If(tuple(branches))

    def _for(self, tag: _Tag) -> _Node:
        names = [tag.variable()]
        while tag.accept(","):
            names.append(tag.variable())
        tag.expect("in")
        iterable = tag.expression()
        tag.finish()
        body, closer = self._block(tag, "else", "endfor")
        otherwise = self._otherwise(tag, closer, "endfor")
        return _For(tuple(names), iterable, body, otherwise)

    def _otherwise(self, tag: _Tag, closer: _Tag, end: str) -> _Body:
        """The ``else`` body *closer* opens, if it does, through the *end* tag."""
        closer.finish()
        if closer.keyword == end:
            return ()
        body, closer = self._block(tag, end)
        closer.finish()
        return body

    def _include(self, tag: _Tag) -> _Node:
        name = tag.string()
        tag.finish()
        path = PurePosixPath(name)
        if "\\" in name or path.is_absolute() or ".." in path.parts:
            tag.fail(f"include {name!r} is refused: name a file in the directory")
        return _Include(name)


def _unchanged(value: Any) -> Any:
    return value


@dataclass(frozen=True)
class PromptTemplate:
    """The template file *name* in *directory*, which its includes stay inside.

    *finalize* maps the value of every ``{{ }}`` before it becomes text; the
    template's own text does not pass through it.
    """

    directory: Path
    name: str
    finalize: Finalize = field(default=_unchanged, kw_only=True)

    def render(self, /, **context: Any) -> str:
        """Render the template with *context* as its variables.

        Raises:
            PromptTemplateError: The template or an include is missing,
                malformed or nested too deeply, uses an unsupported or refused
                construct, or reads a field of an undefined value.

        An ordinary Python error an expression raises (a ``ZeroDivisionError``,
        a ``TypeError`` from iterating a number) and the error of a file that
        cannot be read or decoded propagate unchanged.
        """
        renderer = _Renderer(self.directory, self.finalize)
        try:
            return "".join(renderer.template(self.name, context))
        except RecursionError as exc:
            raise PromptTemplateError(f"{self.name!r} is nested too deeply") from exc
