from pathlib import Path
from textwrap import dedent

import pytest

from ases.core.tools import read_symbol
from ases.index.codegraph import CodeGraph, build, build_sources
from ases.tokens import estimate


def _index(tmp_path: Path, main: str, **sources: str) -> CodeGraph:
    files = {Path("Main.java"): dedent(main), **{Path(name): dedent(text) for name, text in sources.items()}}
    return build_sources(tmp_path, files.items)


def test_comments_cannot_add_structure(tmp_path):
    graph = _index(tmp_path, """
        /* package fake; class Ghost { */
        package demo;
        class Main {
            // public void ghost() { fake(); }
            void real() {
                /* } } */ helper(); // Fake.call();
            }
            void helper() {}
        }
    """)
    assert set(graph.symbols) == {"java:Main.java", "demo.Main", "demo.Main.real", "demo.Main.helper"}
    assert graph.callees("demo.Main.real") == ["demo.Main.helper"]
    assert not graph.unresolved_calls["demo.Main.real"]


@pytest.mark.parametrize("literal", [
    r'''"\" } fake(); // still in string \u1234"''',
    r"""'\''""",
    '"""\n  } notACall(); // \\""" still inside\n  """',
], ids=["escaped string", "character", "text block"])
def test_literals_cannot_add_structure(tmp_path, literal):
    graph = _index(tmp_path, f"""
        class Main {{
            Object literal() {{ return {literal}; }}
            void after() {{ literal(); }}
        }}
    """)
    assert set(graph.symbols) == {"java:Main.java", "Main", "Main.literal", "Main.after"}
    assert graph.callees("Main.after") == ["Main.literal"]
    assert not graph.unresolved_calls["Main.literal"]


def test_javadoc_multiline_annotation_and_ranges(tmp_path):
    path = tmp_path / "Main.java"
    path.write_text(dedent("""\
        package demo;
        class Main {
            /**
             * Use {@code a.Type}. More details.
             * @return the result
             */
            @Trace(values = {"(]", "{"})
            public int real(
                    int input) {
                return input;
            }
        }
    """), encoding="utf-8", newline="\n")
    graph = build(tmp_path)
    symbol = graph.symbols["demo.Main.real"]
    assert symbol.signature == '@Trace(values = {"(]", "{"}) public int real( int input)'
    assert symbol.doc == "Use {@code a.Type}."
    assert (symbol.lineno, symbol.end_lineno) == (7, 11)
    assert graph.source(symbol.id).startswith("    @Trace(")
    assert estimate(graph.source(symbol.id)) == symbol.tokens


def test_nested_classes_resolve_enclosing_methods(tmp_path):
    graph = _index(tmp_path, """
        package demo;
        public sealed class Main permits Child {
            void helper() {}
            class Nested {
                void run() { helper(); Main.this.helper(); this.local(); }
                void local() {}
                class Deep { void runAgain() { run(); } }
            }
        }
        final class Child extends Main {}
    """)
    assert graph.symbols["demo.Main.Nested.Deep"].kind == "class"
    assert graph.callees("demo.Main.Nested.run") == ["demo.Main.Nested.local", "demo.Main.helper"]
    assert graph.callees("demo.Main.Nested.Deep.runAgain") == ["demo.Main.Nested.run"]


def test_local_class_members_are_attributed_to_the_outer_method(tmp_path):
    graph = _index(tmp_path, """
        class Main {
            void helper() {}
            void go() {
                class Local extends Base {
                    Local() { super(1); }
                    void run() { inherited(); helper(); }
                }
                Local local = new Local();
                local.run();
            }
        }
    """, **{"Base.java": "class Base { Base(int value) {} void inherited() {} }"})
    assert graph.callees("Main.go") == ["Base.<init>", "Base.inherited", "Main.helper"]
    assert not graph.unresolved_calls["Main.go"]
    assert not any("Local" in name for name in graph.symbols)


def test_anonymous_class_members_are_attributed_to_the_outer_method(tmp_path):
    graph = _index(tmp_path, """
        class Main {
            void helper() {}
            Base go() {
                return new Base(2) {
                    { helper(); }
                    @Override void run() { super.run(); helper(); }
                };
            }
        }
    """, **{"Base.java": "class Base { Base(int value) {} void run() {} }"})
    assert graph.callees("Main.go") == ["Base.<init>", "Base.run", "Main.helper"]
    assert not graph.unresolved_calls["Main.go"]
    assert set(graph.symbols) == {"java:Main.java", "Main", "Main.go", "Main.helper",
                                 "java:Base.java", "Base", "Base.<init>", "Base.run"}


