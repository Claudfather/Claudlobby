"""Whose GitHub login a bot uses, for each owner of repositories (#3402).

A bot reaches GitHub through ``gh`` and ``git``. The ``github`` line of its ``connectors:`` can name one login for
both, and others for some owners. Without that the older settings count, ``github_app:`` and ``git_credentials:``,
which can give the two different ones. Whatever composes, checks or shows a login asks here, and for the line it is
also here that both are told their login (``git_addresses``, ``git_part``, ``gh_part``).

A login never stands in for another. When one fails, the command fails. That holds for a token that one ``gh`` call brings
itself too (``GH_TOKEN=$OTHER gh pr list``): it counts for that call, and the line's login for every other one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import shlex
import textwrap

#: What gh takes before any other login, in its order.
GH_VARIABLES = ("GH_TOKEN", "GITHUB_TOKEN")
#: What a bot's ``gh`` wrapper tells a ``gh`` inside a call: the token that it gave to that call, and the usual login's.
WRAPPER_VARIABLES = ("CLAUDLOBBY_GH_GIVEN", "CLAUDLOBBY_GH_USUAL")
#: What GitHub wants beside a token. It ignores the name.
TOKEN_USER = "x-access-token"
#: For the scripts that get an App's token: the bot's own three values count, and no App that was set up on this computer.
_ITS_OWN_APP = "CLAUDLOBBY_GITHUB_APP_CONF=/dev/null"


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


def _missing(key: str, whose: str, fleet: str) -> str:
    """``printf``'s words for a saved key without a value. ``key`` and ``whose`` are words of a shell already."""
    return ("'%s has no value here, and it is the GitHub login of this bot%s. A person sets it with: claudlobby --fleet %s "
            f"connector keys set %s\\n' {key} {whose} {shlex.quote(shlex.quote(fleet))} {key}")


def _whose(owner: str) -> str:
    """What ``_missing`` says after "this bot", as one word of a shell."""
    return shlex.quote(f" for {owner}" if owner else "")


def any_case(owner: str) -> str:
    """``owner`` as a pattern of a shell or of git that takes its capitals and small letters for the same, as GitHub does."""
    return "".join(f"[{letter.upper()}{letter.lower()}]" if letter.isalpha() else letter for letter in owner)


def _ways(host: str) -> tuple[str, ...]:
    """Ways to write an address there, HTTPS first."""
    return f"https://{host}/", f"git@{host}:", f"ssh://git@{host}/", f"ssh://git@{host}:22/", f"ssh://{host}/", f"{host}:"


#: The last two are for a network that lets nothing but port 443 out.
GITHUB = (*_ways("github.com"), *(_ways(host)[2] for host in ("ssh.github.com:443", "ssh.github.com")))
_GIST = _ways("gist.github.com")


def git_addresses() -> str:
    """The part of a bot's gitconfig that says how GitHub is reached: over HTTPS, for every owner. A token works there alone,
    and git would tell one owner's addresses from the others' only in the letters' case that they are written in.

    It stands before the person's own config, which can turn HTTPS into SSH, and the person's key would sign in there. Git
    takes the longest prefix that fits, and of two that are as long the first. The computer's system-wide config comes before
    this one, so ``config validate`` names such a line there, and a longer one anywhere.
    """
    return "".join(f'\n[url "{ways[0]}"]\n' + "".join(
        f"\t{setting} = {address}\n" for address in ways for setting in ("insteadOf", "pushInsteadOf"))
        for ways in (GITHUB, _GIST))


