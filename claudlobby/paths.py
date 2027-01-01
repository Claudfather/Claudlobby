"""Path resolution for claudlobby.

Two-layer model:

  1. **Package base** — immutable library (voices in library/voices/),
     templates and native code selected explicitly through PackageResources.
  2. **Source overlay** — writable content beside the selected fleet.yaml,
     including library/ in a root-mode data directory.

Library files are looked up in the overlay first, falling back to the
public base. Voices the same, with one extra rung for one release: the
overlay's pre-#2150 voices/ is read after its library/voices/
(``legacy_overlay_voices``). fleet.yaml lives at the overlay root
(`local/<fleet>/fleet.yaml`); runtime output goes to
`local/<fleet>/runtime/bots/`.

The host data root contains configuration and mutable state, never an implicit
source of package code. Root-mode fleets keep fleet.yaml and runtime/ there.

Vault integration:

  When claudron is installed (``pip install claudlobby[vault]``), vault-aware
  path resolution uses ``claudron.vault.detect()`` for proper fleet discovery.
  When claudron is not installed, a built-in ``.claudron`` bridge file parser
  provides basic vault support. Both paths produce identical results for the
  common case; claudron adds richer vault health and index features.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .resources import PackageResources

if TYPE_CHECKING:
    from .env_tiers import EnvTier, Resolution

log = logging.getLogger(__name__)

# A folder's agent instructions: Claude Code reads CLAUDE.md, Codex reads the
# AGENTS.md copy beside it. They describe the folder they sit in and are
# never library or voice content, so a walk over *.md must skip them.
INSTRUCTION_FILE_NAMES = frozenset({"CLAUDE.md", "AGENTS.md"})


class InvalidPathSelector(ValueError):
    """Invalid selector syntax, distinguished from stored configuration errors."""

    def __init__(self, selector: str, message: str):
        super().__init__(message)
        self.selector = selector


try:
    from claudron.vault import detect as _claudron_detect

    _HAS_CLAUDRON = True
except ImportError:
    _HAS_CLAUDRON = False


def managed_settings_path() -> Path | None:
    """The Claude settings an administrator sets for this whole computer, which win over every other settings
    file, or None on a system where their place is not known here."""
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode/managed-settings.json")
    return Path("/etc/claude-code/managed-settings.json") if sys.platform.startswith("linux") else None


def _read_claudron_config(path: Path) -> dict[str, str]:
    """Read shell-sourceable ``.claudron`` config file at *path*.

    Returns parsed key=value pairs. Returns empty dict if file missing.
    Fallback for when claudron is not installed.
    """
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            key, _, val = line.partition("=")
            result[key.strip()] = val.strip()
    return result


def tmux_socket_for_bot(bot_dir: Path) -> str:
    """Resolve a bot's per-bot tmux server socket name from its ``bot.conf``.

    Mirrors the bash SSOT ``tmux_socket_for_bot`` (claudlobby/_runtime_scripts/lib-common.sh): prefer the
    explicit ``TMUX_SOCKET`` field, fall back to ``BOT_SERVICE`` (equal by
    construction). When neither resolves (an un-regenerated or missing
    ``bot.conf``):

      * ``FLEET_NAME`` set → raise ``ValueError`` (fail-fast). An empty socket in
        a real fleet is a misconfigured bot; silently resolving a bare socket
        would collide across fleets and reintroduce the shared-server SPOF. This
        is the twin of the bash guard's ``return 1`` + 'refusing' stderr, so
        ``doctor``/``status`` error identically on misconfig instead of quietly
        resolving a wrong socket.
      * ``FLEET_NAME`` unset (CLI / pre-fleet) → return "" and let the caller
        decide its own fallback.

    The single Python reader for the socket field, so ``doctor``/``status``/
    ``move_bot`` don't each fork their own.
    """
    conf = bot_dir / "bot.conf"
    found: dict[str, str] = {}
    if conf.is_file():
        try:
            for line in conf.read_text().splitlines():
                line = line.strip().removeprefix("export ").strip()
                for key in ("TMUX_SOCKET", "BOT_SERVICE"):
                    if line.startswith(f"{key}="):
                        found[key] = line.split("=", 1)[1].strip().strip("'\"")
        except OSError:
            pass
    socket = found.get("TMUX_SOCKET") or found.get("BOT_SERVICE") or ""
    if socket:
        return socket
    if os.environ.get("FLEET_NAME"):
        raise ValueError(
            f"tmux_socket_for_bot: empty BOT_SERVICE for '{bot_dir}' while "
            "FLEET_NAME is set — refusing a bare socket name that would collide "
            "across fleets and reintroduce the shared-server SPOF"
        )
    return ""


def vault_api_available() -> bool:
    """True when the ``[vault]`` extra's claudron import seam resolves.

    The one place other modules ask "is the imported Claudron API here?" —
    they must not test the import themselves (the ``[vault]`` extra is the
    single sanctioned import seam and it lives behind this module).
    """
    return _HAS_CLAUDRON


def detect_vault(path: Path) -> Path | None:
    """Resolve *path* to a vault root, or ``None`` when no vault is addressed.

    The sanctioned detection seam for callers outside this module (twin of
    :func:`_resolve_vault_fleet`): nothing else in claudlobby imports
    ``claudron.*``. Uses claudron's own ``vault.detect`` when the ``[vault]``
    extra is installed — that is authoritative. Without it, falls back to the
    documented rule (Claudron ``VAULT-STRUCTURE.md``, Claudron #183): walk-up
    binds a directory carrying the ``.claudron-vault`` identity file, and the
    addressed *path itself* is also accepted when it has a ``_shared/`` or
    ``shared/`` hub but no identity file yet (an explicit address still opens
    a vault awaiting ``claudron doctor --fix``).

    The fallback is deliberately *coarser* than the engine's: it does not
    re-implement the overlay/system-container guards, so it can bind a fleet
    overlay where the engine would keep walking to the true root.
    ``delivery_notes`` leaves an overlay before it asks. Every other caller
    is a warn-level diagnostic, and the coarse direction under-warns rather
    than crying wolf on a vault that is fine.
    """
    try:
        start = path.expanduser().resolve()
    except (OSError, RuntimeError):
        return None

    if _HAS_CLAUDRON:
        vault = _claudron_detect(start)
        return vault.root if vault else None

    if any((start / marker).is_dir() for marker in ("_shared", "shared")):
        return start
    for candidate in [start, *start.parents]:
        if (candidate / ".claudron-vault").is_file():
            return candidate
    return None


def _resolve_vault_fleet(root: Path, fleet: str) -> tuple[Path | None, Path | None]:
    """Resolve a fleet overlay through a vault.

    Tries claudron's ``Vault`` API first (proper fleet discovery via
    ``Vault.fleets``). Falls back to manual ``.claudron`` bridge file
    parsing when claudron is not installed.

    Returns (fleet_dir, vault_root) or (None, None) if no vault match.
    """
    config = _read_claudron_config(root / ".claudron")
    vault_str = config.get("vault")
    if not vault_str:
        return None, None

    vault_path = Path(vault_str)

    if _HAS_CLAUDRON:
        vault = _claudron_detect(vault_path)
        if vault and fleet in vault.fleets:
            return vault.fleets[fleet], vault.root
        return None, None

    # Fallback: manual fleet.yaml existence check
    vault_fleet = vault_path / fleet
    if (vault_fleet / "fleet.yaml").is_file():
        return vault_fleet, vault_path
    return None, None


# --- nested-containment fleet enumeration (Claudlobby#602 P2) -----------------
#
# A vault may nest fleets one level under a ``<system>/`` container: flat
# ``local/<fleet>/`` OR nested ``local/<system>/<fleet>/``. The rule is
# marker-agnostic — Claudlobby needs no knowledge of the system marker: a
# *fleet* is a directory holding ``fleet.yaml``; a *container* is a depth-1 dir
# with no ``fleet.yaml`` of its own. Both helpers below are the single place
# that nested-awareness lives, so the four resolution sites (Paths.detect, the
# --root CLI twin, the validator collision scan, move-bot) stay DRY.


def _iter_fleet_dirs(local_dir: Path) -> Iterator[Path]:
    """Yield candidate fleet overlay dirs under *local_dir*, flat AND nested.

    Enumerates depth 1 (``local/<fleet>/``) and depth 2
    (``local/<system>/<fleet>/`` — one level under a system container). Only
    *containers* (depth-1 dirs with no ``fleet.yaml`` of their own) are
    descended into; never past two levels.

    Depth-1 dirs are always yielded, with no ``fleet.yaml`` gate — the
    pre-nesting enumeration did not require one, and callers (the collision
    scan, move-bot autodetect) already filter to real fleets via their own
    ``runtime/bots`` / ``fleet.yaml`` checks. This keeps the flat case
    byte-identical while making nested siblings visible.
    """
    if not local_dir.is_dir():
        return
    for entry in sorted(local_dir.iterdir()):
        if not entry.is_dir():
            continue
        yield entry
        if not (entry / "fleet.yaml").is_file():
            for child in sorted(entry.iterdir()):
                if child.is_dir():
                    yield child


def unnamed_team_files(root: Path, named: Iterable[Path | str] = ()) -> list[Path]:
    """The team files in this computer's own data that ``named`` leaves out: every render refuses while one is there."""
    files = [directory / "fleet.yaml" for directory in _iter_fleet_dirs(root / "local")] + [root / "fleet.yaml"]
    known = {Path(path).resolve() for path in named}
    return sorted(path for path in files if path.is_file() and path.resolve() not in known)


