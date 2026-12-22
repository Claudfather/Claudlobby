"""App-auth P3 (#1273): github_app config parsing + composed gitconfig routing.

Compose-text pins in the house pin-per-property style (a reorder breaks
routing SILENTLY — git takes the first helper that answers), plus behavioral
runs through REAL `git credential fill` with an on-disk counting stub helper
(no crypto, no network: the stub stands where `claudlobby/_runtime_scripts/git-credential-github-app`
is baked, exactly as a fleet checkout would place it).
"""

import os
import subprocess
from pathlib import Path

import pytest

import claudlobby.composer as comp
from claudlobby.config import (
    BotConfig,
    FleetConfig,
    GithubAppConfig,
    GitProject,
    _merge_github_app,
    _parse_github_app,
)
from tests.conftest import _write_exec, git_isolation_env, make_paths
from dataclasses import replace


def _fleet(bot):
    return FleetConfig(manager="worker", name="t", service_prefix="p", bots={"worker": bot})


def _bare_bot():
    return BotConfig(bot_id="b", name="b", expertise=["eng"])


def _shim_on_disk(tmp_path):
    """Compose the shim for an App bot and place it executable on disk."""
    bot = _app_bot()
    shim_dir = tmp_path / "tools"
    shim_dir.mkdir()
    outputs = comp.compose_tool_outputs(bot, _fleet(bot), make_paths(tmp_path), tmp_path)
    _write_exec(shim_dir / "gh", outputs["gh"])
    return shim_dir


def _app_bot(creds=None, **app_kwargs):
    return BotConfig(
        bot_id="worker",
        name="worker",
        expertise=["eng"],
        git_credentials=creds or {},
        github_app=GithubAppConfig(**app_kwargs),
    )


class TestGithubAppParsing:
    def test_bot_tier_merges_over_fleet_defaults_per_field(self):
        merged = _merge_github_app(
            {"slug": "fleet-app", "bot_user_id": 11, "orgs": ["OrgA"]},
            {"bot_user_id": 22},
            bot_name="w",
        )
        assert (merged.slug, merged.bot_user_id, merged.orgs) == (
            "fleet-app",
            22,
            ["OrgA"],
        )

    def test_enabled_false_at_bot_tier_disables_a_fleet_default(self):
        assert (
            _merge_github_app({"slug": "fleet-app"}, {"enabled": False}, bot_name="w")
            is None
        )

    def test_enabled_requires_a_real_yaml_boolean(self):
        with pytest.raises(ValueError, match="arming knob"):
            _parse_github_app({"enabled": "tue"}, where="bot 'w'")

    def test_bot_user_id_must_be_a_positive_int(self):
        with pytest.raises(ValueError, match="BOT USER id"):
            _parse_github_app({"bot_user_id": True}, where="bot 'w'")
        with pytest.raises(ValueError, match="BOT USER id"):
            _parse_github_app({"bot_user_id": "123"}, where="bot 'w'")

    def test_org_with_slash_is_rejected(self):
        with pytest.raises(ValueError, match="org-scoped"):
            _parse_github_app({"orgs": ["Org/repo"]}, where="fleet defaults")

    def test_unknown_key_and_bad_slug_are_rejected(self):
        with pytest.raises(ValueError, match="unknown key"):
            _parse_github_app({"slugg": "x"}, where="bot 'w'")
        with pytest.raises(ValueError, match="URL slug"):
            _parse_github_app({"slug": "My App"}, where="bot 'w'")

    def test_absent_is_none_not_an_error(self):
        assert _merge_github_app(None, None, bot_name="w") is None

    def test_org_with_config_metacharacters_is_rejected(self):
        # Consensus #1283-review finding: an org value lands UNESCAPED in
        # gitconfig subsection headers and insteadOf values, so a quote or
        # newline is a config-injection sink (ceiling: composed core.sshCommand
        # = RCE). Only a real GitHub login charset may pass.
        for bad in ('x"', "x\n[core]", "x y", "-lead", "trail-"):
            with pytest.raises(ValueError, match="valid GitHub org name"):
                _parse_github_app({"orgs": [bad]}, where="bot 'w'")

    def test_duplicate_orgs_are_deduped(self):
        merged = _merge_github_app({"orgs": ["OrgA", "OrgA", "OrgB"]}, None, bot_name="w")
        assert merged.orgs == ["OrgA", "OrgB"]