def test_generic_types_and_generics_on_calls(tmp_path):
    graph = _index(tmp_path, """
        package p;
        import q.Merchant;
        class Main<Z extends Local> {
            <T extends Merchant> java.util.Map<String, java.util.List<T>> map(T value) {
                this.<String, Integer>pair(value);
                return null;
            }
            <S,U> void pair(Object value) {}
            void diamond() { check(new Merchant<String, Integer>(), 1); }
            void check(Object left, int right) {}
        }
    """, **{
        "Merchant.java": "package q; public class Merchant<S,T> {}",
        "Local.java": "package p; class Local {}",
    })
    assert graph.symbols["p.Main.map"].signature == "<T extends Merchant> java.util.Map<String, java.util.List<T>> map(T value)"
    assert set(graph.callees("p.Main.diamond")) == {"p.Main.check", "q.Merchant"}
    assert graph.callees("p.Main.map") == ["p.Main.pair"]
    assert graph.imports["java:Main.java"] == {"java:Local.java", "java:Merchant.java"}


def test_arrays_are_fields_or_parameters_and_initializer_calls_are_indexed(tmp_path):
    graph = _index(tmp_path, """
        class Main {
            static final int[] VALUES = {number(), number()}, TWO = {2};
            int values[] = new int[number()];
            static int number() { return 1; }
            void accept(int values[]) {}
            void go() { accept(new int[]{number(), 2}); }
        }
    """)
    assert graph.symbols["Main.VALUES"].kind == graph.symbols["Main.TWO"].kind == "const"
    assert graph.symbols["Main.TWO"].value == "{2}"
    assert graph.symbols["Main.values"].kind == "field"
    assert graph.callees("Main.VALUES") == graph.callees("Main.values") == ["Main.number"]
    assert graph.callees("Main.go") == ["Main.accept", "Main.number"]


def test_varargs_contribute_applicable_arities(tmp_path):
    graph = _index(tmp_path, """
        class Main {
            int select(int n) { return n; }
            int select(String head, int... values) { return values.length; }
            int go() { return select("a", 1, 2) + select("b"); }
        }
    """)
    assert "Main.select(String,int[])" in graph.symbols
    assert set(graph.callees("Main.go")) == {"Main.select", "Main.select(String,int[])"}


def test_constructor_overloads_and_constructor_chaining(tmp_path):
    graph = _index(tmp_path, """
        class Main extends Base {
            Main() { this(2); }
            Main(int amount) { super(amount); }
            Main(int amount, String label) { this(amount); }
            Main go() { return new Main(3, "hello"); }
        }
    """, **{"Base.java": "class Base { Base(int amount) {} }"})
    assert graph.resolve("Main.<init>") == ["Main.<init>", "Main.<init>(int)", "Main.<init>(int,String)"]
    assert graph.callees("Main.<init>") == ["Main.<init>(int)"]
    assert graph.callees("Main.<init>(int)") == ["Base.<init>"]
    assert graph.callees("Main.go") == ["Main.<init>(int,String)"]


def test_records_index_compact_constructors_with_components(tmp_path):
    graph = _index(tmp_path, """
        package demo;
        record Main<T>(int amount, T payload) implements Labeled {
            Main { validate(amount); }
            Main(int amount) { this(amount, null); }
            void validate(int amount) {}
            static Main<String> go() { return new Main<>(1, "ok"); }
        }
    """, **{"Labeled.java": "package demo; interface Labeled {}"})
    assert graph.symbols["demo.Main"].kind == "class"
    assert graph.symbols["demo.Main.amount"].kind == "field"
    assert graph.symbols["demo.Main.<init>"].signature == "Main"
    assert graph.resolve("demo.Main.<init>(int,T)") == ["demo.Main.<init>"]
    assert graph.callees("demo.Main.<init>") == ["demo.Main.validate"]
    assert graph.callees("demo.Main.<init>(int)") == graph.callees("demo.Main.go") == ["demo.Main.<init>"]
    assert graph.imports["java:Main.java"] == {"java:Labeled.java"}


def test_initializer_blocks_and_field_initializers_have_edges(tmp_path):
    graph = _index(tmp_path, """
        class Main {
            static { initialize(); }
            { setup(); }
            static final int VALUE = initialize();
            static int initialize() { return 9; }
            void setup() {}
        }
    """)
    assert graph.callees("Main.<clinit>") == graph.callees("Main.VALUE") == ["Main.initialize"]
    assert graph.callees("Main.<initializer>") == ["Main.setup"]