def waiting_team_file(root: Path, named: Iterable[Path | str] = ()) -> str | None:
    """One sentence for the person about the first of them, or None."""
    files = unnamed_team_files(root, named)
    return (f"A team file is on this computer that no start has taken in: {files[0]}. "
            "Move it somewhere else, then try again.") if files else None


def _find_fleet_dir(local_dir: Path, fleet: str) -> Path | None:
    """Resolve a fleet *name* to its overlay dir, flat OR nested.

    Flat (``local/<fleet>/``) is tried first and wins — byte-identical to the
    pre-nesting behavior: a bare dir resolves even without a ``fleet.yaml``
    (scaffolding and the existing suite rely on this). Otherwise the unique
    ``local/<system>/<fleet>/`` that carries a ``fleet.yaml`` (one level under
    a container) resolves. Returns None when the name is present at neither
    depth.

    Raises ``ValueError`` on an F5 global-unique-name violation: the same name
    present as both a flat *fleet* (a dir carrying ``fleet.yaml``) and a nested
    fleet, or under two systems — never silently pick one. A bare flat *husk*
    (a dir with no ``fleet.yaml`` — e.g. the gitignored ``local/<fleet>/runtime/``
    a flat→nested ``git mv`` leaves behind) is NOT a real fleet: it yields to
    the nested fleet rather than falsely colliding.
    """
    flat = local_dir / fleet
    flat_is_fleet = (flat / "fleet.yaml").is_file()
    flat_match = flat if flat.is_dir() else None

    nested_matches: list[Path] = []
    if local_dir.is_dir():
        for entry in sorted(local_dir.iterdir()):
            # Containers only: a dir with a fleet.yaml is itself a flat fleet
            # (handled by flat_match), not a system container to descend.
            if not entry.is_dir() or (entry / "fleet.yaml").is_file():
                continue
            candidate = entry / fleet
            if (candidate / "fleet.yaml").is_file():
                nested_matches.append(candidate)

    # A genuine F5 both-depths collision requires the flat arm to be a REAL
    # fleet. A bare husk (flat dir without fleet.yaml) must NOT trigger it —
    # otherwise a leftover gitignored runtime/ husk bricks nested resolution.
    if flat_is_fleet and nested_matches:
        raise ValueError(
            f"fleet '{fleet}' resolves at two depths — flat ({flat_match}) and "
            f"nested ({nested_matches[0]}); fleet names must be globally unique "
            f"across the vault"
        )
    if len(nested_matches) > 1:
        joined = ", ".join(str(m) for m in nested_matches)
        raise ValueError(
            f"fleet '{fleet}' resolves under multiple systems ({joined}); "
            f"fleet names must be globally unique across the vault"
        )
    if nested_matches and not flat_is_fleet:
        # Flat is a husk (or absent) → the real nested fleet wins.
        return nested_matches[0]
    if flat_match:
        # A real flat fleet with no nested sibling, OR a bare flat dir ALONE
        # (the byte-identical scaffolding corner: a marker-less overlay still
        # resolves when nothing collides).
        return flat_match
    return None


