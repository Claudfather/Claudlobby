"""The front end's sample answers: collected from the real handlers, made repeatable, compared with the JSON.

``tests/fixtures/front_end_contract/*/*.json`` holds one file per door. Its head (``door``, ``about``,
``command_line``, ``guesses``) and each case's ``about`` are written by hand; each case's ``request``,
``status`` and answer are what ``tests/test_front_end_contract.py`` got from the handler. A case with
``by_hand`` was not, and says why. ``documentation/architecture/front-end-contract.md`` explains them all.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys

SAMPLES = Path(__file__).resolve().parent / "fixtures" / "front_end_contract"
#: Every sample was taken at this instant: 2027-01-15T08:00:00Z, the owner door fixtures' own clock.
NOW = 1800000000
#: Set, the test writes the samples instead of comparing them.
WRITE = "FRONT_END_CONTRACT_WRITE"
#: Compared by kind only, all through: an operator's sentence, a library's, or a count of the computer's own records.
LOOSE = {"remediation", "msg", "query_diagnostic", "pid", "ingest_seq", "latest_seq", "last_ingest_seq"}

_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
                 r"|(?<![0-9a-f])(?:[0-9a-f]{64}|[0-9a-f]{40}|[0-9a-f]{32})(?![0-9a-f])")


class Moment:
    """The clock the seeded records are written under, and the one every read then sees.

    ``datetime`` is replaced in the claudlobby modules that hold it and in its own module, for the functions
    that import it when they run. ``restore`` puts the real one back wherever the stand-in has got to.
    """

    def __init__(self):
        self.at = NOW
        moment = self

        class Any(type):
            def __instancecheck__(cls, value):
                return isinstance(value, datetime)

        class Frozen(datetime, metaclass=Any):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(moment.at, tz).replace(microsecond=123456)  # as real times have

        self._frozen = Frozen
        self._swap(datetime, Frozen, lambda name: name == "datetime" or name.startswith("claudlobby"))

    def restore(self):
        self._swap(self._frozen, datetime, lambda name: True)

    @staticmethod
    def _swap(old, new, chosen):
        for name, module in list(sys.modules.items()):
            if chosen(name) and getattr(module, "__dict__", {}).get("datetime") is old:
                module.datetime = new

    def ago(self, **delta):
        self.at = NOW - timedelta(**delta).total_seconds()

    def iso(self, **ahead):
        return (datetime.fromtimestamp(self.at, timezone.utc) + timedelta(**ahead)).isoformat()


class Samples:
    """One world's cases, by sample file: ``files[file][case]``."""

    def __init__(self):
        self.files, self._words = {}, []

    def say(self, real, shown):
        """Write ``shown`` wherever an answer has ``real`` in it: a folder of this run."""
        self._words.append((re.compile(re.escape(str(real))), shown))

    def name(self, real, shown):
        """The same for a fixture's own name, only where it stands alone or between ``: / ' "``: never in a sentence."""
        self._words.append((re.compile(rf"""(?<![^:/"']){re.escape(real)}(?![^:/"'])"""), shown))

    def add(self, file, case, **answer):
        cases = self.files.setdefault(file, {})
        assert case not in cases, (file, case)
        cases[case] = self._tidy(answer)

    def http(self, file, case, response, request, short=None):
        """One answer of an HTTP door, as its status and body (``text`` for one that is not JSON).

        ``short`` shortens a long answer in place and says what it left out, which the case keeps as ``cut``.
        """
        body = {"answer": response.json()} if "json" in response.headers.get("content-type", "") else {"text": response.text}
        if short:
            body["cut"] = short(body["answer"])
        self.add(file, case, request=request, status=response.status_code, **body)

    def _tidy(self, value):
        if isinstance(value, dict):
            return {self._tidy(key): self._tidy(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._tidy(item) for item in value]
        if isinstance(value, str):
            for real, shown in self._words:
                value = real.sub(lambda _: shown, value)
        return value


def sample_files():
    return sorted(path.relative_to(SAMPLES).with_suffix("").as_posix() for path in SAMPLES.glob("*/*.json"))


def load(file):
    path = SAMPLES / (file + ".json")
    return json.loads(path.read_text()) if path.exists() else {
        "door": "", "about": "", "command_line": "", "guesses": {}, "cases": {}}


def taken(world):
    """What the files hold of one world, as its handlers gave it: ``{file: {case: answer}}``."""
    found = {file: {name: {key: value for key, value in case.items() if key not in ("about", "world")}
                    for name, case in load(file)["cases"].items() if case.get("world") == world} for file in sample_files()}
    return {file: cases for file, cases in found.items() if cases}


def numbered(sample, answered):
    """``answered`` with counted ids for its random ones, and the sample's number for an id in the same place.

    So one more id in an answer is one difference, not a new number for every id after it.
    """
    numbers, last = {}, {}

    def bind(old, new):
        if isinstance(old, dict) and isinstance(new, dict):
            for key in old:
                if key in new:
                    bind(old[key], new[key])
        elif isinstance(old, list) and isinstance(new, list):
            for pair in zip(old, new):
                bind(*pair)
        elif isinstance(old, str) and isinstance(new, str):
            for number, found in zip(_ID.findall(old), _ID.findall(new)):
                if len(number) == len(found) and number not in used:
                    if numbers.setdefault(found, number) == number:
                        used.add(number)
                        last[len(number)] = max(last.get(len(number), 0), int(number[-12:]))

    def number(match):
        found = match.group()
        if found not in numbers:
            size = len(found)
            last[size] = last.get(size, 0) + 1
            numbers[found] = f"00000000-0000-4000-8000-{last[size]:012d}" if "-" in found else f"{last[size]:0{size}d}"
        return numbers[found]

    def count(value):
        if isinstance(value, dict):
            return {count(key): count(item) for key, item in value.items()}
        if isinstance(value, list):
            return [count(item) for item in value]
        return _ID.sub(number, value) if isinstance(value, str) else value

    used = set()
    bind(sample, answered)
    return count(answered)


def write(world, answered):
    """Put one world's cases into their files; a case that still matches stays as it is, words included."""
    for file in sorted({*sample_files(), *answered}):
        sample, new, cases = load(file), dict(answered.get(file, {})), {}
        for name, case in sample["cases"].items():
            if case.get("world") != world:
                cases[name] = case
            elif name in new:
                answer = {"about": case["about"], "world": world, **new.pop(name)}
                cases[name] = answer if difference(case, answer) else case
        cases.update({name: {"about": "", "world": world, **answer} for name, answer in new.items()})
        path = SAMPLES / (file + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**sample, "cases": cases}, indent=2, ensure_ascii=False) + "\n")