def test_enum_constant_bodies(tmp_path):
    graph = _index(tmp_path, """
        enum Main {
            DEFAULT, SPECIAL(2) {
                @Override int compute() { return help(); }
            };
            Main() {}
            Main(int mode) {}
            int compute() { return 1; }
            static int help() { return 7; }
        }
    """)
    assert graph.symbols["Main.DEFAULT"].kind == graph.symbols["Main.SPECIAL"].kind == "const"
    assert graph.symbols["Main.SPECIAL"].value == "SPECIAL(2)"
    assert graph.callees("Main.SPECIAL") == ["Main.help"]
    assert not any(name.startswith("Main.SPECIAL.") for name in graph.symbols)


def test_lambda_body_calls_and_scope(tmp_path):
    graph = _index(tmp_path, """
        class Main {
            Other bean;
            void go() {
                java.util.function.Function<Helper, Integer> lambda = (Helper bean) -> {
                    bean.value(); return helper();
                };
                bean.value();
                Runnable r = () -> helper();
            }
            int helper() { return 1; }
        }
    """, **{
        "Other.java": "class Other { int value() { return 1; } }",
        "Helper.java": "class Helper { int value() { return 2; } }",
    })
    assert graph.callees("Main.go") == ["Helper.value", "Main.helper", "Other.value"]
    assert not graph.unresolved_calls["Main.go"]


def test_switch_expressions_resolve_enum_labels(tmp_path):
    graph = _index(tmp_path, """
        class Main {
            int go(Mode mode) {
                return switch (mode) {
                    case A, B -> helper();
                    default -> { yield helper() + Mode.C.ordinal(); }
                };
            }
            int helper() { return 1; }
        }
    """, **{"Mode.java": "enum Mode { A, B, C }"})
    assert graph.callees("Main.go") == ["Main.helper"]
    assert graph.const_reads["Main.go"] == {"Mode.A", "Mode.B", "Mode.C"}
    assert graph.unresolved_calls["Main.go"] == {"Mode.C.ordinal"}


@pytest.mark.parametrize(("source", "name"), [
    ("interface Main { default int f() { return 1; } }", "f"),
    ("@interface Main { String[] labels() default {\"a\", \"b\"}; boolean flag(); }", "flag"),
    ("abstract class Main { abstract void f(); }", "f"),
    ("class Main { native long f(int x); }", "f"),
    ("class Main { void f() throws java.io.IOException, Exception {} }", "f"),
], ids=["default", "annotation element", "abstract", "native", "throws"])
def test_declarations_with_and_without_method_bodies(tmp_path, source, name):
    graph = _index(tmp_path, source)
    assert graph.symbols["Main"].kind == "class"
    assert graph.symbols[f"Main.{name}"].kind == "method"


def test_explicit_static_wildcard_same_package_and_inheritance_imports(tmp_path):
    graph = _index(tmp_path, """
        package demo;
        import lib.Base;
        import lib.Face;
        import misc.*;
        import static lib.Constants.ON;
        import static lib.Constants.*;
        class Main extends Base implements Face {
            int run() {
                Peer peer = new Peer();
                return ON + Base.VALUE + explicit(1) + peer.go() + inherited() + defaulted()
                    + Helper.go() + super.inherited();
            }
        }
    """, **{
        "Base.java": """package lib; public class Base { public static final int VALUE = 8;
                     public int inherited() { return 2; } }""",
        "Face.java": "package lib; public interface Face { default int defaulted(){ return 4; } }",
        "Peer.java": "package demo; class Peer { int go() { return 1; } }",
        "Constants.java": """package lib; public class Constants { public static final int ON = 1;
                          public static int explicit(int n) { return n; } }""",
        "Helper.java": "package misc; public class Helper { public static int go() { return 3; } }",
        "Unused.java": "package misc; public class Unused {}",
    })
    assert graph.imports["java:Main.java"] == {f"java:{file}.java"
                                              for file in ["Base", "Face", "Peer", "Constants", "Helper", "Unused"]}
    assert graph.const_reads["demo.Main.run"] == {"lib.Constants.ON", "lib.Base.VALUE"}
    assert set(graph.callees("demo.Main.run")) == {
        "demo.Peer", "demo.Peer.go", "lib.Base.inherited", "lib.Face.defaulted", "lib.Constants.explicit",
        "misc.Helper.go",
    }
    assert not graph.unresolved_calls["demo.Main.run"]