def _root_manifest_names_fleet(root: Path, fleet: str) -> bool:
    """True when *root*'s own ``fleet.yaml`` declares ``fleet.name == fleet``.

    The shared check behind both `--fleet NAME` refusal sites — ``Paths.detect``
    and the explicit ``--root`` twin in ``commands/_helpers.py`` — for the case
    where NAME resolves to no overlay (flat, nested, or vault-hosted) but IS
    the root manifest's own declared fleet name. That is not a missing fleet:
    it is root mode, addressed by name instead of by omitting ``--fleet``. A
    leaf manager's composed check-in doors write
    ``claudlobby --fleet "$FLEET_NAME" <verb>`` unconditionally, and
    ``FLEET_NAME`` in a composed ``bot.conf`` is ``fleet.name`` in both overlay
    and root mode — so on a root-mode install (fleet.yaml at the repo root,
    documentation/getting-started.md's own first path) those doors named the
    root fleet and still refused, before this fallback existed.

    Never raises: a missing, unreadable, or malformed root manifest (bad YAML,
    no top-level ``fleet`` key, no ``name`` field) answers False — same as a
    manifest naming a different fleet. Every one of those cases leaves the
    caller's existing refusal standing.
    """
    manifest = root / "fleet.yaml"
    try:
        import yaml

        doc = yaml.safe_load(manifest.read_text())
    except Exception:
        return False
    if not isinstance(doc, dict):
        return False
    fleet_section = doc.get("fleet")
    if not isinstance(fleet_section, dict):
        return False
    return fleet_section.get("name") == fleet


