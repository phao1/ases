"""Scan executable Java code for lexical bindings, calls and possible constant reads."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ases.index.java_model import JavaType, Member, Scope, TypeRef, Use
from ases.index.java_syntax import PRIMITIVES, TYPE_KEYWORDS, Syntax, TypeName, declarators

if TYPE_CHECKING:
    from ases.index.java import Parser

_RECEIVERS = {"this", "super"}
_CONTROL_BINDINGS = {"for", "catch", "try"}
_GROUPS = {"(", "[", "{"}


def _path(syntax: Syntax, i: int) -> tuple[tuple[str, ...], int]:
    words = syntax.words
    if words[i + 1] != ".":
        return (words[i],), i + 1
    names = [words[i]]
    i += 1
    while words[i] == ".":
        j = i + 1
        if words[j] == "<" and syntax.pairs[j] > j:
            j = syntax.pairs[j] + 1
        if syntax.names[j] or words[j] in _RECEIVERS or words[j] == "class":
            names.append(words[j])
            i = j + 1
        else:
            break
    return tuple(names), i


def _new_type(s: Syntax, start: int) -> TypeName | None:
    if s.words[start] == "<" and s.pairs[start] > start:
        start = s.pairs[start] + 1
    return s.type_at(start)


def _inferred_type(s: Syntax, start: int, end: int) -> str:
    if s.words[start] == "new" and (typ := _new_type(s, start + 1)) is not None:
        if s.words[typ.end] == "(":
            stop = s.pairs[typ.end] + 1
            if s.words[stop] == "{":
                stop = s.pairs[stop] + 1
            if stop == end:
                return typ.name
    return ""


@dataclass(slots=True)
class _Group:
    close: int
    mark: int | None
    selection: tuple[str, ...] = ()
    selection_binding: TypeRef | None = None
    lambda_mark: int | None = None
    statement_mark: int | None = None


def scan_body(parser: Parser, start: int, end: int, owner: JavaType, member: Member, scope: Scope) -> None:
    s, w, pairs = parser.syntax, parser.words, parser.pairs
    names = s.names
    groups = [_Group(end, len(scope.undo))]
    anonymous: dict[int, TypeRef] = {}
    switches: dict[int, tuple[tuple[str, ...], TypeRef | None]] = {}
    restores: dict[int, int] = {}
    variables: dict[int, tuple[str, TypeRef, int]] = {}

    def binding(path: tuple[str, ...]) -> TypeRef | None:
        return scope.variables.get(path[0], scope.types.get(path[0]))

    def lambda_scope(body: int) -> None:
        mark = len(scope.undo)
        if w[body] == "{":
            restores[pairs[body] + 1] = mark
        elif groups[-1].lambda_mark is None:
            groups[-1].lambda_mark = mark

    i = start
    while i < end:
        if i in restores:
            scope.restore(restores.pop(i))
        word = w[i]
        group = groups[-1]
        if i == group.close:
            groups.pop()
            mark = group.mark if group.mark is not None else group.lambda_mark
            if mark is not None:
                scope.restore(mark)
            i += 1
            continue
        if word in {",", ";"} and group.lambda_mark is not None:
            scope.restore(group.lambda_mark)
            group.lambda_mark = None
        if word == ";" and group.statement_mark is not None:
            scope.restore(group.statement_mark)
            group.statement_mark = None

        if i in anonymous:
            i = parser.anonymous(i, owner, anonymous.pop(i), member, scope)
            continue
        if i in variables:
            name, typ, value = variables.pop(i)
            scope.bind(scope.variables, name, typ)
            i = value
            continue

        if word in _CONTROL_BINDINGS and w[i + 1] == "(":
            body = pairs[i + 1] + 1
            mark = len(scope.undo)
            if w[body] == "{":
                restores[pairs[body] + 1] = min(mark, restores.get(pairs[body] + 1, mark))
            elif group.statement_mark is None:
                group.statement_mark = mark
        previous = w[i - 1]
        statement = i == start or previous in {"{", "}", ";", ":"}
        control = previous == "(" and w[i - 2] in _CONTROL_BINDINGS
        if (statement or control) and (names[i] or word in TYPE_KEYWORDS or word in PRIMITIVES
                                       or word in {"@", "abstract", "final", "static", "strictfp", "sealed"}):
            head = s.prefix(i)
            local = parser.type_declaration(i, head, end, owner, member, scope, local=True)
            if local:
                i = local
                continue
            typ = s.type_at(head.end)
            if typ is not None and names[typ.end]:
                stops = {";", ")", ":"} if control else {";"}
                declared = declarators(s, typ.end, min(end, group.close), stops)
                if declared:
                    owner.references.update(scope.type_ref(ref) for ref in (*head.annotations, *typ.references))
                    at = typ.end
                    for var in declared:
                        name = _inferred_type(s, var.init, var.stop) if typ.name == "var" else typ.name + var.dims
                        variables[at] = var.name, scope.type_ref(name), var.init
                        at = var.stop + 1
                    i = typ.end
                    continue

        if word == "(" and w[pairs[i] + 1] == "->":
            body = pairs[i] + 2
            lambda_scope(body)
            params, refs = parser.parameters(i + 1, pairs[i])
            owner.references.update(scope.type_ref(ref) for ref in refs)
            for param in params:
                scope.bind(scope.variables, param.name, scope.type_ref(param.type))
            for a, b in s.parts(i + 1, pairs[i], types=True):
                if b == a + 1 and names[a]:
                    scope.bind(scope.variables, w[a], "")
            i = body
            continue
        if word in _GROUPS:
            selection, selected_type = switches.pop(i, (group.selection, group.selection_binding))
            mark = None if word == "(" and previous in _CONTROL_BINDINGS else len(scope.undo)
            groups.append(_Group(pairs[i], mark, selection, selected_type))
        elif word == "switch" and w[i + 1] == "(":
            first, close = i + 2, pairs[i + 1]
            if first < close and (names[first] or w[first] in _RECEIVERS) and w[close + 1] == "{":
                path, stop = _path(s, first)
                if stop == close:
                    switches[close + 1] = path, binding(path)
        elif word in {"case", "default"}:
            j = i + 1
            # Common enum/constant labels; complex pattern labels are scanned normally.
            while names[j] and w[j + 1] in {",", ":", "->"}:
                if group.selection:
                    member.uses.append(Use(owner, (*group.selection, w[j]), "case", binding=group.selection_binding))
                else:
                    member.uses.append(Use(owner, (w[j],), "value", binding=scope.variables.get(w[j])))
                j += 1
                if w[j] != ",":
                    break
                j += 1
            if w[j] in {":", "->"}:
                i = j + 1
                continue
        elif word == "new" and (typ := _new_type(s, i + 1)) is not None:
            owner.references.update(scope.type_ref(ref) for ref in typ.references)
            i = typ.end
            if w[i] == "(":
                ref = scope.type_ref(typ.name)
                member.uses.append(Use(owner, (typ.name,), "new", s.arity(i), ref))
                after = pairs[i] + 1
                if w[after] == "{":
                    anonymous[after] = ref
            continue
        elif word == "@" and w[i + 1] != "interface":
            i, name = s.annotation(i)
            owner.references.add(scope.type_ref(name))
            continue
        elif (names[i] or word in _RECEIVERS) and previous != "::":
            if w[i + 1] == "->":
                lambda_scope(i + 2)
                scope.bind(scope.variables, word, "")
                i += 2
                continue
            path, stop = _path(s, i)
            bound = binding(path)
            if previous == ".":
                path = ("?", *path)
                bound = ""
            if w[stop] == "(":
                member.uses.append(Use(owner, path, "call", s.arity(stop), bound))
                receiver = path[:-1]
                if len(receiver) > 1 or (receiver and bound is None and receiver[0] not in _RECEIVERS):
                    member.uses.append(Use(owner, receiver, "value", binding=bound))
                close = pairs[stop]
                if close == stop + 1 or (close == stop + 2 and
                                         (not names[stop + 1] or w[stop + 1] in scope.variables)):
                    # There are no repository references inside these arguments.
                    stop = close + 1
            elif (len(path) > 1 or bound is None) and path != ("this",) and path != ("super",):
                member.uses.append(Use(owner, path, "value", binding=bound))
            i = stop
            continue
        i += 1
