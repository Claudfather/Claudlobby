"""Whose GitHub login a bot uses, for each owner of repositories (#3402).

A bot reaches GitHub through ``gh`` and ``git``. The ``github`` line of its ``connectors:`` can name one login for
both, and others for some owners. Without that the older settings count, ``github_app:`` and ``git_credentials:``,
which can give the two different ones. Whatever composes, checks or shows a login asks here, and for the line it is
also here that both are told their login (``git_addresses``, ``git_part``, ``gh_part``).

A login never stands in for another. When one fails, the command fails.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import shlex

#: What gh takes before any other login, in its order.
GH_VARIABLES = ("GH_TOKEN", "GITHUB_TOKEN")
#: What GitHub wants beside a token. It ignores the name.
TOKEN_USER = "x-access-token"


@dataclass(frozen=True)
class Login:
    """This ``computer``'s own sign-in, the team's GitHub ``app``, or a saved ``key``."""

    kind: str
    key: str = ""  # the name of the variable that has it


COMPUTER, APP = Login("computer"), Login("app")


@dataclass(frozen=True)
class Logins:
    """The ``usual`` login, and that of each owner who has one of their own."""

    usual: Login
    owners: dict[str, Login] = field(default_factory=dict)

    @property
    def apart(self) -> dict[str, Login]:
        """The owners whose login isn't the usual one, by name."""
        return {owner: login for owner, login in sorted(self.owners.items()) if login != self.usual}

    @property
    def plain(self) -> bool:
        """Whether every owner gets this computer's sign-in."""
        return self.usual == COMPUTER and not self.apart

    def has(self, login: Login) -> bool:
        return login in (self.usual, *self.apart.values())

    @property
    def keys(self) -> dict[str, str]:
        """The names of the saved keys among them, by owner, with ``*`` for the usual login."""
        return {owner: login.key for owner, login in {"*": self.usual, **self.apart}.items() if login.key}


def named(bot) -> Logins | None:
    """What the bot's ``github`` line names, or None when it names no login."""
    return next((Logins(entry.login, entry.owners) for entry in getattr(bot, "connectors", None) or ()
                 if getattr(entry, "login", None)), None)


def of_gh(bot) -> Logins:
    """What the bot's ``gh`` signs in with. By the older settings a value in one of ``GH_VARIABLES`` comes before it."""
    return named(bot) or Logins(APP if getattr(bot, "github_app", None) else COMPUTER)


def of_git(bot) -> Logins:
    """What the bot's ``git`` signs in with."""
    if (line := named(bot)) is not None:
        return line
    app, keys = getattr(bot, "github_app", None), getattr(bot, "git_credentials", None) or {}
    owners = dict.fromkeys(app.orgs, APP) if app else {}
    return Logins(APP if app and app.host_generic else COMPUTER, owners | {org: Login("key", key) for org, key in keys.items()})


def uses_app(bot) -> bool:
    """Whether the bot signs in as the team's GitHub App for any owner, and so needs its three values."""
    return of_gh(bot).has(APP) or of_git(bot).has(APP)


def key_for(owner: str) -> str:
    """What a key of ``Logins.keys`` is for."""
    return "GitHub login of the bot" + ("" if owner == "*" else f" for {owner}")


# ----------------------------------------------------------------------
# What the line gives a bot
# ----------------------------------------------------------------------


def _missing(key: str, owner: str, fleet: str) -> str:
    """What a bot reads when a saved key has no value, as one word of a shell."""
    return shlex.quote(f"{key} has no value here, and it is the GitHub login of this bot{f' for {owner}' if owner else ''}. "
                       f"A person sets it with: claudlobby --fleet {shlex.quote(fleet)} connector keys set {key}")


def spelt(owner: str) -> tuple[str, ...]:
    """How git is told an owner: as the settings write the name, and in small letters. GitHub and gh take capitals and small
    letters for the same, git doesn't."""
    return tuple(dict.fromkeys((owner, owner.lower())))


def _ways(host: str) -> tuple[str, ...]:
    """The ways to write an address there, HTTPS first."""
    return f"https://{host}/", f"git@{host}:", f"ssh://git@{host}/"


#: The last is GitHub's own for a network that lets nothing but port 443 out.
GITHUB = (*_ways("github.com"), _ways("ssh.github.com:443")[-1])
_GIST = _ways("gist.github.com")


