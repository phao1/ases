"""Deterministic Python and Java source index. Indexed code is never executed."""
from __future__ import annotations

import ast
import json
import os
import tokenize
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import asdict, dataclass, field, replace
from io import StringIO
from pathlib import Path

from ases.index import java
from ases.index.java_model import JavaFile
from ases.java_source import JavaPaths, read_java
from ases.tokens import estimate

CODE_SUFFIXES = {".py", ".java"}


@dataclass(frozen=True)
class Symbol:
    id: str
    kind: str
    file: str
    lineno: int
    end_lineno: int
    signature: str
    doc: str
    tokens: int
    value: str = ""


@dataclass
class CodeGraph:
    root: Path
    symbols: dict[str, Symbol] = field(default_factory=dict)
    imports: dict[str, set[str]] = field(default_factory=dict)
    calls: dict[str, set[str]] = field(default_factory=dict)
    unresolved_calls: dict[str, set[str]] = field(default_factory=dict)
    const_reads: dict[str, set[str]] = field(default_factory=dict)
    files: dict[str, int] = field(default_factory=dict)
    java_packages: dict[str, str] = field(default_factory=dict)
    java_overloads: dict[str, list[str]] = field(default_factory=dict)

    def _canonical_id(self, sym_id: str) -> str:
        if self.java_overloads and sym_id not in self.symbols:
            base = sym_id.partition("(")[0]
            aliases = self.java_overloads.get(base)
            if aliases and sym_id == aliases[0]:
                return base
        return sym_id

    def definition(self, sym_id: str) -> Symbol | None:
        return self.symbols.get(self._canonical_id(sym_id))

    def source(self, sym_id: str) -> str:
        sym = self.definition(sym_id)
        if sym is None:
            raise KeyError(sym_id)
        if sym.file.endswith(".java"):
            lines = StringIO(read_java(self.root / sym.file)).readlines()
            return "".join(lines[sym.lineno - 1:sym.end_lineno])
        with tokenize.open(self.root / sym.file) as src:
            return "".join(src.readlines()[sym.lineno - 1:sym.end_lineno])

    def callers(self, sym_id: str) -> list[str]:
        sym_id = self._canonical_id(sym_id)
        return sorted(caller for caller, targets in self.calls.items() if sym_id in targets)

    def callees(self, sym_id: str) -> list[str]:
        return sorted(self.calls.get(self._canonical_id(sym_id), ()))

    def consts_used(self, sym_id: str) -> list[Symbol]:
        return [self.symbols[name] for name in sorted(self.const_reads.get(self._canonical_id(sym_id), ()))]

    def impact(self, sym_id: str) -> list[str]:
        sym_id = self._canonical_id(sym_id)
        reverse: dict[str, set[str]] = defaultdict(set)
        for caller, targets in self.calls.items():
            for target in targets:
                reverse[target].add(caller)
        seen = {sym_id}
        stack = [sym_id]
        while stack:
            parents = reverse[stack.pop()] - seen
            seen.update(parents)
            stack.extend(parents)
        return sorted(seen - {sym_id})

    def resolve(self, name: str) -> list[str]:
        query = name.strip()
        if not query:
            return []
        overloads = self.overloads(query)
        if overloads:
            return [ident for ident, _ in overloads]
        if query not in self.symbols and (symbol := self.definition(query)) is not None:
            return [symbol.id]
        matches = [key for key in self.symbols if query.casefold() in key.casefold()]
        return sorted(matches, key=lambda key: (key != query, not key.endswith("." + query), key))

    def overloads(self, name: str) -> list[tuple[str, str]]:
        """Return (symbol ID, accepted lookup spelling) pairs for a bare Java method name."""
        if name in self.java_overloads:
            bases = [name]
        elif name in self.symbols or "(" in name or not name:
            return []
        else:
            bases = sorted(base for base in self.java_overloads if base.endswith("." + name))
        return [(base if i == 0 else alias, alias) for base in bases
                for i, alias in enumerate(self.java_overloads[base])]

    def module_symbols(self, module_id: str) -> list[Symbol]:
        module = self.symbols.get(module_id)
        if not module or module.kind != "module":
            return []
        return sorted((s for s in self.symbols.values() if s.file == module.file and s != module),
                      key=lambda s: s.id)

    def pagerank(self, iterations: int = 30) -> dict[str, float]:
        ids = sorted(self.symbols)
        if not ids:
            return {}
        targets = {key: sorted(self.calls.get(key, set()) | self.imports.get(key, set()))
                   for key in ids}
        n = len(ids)
        ranks = dict.fromkeys(ids, 1.0 / n)
        damping = 0.85
        for _ in range(iterations):
            dangling = sum(ranks[key] for key in ids if not targets[key])
            base = (1 - damping + damping * dangling) / n
            updated = dict.fromkeys(ids, base)
            for key in ids:
                if targets[key]:
                    weight = damping * ranks[key] / len(targets[key])
                    for child in targets[key]:
                        updated[child] += weight
            ranks = updated
        return ranks

    def file_edges(self) -> Iterator[tuple[str, str, int]]:
        for edges in (self.imports, self.calls, self.const_reads):
            for source, targets in edges.items():
                for target in targets:
                    if source in self.symbols and target in self.symbols:
                        yield self.symbols[source].file, self.symbols[target].file, 1

    def to_json(self) -> str:
        data = {key: {name: sorted(targets) for name, targets in getattr(self, key).items()}
                for key in ("imports", "calls", "unresolved_calls", "const_reads")}
        if self.java_packages:
            data.update(java_packages=self.java_packages, java_overloads=self.java_overloads)
        return json.dumps({**data, "root": str(self.root), "files": self.files,
                           "symbols": {key: asdict(s) for key, s in self.symbols.items()}},
                          sort_keys=True, ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str) -> CodeGraph:
        data = json.loads(text)
        for key in ("imports", "calls", "unresolved_calls", "const_reads"):
            data[key] = {name: set(targets) for name, targets in data[key].items()}
        data["symbols"] = {key: Symbol(**sym) for key, sym in data["symbols"].items()}
        data["root"] = Path(data["root"])
        return cls(**data)

    def save(self, path: Path) -> None:
        path.write_text(self.to_json(), encoding="utf-8", newline="\n")

    @classmethod
    def load(cls, path: Path) -> CodeGraph:
        return cls.from_json(path.read_text(encoding="utf-8"))


