# Codex task 26 — Java code index (symbols, calls, imports, regions, read_symbol) with the standard library only

Read `AGENTS.md`, `src/ases/index/*.py`, `src/ases/core/{orchestrator,tools,index_cache,sweep,experts}.py`,
`src/ases/knowledge/*.py`, `src/ases/repository.py`, `src/ases/cli.py`, and the matching tests.

## Why
ASES must run on Java repositories (next: Multi-SWE-bench Java — jackson-core/databind/dataformat-xml, gson, fastjson2,
dubbo, logstash, jib, mockito). Today only `.py` files are indexed, so on a Java repo ASES has no code graph, no regions
and no `read_symbol`; `grep` defaults to `*.py`; prompts talk about Python.

## Requirements
1. **Java front end** `src/ases/index/java.py` (+ small helpers; stdlib only, never executes or compiles the code):
   a real lexer (line/block/Javadoc comments, strings, text blocks `"""`, char literals, unicode escapes don't need
   decoding) and a tolerant declaration parser by brace/paren/angle matching. It must be linear-time and must never raise
   on malformed or unusual input (worst case: file indexed as a `module` symbol only). Support: package/imports (static,
   wildcard), class/interface/enum/record/@interface, nested and local/anonymous classes (anonymous/local: members
   attributed to the enclosing method), generics, annotations with arguments, methods, constructors, compact record constructors, initializer blocks,
   fields, enum constants with bodies, lambdas, switch expressions, arrays, varargs, `throws`, default/abstract/native methods.
2. **Symbols** in the existing `CodeGraph`/`Symbol` model. ids: `<package>.<Type>[.<Inner>]`, `<type>.<method>`; overloads
   must each be addressable: first overload (by position) keeps `<type>.<method>`, others get a deterministic readable suffix
   `<type>.<method>(int,String)` — choose one scheme, document it, and make `resolve()`/`read_symbol` with the bare name list
   the overloads instead of silently picking one. Constructors `<type>.<init>`. Kinds: module (the file; id must not collide with the top-level type of the
   same name), class, method, const (static final fields, enum constants); other fields may be `field`. `signature` is the
   declaration line(s) normalised to one line; `doc` the first Javadoc sentence; line ranges include annotations and
   Javadoc's following declaration (Javadoc itself excluded or included — be consistent).
3. **Edges**: imports between files in the repo (explicit, static, wildcard, same package), `extends`/`implements` as import
   edges, calls resolved conservatively: unqualified calls → own class, enclosing classes, then superclasses in the repo, then static imports;
   `Type.method()`, `new Type()`, `this.`/`super.`, `var.method()` where the variable/parameter/field's declared type is known in
   the method/class and resolves to a repo type (including inherited methods; `var x = new T()`). Overload choice by argument count, else all
   candidates of that arity. Unknown → `unresolved_calls`. const_reads for static finals/enum constants (including switch labels if cheap).
4. **Mixed repositories**: `build`, `build_sources`, `source_paths`, knowledge graph, index cache, regions and the
   orchestrator work with Python + Java in the same repo. Python-only repos must produce **byte-identical** indexes,
   regions and prompts as today (frozen experiments, existing tests) — add a regression test that pins this. Cache keys/versions must
   change where needed so stale caches are not reused, without changing Python-only outputs.
   Java test sources (`src/test/`, `*Test.java`, `*Tests.java`, `*IT.java`) are excluded like Python tests by default; build output
   (`target/`, `build/` with Gradle markers, `out/`, `.gradle`) is always excluded for Java.
   `tokenize.open` is Python-only: read Java as UTF-8 with a latin-1 fallback, CRLF safe.
5. **Orchestrator/tools**: in a repo that contains Java, `grep` covers `*.java` as well, the prompts' examples and tool
   descriptions adapt ("relpath.java"), `read_symbol` and the edit tools (`replace`, delegate) work for Java, and
   nothing requires `ast.parse`-ability of edited files when they are Java. Include configuration text relevant for Java
   (`pom.xml`, `build.gradle`, `*.properties`) for grep only. `ases index`/regions CLI works on a Java repo.
   Region building: package-cohesive regions that respect the window and use import/call edges; a single file larger than
   a region (jackson-databind has 5K-line files) must be split at type/method boundaries the same way large Python files are
   handled today (if today's behaviour has no split, put it in an oversize region with the same policy and say so).
6. **Performance**: pure Python; target ≥ 1 MB/s of Java source on this 2-CPU box and < 60 s, < 600 MB RSS for a 900-file / 12 MB repo.

## Validation
Hermetic tests with small inline Java fixtures (tricky syntax list above, each as its own case) and a generated larger
fixture for determinism and speed sanity (not timing-flaky). In addition, during development — network may be unavailable in your
sandbox; if so, skip — real checkouts may be present under `/tmp/ases-java/` (gson, jackson-core, jackson-databind): if the directory
exists, run the indexer on them, report #files, #symbols, resolved/unresolved call ratio, time, and fix crashes. Do not copy
them into the repo.
In the final summary, list known limitations honestly.
