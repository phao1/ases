"""Link Java declarations and lexical references against types in the repository."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field

from ases.index.codegraph import CodeGraph, Symbol
from ases.index.java_model import Declaration, JavaFile, JavaType, Member, TypeRef, Use


@dataclass(slots=True)
class _Imports:
    types: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    packages: list[str] = field(default_factory=list)
    nested: list[JavaType] = field(default_factory=list)
    static: dict[str, list[JavaType]] = field(default_factory=lambda: defaultdict(list))
    static_wildcards: list[JavaType] = field(default_factory=list)

    def static_owners(self, name: str) -> list[JavaType]:
        return self.static.get(name, []) + self.static_wildcards


def _qualified(parent: str, name: str) -> str:
    return f"{parent}.{name}" if parent else name


def _parameter_types(member: Member) -> tuple[str, ...]:
    return tuple(p.type for p in member.parameters)


def _accepts(member: Member, arity: int) -> bool:
    count = len(member.parameters)
    return count == arity or (count > 0 and member.parameters[-1].varargs and arity >= count - 1)


class _Linker:
    def __init__(self, graph: CodeGraph, files: list[JavaFile]) -> None:
        self.graph = graph
        self.by_name: dict[str, list[JavaType]] = defaultdict(list)
        self.packages: dict[str, list[JavaType]] = defaultdict(list)
        self.imports: dict[JavaFile, _Imports] = {}
        self.parents: dict[JavaType, tuple[JavaType, ...]] = {}
        self.type_cache: dict[tuple[JavaType, str], JavaType | None] = {}
        self.field_cache: dict[tuple[JavaType, str, bool], tuple[JavaType, Member] | None] = {}
        self.call_cache: dict[tuple[JavaType, str, int, bool], tuple[Member, ...]] = {}
        self.ancestors: dict[JavaType, tuple[JavaType, ...]] = {}
        self.field_names: set[str] = set()
        self.members: list[Member] = []
        for file in files:
            self._declare(file)
        for file in files:
            self.imports[file] = self._imports(file)
        for file in files:
            for owner in file.types:
                self.field_names.update(owner.fields)
                self.parents[owner] = tuple(dict.fromkeys(
                    target for ref in owner.parents if (target := self._type(owner, ref)) is not None))

    def _symbol(self, file: JavaFile, ident: str, kind: str, decl: Declaration) -> None:
        self.graph.symbols[ident] = Symbol(ident, kind, file.path, decl.first, decl.last,
                                          decl.signature, decl.doc, decl.tokens, decl.value)

    def _declare(self, file: JavaFile) -> None:
        graph = self.graph
        self._symbol(file, file.id, "module", file.module)
        graph.files[file.path] = file.module.tokens
        graph.java_packages[file.path] = file.package
        graph.imports[file.id] = set()

        qualified: dict[JavaType, str] = {}
        for owner in file.types:
            if owner.declaration is None:
                continue
            parent = owner.outer
            full = _qualified(qualified[parent] if parent is not None else file.package, owner.name)
            qualified[owner] = full
            siblings = self.by_name[full]
            siblings.append(owner)
            if parent is None:
                self.packages[file.package].append(owner)
            ident = _qualified(parent.id if parent is not None else file.package, owner.name)
            if ident in graph.symbols:
                ident += f"@{len(siblings)}"
            owner.id = ident
            self._symbol(file, ident, "class", owner.declaration)

        for owner in file.types:
            if not owner.id:
                continue
            for name, overloads in owner.methods.items():
                base = _qualified(owner.id, name)
                aliases = []
                spellings: set[str] = set()
                for i, member in enumerate(overloads):
                    decl = member.declaration
                    assert decl is not None
                    bare = i == 0 and base not in graph.symbols
                    ident = base
                    if not bare or len(overloads) > 1:
                        typed = f"{base}({','.join(_parameter_types(member))})"
                        if typed in graph.symbols or typed in spellings:
                            typed += f"@{decl.offset}"
                        aliases.append(typed)
                        spellings.add(typed)
                        if not bare:
                            ident = typed
                    member.id = ident
                    self._symbol(file, ident, "method", decl)
                    self.members.append(member)
                if overloads[0].id == base and len(aliases) > 1:
                    graph.java_overloads[base] = aliases
            for name, member in owner.fields.items():
                decl = member.declaration
                assert decl is not None
                ident = _qualified(owner.id, name)
                if ident in graph.symbols:
                    ident += "@field"
                member.id = ident
                self._symbol(file, ident, member.kind, decl)
                self.members.append(member)

    def _dependency(self, file: JavaFile, other: JavaFile) -> None:
        if file is not other:
            self.graph.imports[file.id].add(other.id)

    def _named(self, file: JavaFile, name: str) -> JavaType | None:
        types = self.by_name.get(name, ())
        if len(types) == 1:
            return types[0]
        return next((owner for owner in types if owner.file is file), None)

    def _imports(self, file: JavaFile) -> _Imports:
        imports = _Imports()
        for entry in file.imports:
            name = entry.name
            if entry.static:
                type_name, _, member = name.rpartition(".") if not entry.wildcard else (name, "", "")
                if owner := self._named(file, type_name):
                    self._dependency(file, owner.file)
                    if entry.wildcard:
                        imports.static_wildcards.append(owner)
                        imports.nested.append(owner)
                    else:
                        imports.static[member].append(owner)
            elif entry.wildcard:
                imports.packages.append(name)
                for owner in self.packages.get(name, ()):
                    self._dependency(file, owner.file)
                if owner := self._named(file, name):
                    self._dependency(file, owner.file)
                    imports.nested.append(owner)
            else:
                imports.types[name.rpartition(".")[2]].add(name)
                if owner := self._named(file, name):
                    self._dependency(file, owner.file)
        return imports

    def _simple_type(self, owner: JavaType, name: str) -> JavaType | None:
        scope: JavaType | None = owner
        while scope is not None:
            if name in scope.type_parameters:
                return None
            if target := scope.nested.get(name):
                return target
            if name == scope.name:
                return scope
            scope = scope.outer
        file = owner.file
        imports = self.imports[file]
        explicit = imports.types.get(name)
        if explicit:
            return self._named(file, next(iter(explicit))) if len(explicit) == 1 else None
        static = {target for source in imports.static.get(name, ()) if (target := source.nested.get(name))}
        if static:
            return next(iter(static)) if len(static) == 1 else None
        if target := self._named(file, _qualified(file.package, name)):
            return target
        candidates = {target for package in ("java.lang", *imports.packages)
                      if (target := self._named(file, _qualified(package, name))) is not None}
        candidates.update(target for source in imports.nested if (target := source.nested.get(name)) is not None)
        return next(iter(candidates)) if len(candidates) == 1 else None

    def _type(self, owner: JavaType, ref: TypeRef) -> JavaType | None:
        if isinstance(ref, JavaType):
            self._dependency(owner.file, ref.file)
            return ref
        if not ref or ref.endswith("[]"):
            return None
        key = owner, ref
        if key not in self.type_cache:
            name, dot, tail = ref.partition(".")
            target = self._named(owner.file, ref) if dot else None
            if target is None:
                target = self._simple_type(owner, name)
                if dot:
                    for part in tail.split("."):
                        if target is None:
                            break
                        target = target.nested.get(part)
            self.type_cache[key] = target
            if target is not None:
                self._dependency(owner.file, target.file)
        return self.type_cache[key]

    def _inherited(self, owner: JavaType) -> tuple[JavaType, ...]:
        if owner not in self.ancestors:
            seen = {owner}
            queue = deque(self.parents.get(owner, ()))
            result = []
            while queue:
                parent = queue.popleft()
                if parent in seen:
                    continue
                seen.add(parent)
                result.append(parent)
                queue.extend(self.parents.get(parent, ()))
            self.ancestors[owner] = tuple(result)
        return self.ancestors[owner]

    def _super(self, owner: JavaType) -> JavaType | None:
        return next((t for t in self.parents.get(owner, ()) if t.flavor in {"class", "enum", "record"}), None)

    def _field(self, owner: JavaType, name: str, static: bool = False) -> tuple[JavaType, Member] | None:
        if name not in self.field_names:
            return None
        key = owner, name, static
        if key not in self.field_cache:
            field_owner = next((t for t in (owner, *self._inherited(owner)) if name in t.fields), None)
            member = field_owner.fields[name] if field_owner is not None else None
            self.field_cache[key] = ((field_owner, member)
                                     if member is not None and (not static or member.static) else None)
        return self.field_cache[key]

    def _unqualified_fields(self, owner: JavaType, name: str) -> list[tuple[JavaType, Member]]:
        if name not in self.field_names:
            return []
        scope: JavaType | None = owner
        while scope is not None:
            if field := self._field(scope, name):
                return [field]
            scope = scope.outer
        explicit = self.imports[owner.file].static.get(name, ())
        targets = explicit or self.imports[owner.file].static_wildcards
        return [field for source in targets if (field := self._field(source, name, True))]

    def _receiver(self, use: Use, path: tuple[str, ...]) -> tuple[JavaType | None, bool]:
        head, *rest = path
        if use.binding is not None:
            target, static = self._type(use.owner, use.binding), False
        elif head in {"this", "super"}:
            target, static = (use.owner if head == "this" else self._super(use.owner)), False
        elif "this" in rest or "super" in rest:
            i = next(i for i, name in enumerate(path) if name in {"this", "super"})
            target = self._type(use.owner, ".".join(path[:i]))
            if target is not None and path[i] == "super" and target.flavor != "interface":
                target = self._super(target)
            rest, static = path[i + 1:], False
        elif fields := self._unqualified_fields(use.owner, head):
            declaring, member = fields[0]
            target = self._type(declaring, member.type) if len(fields) == 1 else None
            static = False
        elif target := self._type(use.owner, head):
            static = True
        else:
            return self._type(use.owner, ".".join(path)), True
        for part in rest:
            if target is None:
                break
            if field := self._field(target, part, static):
                declaring, member = field
                target, static = self._type(declaring, member.type), False
            else:
                target = target.nested.get(part) if static else None
        return target, static

    def _own_methods(self, owner: JavaType, name: str, arity: int, static: bool) -> tuple[Member, ...]:
        return tuple(m for m in owner.methods.get(name, ()) if (not static or m.static) and _accepts(m, arity))

    def _method_signature(self, owner: JavaType, member: Member) -> tuple[str, ...]:
        signature = []
        for parameter in member.parameters:
            name, marker, dimensions = parameter.type.partition("[")
            if target := self._type(owner, name):
                name = target.id or name
            signature.append(name + marker + dimensions)
        return tuple(signature)

    def _methods(self, owner: JavaType, name: str, arity: int, static: bool) -> tuple[Member, ...]:
        key = owner, name, arity, static
        if key not in self.call_cache:
            inherited = self._inherited(owner)
            if not inherited:
                matches = self._own_methods(owner, name, arity, static)
                self.call_cache[key] = matches
                return matches
            methods, seen = [], set()
            for t in (owner, *inherited):
                declared = set()
                for m in t.methods.get(name, ()):
                    if t is not owner and t.flavor in {"interface", "@interface"} and m.static:
                        continue
                    signature = self._method_signature(t, m)
                    declared.add(signature)
                    if signature not in seen and (not static or m.static) and _accepts(m, arity):
                        methods.append(m)
                seen.update(declared)
            self.call_cache[key] = tuple(methods)
        return self.call_cache[key]

    def _constructors(self, target: JavaType | None, arity: int) -> tuple[str, ...] | None:
        if target is None:
            return None
        matches = self._own_methods(target, "<init>", arity, False)
        if matches:
            return tuple(m.id for m in matches if m.id)
        if arity == len(target.components) and (target.flavor == "record" or "<init>" not in target.methods):
            # The implicit constructor has no separate source range.
            return (target.id,) if target.id else ()
        return None

    def _call(self, use: Use) -> tuple[str, ...] | None:
        owner, path, arity = use.owner, use.path, use.arity
        name = path[-1]
        if use.mode == "new":
            return self._constructors(self._type(owner, use.binding or ""), arity)
        if len(path) == 1 and name in {"this", "super"}:
            return self._constructors(owner if name == "this" else self._super(owner), arity)
        if len(path) > 1:
            target, static = self._receiver(use, path[:-1])
            methods = self._methods(target, name, arity, static) if target is not None else ()
        else:
            lexical = []
            scope: JavaType | None = owner
            while scope is not None:
                lexical.append(scope)
                if methods := self._own_methods(scope, name, arity, False):
                    return tuple(m.id for m in methods if m.id)
                scope = scope.outer
            for scope in lexical:
                if methods := self._methods(scope, name, arity, False):
                    return tuple(m.id for m in methods if m.id)
            imports = self.imports[owner.file]
            methods = tuple(m for t in imports.static.get(name, ()) for m in self._methods(t, name, arity, True))
            if not methods:
                methods = tuple(m for t in imports.static_wildcards for m in self._methods(t, name, arity, True))
        return tuple(m.id for m in methods if m.id) if methods else None

    def _consts(self, use: Use) -> tuple[str, ...]:
        name = use.path[-1]
        if name == "class" and len(use.path) > 1 and use.binding is None:
            self._type(use.owner, ".".join(use.path[:-1]))
        if name not in self.field_names:
            return ()
        if len(use.path) == 1:
            fields = self._unqualified_fields(use.owner, name) if use.binding is None else []
        else:
            receiver, static = self._receiver(use, use.path[:-1])
            field = self._field(receiver, name, static) if receiver is not None else None
            if use.mode == "case" and (receiver is None or receiver.flavor != "enum"):
                fields = self._unqualified_fields(use.owner, name)
            else:
                fields = [field] if field is not None else []
        return tuple(member.id for _, member in fields if member.kind == "const" and member.id)

    def link(self, files: list[JavaFile]) -> None:
        for file in files:
            for owner in file.types:
                for ref in owner.references:
                    self._type(owner, ref)
        graph = self.graph
        for member in self.members:
            calls, unresolved, consts = set(), set(), set()
            for use in member.uses:
                if use.arity == -1:
                    consts.update(self._consts(use))
                elif (targets := self._call(use)) is not None:
                    calls.update(targets)
                else:
                    label = ".".join(use.path)
                    unresolved.add(f"new {label}" if use.mode == "new" else label)
            if member.kind == "method" or calls or unresolved or consts:
                graph.calls[member.id] = calls
                graph.unresolved_calls[member.id] = unresolved
                graph.const_reads[member.id] = consts


def link(graph: CodeGraph, files: list[JavaFile]) -> None:
    files.sort(key=lambda file: file.path)
    _Linker(graph, files).link(files)
