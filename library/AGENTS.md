# library/ — placement guidance

Composable sources of truth the compositor assembles into bots. Each category's README states its
format; this file is the boundary at the seam — what belongs here, what must never land here.

**What belongs here.** Composition inputs: `expertise/` (roles), `skills/` (fleet-operations
commands), `connectors/` (one folder per service, `${ENV_VAR}` placeholders only), `guardrails/`,
`protocols/` (workflow patterns), `principles/`, `resources/` (non-secret environment facts),
`post_actions/`, `voices/` (personality overlays).

**What must never land here.**

- **The durable knowledge corpus.** "We learned this the hard way" content is Claudron vault
  material — write it through the door (`/claudna:capture`), where it is typed, deduped, and
  recallable fleet-wide. `lessons/` is the legacy corpus and freezes once the vault migration
  lands (boundary plan L3); do not add to it.
- **Engineering-workflow skills** — clauDNA's. Skills here operate the *fleet* (dispatch,
  restart, pulse), never the code the fleet works on.
- **Real tokens, IDs, PII, or fleet-specific paths** — those go in `local/` or `.env` (root
  CLAUDE.md, "The bright line").

**Placement test** (one line): does it *wire or operate* the fleet? → stays. Is it *true about
the world*? → vault. Is it *how to engineer*? → clauDNA. Full algorithm: Claudron repo,
`documentation/decisions/005-claudfather-boundary-separation.md` §10.3.

## Adding library content

Each library category has its own format. Check the category's `README.md` for specifics. General rules:

1. Create the file in the appropriate `library/<category>/` directory
2. Use YAML frontmatter with `title:` and `description:` fields
3. Add an H1 heading (`# Title`) matching the frontmatter title — the loader strips it to avoid duplication in composed output
4. Use `{{BOT_NAME}}`, `{{FLEET_NAME}}`, `{{CLAUDLOBBY_ROOT}}` Jinja2 placeholders where appropriate
5. In an independent canary installation, inspect the bot's rendered CLAUDE.md before starting it.
6. Commit to a branch, PR, review

**Heading levels matter.** The template renders library content inside `##`/`###` sections. The loader runs `_demote_headings` to shift all headings down. An H1 (`#`) in your file becomes H2 in the output. If you start with H3, it becomes H4 — which may be too deep.
