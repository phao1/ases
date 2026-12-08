"""The declarations and lexical bindings retained by the Java indexer."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Declaration:
    first: int
    last: int
    signature: str
    doc: str
    tokens: int
    offset: int
    value: str = ""


@dataclass(frozen=True, slots=True)
class Import:
    name: str
    static: bool
    wildcard: bool


@dataclass(frozen=True, slots=True)
class Parameter:
    name: str
    type: str
    start: int
    end: int
    varargs: bool = False


@dataclass(eq=False, slots=True)
class JavaFile:
    path: str
    package: str
    imports: list[Import]
    module: Declaration
    types: list[JavaType] = field(default_factory=list)

    @property
    def id(self) -> str:
        return "java:" + self.path


@dataclass(eq=False, slots=True)
class JavaType:
    file: JavaFile
    name: str
    flavor: str
    outer: JavaType | None
    declaration: Declaration | None
    parents: tuple[TypeRef, ...]
    type_parameters: frozenset[str] = frozenset()
    components: tuple[Parameter, ...] = ()
    references: set[TypeRef] = field(default_factory=set)
    methods: dict[str, list[Member]] = field(default_factory=dict)
    fields: dict[str, Member] = field(default_factory=dict)
    nested: dict[str, JavaType] = field(default_factory=dict)
    id: str = ""


type TypeRef = str | JavaType


@dataclass(frozen=True, slots=True)
class Use:
    owner: JavaType
    path: tuple[str, ...]
    mode: str
    arity: int = -1
    binding: TypeRef | None = None


@dataclass(slots=True)
class Member:
    name: str
    kind: str
    declaration: Declaration | None
    static: bool = False
    parameters: tuple[Parameter, ...] = ()
    type: TypeRef = ""
    uses: list[Use] = field(default_factory=list)
    id: str = ""


class Scope:
    """Scoped bindings with constant-time lookup and one undo entry per declaration."""

    def __init__(self) -> None:
        self.variables: dict[str, TypeRef] = {}
        self.types: dict[str, TypeRef] = {}
        self.undo: list[tuple[dict[str, TypeRef], str, TypeRef | None]] = []

    def bind(self, mapping: dict[str, TypeRef], name: str, value: TypeRef) -> None:
        self.undo.append((mapping, name, mapping.get(name)))
        mapping[name] = value

    def restore(self, mark: int) -> None:
        while len(self.undo) > mark:
            mapping, name, old = self.undo.pop()
            if old is None:
                del mapping[name]
            else:
                mapping[name] = old

    def type_ref(self, name: str) -> TypeRef:
        if not self.types:
            return name
        head, dot, _ = name.partition(".")
        if name in self.types:
            return self.types[name]
        if dot and head in self.types:
            return ""  # A qualified reference through a local type or a type parameter.
        return name