def git_part(logins: Logins, fleet: str, *, app_helper: str, gh: str | None) -> str:
    """The part of a bot's gitconfig that signs in to GitHub, to stand after the person's own config.

    Git asks its helpers in the order they are written, and an empty one takes away those before it, so no login but the
    line's answers. One helper answers for all owners and gets the address with its path: a section for one owner would
    count only in the letters' case that it is written in. This computer's sign-in is that of its ``gh``.

    When a helper ends a command git repeats the helper's text, so no finished sentence about a key stands in it.
    """
    no_value = _missing('"$2"', '"$4"', fleet)
    functions = {
        "stop": 'if [ "$1" = get ]; then echo quit=1; echo "$2" >&2; fi',
        "key": f'case "$1" in get) if [ -n "$3" ]; then echo username={TOKEN_USER}; echo "password=$3"; '
               f"else echo quit=1; printf {no_value} >&2; fi ;; "
               'erase) echo "GitHub refused $2, the login of this bot$4" >&2 ;; esac',
    }

    def answer(owner: str, login: Login) -> str:
        if login == APP:
            return f'{_ITS_OWN_APP} {shlex.quote(app_helper)} "$1"'
        if login == COMPUTER and gh:
            return f'env -u GH_TOKEN -u GITHUB_TOKEN {shlex.quote(gh)} auth git-credential "$1"'
        if login == COMPUTER:
            return ("stop \"$1\" 'This computer had no gh when this bot was set up, and its sign-in is the GitHub login of this "
                    f"bot'{_whose(owner)}'. A person installs gh, then updates the team'")
        inside = "" if login.key not in GH_VARIABLES or not logins.apart else (  # a call of gh, as in ``gh_part``
            '[ -n "${0}" ] && [ "${0}" != "${1}" ] || {0}="${2}"; '.format(login.key, *WRAPPER_VARIABLES))
        return f'{inside}key "$1" {login.key} "${login.key}" {_whose(owner)}'

    def section(host: str, owners: dict[str, Login]) -> str:
        script = answer("", logins.usual)
        if owners:
            script = (
                'path=; while read -r line; do case "$line" in path=*) path="${line#path=}" ;; esac; done; '
                f"printf 'protocol=https\\nhost={host}\\n\\n' | case \"$path/\" in "
                "./*|*/./*|*/../*) stop \"$1\" 'It is not clear whose repository an address with /./ or /../ is about. "
                "Write it without' ;; "
                + "".join(f"{any_case(owner)}/*) {answer(owner, login)} ;; " for owner, login in owners.items())
                + f"*) {script} ;; esac")
        script = "".join(f"{name}() {{ {does}; }}; " for name, does in functions.items() if f'{name} "$1"' in script) + (
            f"f() {{ {script}; }}; f")
        escaped = script.replace("\\", r"\\").replace('"', r'\"')
        return (f'\n[credential "https://{host}"]\n' + ("\tuseHttpPath = true\n" if owners else "")
                + f'\thelper =\n\thelper = "!{escaped}"\n')

    return section("github.com", logins.apart) + section("gist.github.com", {})


def mint(settings: str = "") -> str:
    """Mints a token for one call, or ends it: gh's own sign-in would be another identity. ``settings`` go to the script."""
    return f"""if ! GH_TOKEN="$({settings}"$CLAUDLOBBY_NATIVE_DIR/mint-github-token.sh")"; then
    printf 'gh (App wrapper): mint failed — refusing to fall through to another identity; see stderr above\\n' >&2
    exit 1
fi
export GH_TOKEN
"""


def gh_part(logins: Logins, fleet: str) -> str:
    """The part of a bot's ``gh`` wrapper that gives a call its login, unless the call brings a token itself. Whose
    repository a call is about is asked only where that makes a difference, and a call for which it can't be told doesn't run.

    The session has no other token than one that the line names (``bot.conf``). So when the usual login is the key
    ``GH_TOKEN``, one that a call brings by that name can't be told from it, and ``gh`` takes it before a ``GITHUB_TOKEN``. A
    ``gh`` that runs inside a call, as in an extension, can be about another owner. The token that this file gave to that call
    is not the bot's own nor one that is brought, so it is kept under a name of its own to be told apart, and so is the usual
    login where ``gh`` takes that from a variable."""
    usual = logins.usual.key if logins.usual.key in GH_VARIABLES else None
    given, kept = WRAPPER_VARIABLES

    def use(owner: str, login: Login) -> str:
        if login == APP:
            return mint(f"{_ITS_OWN_APP} ")
        if login == COMPUTER:
            return "unset GH_TOKEN GITHUB_TOKEN\n"
        held = kept if logins.apart and login.key == usual else login.key
        return (f'if [ -z "${{{held}:-}}" ]; then\n'
                f"    printf 'gh (bot wrapper): '{_missing(login.key, _whose(owner), fleet)} >&2\n"
                f'    exit 1\nfi\nexport GH_TOKEN="${held}"\n')

    about = "# The login that the bot's `github` line names. A token that the call brings itself counts instead, for this call.\n"
    brings = GH_VARIABLES[:GH_VARIABLES.index(usual)] if usual else GH_VARIABLES
    if logins.apart:
        gives = _BY_OWNER + "".join(f"{owner.lower() or '*'})\n{use(owner, login)};;\n"
                                    for owner, login in (*logins.apart.items(), ("", logins.usual))) + (
            f'esac\nexport {given}="${{GH_TOKEN:-}}"\n')
        if usual:
            about += f'if [ -n "${{{usual}:-}}" ] && [ "${usual}" != "${{{given}:-}}" ]; then export {kept}="${usual}"; fi\n'
        if brings:
            about += f'if [ "${{GH_TOKEN:-}}" = "${{{given}:-}}" ]; then unset GH_TOKEN; fi\n'
    else:
        gives = use("", logins.usual)
    if not brings:
        return about + gives
    tokens = "".join(f"${{{name}:-}}" for name in brings)
    return f'{about}if [ -z "{tokens}" ]; then\n{textwrap.indent(gives, "    ")}fi\n'


_BY_OWNER = """if ! _owner="$(python3 -S -E -B "${CLAUDLOBBY_NATIVE_DIR:-}/gh-command.py" owner "$@")"; then
    printf 'gh (bot wrapper): it could not be told whose repository this is about, so nothing ran; see above\\n' >&2
    exit 1
fi
case "$_owner" in
"""
