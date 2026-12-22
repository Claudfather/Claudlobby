#!/usr/bin/env python3
"""How an MCP server's `command` + `args` name a package, in ONE place (#1577).

Three readers ask it:

  * `claudlobby/commands/core.py`      `host cache warm`, what to download
  * `connector-launch.py`              which copy a server starts from, and what
                                       `check-npx-cache.sh` looks up
  * `claudlobby/mcp_packages.py`       which declarations pin a version, and
                                       whether the registry has them

It is **stdlib-only and standalone** (the `dispatch-overdue.py` precedent): the
launcher loads this file from beside itself at each server start, on a host
where the package may not be importable by whatever `python3` is on PATH. The
package reaches it through `claudlobby/mcp_grammar.py`, which REFUSES rather
than falling back: a second copy would be consulted exactly when the two had
diverged (`env_tiers.py`'s rule, same reasoning).

**A download and a cache lookup ask different questions.** A download needs the
spec, its version included; a cache is keyed by the bare distribution NAME.
Hence `package_spec` and `bare_name`, separate functions rather than one with a
flag.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

#: Package managers that fetch on demand, each with the toolchain an operator
#: installs to get it. A `command` absent from here downloads nothing at boot
#: and has no cache to warm or probe.
WARM_RUNTIMES = {
    "npx": "install Node.js first",
    "uvx": "install uv first",
}

#: npm version/tag suffix on a package spec: `pkg@1.2.3`, `pkg@latest`,
#: `@org/pkg@^2.0.0`. Anchored to the end and required to start with a digit or
#: a range operator, so the `@` of a SCOPED name is never mistaken for one.
_NPM_VERSION_SUFFIX = re.compile(r"@(?:[0-9^~><=*][^/]*|latest|next)$")

#: PEP 440 version specifier on a PyPI spec: `pkg==1.2.3`, `pkg>=2`, `pkg[extra]`.
_PYPI_VERSION_SUFFIX = re.compile(r"(\[[^\]]*\])?\s*(===|==|!=|~=|>=|<=|>|<).*$")

# --- pinning is a DIFFERENT question from where-does-the-suffix-begin ---------
#
# The two patterns above answer "where does the version part start", which is
# what `bare_name` needs, and stripping `@latest` there is CORRECT: the cache is
# keyed by name. They deliberately do NOT answer "is this an EXACT version",
# because `@latest`, `^2.0.0` and `>=2` all have a version part and none of them
# pins anything. Sharing one pattern for both conflated the questions and read a
# floating tag as pinned (vera, PR #1705).

#: An EXACT npm version: full MAJOR.MINOR.PATCH, with optional prerelease and
#: build metadata. Measured rather than assumed: `npm view cowsay@1 version`
#: answers **1.6.0**, not 1.0.0, so a PARTIAL version is a range that resolves
#: to the newest match — only a complete triple pins. `latest` and `next` are
#: dist-tags (npm's own idiom for "give me current") and pin nothing.
_NPM_EXACT_VERSION = re.compile(
    r"@(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)$"
)

#: An EXACT PyPI pin: `==` or `===` only. `~=`, `>=`, `<=`, `>`, `<` are ranges;
#: `!=` is an EXCLUSION, which names the one version NOT to run and so pins
#: least of all. A trailing `.*` is PEP 440 prefix matching (`==1.2.*` means any
#: 1.2.x), so it is excluded even though the operator is `==`.
_PYPI_EXACT_VERSION = re.compile(r"(?:\[[^\]]*\])?\s*={2,3}\s*([^=<>!~,\s*]+)$")


def split_npx_args(args: list[str]) -> tuple[str | None, list[str]]:
    """`npx [-y] <pkg> <rest...>` -> (package, rest).

    Both halves are real consumers: `package_spec` wants the package, the
    connector launcher wants the rest. Returning both from one parse is
    what stops them disagreeing about where the boundary is.

    The package is the first token after `-y`. `rest` is everything else with
    `-y <pkg>` removed, preserving order.
    """
    pkg: str | None = None
    rest: list[str] = []
    skip_next = False
    for a in args:
        if skip_next:
            skip_next = False
            if pkg is None:
                pkg = a
            continue
        if a == "-y":
            skip_next = True
            continue
        rest.append(a)
    return pkg, rest


def split_uvx_args(args: list[str]) -> tuple[str, str, list[str]] | None:
    """`uvx --from <spec> <entry> <rest...>` or `uvx <spec> <rest...>` ->
    (package spec, the command uvx runs, rest), else None.

    The connector launcher runs a dated copy from this (#3399, 1e): the copy
    holds the package, the entry is the command it runs, and the rest goes to
    the server. In the bare shape uvx runs the command named after the package,
    which is the spec without its version or extras, as written.

    Stricter than `package_spec`: anything before `--from` is one of uv's own
    options (`--python 3.12`, `--with x`), which changes what uvx installs and
    which a copy would not honour, so that shape has no split.
    """
    if args[:1] == ["--from"]:
        if len(args) >= 3 and args[1] and args[2] and not args[2].startswith("-"):
            return args[1], args[2], list(args[3:])
        return None
    if args and args[0] and not args[0].startswith("-"):
        entry = _PYPI_VERSION_SUFFIX.sub("", args[0]).strip()
        return (args[0], entry, list(args[1:])) if entry else None
    return None


def package_spec(command: str, args: list[str]) -> str | None:
    """The package a server's (command, args) name, version included.

    Only the spec, never the server's own flags, so an unexpanded `${VAR}`
    placeholder cannot reach a download.

    Returns None when the args name no package this can identify. That is
    deliberately not a guess: a download of the wrong token would report the
    server as covered while it keeps paying the cold cost.
    """
    if command == "npx":
        return split_npx_args(args)[0] or None

    if command == "uvx":
        # `uvx --from <spec> <entry>`: the package and the command uvx runs are
        # different tokens. The entry must sit adjacent to the spec; any other
        # arrangement is a shape this cannot read rather than one it should
        # guess at.
        for i, a in enumerate(args):
            if a == "--from":
                if i + 2 < len(args) and not args[i + 2].startswith("-"):
                    return args[i + 1]
                return None
        # `uvx <pkg> [server flags...]`: only the first token is the package.
        # A leading flag means some other shape -- uv's own value-taking
        # options (--python, --with) would otherwise have their value read as
        # a package name.
        if args and not args[0].startswith("-"):
            return args[0]

    return None


def download_argv(command: str, spec: str, dated=()) -> list[str]:
    """The argv that downloads *spec* into npx's or uvx's cache without
    starting its server.

    npx and uvx fetch a package before they run any command beside it, so each
    is given one that does nothing: the shell's `true`, and an empty Python
    program. A non-zero exit is therefore a download that failed. *dated* is
    the launcher's `dated` options, which resolve as of the fragment's date.
    """
    if command == "npx":
        return ["npx", *dated, "--yes", "--package", spec, "-c", "true"]
    return ["uvx", *dated, "--from", spec, "python", "-c", ""]


def normalize_pypi_name(name: str) -> str:
    """PEP 503 normalization: lowercase, runs of `-_.` collapse to `-`.

    uv keys its wheel cache on the normalized name, so a fragment spelling
    `Google_Analytics_MCP` must be looked up as `google-analytics-mcp`.
    """
    return re.sub(r"[-_.]+", "-", name).lower()


def bare_name(command: str, spec: str) -> str:
    """Strip a display spec down to the name a CACHE is keyed by.

    Separate from `package_spec` because a download and a lookup want different
    answers: a download fetches exactly what the server runs, pin included,
    while a cache is keyed by name alone. Taking a spec rather than args lets
    a caller that already holds one avoid parsing twice.
    """
    if command == "npx":
        return _NPM_VERSION_SUFFIX.sub("", spec)
    return normalize_pypi_name(_PYPI_VERSION_SUFFIX.sub("", spec).strip())


def is_pinned(command: str, spec: str) -> bool:
    """Does *spec* name an EXACT version, rather than whatever the registry
    serves today?

    **Exact, not merely "carries a version part".** `pkg@latest`, `pkg@^2.0.0`
    and `pkg>=2` all have a version part and none of them pins: each resolves to
    whatever the registry answers with at boot, which is precisely the risk the
    unpinned warning describes. An earlier cut keyed this on the same patterns
    `bare_name` strips with, and so read all three as pinned — the two questions
    look alike and are not the same one. `bare_name` asks *where does the
    suffix begin* (and stripping `@latest` is right for a cache key);
    this asks *is that suffix one version*.

    **Deliberately NOT `bare_name(command, spec) != spec`**, which is the
    obvious shortcut and is wrong for PyPI: `bare_name` also applies PEP 503
    normalization, so an unpinned `Google_Analytics_MCP` differs from its bare
    form and would report as pinned. The npm arm would have passed that test
    and the uvx arm would not.

    An unpinned spec is not broken; it is unverified. Nothing here says a
    package is missing — that is a question only the registry can answer.
    """
    return pinned_version(command, spec) is not None


def pinned_version(command: str, spec: str) -> str | None:
    """The one version *spec* pins exactly, or None: `is_pinned`'s rule, with
    the version it found. The connector launcher names a copy by it (#3399,
    1d and 1e), so the version is read here once rather than re-split there."""
    pattern = _NPM_EXACT_VERSION if command == "npx" else _PYPI_EXACT_VERSION
    found = pattern.search(spec)
    return found.group(1) if found else None


def declared_packages(
    paths: list[str],
) -> list[tuple[str, str, str, str, str, bool, list[str]]]:
    """Every server declaration that names an npx or uvx package, KEYED BY THE
    FRAGMENT THAT MADE IT.

    Rows are (fragment path, server key, runtime, display spec, bare name,
    pinned, download argv). Not deduped: a reader reporting a finding has to
    name the FILE an operator would edit, and two fragments sharing
    `mcp-remote@0.1.38` are two declarations.

    The argv rides along so a caller never re-reads the fragment to get it: the
    command a probe runs then provably comes from the same parse as the row it
    is reported against, rather than from a second read that could disagree.
    """
    out: list[tuple[str, str, str, str, str, bool, list[str]]] = []
    for p in paths:
        path = Path(p)
        files = sorted(path.glob("*.json")) if path.is_dir() else [path]
        for frag_path in files:
            try:
                frag = json.loads(frag_path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(frag, dict):
                continue
            for key, server in servers_in(frag):
                runtime = server.get("command")
                if runtime not in WARM_RUNTIMES or "args" not in server:
                    continue
                spec = package_spec(runtime, server["args"])
                if spec is None:
                    continue
                out.append(
                    (
                        str(frag_path),
                        key,
                        runtime,
                        spec,
                        bare_name(runtime, spec),
                        is_pinned(runtime, spec),
                        download_argv(runtime, spec),
                    )
                )
    return sorted(out)


def servers_in(fragment: dict) -> list[tuple[str, dict]]:
    """The real server entries of a fragment — `_`-prefixed keys are contracts
    (`_env_contract`, `_permissions_contract`), never servers.

    TWO copies still stand and are named rather than quietly left: `composer.py`'s
    `compose_mcp_json` (which `break`s at the first server where this returns
    all — latent only because every shipped fragment holds exactly one) and
    `doctor.py`'s fragment walk. Routing those through here would make ALL
    composition load this file, which `mcp_grammar` refuses rather than
    falling back on, so it is a rollout decision and a follow-up."""

    return [
        (k, v) for k, v in fragment.items() if not k.startswith("_") and isinstance(v, dict)
    ]


def probe_targets(paths: list[str]) -> list[tuple[str, str, str]]:
    """Every warmable server across the given fragment files or directories, as
    (runtime, display spec, bare name), deduped and sorted.

    One call answers for a whole library, which is why `check-npx-cache.sh`
    spawns this ONCE where it used to spawn `python3` per fragment.
    """
    out: dict[tuple[str, str], tuple[str, str, str]] = {}
    for _frag, _key, runtime, spec, bare, _pinned, _argv in declared_packages(paths):
        out[(runtime, spec)] = (runtime, spec, bare)
    return sorted(out.values())


def main(argv: list[str]) -> int:
    """`--probe-targets <path>...` prints one TAB-separated row per server:
    `<runtime>\\t<display spec>\\t<bare name>`. Machine-read by bash, so the
    rows carry no prose and nothing else goes to stdout."""
    if len(argv) < 2 or argv[1] != "--probe-targets":
        sys.stderr.write("usage: mcp-package-grammar.py --probe-targets <path>...\n")
        return 2
    for runtime, spec, bare in probe_targets(argv[2:]):
        sys.stdout.write(f"{runtime}\t{spec}\t{bare}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