class TestGithubAppComposedText:
    def _render(self, tmp_path, monkeypatch, bot):
        monkeypatch.setattr(comp, "_resolve_gh_executable", lambda: "/usr/bin/gh")
        monkeypatch.setattr(
            comp, "_operator_gitconfig", lambda: tmp_path / "user.gitconfig"
        )
        return comp.compose_bot_gitconfig(bot, make_paths(tmp_path))

    def test_pat_org_section_precedes_the_app_block(self, tmp_path, monkeypatch):
        out = self._render(
            tmp_path, monkeypatch, _app_bot(creds={"OrgA": "ORG_A_PAT"})
        )
        assert out.index('github.com/OrgA"') < out.index("git-credential-github-app")

    def test_nothing_stores_an_app_token(self, tmp_path, monkeypatch):
        # #3399, 1c (#1286): a `cache` layer kept tokens per URL for every bot
        # on the host, so one bot could be handed another App's token. Each
        # App section now names the App helper and nothing else.
        for orgs in ([], ["OrgA", "OrgB"]):
            out = self._render(tmp_path, monkeypatch, _app_bot(orgs=orgs))
            sections = out.split("[credential ")[1:]
            app_sections = [s for s in sections if "git-credential-github-app" in s]
            assert len(app_sections) == max(len(orgs), 1)
            for s in app_sections:
                helpers = [l.strip() for l in s.splitlines() if l.strip().startswith("helper")]
                assert len(helpers) == 1 and helpers[0].endswith("git-credential-github-app"), s

    def test_app_helper_is_a_baked_absolute_path(self, tmp_path, monkeypatch):
        out = self._render(tmp_path, monkeypatch, _app_bot())
        assert str(make_paths(tmp_path).lib / "git-credential-github-app") in out
        assert "$CLAUDLOBBY_ROOT" not in out, "gitconfig files do not expand env vars"

    def test_app_block_scoped_per_org_when_orgs_declared(self, tmp_path, monkeypatch):
        out = self._render(tmp_path, monkeypatch, _app_bot(orgs=["OrgB", "OrgA"]))
        assert '[credential "https://github.com/OrgA"]' in out
        assert '[credential "https://github.com/OrgB"]' in out
        # No host-generic App section when scoped.
        assert out.count("git-credential-github-app") == 2

    def test_host_generic_app_suppresses_the_gh_fallback(self, tmp_path, monkeypatch):
        out = self._render(tmp_path, monkeypatch, _app_bot())
        assert "auth git-credential" not in out, (
            "for a host-generic App, gh could only answer after an App-helper "
            "failure — a silent operator-identity substitution"
        )

    def test_org_scoped_app_keeps_the_gh_fallback(self, tmp_path, monkeypatch):
        out = self._render(tmp_path, monkeypatch, _app_bot(orgs=["OrgA"]))
        assert "auth git-credential" in out

    def test_host_generic_app_identity_is_global(self, tmp_path, monkeypatch):
        # No orgs → the whole host is the App → identity is a global [user],
        # AFTER the include (later-wins).
        both = self._render(
            tmp_path, monkeypatch, _app_bot(slug="my-app", bot_user_id=42)
        )
        assert 'name = "Worker"' in both
        assert "email = 42+my-app[bot]@users.noreply.github.com" in both
        assert both.index("[include]") < both.index("[user]")
        for partial in (dict(slug="my-app"), dict(bot_user_id=42)):
            out = self._render(tmp_path, monkeypatch, _app_bot(**partial))
            assert "[user]" not in out, partial

    def test_org_scoped_app_identity_is_per_org_includeif(self, tmp_path, monkeypatch):
        # #1300: orgs + identity → the [user] block is NOT global; it is pulled
        # in by a per-org includeIf keyed on the repo remote, so a multi-org bot
        # keeps the operator identity on non-App repos.
        out = self._render(
            tmp_path,
            monkeypatch,
            _app_bot(slug="my-app", bot_user_id=42, orgs=["OrgA", "OrgB"]),
        )
        assert "[user]" not in out, "org-scoped identity must not emit a global [user]"
        # All three remote spellings per org (https + scp-ssh + ssh-url), since
        # hasconfig matches the raw remote url, not the insteadOf rewrite.
        for org in ("OrgA", "OrgB"):
            for url in (
                f"https://github.com/{org}/**",
                f"git@github.com:{org}/**",
                f"ssh://git@github.com/{org}/**",
            ):
                assert f'includeIf "hasconfig:remote.*.url:{url}"' in out, url
        assert f"path = ./{comp.GH_APP_IDENTITY_FILENAME}" in out

    def test_identity_fragment_written_only_for_org_scoped_identity(self, tmp_path):
        from claudlobby.composer import compose_bot_gitconfig_app_identity as frag

        # org-scoped identity → fragment with the [user] block
        f = frag(_app_bot(slug="my-app", bot_user_id=42, orgs=["OrgA"]))
        assert f and 'name = "Worker"' in f
        # host-generic identity → None (identity is inline/global, no fragment)
        assert frag(_app_bot(slug="my-app", bot_user_id=42)) is None
        # no identity → None
        assert frag(_app_bot(orgs=["OrgA"])) is None

    def test_ssh_rewrite_scoping(self, tmp_path, monkeypatch):
        scoped = self._render(tmp_path, monkeypatch, _app_bot(orgs=["OrgA"]))
        assert "insteadOf = git@github.com:OrgA/" in scoped
        assert "insteadOf = git@github.com:\n" not in scoped
        generic = self._render(tmp_path, monkeypatch, _app_bot())
        assert "insteadOf = git@github.com:\n" in generic

    def test_bot_conf_gate_and_path_prepend(self, tmp_path, monkeypatch):
        from tests.conftest import install_real_template

        install_real_template(tmp_path)
        bot = _app_bot()
        fleet = _fleet(bot)
        conf = comp.compose_bot_conf(bot, fleet, make_paths(tmp_path))
        assert "GIT_CONFIG_GLOBAL" in conf
        assert 'export PATH="$BOT_DIR/tools:$PATH"' in conf
        bare = _bare_bot()
        conf2 = comp.compose_bot_conf(bare, fleet, make_paths(tmp_path))
        assert "GIT_CONFIG_GLOBAL" not in conf2
        assert 'export PATH="$BOT_DIR/tools:$PATH"' in conf2  # every bot's gh is the wrapper

    def test_non_declaring_bot_composes_nothing_new(self, tmp_path, monkeypatch):
        # The dormancy pin: without github_app, the composed gitconfig for a
        # git_credentials bot carries not one App-flavored byte.
        out = self._render(tmp_path, monkeypatch,
            BotConfig(
                bot_id="w",
                name="w",
                expertise=["eng"],
                git_credentials={"OrgA": "ORG_A_PAT"},
            ),
        )
        for token in ("github-app", "insteadOf", "[user]"):
            assert token not in out, token
        bare = _bare_bot()
        assert comp.compose_bot_gitconfig(bare, make_paths(tmp_path)) is None


