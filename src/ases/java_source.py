"""File selection and decoding shared by the Java index and repository tools."""

from pathlib import Path

_GRADLE_MARKERS = ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradlew", "gradlew.bat")
_OUTPUT_DIRS = {"target", "out", ".gradle"}
_CONFIG_NAMES = {"pom.xml", "build.gradle", "build.gradle.kts"}


class JavaPaths:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.gradle: dict[Path, bool] = {}

    def _uses_gradle(self, directory: Path) -> bool:
        parents = []
        while directory not in self.gradle:
            parents.append(directory)
            if any((self.root / directory / name).is_file() for name in _GRADLE_MARKERS):
                self.gradle[directory] = True
                break
            if directory == Path("."):
                self.gradle[directory] = False
                break
            directory = directory.parent
        found = self.gradle[directory]
        self.gradle.update(dict.fromkeys(parents, found))
        return found

    def allowed(self, path: Path, *, include_tests: bool = False) -> bool:
        if path.is_absolute() or any(part.startswith(".") or part in _OUTPUT_DIRS for part in path.parts):
            return False
        for i, part in enumerate(path.parts[:-1]):
            if part == "build" and self._uses_gradle(Path(*path.parts[:i])):
                return False
            if not include_tests and path.parts[i:i + 2] == ("src", "test"):
                return False
        return include_tests or not path.name.endswith(("Test.java", "Tests.java", "IT.java"))


def is_java_config(path: Path) -> bool:
    return path.name in _CONFIG_NAMES or path.suffix == ".properties"


def decode_java(data: bytes) -> tuple[str, str]:
    """Return the text and the encoding to use if it is written back."""
    encoding = "utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8"
    try:
        return data.decode(encoding), encoding
    except UnicodeDecodeError:
        return data.decode("latin-1"), "latin-1"


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def read_java(path: Path) -> str:
    return normalize_newlines(decode_java(path.read_bytes())[0])