Function = ast.FunctionDef | ast.AsyncFunctionDef
_FUNCTION_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)


def scope_nodes(body: list[ast.stmt]) -> Iterator[ast.AST]:
    """Traverse this lexical scope, leaving nested scopes to their own analysis."""
    stack: list[ast.AST] = list(reversed(body))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (*_FUNCTION_TYPES, ast.ClassDef, ast.Lambda)):
            stack.extend(reversed(list(ast.iter_child_nodes(node))))


def _doc(node: ast.Module | ast.ClassDef | Function) -> str:
    doc = (ast.get_docstring(node) or "").splitlines()
    return doc[0] if doc else ""


def _signature(node: Function | ast.ClassDef) -> str:
    params = getattr(node, "type_params", [])
    type_params = "[" + ", ".join(map(ast.unparse, params)) + "]" if params else ""
    if isinstance(node, ast.ClassDef):
        bases = ", ".join(ast.unparse(base) for base in [*node.bases, *node.keywords])
        return f"class {node.name}{type_params}" + (f"({bases})" if bases else "")
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    return f"{prefix} {node.name}{type_params}({ast.unparse(node.args)}){ret}"


def _definitions(body: list[ast.stmt], parent: str, *, in_class: bool = False,
                 module_scope: bool = False) -> Iterator[tuple[str, str, Function | ast.ClassDef | ast.Assign | ast.AnnAssign]]:
    top_level = set(body) if module_scope else set()
    for node in scope_nodes(body):
        if isinstance(node, (*_FUNCTION_TYPES, ast.ClassDef)):
            key = f"{parent}.{node.name}"
            kind = "class" if isinstance(node, ast.ClassDef) else "method" if in_class else "function"
            yield key, kind, node
            yield from _definitions(node.body, key, in_class=kind == "class")
        elif node in top_level and isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    yield f"{parent}.{target.id}", "const", node


def _index_symbols(graph: CodeGraph, module: str, file: str, source: str,
                   tree: ast.Module) -> dict[str, Function]:
    lines = source.splitlines(keepends=True)
    total = estimate(source)
    graph.files[file] = total
    graph.symbols[module] = Symbol(module, "module", file, 1, max(1, len(lines)), module,
                                   _doc(tree), total)
    functions: dict[str, Function] = {}

    for key, kind, node in _definitions(tree.body, module, module_scope=True):
        first, last = node.lineno, node.end_lineno or node.lineno
        count = estimate("".join(lines[first - 1:last]))
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = ast.unparse(node.value)[:200] if node.value is not None else ""
            graph.symbols[key] = Symbol(key, kind, file, first, last, key.rpartition(".")[2], "", count, value)
        else:
            graph.symbols[key] = Symbol(key, kind, file, first, last, _signature(node), _doc(node), count)
            if not isinstance(node, ast.ClassDef):
                functions[key] = node
    return functions


