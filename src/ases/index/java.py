"""Index Java declarations without compiling or executing the source.

Java file IDs are 'java:' followed by the repository-relative path. Types use
their qualified names and methods use Type.name (Type.<init> for constructors).
The first declaration of a method keeps that ID. Later declarations append
their erased parameter spellings, retaining qualification and array dimensions.
The first overload also has a parameterized lookup alias. Duplicate spellings
use a source offset to keep every declaration addressable.

Ranges start at the declaration or its first annotation. The preceding Javadoc
is represented by its first sentence in the symbol's doc field.
"""

from __future__ import annotations

from dataclasses import replace

from ases.index.java_model import Declaration, Import, JavaFile, JavaType, Member, Parameter, Scope, TypeRef
from ases.index.java_syntax import TYPE_KEYWORDS, Header, Syntax, declarators
from ases.index.java_usage import scan_body


class Parser:
    def __init__(self, path: str, text: str) -> None:
        self.syntax = Syntax(text)
        self.words, self.pairs = self.syntax.words, self.syntax.pairs
        module = Declaration(1, max(1, len(self.syntax.line_offsets) - 1), path, "",
                             self.syntax.cost(1, len(self.syntax.line_offsets) - 1), 0)
        self.file = JavaFile(path, "", [], module)

    def declaration(self, start: int, header_end: int, end: int, *,
                    signature: str | None = None, value: str = "") -> Declaration:
        s = self.syntax
        first, last = s.lines[start], s.lines[end - 1]
        return Declaration(first, last, signature if signature is not None else " ".join(s.raw(start, header_end).split()),
                           s.docs.get(start, ""), s.cost(first, last),
                           s.starts[start], value)

    def parse(self) -> JavaFile:
        s, words = self.syntax, self.words
        i = 0
        while i < s.end:
            head = s.prefix(i)
            if words[head.end] == "package":
                start = head.end + 1
                end = self._qualified_end(start)
                if words[end] != ";":
                    break
                self.file.package = "".join(words[start:end])
                if i in s.docs:
                    self.file.module = replace(self.file.module, doc=s.docs[i])
                i = end + 1
            elif words[i] == "import":
                static = words[i + 1] == "static"
                start = i + 1 + static
                end = self._qualified_end(start)
                wildcard = words[end] == "." and words[end + 1] == "*"
                if words[end + 2 * wildcard] != ";":
                    break
                self.file.imports.append(Import("".join(words[start:end]), static, wildcard))
                i = end + 1 + 2 * wildcard
            else:
                break
        if not s.balanced:
            return self.file
        scope = Scope()
        while i < s.end:
            i = (self.type_declaration(i, s.prefix(i), s.end, None, None, scope)
                 or self._recover(i, s.end))
        return self.file

    def _qualified_end(self, start: int) -> int:
        i = start
        if self.syntax.names[i]:
            i += 1
            while self.words[i] == "." and self.syntax.names[i + 1]:
                i += 2
        return i

    def _recover(self, start: int, end: int) -> int:
        stop = self.syntax.delimiter(start, end, {";", "{"}, types=True)
        return self.pairs[stop] + 1 if stop < end and self.words[stop] == "{" else stop + 1

    def parameters(self, start: int, end: int) -> tuple[tuple[Parameter, ...], list[str]]:
        s, w = self.syntax, self.words
        result, refs = [], []
        i = start
        while i < end:
            head = s.prefix(i)
            typ = s.type_at(head.end)
            if typ is not None and typ.end < end and w[typ.end] != ",":
                name = typ.end
                refs.extend((*head.annotations, *typ.references))
                while w[name] == "@":
                    name, annotation = s.annotation(name)
                    refs.append(annotation)
                varargs = w[name] == "..."
                name += varargs
                if s.names[name]:
                    stop, dims = s.dimensions(name + 1)
                    if stop == end or w[stop] == ",":
                        result.append(Parameter(w[name], typ.name + ("[]" if varargs else "") + dims,
                                                i, stop, varargs))
                        i = stop + 1
                        continue
            i = s.delimiter(i, end, {","}, types=True) + 1
        return tuple(result), refs

    def type_declaration(self, start: int, head: Header, end: int, outer: JavaType | None,
                         origin: Member | None, scope: Scope, *, local: bool = False) -> int:
        s, w = self.syntax, self.words
        i = head.end
        flavor = "@interface" if w[i] == "@" and w[i + 1] == "interface" else w[i]
        i += 2 if flavor == "@interface" else 1
        if flavor not in TYPE_KEYWORDS or not s.names[i]:
            return 0
        name = w[i]
        i, generics, bounds = s.type_parameters(i + 1)
        refs = list(bounds)
        components = ()
        if flavor == "record":
            if w[i] != "(":
                return 0
            close = self.pairs[i]
            components, record_refs = self.parameters(i + 1, close)
            refs.extend(record_refs)
            i = close + 1
        parents = []
        while w[i] in {"extends", "implements", "permits"}:
            relation = w[i]
            i += 1
            while typ := s.type_at(i):
                if relation != "permits":
                    parents.append(scope.type_ref(typ.name) if typ.name not in generics else "")
                refs.extend(typ.references)
                i = typ.end
                if w[i] != ",":
                    break
                i += 1
        if i >= end or w[i] != "{":
            return 0
        close = self.pairs[i]
        decl = self.declaration(start, i, close + 1) if origin is None else None
        owner = JavaType(self.file, name, flavor, outer, decl, tuple(parents), generics, components)
        self.file.types.append(owner)
        if local:
            scope.bind(scope.types, name, owner)
        elif outer is not None:
            outer.nested.setdefault(name, owner)
        for ref in (*head.annotations, *refs):
            if ref not in generics:
                owner.references.add(scope.type_ref(ref))
        for component in components:
            declaration = self.declaration(component.start, component.end, component.end) if decl else None
            owner.fields[component.name] = Member(component.name, "field", declaration,
                                                   type=scope.type_ref(component.type))
        self._members(owner, i + 1, close, origin, scope)
        return close + 1

    def anonymous(self, start: int, outer: JavaType, parent: TypeRef, origin: Member, scope: Scope) -> int:
        close = self.pairs[start]
        owner = JavaType(self.file, "", "anonymous", outer, None, (parent,))
        self.file.types.append(owner)
        self._members(owner, start + 1, close, origin, scope)
        return close + 1

    def _enum_constants(self, owner: JavaType, i: int, end: int, origin: Member | None, scope: Scope) -> int:
        w = self.words
        while i < end and w[i] != ";":
            start = i
            head = self.syntax.prefix(i)
            i = head.end
            name = w[i]
            if not self.syntax.names[i]:
                return start
            i += 1
            args = i if w[i] == "(" else None
            if args is not None:
                i = self.pairs[i] + 1
            body = i if w[i] == "{" else None
            stop = i if body is None else self.pairs[body] + 1
            if stop < end and w[stop] not in {",", ";"}:
                return start
            signature_end = i
            value = self.syntax.raw(head.end, signature_end, 200)
            decl = self.declaration(start, signature_end, stop, value=value) if origin is None else None
            member = Member(name, "const", decl, True, type=owner)
            owner.fields.setdefault(name, member)
            target = origin or member
            owner.references.update(scope.type_ref(ref) for ref in head.annotations)
            if args is not None:
                self.scan(args + 1, self.pairs[args], owner, target, scope)
            if body is not None:
                self.anonymous(body, owner, owner, target, scope)
            if w[stop] != ",":
                return stop
            i = stop + 1
        return i

    def _members(self, owner: JavaType, start: int, end: int, origin: Member | None, scope: Scope) -> None:
        i = self._enum_constants(owner, start, end, origin, scope) if owner.flavor == "enum" else start
        while i < end:
            if self.words[i] == ";":
                i += 1
                continue
            head = self.syntax.prefix(i)
            i = (self.type_declaration(i, head, end, owner, origin, scope)
                 or self._member(owner, i, head, end, origin, scope)
                 or self._recover(i, end))

    def _member(self, owner: JavaType, start: int, head: Header, limit: int,
                origin: Member | None, scope: Scope) -> int:
        s, w = self.syntax, self.words
        i, generics, bounds = s.type_parameters(head.end)
        refs = [*head.annotations, *bounds]
        static = "static" in head.modifiers
        if w[i] == "{":
            end = self.pairs[i]
            decl = self.declaration(start, i, end + 1, signature="static {}" if static else "{}") if origin is None else None
            member = Member("<clinit>" if static else "<initializer>", "method", decl, static)
            owner.methods.setdefault(member.name, []).append(member)
            self.scan(i + 1, end, owner, origin or member, scope)
            return end + 1

        constructor = w[i] == owner.name and (w[i + 1] == "(" or (owner.flavor == "record" and w[i + 1] == "{"))
        typ = None if constructor else s.type_at(i)
        if not constructor and (typ is None or not s.names[typ.end]):
            return 0
        if typ is not None:
            i = typ.end
            refs.extend(typ.references)
        name = "<init>" if constructor else w[i]
        compact = constructor and w[i + 1] == "{"
        if compact or w[i + 1] == "(":
            params = owner.components if compact else ()
            body = i + 1
            default = None
            if not compact:
                close = self.pairs[body]
                params, param_refs = self.parameters(body + 1, close)
                refs.extend(param_refs)
                body, _ = s.dimensions(close + 1)
                if w[body] == "throws":
                    body += 1
                    while thrown := s.type_at(body):
                        refs.extend(thrown.references)
                        body = thrown.end
                        if w[body] != ",":
                            break
                        body += 1
            if w[body] == "default" and owner.flavor == "@interface":
                default = body + 1
                body = s.delimiter(default, limit, {";"})
            if body >= limit or w[body] not in {"{", ";"}:
                return 0
            end = self.pairs[body] + 1 if w[body] == "{" else body + 1
            decl = self.declaration(start, body, end) if origin is None else None
            member = Member(name, "method", decl, static, params)
            owner.methods.setdefault(name, []).append(member)
            owner.references.update(scope.type_ref(ref) for ref in refs if ref not in generics)
            if w[body] == "{":
                mark = len(scope.undo)
                for generic in generics:
                    scope.bind(scope.types, generic, "")
                for param in params:
                    scope.bind(scope.variables, param.name, scope.type_ref(param.type))
                self.scan(body + 1, end - 1, owner, origin or member, scope)
                scope.restore(mark)
            elif default is not None:
                self.scan(default, body, owner, origin or member, scope)
            return end
        if typ is None:
            return 0

        fields = declarators(s, i, limit, {";"})
        if not fields or w[fields[-1].stop] != ";":
            return 0
        owner.references.update(scope.type_ref(ref) for ref in refs)
        implicit_const = owner.flavor in {"interface", "@interface"}
        kind = "const" if implicit_const or (static and "final" in head.modifiers) else "field"
        prefix = " ".join(s.raw(start, i).split())
        for var in fields:
            value = s.raw(var.init, var.stop, 200) if kind == "const" else ""
            signature = f"{prefix} {var.name}{var.dims}"
            decl = self.declaration(start, var.end, var.stop + 1, signature=signature,
                                    value=value) if origin is None else None
            member = Member(var.name, kind, decl, static or implicit_const, type=scope.type_ref(typ.name + var.dims))
            owner.fields.setdefault(var.name, member)
            self.scan(var.init, var.stop, owner, origin or member, scope)
        return fields[-1].stop + 1

    def scan(self, start: int, end: int, owner: JavaType, member: Member, scope: Scope) -> None:
        if start < end:
            mark = len(scope.undo)
            scan_body(self, start, end, owner, member, scope)
            scope.restore(mark)


def parse(path: str, source: str) -> JavaFile:
    parser = Parser(path, source)
    try:
        return parser.parse()
    except RecursionError:
        # Pathologically deep or malformed declarations still have a file symbol.
        parser.file.types.clear()
        return parser.file
