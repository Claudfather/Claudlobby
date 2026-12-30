"""#3399, 1c (#1286): no stored App tokens.

The composed gitconfig used to put `cache --timeout=3000` in front of the App
helper. Every bot on a host shares one cache, keyed by URL, so after one bot
pushed, another bot asking for the same repository was handed the first bot's
token, whatever App it belonged to. Now each git connection mints its own.

Real git, the real composed gitconfig, the real helper and real openssl; only
GitHub is fake: a curl stub that accepts a JWT only when it is signed with the
App's current key and names that App, and answers with a token naming the
installation. All bots share one HOME, cache folder and temp folder, as bots
on one host do. No token value is written by the fake.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

import claudlobby.composer as comp
from claudlobby.config import BotConfig, FleetConfig, GithubAppConfig
from tests.conftest import _write_exec, constructed_env, git_isolation_env, make_paths

REPO = "OrgA/shared.git"

# name -> (App id, installation id). f1-a and f1-b are two bots of one fleet
# with different Apps; f2-c is a bot of a second fleet with its own App.
BOTS = {"f1-a": ("1001", "2001"), "f1-b": ("1002", "2002"), "f2-c": ("1003", "2003")}

FAKE_GITHUB = r"""#!/bin/bash
# Fake api.github.com for the helper's one call: POST access_tokens.
out="" cfg="" url="" prev=""
for a in "$@"; do
  case "$prev" in -o) out="$a";; --config) cfg="$a";; esac
  case "$a" in https://*) url="$a";; esac
  prev="$a"