def git_addresses(logins: Logins) -> str:
    """The part of a bot's gitconfig that says how GitHub is reached. A token works over HTTPS alone, so where one signs in,
    every address becomes HTTPS. For an owner with this computer's sign-in beside another usual login it stays as it is.

    It stands before the person's own config, which can turn HTTPS into SSH, and the person's key would sign in there. Git
    takes the longest prefix that fits, and of two that are as long the first. The computer's system-wide config comes before
    this one, so ``config validate`` names such a line there, and a longer one anywhere.
    """
    def rewrite(target: str, addresses) -> str:
        return f'\n[url "{target}"]\n' + "".join(
            f"\t{setting} = {address}\n" for address in addresses for setting in ("insteadOf", "pushInsteadOf"))

    out = "".join(rewrite(ways[0], ways) for ways in (GITHUB, _GIST) if logins.usual != COMPUTER)
    for owner, login in logins.apart.items():
        for name in spelt(owner):
            ways = [f"{way}{name}/" for way in GITHUB]
            out += "".join(rewrite(way, [way]) for way in ways) if login == COMPUTER else rewrite(ways[0], ways)
    return out


def git_part(logins: Logins, fleet: str, *, app_helper: str, gh: str | None) -> str:
    """The part of a bot's gitconfig that signs in to GitHub, to stand after the person's own config.

    Git asks its helpers in the order they are written, and an empty one takes away those before it. So the section of each
    owner, and that of a usual login other than this computer's, begins with an empty one: no other login answers there.

    This computer's sign-in, when it is the usual one, is whatever the person's git has, SSH included, and ``gh`` last. For
    an owner beside another usual login it is that of ``gh``, or SSH where the address says so.
    """
    def helper(owner: str, login: Login) -> str:
        if login == APP:
            return app_helper
        if login == COMPUTER and gh:
            return f"!env -u GH_TOKEN -u GITHUB_TOKEN {gh} auth git-credential"
        if login == COMPUTER:
            no_gh = shlex.quote(f"This computer had no gh when this bot was set up, and its sign-in is the GitHub login of "
                                f"this bot for {owner}. A person installs gh, then updates the team")
            script = f'f() {{ if [ "$1" = get ]; then echo quit=1; echo {no_gh} >&2; fi; }}; f'
        else:
            script = (f'f() {{ case "$1" in get) if [ -n "${login.key}" ]; then echo username={TOKEN_USER}; '
                      f'echo "password=${login.key}"; '
                      f"else echo quit=1; echo {_missing(login.key, owner, fleet)} >&2; fi ;; "
                      f"erase) echo 'GitHub refused {login.key}, the login of this bot{f' for {owner}' if owner else ''}' >&2 ;; "
                      "esac; }; f")
        return '"!' + script.replace("\\", r"\\").replace('"', r'\"') + '"'

    def section(address: str, owner: str, login: Login) -> str:
        return f'\n[credential "https://{address}"]\n\thelper =\n\thelper = {helper(owner, login)}\n'

    if logins.usual != COMPUTER:
        out = section("github.com", "", logins.usual) + section("gist.github.com", "", logins.usual)
    else:
        out = (f'\n# After what this computer has for git already.\n[credential "https://github.com"]\n'
               f'\thelper = {helper("", COMPUTER)}\n' if gh else "")
    return out + "".join(section(f"github.com/{name}", owner, login)
                         for owner, login in logins.apart.items() for name in spelt(owner))


#: Mints a token for one call, or ends it: gh's own sign-in would be another identity.
MINT = """if ! GH_TOKEN="$("$CLAUDLOBBY_NATIVE_DIR/mint-github-token.sh")"; then
    printf 'gh (App wrapper): mint failed — refusing to fall through to another identity; see stderr above\\n' >&2
    exit 1
fi
export GH_TOKEN
"""


def gh_part(logins: Logins, fleet: str) -> str:
    """The part of a bot's ``gh`` wrapper that gives a call its login. Whose repository a call is about is asked only where
    that makes a difference, and a call for which it can't be told doesn't run."""
    def use(owner: str, login: Login) -> str:
        if login == APP:
            return MINT
        if login == COMPUTER:
            return "unset GH_TOKEN GITHUB_TOKEN\n"
        return (f'if [ -z "${{{login.key}:-}}" ]; then\n'
                f"    printf 'gh (bot wrapper): %s\\n' {_missing(login.key, owner, fleet)} >&2\n"
                f'    exit 1\nfi\nexport GH_TOKEN="${login.key}"\n')

    about = "# The login that the bot's `github` line names. One from elsewhere, such as GH_TOKEN, doesn't count.\n"
    if not logins.apart:
        return about + use("", logins.usual)
    return about + """if ! _owner="$(python3 -S -E -B "${CLAUDLOBBY_NATIVE_DIR:-}/gh-command.py" owner "$@")"; then
    printf 'gh (bot wrapper): it could not be told whose repository this is about, so nothing ran; see above\\n' >&2
    exit 1
fi
case "$_owner" in
""" + "".join(f"{owner.lower() or '*'})\n{use(owner, login)};;\n"
              for owner, login in (*logins.apart.items(), ("", logins.usual))) + "esac\n"