def test_known_variable_parameter_field_and_inferred_receivers(tmp_path):
    graph = _index(tmp_path, """
        class Main {
            Child field;
            void run(Child parameter) {
                Child local = new Child();
                var inferred = new Child();
                field.act(1);
                this.field.act();
                local.act();
                inferred.act(1);
                parameter.act();
                {
                    Object field = external();
                    field.act();
                }
                Object unknown = make();
                unknown.act();
            }
        }
    """, **{
        "Child.java": "class Child extends Base { void act(int n) {} }",
        "Base.java": "class Base { void act() {} }",
    })
    assert set(graph.callees("Main.run")) == {"Base.act", "Child", "Child.act"}
    assert graph.unresolved_calls["Main.run"] == {"external", "field.act", "make", "unknown.act"}


def test_qualified_and_imported_parameter_types_match_for_overrides(tmp_path):
    graph = _index(tmp_path, """
        package demo;
        import library.Token;
        class Main extends Base {
            void accept(Token token) {}
            void run(Main target, Token token) { target.accept(token); }
        }
    """, **{
        "Base.java": "package demo; class Base { void accept(library.Token token) {} }",
        "Token.java": "package library; public class Token {}",
    })
    assert graph.callees("demo.Main.run") == ["demo.Main.accept"]


def test_overloads_are_discoverable_and_each_has_a_readable_lookup(tmp_path):
    text = dedent("""\
        package demo;
        class Main {
            int pick(int n) { return 1; }
            int pick(String n) { return 2; }
            int pick(int n, String s) { return 3; }
            int pick(int n, String s, String t) { return 4; }
            int run() { return pick(1) + pick(1, "a"); }
        }
    """)
    (tmp_path / "Main.java").write_text(text, encoding="utf-8", newline="\n")
    graph = CodeGraph.from_json(build(tmp_path).to_json())
    assert graph.resolve("demo.Main.pick") == [
        "demo.Main.pick", "demo.Main.pick(String)", "demo.Main.pick(int,String)", "demo.Main.pick(int,String,String)",
    ]
    for query in ("demo.Main.pick", "Main.pick", "pick"):
        result = read_symbol(graph, query)
        assert "Overloads" in result
        assert "demo.Main.pick(int)" in result and "demo.Main.pick(String)" in result
        assert "return 1" not in result
    assert "return 1" in read_symbol(graph, "demo.Main.pick(int)")
    assert "return 2" in read_symbol(graph, "demo.Main.pick(String)")
    assert "return 3" in graph.source("demo.Main.pick(int,String)")
    assert graph.callers("demo.Main.pick(int)") == ["demo.Main.run"]
    assert set(graph.callees("demo.Main.run")) == {"demo.Main.pick", "demo.Main.pick(String)", "demo.Main.pick(int,String)"}


@pytest.mark.parametrize("source", ["package p; class Main {", "class Main { void method([){} }", '/* class Broken {'])
def test_malformed_java_keeps_a_module_symbol(tmp_path, source):
    graph = _index(tmp_path, source)
    assert set(graph.symbols) == {"java:Main.java"}
    assert graph.files == {"Main.java": estimate(source)}


def test_generated_repository_is_deterministic(tmp_path):
    # Exercise many declarations, wildcard edges and overloaded calls without clock assertions.
    files = {}
    for i in range(100):
        methods = "".join(
            f"    int method{m:02d}(Service input) {{ return input.total({m}) + total({i}, {m}); }}\n"
            for m in range(50)
        )
        files[Path(f"source/Worker{i:03d}.java")] = (
            f"package p{i // 10};\nimport shared.*;\nclass Worker{i:03d} extends Service {{\n"
            f"{methods}}}\n"
        )
    files[Path("shared/Service.java")] = """
        package shared; public class Service {
            public int total(int x) { return x; }
            public int total(int x, int y) { return x + y; }
        }
    """
    graph = build_sources(tmp_path, files.items)
    reverse = build_sources(tmp_path, lambda: reversed(list(files.items())))
    assert graph.to_json() == reverse.to_json()
    assert len(graph.files) == 101
    assert len(graph.symbols) == 5204
    assert graph.callees("p0.Worker000.method00") == ["shared.Service.total", "shared.Service.total(int,int)"]