done
b64d() {
  local s="${1//-/+}"; s="${s//_//}"
  case $(( ${#s} % 4 )) in 2) s="$s==";; 3) s="$s=";; esac
  printf '%s' "$s" | openssl base64 -d -A
}
inst="${url#*/app/installations/}"; inst="${inst%%/*}"
jwt="$(sed -n 's/^header = "Authorization: Bearer \(.*\)"$/\1/p' "$cfg")"
IFS=. read -r h p s <<<"$jwt"
read -r app pub < "$FAKE_GH/apps/$inst" || { printf '{}' > "$out"; printf '404'; exit 0; }
b64d "$s" > "$FAKE_GH/sig.bin"
if [ "$(b64d "$p" | jq -r .iss)" = "$app" ] \
   && printf '%s' "$h.$p" | openssl dgst -sha256 -verify "$pub" -signature "$FAKE_GH/sig.bin" >/dev/null 2>&1; then
  n=$(( $(cat "$FAKE_GH/count" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$FAKE_GH/count"
  echo "installation=$inst mint=$n" >> "$FAKE_GH/requests.log"
  printf '{"token":"ghs_I%sN%s"}' "$inst" "$n" > "$out"
  printf '201'
else
  echo "installation=$inst refused" >> "$FAKE_GH/requests.log"
  printf '{"message":"A JSON web token could not be decoded"}' > "$out"
  printf '401'
fi
"""


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    """Real throwaway RSA keys: one per App, plus a replacement for f1-a."""
    d = tmp_path_factory.mktemp("app-keys")
    out = {}
    for name in [*BOTS, "f1-a-new"]:
        key, pub = d / f"{name}.pem", d / f"{name}.pub"
        subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True)
        subprocess.run(["openssl", "rsa", "-in", str(key), "-pubout", "-out", str(pub)],
                       check=True, capture_output=True)
        out[name] = (key, pub)
    return out


@pytest.fixture
def host(tmp_path, keys, monkeypatch):
    """One host: a shared HOME with the owner's storing helper, a fake GitHub,
    and one composed gitconfig, key and environment per bot."""
    home, xdg, tmp = tmp_path / "home", tmp_path / "xdg", tmp_path / "tmp"
    fake, stub = tmp_path / "fake-github", tmp_path / "bin"
    for d in (home, xdg, tmp, fake / "apps", stub):
        d.mkdir(parents=True)
    _write_exec(stub / "curl", FAKE_GITHUB)
    owner_store = tmp_path / "owner-store"
    owner_cfg = home / ".gitconfig"
    owner_cfg.write_text(
        "[user]\n\temail = owner@example.com\n"
        f"[credential]\n\thelper = store --file={owner_store}\n"
    )
    monkeypatch.setattr(comp, "_operator_gitconfig", lambda: owner_cfg)
    real_gh = tmp_path / "real-gh"
    real_gh.mkdir()
    _write_exec(real_gh / "gh", '#!/bin/bash\nprintf "%s" "$GH_TOKEN"\n')

    bots = {}
    for name, (app, inst) in BOTS.items():
        bot = BotConfig(bot_id=name, name=name, expertise=["eng"], github_app=GithubAppConfig())
        bot_dir = tmp_path / "bots" / name
        (bot_dir / "tools").mkdir(parents=True)
        cfg = bot_dir / ".gitconfig"
        cfg.write_text(comp.compose_bot_gitconfig(bot, make_paths(tmp_path)))
        fleet = FleetConfig(manager=name, name=name[:2], service_prefix="p", bots={name: bot})
        _write_exec(bot_dir / "tools" / "gh",
                    comp.compose_tool_outputs(bot, fleet, make_paths(tmp_path), bot_dir)["gh"])
        key = bot_dir / "app-key.pem"
        shutil.copy(keys[name][0], key)
        (fake / "apps" / inst).write_text(f"{app} {keys[name][1]}\n")
        bots[name] = {
            "inst": inst,
            "key": key,
            "env": git_isolation_env(cfg, base=constructed_env(
                PATH=f"{bot_dir / 'tools'}:{stub}:{real_gh}:{os.environ['PATH']}",
                HOME=home, XDG_CACHE_HOME=xdg, TMPDIR=tmp,
                CLAUDLOBBY_ROOT=tmp_path, CLAUDLOBBY_NATIVE_DIR=make_paths(tmp_path).package.runtime_native,
                FAKE_GH=fake,
                GITHUB_APP_ID=app, GITHUB_APP_INSTALLATION_ID=inst, GITHUB_APP_PRIVATE_KEY_PATH=key,
            )),
        }
    yield {"bots": bots, "fake": fake, "owner_store": owner_store,
           "home": home, "xdg": xdg, "tmp": tmp}
    # Should the cache ever come back, stop the daemon it starts.
    subprocess.run(["git", "credential-cache", "exit"], env=bots["f1-a"]["env"], capture_output=True)


def _git_connect(bot) -> str:
    """What git does around one push: ask for a credential, then approve it."""
    ctx = f"protocol=https\nhost=github.com\npath={REPO}\n"
    r = subprocess.run(["git", "credential", "fill"], input=ctx + "\n", env=bot["env"],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    token = next(l[len("password="):] for l in r.stdout.splitlines() if l.startswith("password="))
    subprocess.run(["git", "credential", "approve"],
                   input=f"{ctx}username=x-access-token\npassword={token}\n\n",
                   env=bot["env"], capture_output=True, text=True, timeout=60, check=True)
    return token


def _gh(bot) -> str:
    r = subprocess.run(["gh", "pr", "list"], env=bot["env"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout


def _owns(token: str, bot) -> bool:
    return token.startswith(f"ghs_I{bot['inst']}N")


@pytest.mark.parametrize("order", [["f1-a", "f1-b", "f2-c"], ["f2-c", "f1-b", "f1-a"]])
def test_each_bot_gets_its_own_apps_token_for_the_same_repository(host, order):
    bots = host["bots"]
    seen = set()
    for name in order + order:
        token = _git_connect(bots[name])
        assert _owns(token, bots[name]), name
        assert token not in seen, name
        seen.add(token)
    # Every connection reached GitHub; none was answered from a store.
    log = (host["fake"] / "requests.log").read_text().splitlines()
    assert len(log) == 2 * len(order) and not any("refused" in l for l in log)


def test_unconfigured_app_stops_git_before_the_next_helper(host):
    env = {k: v for k, v in host["bots"]["f1-a"]["env"].items() if not k.startswith("GITHUB_APP_")}
    # A prompt refusal alone would also exit nonzero. Catch fall-through directly.
    fallback = 'credential.helper=!echo consulted > "$HOME/fallback"'
    result = subprocess.run(["git", "-c", fallback, "credential", "fill"],
                            input=f"protocol=https\nhost=github.com\npath={REPO}\n\n",
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode != 0 and "GITHUB_APP_ID" in result.stderr
    assert "password=" not in result.stdout + result.stderr
    assert not (host["home"] / "fallback").exists()


def test_a_replaced_key_counts_at_the_next_git_and_gh_call(host, keys):
    bot = host["bots"]["f1-a"]
    first = _git_connect(bot)
    assert _owns(first, bot)
    # The owner replaces the App's key: GitHub now accepts only the new one,
    # and the bot's key file holds it.
    (host["fake"] / "apps" / bot["inst"]).write_text(f"{BOTS['f1-a'][0]} {keys['f1-a-new'][1]}\n")
    shutil.copy(keys["f1-a-new"][0], bot["key"])
    after_git, after_gh = _git_connect(bot), _gh(bot)
    assert _owns(after_git, bot) and after_git != first
    assert _owns(after_gh, bot) and after_gh not in (first, after_git)
    assert not any("refused" in l for l in (host["fake"] / "requests.log").read_text().splitlines())


def test_no_token_reaches_the_owners_store_or_the_disk(host):
    for name in BOTS:
        bot = host["bots"][name]
        _git_connect(bot)
        assert "ghs_" not in Path(bot["env"]["GIT_CONFIG_GLOBAL"]).read_text()
    assert not host["owner_store"].exists(), "the owner's storing helper received a token"
    for top in (host["home"], host["xdg"], host["tmp"], host["fake"]):
        for f in top.rglob("*"):
            if f.is_file():
                assert b"ghs_" not in f.read_bytes(), f