def _imports(node: ast.Import | ast.ImportFrom, package: str,
             modules: set[str]) -> Iterator[tuple[str, str, str]]:
    """Yield (local name, fully qualified name, module dependency)."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            head = alias.name.split(".", 1)[0]
            yield alias.asname or head, alias.name if alias.asname else head, alias.name
        return

    base = node.module or ""
    if node.level:
        parts = package.split(".")
        if node.level > len(parts):
            return
        base = ".".join(filter(None, [*parts[:len(parts) - node.level + 1], base]))
    for alias in node.names:
        full = f"{base}.{alias.name}"
        yield alias.asname or alias.name, full, full if full in modules else base


def _attribute(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


def _function_edges(graph: CodeGraph, module: str, package: str, modules: set[str],
                    aliases: dict[str, str], key: str, func: Function) -> None:
    nodes = list(scope_nodes(func.body))
    args = func.args
    local = {arg.arg for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]}
    local.update(arg.arg for arg in (args.vararg, args.kwarg) if arg)
    local.update(node.id for node in nodes if isinstance(node, ast.Name)
                 and isinstance(node.ctx, (ast.Store, ast.Del)))
    local.update(node.name for node in nodes if isinstance(node, (*_FUNCTION_TYPES, ast.ClassDef)))
    local.difference_update(name for node in nodes if isinstance(node, ast.Global)
                            for name in node.names)
    bindings = {name: target for name, target in aliases.items() if name not in local}
    if graph.symbols[key].kind == "method":
        for receiver in [*args.posonlyargs, *args.args][:1]:
            if receiver.arg in ("self", "cls"):
                bindings[receiver.arg] = key.rpartition(".")[0]
    for node in nodes:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for name, target, dep in _imports(node, package, modules):
                bindings[name] = target
                if dep in modules:
                    graph.imports[module].add(dep)

    def resolve(expr: str) -> Symbol | None:
        name, sep, tail = expr.partition(".")
        if name in bindings:
            base = bindings[name]
        elif name in local:
            return None
        else:
            base = f"{module}.{name}"
        return graph.symbols.get(base + sep + tail)

    calls, unresolved, consts = set(), set(), set()
    for node in nodes:
        if isinstance(node, ast.Call):
            expr = _attribute(node.func)
            target = resolve(expr)
            if target and target.kind in ("class", "function", "method"):
                calls.add(target.id)
            else:
                unresolved.add(expr or ast.unparse(node.func))
        elif isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
            target = resolve(_attribute(node))
            if target and target.kind == "const":
                consts.add(target.id)
    graph.calls[key] = calls
    graph.unresolved_calls[key] = unresolved
    graph.const_reads[key] = consts


def source_paths(root: Path, include_tests: bool = False) -> Iterator[Path]:
    excluded = {"__pycache__", "venv", "node_modules"}
    java_paths = JavaPaths(root)
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in excluded
                         and not Path(directory, d).is_junction())
        parent = Path(directory).relative_to(root)
        python_tests = bool({"test", "tests"}.intersection(parent.parts))
        for name in sorted(files):
            path = Path(directory, name)
            if name.startswith(".") or path.suffix not in CODE_SUFFIXES or path.is_symlink():
                continue
            if path.suffix == ".java":
                if java_paths.allowed(parent / name, include_tests=include_tests):
                    yield path
            elif include_tests or not (python_tests or name.startswith("test_") or name.endswith("_test.py")):
                yield path


def _module_name(root: Path, rel: Path, package_root: bool) -> str:
    parts = list(rel.with_suffix("").parts)
    if package_root:
        parts.insert(0, root.name)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _module_imports(tree: ast.Module) -> list[ast.Import | ast.ImportFrom]:
    return [node for node in scope_nodes(tree.body) if isinstance(node, (ast.Import, ast.ImportFrom))]


def _module_edges(graph: CodeGraph, module: str, package: str, imports: list[ast.Import | ast.ImportFrom],
                  functions: dict[str, Function], modules: set[str]) -> None:
    aliases = {}
    graph.imports[module] = set()
    for node in imports:
        for name, target, dep in _imports(node, package, modules):
            aliases[name] = target
            if dep in modules:
                graph.imports[module].add(dep)
    for key, func in functions.items():
        _function_edges(graph, module, package, modules, aliases, key, func)


def _add_java(graph: CodeGraph, sources: list[JavaFile]) -> None:
    if not sources:
        return
    from ases.index.java_edges import link

    indexed = CodeGraph(graph.root)
    link(indexed, sources)
    # A Java type can have the same qualified name as a Python module or symbol.
    collisions = graph.symbols.keys() & indexed.symbols.keys()
    if collisions:
        renames = {name: f"python:{graph.symbols[name].file}:{name}" for name in collisions}
        for name, ident in renames.items():
            graph.symbols[ident] = replace(graph.symbols.pop(name), id=ident)
        for edges in (graph.imports, graph.calls, graph.unresolved_calls, graph.const_reads):
            for name in collisions:
                if name in edges:
                    edges[renames[name]] = edges.pop(name)
            if edges is not graph.unresolved_calls:
                for targets in edges.values():
                    renamed = targets & collisions
                    targets.difference_update(renamed)
                    targets.update(renames[target] for target in renamed)
    for field_name in ("symbols", "files", "imports", "calls", "unresolved_calls", "const_reads",
                       "java_packages", "java_overloads"):
        getattr(graph, field_name).update(getattr(indexed, field_name))


def build_sources(root: Path, sources: Callable[[], Iterable[tuple[Path, str]]], *,
                  package_root: bool = False, include_tests: bool = False) -> CodeGraph:
    """Index a repeatable stream of decoded source files, retaining one Python AST at a time."""
    graph = CodeGraph(root)
    java_paths = JavaPaths(root)
    java_files = []
    for rel, source in sources():
        if rel.suffix == ".java":
            if java_paths.allowed(rel, include_tests=include_tests):
                java_files.append(java.parse(rel.as_posix(), source))
            continue
        if rel.suffix != ".py":
            continue
        module = _module_name(root, rel, package_root)
        indexed = CodeGraph(root)
        try:
            tree = ast.parse(source, filename=str(rel))
            _index_symbols(indexed, module, rel.as_posix(), source, tree)
        except (SyntaxError, UnicodeError, RecursionError):
            continue
        graph.symbols.update(indexed.symbols)
        graph.files.update(indexed.files)

    modules = {symbol.id for symbol in graph.symbols.values() if symbol.kind == "module"}
    for rel, source in sources() if modules else ():
        if rel.as_posix() not in graph.files:
            continue
        module = _module_name(root, rel, package_root)
        try:
            tree = ast.parse(source, filename=str(rel))
            package = module if rel.name == "__init__.py" else module.rpartition(".")[0]
            functions = {key: node for key, _, node in _definitions(tree.body, module)
                         if isinstance(node, _FUNCTION_TYPES)}
            _module_edges(graph, module, package, _module_imports(tree), functions, modules)
        except (SyntaxError, UnicodeError, RecursionError):
            continue
    _add_java(graph, java_files)
    return graph


def build(root: Path, include_tests: bool = False, *, paths: Collection[Path] | None = None,
          skip_invalid: bool = False) -> CodeGraph:
    root = root.resolve()
    graph = CodeGraph(root)
    init = root / "__init__.py"
    package_root = init.is_file() if paths is None else init in paths
    pending = []
    java_paths = JavaPaths(root)
    java_files = []
    for path in source_paths(root, include_tests) if paths is None else paths:
        rel = path.relative_to(root)
        if rel.suffix == ".java":
            if paths is None or (java_paths.allowed(rel, include_tests=include_tests) and path.resolve() == path):
                java_files.append(java.parse(rel.as_posix(), read_java(path)))
            continue
        if rel.suffix != ".py":
            continue
        module = _module_name(root, rel, package_root)
        try:
            with tokenize.open(path) as src:
                source = src.read()
            tree = ast.parse(source, filename=str(rel))
        except (SyntaxError, UnicodeError):
            if not skip_invalid:
                raise
            continue
        functions = _index_symbols(graph, module, rel.as_posix(), source, tree)
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        pending.append((module, package, _module_imports(tree), functions))

    modules = {module for module, *_ in pending}
    for module, package, imports, functions in pending:
        _module_edges(graph, module, package, imports, functions, modules)
    _add_java(graph, java_files)
    return graph