@dataclass(frozen=True)
class Paths:
    """Mutable host/fleet paths with an explicitly selected package base.

    ``root`` is the host data root. ``fleet_dir`` may be flat, nested or in a
    vault; None selects root mode. A seed reads its package template while all
    writable source and output paths still belong to the selected data root.
    Tests may inject source resources explicitly; discovery never selects them.
    """

    root: Path
    package: PackageResources = field(kw_only=True)
    fleet_dir: Path | None = None
    seed: bool = False
    vault_root: Path | None = None
    published_resources: dict[Path, bytes] = field(
        default_factory=dict, kw_only=True, compare=False, hash=False, repr=False)

    def library_text(self, path: Path) -> str:
        """The same text for the composition and the scan of what a bot is told."""
        if path in self.published_resources:
            return self.published_resources[path].decode().replace("\r\n", "\n").replace("\r", "\n")
        return path.read_text(encoding="utf-8")

    def __post_init__(self) -> None:
        for name in ("root", "fleet_dir", "vault_root"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, Path(value).expanduser().resolve())
        installation = getattr(self.package, "installation", None)
        if installation is not None and self.root != installation.data_root:
            raise ValueError("selected installation belongs to a different persistent data root")

    # --- immutable package base ---

    @property
    def base_library(self) -> Path:
        return self.package.library

    @property
    def base_expertise(self) -> Path:
        return self.base_library / "expertise"

    @property
    def base_skills(self) -> Path:
        return self.base_library / "skills"

    @property
    def base_guardrails(self) -> Path:
        return self.base_library / "guardrails"

    @property
    def base_protocols(self) -> Path:
        return self.base_library / "protocols"

    @property
    def base_resources(self) -> Path:
        return self.base_library / "resources"

    @property
    def base_lessons(self) -> Path:
        return self.base_library / "lessons"

    @property
    def base_voices(self) -> Path:
        return self.package.voices

    @property
    def base_templates(self) -> Path:
        return self.package.templates

    # --- writable source overlay, including root mode ---

    @property
    def source_dir(self) -> Path:
        return self.fleet_dir if self.fleet_dir is not None else self.root

    @property
    def overlay_library(self) -> Path:
        return self.source_dir / "library"

    @property
    def overlay_voices(self) -> Path:
        return self.overlay_library / "voices"

    @property
    def legacy_overlay_voices(self) -> Path:
        """Where an overlay kept its voices before #2150 moved them into library/.

        Read after ``overlay_voices`` for one release, so a host that has not
        moved its files still composes the same text; validate names each voice
        it finds here (``voice-legacy-path``). #2202 stops reading it.
        """
        return self.source_dir / "voices"

    @property
    def overlay_templates(self) -> Path:
        return self.source_dir / "templates"

    @property
    def release_store(self) -> Path:
        """Host-owned immutable releases; activation, never composition, writes here."""
        return self.root / "state" / "releases"

    @property
    def immutable_roots(self) -> tuple[Path, ...]:
        """Code/assets and retained release targets protected from source edits."""
        roots = [
            Path(__file__).resolve().parent,
            self.package.system_yaml.parent,
            self.package.library, self.package.voices, self.package.templates,
            self.package.seeds, self.package.native, self.release_store,
        ]
        if self.package.installation is not None:
            roots.append(self.package.installation.directory)
        if self.release_store.is_dir():
            roots.extend(child for child in self.release_store.iterdir() if child.is_dir())
        return tuple(dict.fromkeys([self.release_store, *(path.resolve() for path in roots)]))

    def assert_writable(self, path: Path, *, output_root: Path | None = None) -> Path:
        """Resolve a source/output destination or refuse a package/scope escape.

        Call immediately before a write, including writes to descendants of a
        symlinked directory. An explicit output_root permits staging without
        changing the data paths baked into generated configuration. This is a
        path ownership check, not protection against another process changing
        symlinks after the check.
        """
        destination = Path(path).expanduser().resolve()
        for owned in self.immutable_roots:
            if destination.is_relative_to(owned) or owned.is_relative_to(destination):
                raise ValueError(
                    f"refusing writable destination {path}: overlaps package-owned "
                    f"path {owned}; select a separate data root or source overlay"
                )
        allowed = [self.root.resolve(), self.source_dir.resolve()]
        if output_root is not None:
            allowed.append(Path(output_root).expanduser().resolve())
        # Physical ownership accepts aliases such as /tmp -> /private/tmp;
        # a symlink is an escape only when its target leaves all selected roots.
        if not any(destination.is_relative_to(root) for root in allowed):
            raise ValueError(
                f"refusing writable destination {path}: resolves outside selected "
                f"data/source/output roots: {', '.join(map(str, allowed))}"
            )
        return destination

    # --- effective paths (overlay-aware lookup) ---
    # These return BOTH dirs (overlay first, base second) for callers
    # that walk-and-merge. For single-file lookup, use `find_library_file`.

    def library_search_dirs(self, kind: str) -> list[Path]:
        """Search dirs for a given library kind, in precedence order.

        kind ∈ {expertise, skills, mcp, integrations, guardrails,
                protocols, principles, resources, lessons, post_actions,
                permissions, tools, voices}
        """
        out: list[Path] = []
        if self.overlay_library:
            p = self.overlay_library / kind
            if p.is_dir():
                out.append(p)
        out.append(self.base_library / kind)
        return out

    def find_library_file(self, kind: str, stem: str, ext: str = ".md") -> Path | None:
        """Find a single library file by kind + stem. Overlay wins."""
        if ".." in stem:
            raise ValueError(f"path traversal in library file name: {stem!r}")
        for d in self.library_search_dirs(kind):
            p = d / f"{stem}{ext}"
            if p.is_file():
                return p
        return None

    def find_library_dir(self, kind: str, name: str) -> Path | None:
        """Find a dir-form library item (skills, tools). Overlay wins."""
        if ".." in name:
            raise ValueError(f"path traversal in library dir name: {name!r}")
        for d in self.library_search_dirs(kind):
            p = d / name
            if p.is_dir():
                return p
        return None

    def library_dir_names(self, kind: str, sentinel: str) -> dict[str, bool]:
        """Names of dir-form library items (flat scan), name → is-overlay.

        Only dirs containing the category's sentinel file count (e.g.
        tools/tool.yaml). Overlay wins on collisions.
        """
        out: dict[str, bool] = {}
        for d in self.library_search_dirs(kind):
            if not d.is_dir():
                continue
            is_overlay = bool(self.overlay_library and d == self.overlay_library / kind)
            for sub in sorted(d.iterdir()):
                if sub.is_dir() and (sub / sentinel).is_file() and sub.name not in out:
                    out[sub.name] = is_overlay
        return out

    def expand_library_folder(self, kind: str, dir_name: str) -> dict[str, Path]:
        """Expand a ``dir/`` entry into ``{rel_key: Path}`` for every ``.md`` file.

        Walks overlay → base, deduplicates by relative path (sans extension),
        skips README files, returns a sorted dict. Overlay wins on collisions.
        """
        collected: dict[str, Path] = {}
        for search_dir in self.library_search_dirs(kind):
            target = search_dir / dir_name if dir_name else search_dir
            if not target.is_dir():
                continue
            for path in sorted(target.rglob("*.md")):
                if path.stem.lower().startswith("readme"):
                    continue
                rel_key = str(path.relative_to(target).with_suffix(""))
                if rel_key not in collected:  # overlay (first) wins
                    collected[rel_key] = path
        return dict(sorted(collected.items()))

    def expand_skill_folder(self, dir_name: str) -> dict[str, Path]:
        """Expand a ``dir/`` entry into ``{leaf_name: Path}`` for every skill dir.

        A skill dir is any directory containing a ``SKILL.md`` marker file.
        Walks overlay → base, deduplicates by leaf directory name, returns a
        sorted dict. Overlay wins on collisions.
        """
        collected: dict[str, Path] = {}
        for search_dir in self.library_search_dirs("skills"):
            target = search_dir / dir_name if dir_name else search_dir
            if not target.is_dir():
                continue
            for sub in sorted(target.rglob("*")):
                if not sub.is_dir():
                    continue
                if not (sub / "SKILL.md").is_file():
                    continue
                leaf = sub.name
                if leaf not in collected:
                    collected[leaf] = sub
        return dict(sorted(collected.items()))

    def skill_partials(self) -> dict[str, Path]:
        """Shared skill partials, file name -> path: every flat ``_<name>.md``
        at the top of a skills search dir. Overlay wins on collisions."""
        out: dict[str, Path] = {}
        for d in self.library_search_dirs("skills"):
            for p in sorted(d.glob("_*.md")):
                if p.is_file() and p.name not in out:
                    out[p.name] = p
        return out

    def find_voice_file(self, rel_path: str) -> Path | None:
        """The first of `voice_places` that is there."""
        return next((place for place in self.voice_places(rel_path) if place.is_file()), None)

    def voice_places(self, rel_path: str) -> list[Path]:
        """Where a voice is looked for. `rel_path` is relative to library/voices/ (e.g. 'erlich-bachman.md').

        Accepts a bare voice name, the 'voices/<name>.md' that fleet.yaml
        declares, or 'library/voices/<name>.md'. Order: the overlay's
        library/voices/, its pre-#2150 voices/ (``legacy_overlay_voices``), a
        path relative to the source directory, then the package.
        """
        clean = rel_path
        for prefix in ("library/voices/", "voices/"):
            if rel_path.startswith(prefix):
                clean = rel_path[len(prefix):]
                break
        # The third supports a path relative to the selected fleet source directory.
        return [self.overlay_voices / clean, self.legacy_overlay_voices / clean, self.source_dir / rel_path,
                self.base_voices / clean]

    # --- shared documentation ---

    @property
    def shared_docs(self) -> Path | None:
        """Fleet-level shared documentation directory."""
        if self.fleet_dir:
            return self.fleet_dir / "shared"
        return None

    # --- fleet-specific files ---

    @property
    def fleet_yaml(self) -> Path:
        if self.seed:
            return self.package.seeds / "fleet.yaml.seed"
        if self.fleet_dir:
            return self.fleet_dir / "fleet.yaml"
        return self.root / "fleet.yaml"

    @property
    def projects_yaml(self) -> Path:
        """Project declarations belong to writable fleet configuration.

        Selecting a packaged seed template does not move this write/read target
        into the package. Every Paths-aware consumer uses this property.
        """
        return self.fleet_config_dir / "projects.yaml"

    @property
    def fleet_config_dir(self) -> Path:
        """Writable fleet configuration directory, separate from a seed input."""
        return self.source_dir

    @property
    def env_file(self) -> Path:
        """The tier a NEW operator-supplied value should be WRITTEN to.

        One file, deliberately: a write has to land somewhere, and the fleet
        tier (falling back to root) is where a fleet-scoped secret belongs.

        **This is not where a value is read from, and reading it as such was
        the #1226 defect.** The runtime cascades four tiers; this property knows
        two and picks one, so a credential placed at the host or bot tier
        resolved fine at boot and read as missing to every tool that came here
        for the answer. For reads use :meth:`env_resolved` — it asks the runtime
        rather than guessing, and it can tell you which tier won.
        """
        if self.fleet_dir and (self.fleet_dir / ".env").is_file():
            return self.fleet_dir / ".env"
        return self.root / ".env"

    def env_tiers(self, bot_name: str | None = None) -> list["EnvTier"]:
        """The four ``.env`` tiers in runtime sourcing order, least specific first.

        Answered by ``claudlobby/_runtime_scripts/env-tiers.sh`` — the runtime's own resolver — not by a
        copy of its order kept here. Pass *bot_name* to include that bot's tier;
        without it the bot tier reports ``unresolved`` rather than guessing.
        """
        from .env_tiers import read_tiers

        return read_tiers(self, bot_name=bot_name)

    def env_resolved(self, bot_name: str | None = None, timeout: float | None = None) -> dict[str, "Resolution"]:
        """Every env var the runtime would see, with the tier that decided it.

        The read door :attr:`env_file` was mistaken for. Values are merged the
        way the shell merges them — most specific ASSIGNMENT wins, including an
        assignment to the empty string.
        """
        from .env_tiers import resolve

        return resolve(self, bot_name=bot_name, **({} if timeout is None else {"timeout": timeout}))

    @property
    def runtime(self) -> Path:
        if self.seed:
            return self.root / "runtime" / "seed"
        if self.fleet_dir:
            return self.fleet_dir / "runtime"
        return self.root / "runtime"

    @property
    def runtime_bots(self) -> Path:
        return self.runtime / "bots"

    @property
    def runtime_fleet(self) -> Path:
        return self.runtime / "fleet"

    @property
    def fleet_name(self) -> str | None:
        """The overlay fleet's name (its dir name at flat OR nested depth), or
        None in root mode — the one-liner four modules had inlined."""
        return self.fleet_dir.name if self.fleet_dir else None

    @property
    def fleet_state(self) -> Path:
        """Directory for fleet-scoped runtime state (the brief cursors,
        the workstreams lock): the fleet's own ``runtime/`` in overlay mode, the
        shared ``runtime/fleet/`` in root mode. The single home for that
        overlay-vs-root rule."""
        return self.runtime if self.fleet_dir else self.runtime_fleet

    @property
    def lib(self) -> Path:
        return self.package.native

    def bot_runtime(self, bot_name: str) -> Path:
        return self.runtime_bots / bot_name

    # --- detection ---

    @classmethod
    def detect(
        cls, hint: Path | None = None, fleet: str | None = None, *,
        package: PackageResources, seed: bool = False,
    ) -> "Paths":
        """Resolve data scope with explicit root > environment > known layout.

        An explicit root is authoritative, including an empty/new data directory;
        never walk from it to another installation. Cwd discovery requires one
        existing host layout, not a nearby checkout or a lone fleet manifest.
        """
        if seed and fleet:
            raise InvalidPathSelector("seed", "--seed and --fleet are mutually exclusive")
        if fleet is not None and (
            not fleet or fleet in (".", "..") or Path(fleet).name != fleet
        ):
            raise InvalidPathSelector("fleet", "--fleet must name one fleet, not a filesystem path")
        if hint is not None:
            if str(hint) == "":
                raise InvalidPathSelector("root", "--root is empty; supply --root DATA_ROOT")
            root = Path(hint).expanduser().resolve()
        elif "CLAUDLOBBY_ROOT" in os.environ:
            value = os.environ["CLAUDLOBBY_ROOT"]
            if not value:
                raise ValueError("CLAUDLOBBY_ROOT is empty; supply --root DATA_ROOT")
            root = Path(value).expanduser().resolve()
        else:
            start = Path.cwd().resolve()
            candidates = [p for p in (start, *start.parents) if _is_host_data_root(p)]
            if len(candidates) != 1:
                raise FileNotFoundError(
                    f"Cannot determine one host data root from cwd {start}; "
                    "supply --root DATA_ROOT (a fleet.yaml alone is ambiguous)"
                )
            root = candidates[0]
        if root.exists() and not root.is_dir():
            raise InvalidPathSelector("root", f"data root {root} is not a directory; supply --root DATA_ROOT")

        fleet_dir = None
        vault_root = None

        if fleet:
            # Try vault-based fleet resolution (.claudron bridge → claudron API)
            fleet_dir, vault_root = _resolve_vault_fleet(root, fleet)

            # Fall back to local/ — flat OR nested (one level under a container).
            if fleet_dir is None:
                fleet_dir = _find_fleet_dir(root / "local", fleet)
                if fleet_dir is None:
                    if _root_manifest_names_fleet(root, fleet):
                        # --fleet names the root manifest's own fleet, not an
                        # overlay: resolve to root mode instead of refusing.
                        log.info(
                            "--fleet %s names the root fleet.yaml's own fleet; "
                            "running in root mode",
                            fleet,
                        )
                        _refuse_checkout_root(root)
                        return cls(root=root, package=package)
                    flat = root / "local" / fleet
                    raise FileNotFoundError(
                        f"Fleet overlay not found: {flat} (check the --fleet name;"
                        f" `claudlobby --fleet {fleet} fleet setup` prepares a host's first fleet)"
                    )

        if fleet_dir is None and not seed:
            _refuse_checkout_root(root)
        return cls(root=root, package=package, fleet_dir=fleet_dir,
                   vault_root=vault_root, seed=seed)


