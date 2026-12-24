# Contributing to Brevet

Thank you for your interest. The JSON Schemas define Brevet's records, [SPEC.md](SPEC.md) states the
rules, and one Python runtime implements them.

## Setup

```console
git clone https://github.com/BrightbeamAI/brevet && cd brevet
pip install -e ".[dev]"
pytest
ruff check .
brevet demo
```

The tests and the demo run offline.

## Where help is welcome

- **Framework adapters.** An adapter is one small class that checks the shape of the agent object.
  Test it against a stand-in, as `tests/test_adapters.py` does. No framework may become a
  dependency.
- **The schemas and the specification.** Where they ask for too much or too little in practice, open
  an issue with the case you met.
- **The benchmark.** `brevet benchmark` scores a workspace on the axes of
  [BENCHMARK.md](BENCHMARK.md). Data sets, baselines, and comparisons across systems are welcome.

## Ground rules

- Nothing in Brevet may raise a capability's authority without a `human:` or `mission_group:`
  approver, and no machine identity may promote, release, or recall ([SPEC.md](SPEC.md) section 2).
  A pull request that weakens this will be declined.
- The core needs no network. Model assist and the CHAP mirror stay optional, and a failure in either
  leaves the local record complete.
- Keep the dependencies few: pydantic, typer, PyYAML, cryptography, and the MCP SDK.
- New behaviour needs a test. A changed schema needs one in `tests/test_schemas.py`.
- A change to how envelopes are judged must leave every existing chain valid. `brevet/replay.py`
  replays each record by the rules of the version that wrote it.

## Style

- `ruff check .` must pass, with lines of up to 100 characters.
- Prefer small modules. A module's docstring says in plain words what the module is for and how it
  works.
- Write documents, messages, and changelog entries in British English, in plain and direct
  sentences, without em or en dashes. Use the terms of the [glossary](GLOSSARY.md), and explain a
  term where a newcomer meets it first. A changelog entry says what a user will notice.
- The figures in `docs/assets/` are generated. Edit `scripts/make_diagrams.py` and run it again,
  which also refreshes the copies in `docs/demo.html`. It needs Pillow, and either Liberation Sans
  or Arial.

`tests/test_docs.py` checks the links and the dashes, and that the documents name every command,
tool, and envelope kind that exists.

## Releasing

1. Set the version in `pyproject.toml`, `brevet/__init__.py`, `server.json` (twice), and
   `CITATION.cff`, with its `date-released`. Date the changelog entry. Where they change, update the
   supported versions in `SECURITY.md` and the draft number in the title of `SPEC.md`.
2. Run `python scripts/make_pypi_readme.py`, then `pytest`, which checks that the generated files
   are current.
3. Commit, tag `v<version>`, and push both. Push the tag before you upload, because the README on
   PyPI loads its figures from it.
4. Run `python -m build`, `twine check dist/*`, then `twine upload dist/*`.
5. Create the GitHub release from the tag, with the changelog entry and the two files in `dist/`.
   That starts the *Publish to MCP Registry* workflow, which waits for the version on PyPI and then
   publishes `server.json`. You can also run it from the Actions tab.

## Licence

Apache-2.0. By contributing you agree that your contributions are licensed under the same terms.