class TestPathAudit:
    def test_composed_gitconfig_passes_the_l2_emitted_path_scan(self, tmp_path, monkeypatch):
        # S6 regression pin: the App helper is baked as an absolute path into
        # the composed .gitconfig; audit_bot_paths (the deny-by-default L2
        # emitted-path guard) must accept it exactly as it accepts the two
        # pre-existing baked absolutes (operator include, resolved gh). A
        # fleet-shaped absolute that did NOT resolve inside the fleet root
        # would FAIL generate.
        from claudlobby import path_audit

        monkeypatch.setattr(comp, "_resolve_gh_executable", lambda: "/usr/bin/gh")
        monkeypatch.setattr(comp, "_operator_gitconfig", lambda: tmp_path / "user.gitconfig")
        bot = _app_bot(orgs=["OrgA"])
        bot_dir = make_paths(tmp_path).runtime_bots / "worker"
        bot_dir.mkdir(parents=True)
        (bot_dir / ".gitconfig").write_text(
            comp.compose_bot_gitconfig(bot, make_paths(tmp_path))
        )
        findings = path_audit.audit_bot_paths(bot, _fleet(bot), make_paths(tmp_path))
        gitconfig_findings = [f for f in findings if ".gitconfig" in str(f.file)]
        assert gitconfig_findings == [], [str(f) for f in gitconfig_findings]