def _refuse_checkout_root(root: Path) -> None:
    """A root-mode fleet makes root/library|templates|voices overlays that
    outrank the sealed release. On a source checkout that would silently shadow
    the release with the working tree, so refuse that fleet. A checkout kept as
    the data root with fleets under local/ (and host-level scope) stays valid.
    """
    if not (root / "fleet.yaml").is_file():
        return
    # A native helper alone can belong to a legitimate data overlay. The
    # Python source package distinguishes a source tree from that layout.
    if (root / "claudlobby" / "__init__.py").is_file():
        raise InvalidPathSelector(
            "root",
            f"data root {root} is a Claudlobby source checkout with a root-mode fleet.yaml; "
            "its library/templates would shadow the selected release. Move that fleet.yaml "
            "into local/<fleet>/ (the checkout may stay the data root)",
        )


def _is_host_data_root(path: Path) -> bool:
    """Existing host-scoped state/layout, never package/source markers."""
    return (
        (path / "state" / "plane").is_dir()
        or (path / "state" / "fleet-state.json").is_file()
        or bool(_read_claudron_config(path / ".claudron").get("vault"))
        or any((p / "fleet.yaml").is_file() for p in _iter_fleet_dirs(path / "local"))
    )


# --- importing the INSTALL's stdlib claudlobby/_runtime_scripts/*.py doors --------------------------

