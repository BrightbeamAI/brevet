"""The documents agree with the code: their links resolve, the commands, tools,
settings and envelope kinds they name exist and are all named, and their
examples run."""

import asyncio
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from typer.main import get_command

from brevet import cli, ledger

ROOT = Path(__file__).resolve().parent.parent
DOCS = [p for p in sorted([*ROOT.glob("*.md"), *(ROOT / "examples").rglob("*.md")])
        if p.name not in ("README_PYPI.md", "CHANGELOG.md")]
SKIP = {"__pycache__", "brevet.egg-info", ".pytest_cache", ".ruff_cache", "build", "dist"}
FENCE = re.compile(r"^( *)```(\w*)\n(.*?)^\1```", re.MULTILINE | re.DOTALL)


def text_of(name):
    return (ROOT / name).read_text(encoding="utf-8")


def blocks(path, language):
    return [m[3] for m in FENCE.finditer(path.read_text(encoding="utf-8")) if m[2] == language]


def project_files():
    """The files git knows or would add, or everything in an unpacked archive."""
    try:
        listed = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT,
                                capture_output=True, text=True, check=True).stdout.splitlines()
    except (OSError, subprocess.CalledProcessError):
        listed = []
    return [ROOT / name for name in listed] or [
        p for p in ROOT.rglob("*") if not SKIP & set(p.relative_to(ROOT).parts)]


def test_no_em_or_en_dashes():
    kinds = {".md", ".py", ".json", ".html", ".svg", ".yaml", ".yml", ".sh", ".toml", ".cff"}
    found = [str(p.relative_to(ROOT)) for p in project_files()
             if p.suffix in kinds and p.is_file()
             and re.search("[\u2013\u2014]", p.read_text(encoding="utf-8"))]
    assert found == []


def anchors(path):
    """The ids GitHub gives the headings of a page."""
    seen, out = {}, set()
    for title in re.findall(r"^#+ +(.*)$", FENCE.sub("", path.read_text(encoding="utf-8")),
                            re.MULTILINE):
        plain = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", title).replace("`", "").strip().lower()
        slug = re.sub(r"[^\w\- ]", "", plain).replace(" ", "-")
        n = seen[slug] = seen.get(slug, -1) + 1
        out.add(f"{slug}-{n}" if n else slug)
    return out


@pytest.mark.parametrize("path", [*DOCS, ROOT / "CHANGELOG.md"],
                         ids=lambda p: str(p.relative_to(ROOT)))
def test_links_lead_somewhere(path):
    text = FENCE.sub("", path.read_text(encoding="utf-8"))
    links = re.findall(r"\]\(([^)\s]+)\)", text) + re.findall(r'(?:href|src|srcset)="([^"]+)"', text)
    broken = []
    for link in links:
        if re.match(r"(https?|mailto):", link):
            continue
        name, _, anchor = link.partition("#")
        target = (path.parent / name).resolve() if name else path
        if not target.exists() or (anchor and anchor not in anchors(target)):
            broken.append(link)
    assert broken == []


# ------------------------------------------------------------- commands

def commands():
    """Every command, with its options."""
    out = {}

    def walk(command, path):
        if hasattr(command, "commands"):
            for name, sub in command.commands.items():
                walk(sub, (*path, name))
        else:
            out[" ".join(path)] = {o for p in command.params for o in [*p.opts, *p.secondary_opts]}
    walk(get_command(cli.app), ())
    return out


def spoken():
    """Every brevet command line in the documents, as (file, words)."""
    for path in DOCS:
        text = path.read_text(encoding="utf-8").replace("\\\n", " ")
        lines = [line for m in FENCE.finditer(text) if m[2] in ("console", "")
                 for line in m[3].splitlines()]
        for code in [*lines, *re.findall(r"`([^`\n]+)`", FENCE.sub("", text))]:
            code = code.split("#")[0].strip()
            found = re.match(r"(?:uvx |~/\.brevet/venv/bin/)?brevet (.+)$", code)
            if found and not found[1].startswith("<"):
                yield path.name, shlex.split(found[1].replace("...", ""))


def test_the_commands_in_the_documents_exist():
    known = commands()
    wrong = []
    for name, words in spoken():
        two, one = " ".join(words[:2]), words[0]
        command = two if two in known else one
        group = any(k.startswith(one + " ") for k in known)
        if command not in known and not group:
            wrong.append((name, words))
            continue
        options = known.get(command, set().union(*(
            v for k, v in known.items() if k.startswith(one + " "))))
        wrong += [(name, w) for w in words if w.startswith("--")
                  and w.split("=")[0] not in options | {"--help"}]
    assert wrong == []


def table(document, heading):
    """The first column of the table under a heading."""
    section = re.split(r"^## ", text_of(document), flags=re.MULTILINE)
    body = next(s for s in section if s.startswith(heading))
    return re.findall(r"^\| `([^`]+)`", body, re.MULTILINE)


def test_about_lists_every_command_tool_and_envelope(tmp_path):
    pytest.importorskip("mcp")
    from brevet.mcp_server import build_server
    named = {re.sub(r"^brevet ", "", c) for c in table("ABOUT.md", "Commands")}
    known = {k if k.startswith("consent") else k.split()[0] for k in commands()}
    assert named == known
    tools = {t.name for t in asyncio.run(build_server(str(tmp_path)).list_tools())}
    assert set(table("ABOUT.md", "The MCP server")) == tools
    kinds = set(re.findall(r"^ {4}(brevet\.\w+)", ledger.__doc__, re.MULTILINE))
    assert set(table("ABOUT.md", "Evidence envelopes")) == kinds
    assert set(re.findall(r"`(brevet\.\w+)`", text_of("SPEC.md"))) == kinds
    modules = {p.name for p in (ROOT / "brevet").glob("*.py")} - {"__init__.py"}
    listed = re.findall(r"│   [├└]── (\w+\.py)", text_of("ABOUT.md"))
    assert set(listed) - {"pump_vibration.py"} == modules


# ------------------------------------------------------------- settings

def manifest_schema():
    return json.loads(text_of("schemas/agent_manifest.schema.json"))


def test_the_settings_in_the_documents_are_in_the_schema():
    schema, wrong = manifest_schema(), []
    for path in [*DOCS, ROOT / "CHANGELOG.md"]:
        for dotted in re.findall(r"`((?:identity_policy|bindings|runtime_safety|prompt_architecture)"
                                 r"(?:\.\w+)+)", path.read_text(encoding="utf-8")):
            at = schema
            for part in dotted.split("."):
                at = (at.get("properties") or {}).get(part)
                if at is None:
                    wrong.append((path.name, dotted))
                    break
    assert wrong == []


@pytest.mark.parametrize("path", DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_the_manifests_in_the_documents_are_valid(path):
    jsonschema = pytest.importorskip("jsonschema")
    check = jsonschema.Draft202012Validator(manifest_schema())
    known = set(manifest_schema()["properties"])
    for block in blocks(path, "yaml"):
        data = yaml.safe_load(block)
        assert set(data) <= known
        assert list(check.iter_errors({"agent": "a", **data})) == []


# ------------------------------------------------------------- examples

def test_the_readme_example_runs(tmp_path):
    (code,) = blocks(ROOT / "README.md", "python")
    (tmp_path / "example.py").write_text(code, encoding="utf-8")
    done = subprocess.run([sys.executable, "example.py"], cwd=tmp_path, capture_output=True,
                          text=True, env={**os.environ, "PYTHONPATH": str(ROOT)}, check=False)
    assert done.returncode == 0 and done.stdout.startswith("(True,"), done.stderr