class TestGhShim:
    def test_only_an_app_bots_wrapper_mints(self, tmp_path):
        bot = _app_bot()
        fleet = _fleet(bot)
        outputs = comp.compose_tool_outputs(bot, fleet, make_paths(tmp_path), tmp_path)
        assert "mint-github-token.sh" in outputs["gh"]
        assert "exec" in outputs["gh"]
        bare = _bare_bot()
        assert "mint-github-token.sh" not in comp.compose_tool_outputs(bare, fleet, make_paths(tmp_path), tmp_path)["gh"]

    def test_shim_mints_and_execs_the_real_gh(self, tmp_path):
        # Behavioral: run the composed shim with a stub mint CLI (via
        # CLAUDLOBBY_ROOT) and a fake real-gh further down PATH.
        shim_dir = _shim_on_disk(tmp_path)
        (tmp_path / "lib").mkdir()
        _write_exec(
            tmp_path / "lib" / "mint-github-token.sh",
            "#!/bin/bash\nprintf 'ghs_SHIMMINT'\n",
        )
        real_dir = tmp_path / "real-bin"
        real_dir.mkdir()
        _write_exec(
            real_dir / "gh",
            '#!/bin/bash\nprintf "%s|%s" "$GH_TOKEN" "$*"\n',
        )
        r = subprocess.run(
            [str(shim_dir / "gh"), "pr", "list"],
            env={
                "PATH": f"{shim_dir}:{real_dir}:{os.environ['PATH']}",
                "CLAUDLOBBY_ROOT": str(tmp_path),
                "CLAUDLOBBY_NATIVE_DIR": str(tmp_path / "lib"),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 0, r.stderr
        assert r.stdout == "ghs_SHIMMINT|pr list"

    @pytest.mark.parametrize("args", [["pr", "list"], ["issue", "create", "-t", "T", "-b", "x"]])
    def test_shim_is_loud_when_mint_fails(self, tmp_path, args):
        """A failed login is the one thing that stops a call, a signed post included."""
        shim_dir = _shim_on_disk(tmp_path)
        (tmp_path / "lib").mkdir()
        _write_exec(tmp_path / "lib" / "mint-github-token.sh", "#!/bin/bash\nexit 1\n")
        real_dir = tmp_path / "real-bin"
        real_dir.mkdir()
        _write_exec(real_dir / "gh", f"#!/bin/bash\ntouch {tmp_path}/gh-ran\n")
        _write_exec(tmp_path / "lib" / "gh-post.sh", f"#!/bin/bash\ntouch {tmp_path}/gh-ran\n")
        r = subprocess.run(
            [str(shim_dir / "gh"), *args],
            env={
                "PATH": f"{shim_dir}:{real_dir}:{os.environ['PATH']}",
                "CLAUDLOBBY_ROOT": str(tmp_path),
                "CLAUDLOBBY_NATIVE_DIR": str(tmp_path / "lib"),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r.returncode == 1
        assert "refusing to fall through" in r.stderr
        assert not (tmp_path / "gh-ran").exists()


class TestGithubAppRoutingResolvesForReal:
    """Real `git credential fill` against the composed file; the App helper is
    an on-disk COUNTING stub standing exactly where the composer bakes it."""

    def _composed(self, tmp_path, monkeypatch, bot, app_body=None, fleet_name=None):
        lib = tmp_path / "lib"
        lib.mkdir(exist_ok=True)
        _write_exec(
            lib / "git-credential-github-app",
            app_body
            or (
                "#!/bin/bash\n"
                'printf "x" >> "$APP_STUB_LOG"\n'
                "printf 'username=x-access-token\\npassword=ghs_APPSTUB\\n'\n"
            ),
        )
        gh_stub = tmp_path / "gh-stub"
        _write_exec(
            gh_stub,
            "#!/bin/bash\n"
            '[ "$1" = "auth" ] || exit 0\n'
            'printf "x" >> "$GH_STUB_LOG"\n'
            "printf 'username=u\\npassword=HOST_DEFAULT\\n'\n",
        )
        user_cfg = tmp_path / "user.gitconfig"
        user_cfg.write_text("[user]\n\tname = Operator\n\temail = operator@example.com\n")
        monkeypatch.setattr(comp, "_resolve_gh_executable", lambda: str(gh_stub))
        monkeypatch.setattr(comp, "_operator_gitconfig", lambda: user_cfg)
        cfg = tmp_path / "composed.gitconfig"
        paths = make_paths(tmp_path)
        paths = replace(paths, package=replace(paths.package, native=lib))
        cfg.write_text(comp.compose_bot_gitconfig(bot, paths, fleet_name))
        return cfg

    def _env(self, tmp_path, cfg, extra=None):
        return {
            **os.environ,
            **(extra or {}),
            "GIT_CONFIG_GLOBAL": str(cfg),
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "APP_STUB_LOG": str(tmp_path / "app-calls.log"),
            "GH_STUB_LOG": str(tmp_path / "gh-calls.log"),
        }

    def _fill(self, tmp_path, cfg, path, extra=None):
        return subprocess.run(
            ["git", "credential", "fill"],
            input=f"protocol=https\nhost=github.com\npath={path}\n\n",
            env=self._env(tmp_path, cfg, extra),
            capture_output=True,
            text=True,
        )

    @staticmethod
    def _password(r):
        for line in r.stdout.splitlines():
            if line.startswith("password="):
                return line.removeprefix("password=")
        return None

    def test_pat_org_wins_and_the_app_helper_is_never_consulted(
        self, tmp_path, monkeypatch
    ):
        cfg = self._composed(
            tmp_path,
            monkeypatch,
            _app_bot(creds={"OrgA": "ORG_A_PAT"}, orgs=["OrgA", "OrgB"]),
        )
        r = self._fill(tmp_path, cfg, "OrgA/repo.git", {"ORG_A_PAT": "PAT_SENTINEL"})
        assert self._password(r) == "PAT_SENTINEL"
        assert not (tmp_path / "app-calls.log").exists(), (
            "PAT-beats-App is by ORDER: the App helper must not even run"
        )

    def test_app_org_resolves_via_the_app_helper(self, tmp_path, monkeypatch):
        cfg = self._composed(
            tmp_path, monkeypatch, _app_bot(creds={"OrgA": "ORG_A_PAT"}, orgs=["OrgB"])
        )
        r = self._fill(tmp_path, cfg, "OrgB/repo.git", {"ORG_A_PAT": "PAT_SENTINEL"})
        assert self._password(r) == "ghs_APPSTUB"

    def test_host_generic_app_serves_everything(self, tmp_path, monkeypatch):
        cfg = self._composed(tmp_path, monkeypatch, _app_bot())
        r = self._fill(tmp_path, cfg, "AnyOrg/repo.git")
        assert self._password(r) == "ghs_APPSTUB"
        assert not (tmp_path / "gh-calls.log").exists()

    def test_app_identity_wins_over_the_operator_include(self, tmp_path, monkeypatch):
        cfg = self._composed(
            tmp_path, monkeypatch, _app_bot(slug="my-app", bot_user_id=42)
        )
        r = subprocess.run(
            ["git", "config", "--get", "user.email"],
            env=self._env(tmp_path, cfg),
            capture_output=True,
            text=True,
        )
        assert r.stdout.strip() == "42+my-app[bot]@users.noreply.github.com"

    def test_identity_less_app_keeps_the_operator_identity(self, tmp_path, monkeypatch):
        cfg = self._composed(tmp_path, monkeypatch, _app_bot())
        r = subprocess.run(
            ["git", "config", "--get", "user.email"],
            env=self._env(tmp_path, cfg),
            capture_output=True,
            text=True,
        )
        assert r.stdout.strip() == "operator@example.com"

    def test_per_org_identity_resolves_by_remote(self, tmp_path, monkeypatch):
        # #1300 killer test: with orgs:[OrgA] + identity, a repo whose remote is
        # OrgA authors with the App's email; a repo on any other remote authors as the
        # operator — the multi-org bot's exact requirement, proven through real
        # git config resolution (mirrors the mini feasibility check).
        bot = _app_bot(slug="my-app", bot_user_id=42, orgs=["OrgA"])
        cfg = self._composed(tmp_path, monkeypatch, bot)
        # The fragment must sit beside the composed gitconfig for the relative
        # includeIf to resolve — write it exactly as compose_bot would.
        from claudlobby.composer import (
            GH_APP_IDENTITY_FILENAME,
            compose_bot_gitconfig_app_identity,
        )

        (cfg.parent / GH_APP_IDENTITY_FILENAME).write_text(
            compose_bot_gitconfig_app_identity(bot)
        )
        # Every remote spelling of an App-org repo must author as the bot —
        # hasconfig matches the RAW remote url, so ssh-form (which the composed
        # insteadOf rewrites for TRANSPORT but not for hasconfig) must be matched
        # explicitly or it silently authors as the operator (#1302 review).
        cases = {
            "https": ("OrgA", "https://github.com/OrgA/x.git", "bot"),
            "scp-ssh": ("OrgA", "git@github.com:OrgA/x.git", "bot"),
            "ssh-url": ("OrgA", "ssh://git@github.com/OrgA/x.git", "bot"),
            "other": ("OtherOrg", "https://github.com/OtherOrg/x.git", "operator"),
            "prefix-bleed": ("OrgABar", "https://github.com/OrgABar/x.git", "operator"),
        }
        for name, (org, url, who) in cases.items():
            repo = tmp_path / f"repo-{name}"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "."], cwd=repo, check=True, env=self._env(tmp_path, cfg))
            subprocess.run(
                ["git", "remote", "add", "origin", url],
                cwd=repo, check=True, env=self._env(tmp_path, cfg),
            )
            email = subprocess.run(
                ["git", "config", "user.email"],
                cwd=repo, capture_output=True, text=True, env=self._env(tmp_path, cfg),
            ).stdout.strip()
            expected = (
                "42+my-app[bot]@users.noreply.github.com"
                if who == "bot"
                else "operator@example.com"
            )
            assert email == expected, f"{name} ({url}) -> {email}, expected {who}"

    @pytest.mark.parametrize("bot, authors", [
        # The App everywhere.
        (_app_bot(slug="my-app", bot_user_id=42),
         {"OrgA": "Worker <42+my-app[bot]@users.noreply.github.com>",
          "OrgB": "Worker <42+my-app[bot]@users.noreply.github.com>"}),
        # The App in one org and the owner's login in another.
        (_app_bot(slug="my-app", bot_user_id=42, orgs=["OrgA"], creds={"OrgB": "ORG_B_PAT"}),
         {"OrgA": "Worker <42+my-app[bot]@users.noreply.github.com>",
          "OrgB": "Operator <operator@example.com>"}),
        # The owner's login only.
        (BotConfig(bot_id="worker", name="worker", expertise=["eng"],
                   git_credentials={"OrgA": "ORG_A_PAT"}),
         {"OrgA": "Operator <operator@example.com>",
          "OrgB": "Operator <operator@example.com>"}),
        # A bot with git projects, whose copies keep <bot>@<fleet>.invalid.
        (BotConfig(bot_id="worker", name="worker", expertise=["eng"],
                   projects=(GitProject("site", github="OrgA/site"),)),
         {"OrgA": "Worker <worker@team.invalid>"}),
        # Its own name, with a character git would read as the end of the name.
        (replace(_app_bot(slug="my-app", bot_user_id=42), name='Jo "J" \\ #1'),
         {"OrgA": 'Jo "J" \\ #1 <42+my-app[bot]@users.noreply.github.com>'}),
    ], ids=["app", "app-and-owner", "owner", "project-copy", "quoted-name"])
    def test_a_commit_is_authored_by_the_login_its_repository_uses(
        self, tmp_path, monkeypatch, bot, authors
    ):
        """Step 7 of #3405, through real commits: the bot's name with the App's
        email where the App answers, and everywhere else the author it had."""
        cfg = self._composed(tmp_path, monkeypatch, bot, fleet_name="team")
        if fragment := comp.compose_bot_gitconfig_app_identity(bot):
            (cfg.parent / comp.GH_APP_IDENTITY_FILENAME).write_text(fragment)
        env = {k: v for k, v in self._env(tmp_path, cfg).items()
               if not k.startswith(("GIT_AUTHOR", "GIT_COMMITTER"))}
        for org, author in authors.items():
            repo = tmp_path / f"repo-{org}"
            for args in (
                ["init", "-q", str(repo)],
                ["-C", str(repo), "remote", "add", "origin", f"https://github.com/{org}/x.git"],
                ["-C", str(repo), "commit", "-q", "--allow-empty", "-m", "work"],
            ):
                subprocess.run(["git", *args], check=True, env=env, capture_output=True)
            made = subprocess.run(
                ["git", "-C", str(repo), "log", "-1", "--format=%an <%ae>|%cn <%ce>"],
                check=True, env=env, capture_output=True, text=True,
            ).stdout.strip()
            assert made == f"{author}|{author}", org

    def test_insteadof_rewrites_ssh_remotes(self, tmp_path, monkeypatch):
        cfg = self._composed(tmp_path, monkeypatch, _app_bot(orgs=["OrgB"]))
        r = subprocess.run(
            ["git", "ls-remote", "--get-url", "git@github.com:OrgB/x.git"],
            env=self._env(tmp_path, cfg),
            capture_output=True,
            text=True,
        )
        assert r.stdout.strip() == "https://github.com/OrgB/x.git"

    def test_failing_app_helper_stops_the_chain_loudly(self, tmp_path, monkeypatch):
        # The B2/D11 pin at the composed layer: quit=1 from the helper must
        # stop git dead — never a fall-through to the gh fallback.
        cfg = self._composed(
            tmp_path,
            monkeypatch,
            _app_bot(orgs=["OrgB"]),
            app_body=(
                "#!/bin/bash\n"
                'printf "x" >> "$APP_STUB_LOG"\n'
                "printf 'quit=1\\n'\n"
                "exit 1\n"
            ),
        )
        r = self._fill(tmp_path, cfg, "OrgB/repo.git")
        assert r.returncode != 0
        assert self._password(r) is None
        assert not (tmp_path / "gh-calls.log").exists(), (
            "git consulted the gh fallback after quit=1 — the silent "
            "operator-identity substitution D11 exists to stop"
        )