_LIB_MODULES: dict[tuple[str, float], object] = {}


def load_lib_module(lib_dir: Path, filename: str):
    """Import one of the INSTALL's stdlib ``claudlobby/_runtime_scripts/*.py`` scripts as a module, or
    None when unreadable.

    Lives here rather than in any one consumer because three of them now exist
    (``brief``'s dispatch doors, ``mcp_grammar``'s package grammar, and the
    bash side which execs the same files directly), and a private copy of a
    loading mechanism is how the *next* consumer ends up loading from somewhere
    else. Memoized on (path, mtime): a brief once exec'd ``plane-readers.py``
    six times per call; a re-installed ``claudlobby/_runtime_scripts/`` changes the mtime and is
    re-read.

    Returning None rather than raising is deliberate and is NOT a fallback —
    it hands the caller the choice, and the two live callers make opposite
    ones: ``brief`` degrades one section, ``mcp_grammar`` refuses outright.
    """
    import importlib.util

    src = lib_dir / filename
    try:
        key = (str(src), src.stat().st_mtime)
    except OSError:
        return None
    if key in _LIB_MODULES:
        return _LIB_MODULES[key]
    try:
        spec = importlib.util.spec_from_file_location(
            f"_claudlobby_lib_{src.stem.replace('-', '_')}", src
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except (OSError, SyntaxError, ImportError):
        return None
    _LIB_MODULES[key] = mod
    return mod