def difference(sample, answer, path="", loose=False) -> list[str]:
    """Where a handler's answer and its sample part, one line each; ``loose``, only where a value's kind does."""
    if isinstance(sample, dict) and isinstance(answer, dict):
        lines = []
        for key in dict.fromkeys([*sample, *answer]):
            here = f"{path}.{key}" if path else key
            if key not in answer:
                lines.append(f"{here}: the handler no longer answers it")
            elif key not in sample:
                lines.append(f"{here}: new, {json.dumps(answer[key])[:200]}")
            else:
                lines += difference(sample[key], answer[key], here, loose or key in LOOSE)
        return lines
    if isinstance(sample, list) and isinstance(answer, list) and len(sample) == len(answer):
        return [line for index, pair in enumerate(zip(sample, answer))
                for line in difference(*pair, f"{path}[{index}]", loose)]
    same = type(sample) is type(answer) and (loose or sample == answer)
    return [] if same else [f"{path}: sample {json.dumps(sample)[:200]}, handler {json.dumps(answer)[:200]}"]


def paths(value, path=""):
    """Every path in a case, spelled as ``guesses`` spells them: ``answer.data.bots[].presence``."""
    if isinstance(value, dict):
        for key, item in value.items():
            here = f"{path}.{key}" if path else key
            yield here
            yield from paths(item, here)
    elif isinstance(value, list):
        for item in value:
            yield from paths(item, path + "[]")
