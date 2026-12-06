"""The guards of the documentation.

The example config, the env registry and the version numbers are part of the
documentation - they must not drift from the code they describe.
"""

import ast
import re
import tomllib
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

from a2a_opencode import config as config_module
from a2a_opencode.__main__ import MIN_OC_VERSION, SUPPORTED_OC_VERSION
from a2a_opencode.config import ENV_VARS, SECRET_KEY_RE, Config

#: The repository root.
ROOT = Path(__file__).resolve().parent.parent

#: The example config of the repository root.
EXAMPLE_CONFIG = ROOT / "config.example.yaml"

#: The package that reads the environment.
PACKAGE = Path(config_module.__file__).parent

#: The documents that name the supported versions. The site includes the
#: README's home section, so the README is the only place the numbers live.
VERSION_DOCS = (ROOT / "README.md",)


def _schema_keys(model: type[BaseModel], prefix: str = "") -> set[str]:
    """The leaf keys of a model, with their dotted key path."""
    keys: set[str] = set()
    for name, field in model.model_fields.items():
        key = f"{prefix}{name}"
        annotation = field.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            keys |= _schema_keys(annotation, f"{key}.")
        else:
            keys.add(key)
    return keys


def _yaml_leaves(node: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """The leaf values of a loaded yaml mapping, with their dotted key path."""
    leaves: dict[str, Any] = {}
    for name, value in node.items():
        key = f"{prefix}{name}"
        if isinstance(value, dict):
            leaves |= _yaml_leaves(value, f"{key}.")
        else:
            leaves[key] = value
    return leaves


def _commented_keys(text: str) -> dict[str, str]:
    """The dotted key paths of the commented-out keys of the example, with their values.

    A commented key keeps the indentation it would have in the yaml, so the
    path is rebuilt from the comment prefixes. The section headers of a
    commented block are dropped - only the leaves are keys of the schema.
    """
    paths: dict[str, str] = {}
    stack: list[tuple[int, str]] = []
    for line in text.splitlines():
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        commented = stripped.startswith("#")
        if commented:
            body = stripped.lstrip("#")
            spaces = len(body) - len(body.lstrip(" "))
            indent += max(0, spaces - 1)
            content = body.strip()
        else:
            content = stripped
        match = re.match(r"([a-z_]+):(.*)", content)
        if match is None:
            continue
        key = match.group(1)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        if commented:
            paths[".".join([name for _, name in stack] + [key])] = match.group(2).strip()
        stack.append((indent, key))
    return {path: value for path, value in paths.items() if not any(other.startswith(f"{path}.") for other in paths)}


def _env_names(source: Path) -> set[str]:
    """The environment variables a module reads through the config helper."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.func.id != "_env":
            continue
        if not node.args:
            raise AssertionError(f"an env var name is missing in {source.name}")
        argument = node.args[0]
        if not isinstance(argument, ast.Constant) or not isinstance(argument.value, str):
            raise AssertionError(f"unreadable env var name in {source.name}: {ast.dump(argument)}")
        names.add(argument.value)
    return names


def _env_reads() -> list[str]:
    """The places that touch the environment without the config helper."""
    reads: list[str] = []
    for source in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in {"environ", "getenv"}:
                reads.append(f"{source.name}:{node.lineno}")
    return reads


def test_the_example_config_names_every_key() -> None:
    """The example names every key of the schema - active or commented."""
    text = EXAMPLE_CONFIG.read_text(encoding="utf-8")
    active = set(_yaml_leaves(yaml.safe_load(text)))
    commented = set(_commented_keys(text))
    schema = _schema_keys(Config)
    assert active | commented == schema, (
        f"not in the example: {sorted(schema - active - commented)}; not in the schema: {sorted((active | commented) - schema)}"
    )
    assert not active & commented, f"both active and commented: {sorted(active & commented)}"


def test_the_example_config_passes_no_null() -> None:
    """The example carries no empty value - a commented key shows an example."""
    text = EXAMPLE_CONFIG.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    active = _yaml_leaves(data)
    assert None not in active.values()
    assert not [key for key, value in active.items() if value == ""]
    empty = [path for path, value in _commented_keys(text).items() if not value]
    assert not empty, f"commented keys without a value: {empty}"


def test_the_example_config_validates() -> None:
    """The example is a config the sidecar accepts."""
    data = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    assert Config.model_validate(data)


def test_the_example_config_has_no_secret_key() -> None:
    """The example config holds no key the loader would refuse."""
    data = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    assert not [key for key in _yaml_leaves(data) if SECRET_KEY_RE.search(key)]


def test_the_env_registry_matches_the_reads() -> None:
    """The env vars the code reads are the env vars the docs list."""
    reads = {name for source in sorted(PACKAGE.rglob("*.py")) for name in _env_names(source)}
    registered = set(ENV_VARS)
    assert reads == registered, (
        f"read but not documented: {sorted(reads - registered)}; documented but not read: {sorted(registered - reads)}"
    )


def test_the_environment_is_read_in_one_place() -> None:
    """The config helper is the only code that touches the environment."""
    reads = _env_reads()
    assert len(reads) == 1 and reads[0].startswith("config.py:"), (
        f"the environment must be read in the config helper alone: {reads}"
    )


def test_the_docs_name_the_supported_versions() -> None:
    """The docs name the versions the code accepts."""
    minimum = ".".join(str(part) for part in MIN_OC_VERSION)
    baseline = ".".join(str(part) for part in SUPPORTED_OC_VERSION)
    requires = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["requires-python"]
    floor = requires.split(",")[0].removeprefix(">=")
    for document in VERSION_DOCS:
        text = document.read_text(encoding="utf-8")
        assert minimum in text, f"{document.name} does not name the minimum OpenCode version {minimum}"
        assert baseline in text, f"{document.name} does not name the OpenCode baseline {baseline}"
        assert floor in text, f"{document.name} does not name the Python floor {floor}"
