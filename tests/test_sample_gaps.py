"""The stretches without a sample, and the updates that ran in them (#2810). Every team, time and repository is made up."""

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from claudlobby import active_config, sample_gaps, update_history, uptime, utilization
from claudlobby.__main__ import main
from claudlobby.commands import orientation, status_read
from claudlobby.paths import Paths
from claudlobby.plane.emit_api import emit_batch
from tests.package_fixtures import git_package
from tests.plane_setup import initialize_plane
from tests.test_update_history import A, B, C, D, NONE, Computer

NOW = datetime(2026, 5, 28, 12, tzinfo=timezone.utc)
WEEK = NOW - timedelta(days=7)
HEAD = "Not observed for more than 10 minutes, no bot of the team has a sample:"


def at(clock, day=28):
    return datetime.fromisoformat(f"2026-05-{day:02}T{clock}+00:00")


def told(clock, day=28):
    return f"2026-05-{day:02}T{clock}Z"


def ticks(start, end, step=540):
    return [at(start) + timedelta(seconds=step * n) for n in range(int((at(end) - at(start)).total_seconds()) // step + 1)]


def merge(old, new, clock, day=28):
    return old, new, int(at(clock, day).timestamp()), f"merge {new}: Fast-forward"


INSTALLED = (NONE, A, int(at("10:00:00", 1).timestamp()), "checkout: moving from master to " + A)
# Both bots are silent from 04:12 to 04:39, and ann alone from 05:51 to 07:00.
ANN = [*ticks("00:00:00", "04:12:00"), *ticks("04:39:00", "05:51:00"), *ticks("07:00:00", "11:57:00")]
BEN = [*ticks("00:00:00", "04:12:00"), *ticks("04:39:00", "11:57:00")]


class Team(Computer):
    """A team of two on a made-up computer: its Plane, Git's log of the installation and the updater's record."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.data, self.capsys, self.monkeypatch, self.now = tmp_path / "data", capsys, monkeypatch, None
        for folder in ("library", "state/plane", "bots/ann", "bots/ben"):
            (self.data / folder).mkdir(parents=True)
        self.paths = Paths(root=self.data, package=git_package(self.data))
        self.installation = self.paths.package.installation
        self.app, self.source, self.state = self.installation.directory, self.installation.source, self.data / "state"
        (self.source / ".git/logs").mkdir(parents=True)
        monkeypatch.setattr(update_history, "checkout_revision", self.revision)

    def gaps(self, *moments, now=NOW):
        return sample_gaps.team_gaps(moments, WEEK, now, self.installation)

    def updates(self, *moments, now=NOW):
        gaps, unread = self.gaps(*moments, now=now)
        assert unread == []
        return [[(one["from"], one["to"], one["at"]) for one in gap["updates"]] for gap in gaps]

    def serve(self, down=(), **samples):
        """Put samples on the Plane and let the public commands run on this team at NOW. ``down``: when ann had no session."""
        paths = self.paths
        for name in ("ann", "ben"):
            folder = paths.runtime_bots / name
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "bot.conf").write_text(f'BOT_NAME="{name}"\n')
        initialize_plane(self.data)
        landed = emit_batch(self.data, [
            {"event_type": "metric_sample", "emitter": "keepalive", "fleet": "f", "occurred_at": moment.isoformat(),
             "payload": {"subject_kind": "bot_instance", "subject": f"bot:f/{name}", "metric": "bot.heartbeat",
                         "value": {"state": "IDLE"}}} for name, moments in samples.items() for moment in moments] + [
            {"event_type": "metric_sample", "emitter": "keepalive", "fleet": "f", "occurred_at": moment.isoformat(),
             "payload": {"subject_kind": "bot_instance", "subject": "bot:f/ann", "metric": "bot.session_up", "value": False}}
            for moment in down])
        assert all(one.status == "committed" for one in landed)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return NOW

        for module in (status_read, uptime, utilization):
            self.monkeypatch.setattr(module, "datetime", Clock)
        fleet = SimpleNamespace(name="f", manager="lead", bots={"ann": object(), "ben": object()})
        self.monkeypatch.setattr(orientation, "_context", lambda args: SimpleNamespace(paths=paths, fleet=fleet))
        stamp = active_config.RuntimeReadStamp("git", source_revision=paths.package.source_revision, config_fingerprint="b" * 64)
        self.monkeypatch.setattr(active_config, "runtime_read_stamp", lambda *args, **kwargs: stamp)

    def run(self, *words):
        """The command's data, and its text."""
        answers = []
        for form in (("--json",), ()):
            self.capsys.readouterr()
            assert main(["--root", str(self.data), *form, "fleet", *words]) == 0
            answers.append(self.capsys.readouterr().out)
        return json.loads(answers[0])["data"], answers[1].splitlines()


@pytest.fixture
def team(tmp_path, monkeypatch, capsys):
    return Team(tmp_path, monkeypatch, capsys)


def ends(moments, since=WEEK, now=NOW):
    return [(one["from"], one["to"], one["seconds"]) for one in sample_gaps.find_gaps(moments, since, now)]


def test_a_gap_is_more_than_ten_minutes_without_a_sample_of_any_bot_the_newest_first():
    assert ends([*ANN, *BEN]) == [(told("04:12:00"), told("04:39:00"), 1620)]
    assert ends(ANN) == [(told("05:51:00"), told("07:00:00"), 4140), (told("04:12:00"), told("04:39:00"), 1620)]
    ten = [at("11:40:00"), at("11:50:00")]
    assert ends(ten) == [] and ends([*ten[:1], at("11:50:01")]) == [(told("11:40:00"), told("11:50:01"), 601)]


def test_a_gap_at_the_edges():
    """The time before the first sample is none. One that began before the window counts whole, one that has no end yet is open."""
    assert ends([]) == [] and ends([at("11:59:00")]) == []
    moments = [at("08:00:00", 20), at("20:00:00", 21), at("11:30:00")]
    assert ends(moments, since=at("12:00:00", 21)) == [
        (told("11:30:00"), None, 1800), (told("20:00:00", 21), told("11:30:00"), 574200),
        (told("08:00:00", 20), told("20:00:00", 21), 129600)]
    assert len(ends(moments, since=at("20:00:00", 21))) == 2, "it ended when the window began"
    assert ends([at("11:55:00"), at("13:00:00")]) == [], "a sample from the future is none"


def test_each_gap_has_the_updates_that_switched_the_version_in_it(team):
    team.log(INSTALLED, merge(A, B, "04:25:02", 22), (B, C, int(at("04:30:00", 23).timestamp()), "commit: words"),
             merge(C, D, "10:10:00", 24), merge(D, A, "10:50:00", 24), merge(A, B, "18:00:00", 25))
    moments = [at("04:12:00", 22), at("04:39:00", 22), at("04:12:00", 23), at("10:00:00", 24), at("11:00:00", 24), at("11:55:00")]
    assert team.updates(*moments) == [
        [(A, B, told("18:00:00", 25))], [(C, D, told("10:10:00", 24)), (D, A, told("10:50:00", 24))],
        [], [], [(A, B, told("04:25:02", 22))]], "a change by hand is no update"


def test_the_version_before_an_update_is_left_out_where_lines_are_missing(team):
    around = [at("04:00:00"), at("05:00:00"), *ticks("05:00:00", "11:57:00")]
    team.log(INSTALLED, merge(C, D, "04:30:00"))
    assert team.updates(*around) == [[(None, D, told("04:30:00"))]]
    team.log(merge(A, B, "04:30:00"))
    assert team.updates(*around) == [[(A, B, told("04:30:00"))]], "the first line that is left has it"


@pytest.mark.parametrize("case, wanted", [
    ("switched", [(A, B, "2026-05-28T04:25:02Z")]), ("settings only", [(B, B, None)]), ("not switched", [(B, C, None)]),
    ("elsewhere", [(A, B, "2026-05-28T04:25:02Z")])])
def test_the_newest_update_counts_with_its_own_times(team, case, wanted):
    """It is named once, and also when it changed only settings or never switched the files."""
    day = 28 if case in ("switched", "elsewhere") else 20
    team.log(INSTALLED, merge(A, B, "04:25:02", day))
    before, target, start = {"switched": (A, B, "04:12:10"), "settings only": (B, B, "04:12:10"),
                             "not switched": (B, C, "04:12:10"), "elsewhere": (B, B, "09:00:00")}[case]
    team.record(before, target, started=int(at(start).timestamp()), ended=int(at(start).timestamp()) + 1500)
    assert team.updates(*ANN, *BEN) == [wanted]


@pytest.mark.parametrize("last", ["04:12:00", "04:12:40"])
def test_an_update_without_an_end_is_only_in_the_gap_that_has_its_start(team, last):
    """One that stopped half way can stand for days, while the bots it had started again are sampled. A sample that was being
    taken when it began can come in just after."""
    team.log(INSTALLED)
    moments = [*ticks("00:00:00", "04:03:00"), at(last), *ticks("05:00:00", "11:33:00")]
    began = int(at("04:12:10").timestamp())
    for phase in ("restore", "done"):
        team.record(A, B, started=began, phase=phase)
        assert team.updates(*moments) == [[], [(A, B, None)]], phase
    team.record(A, B, started=int(at("11:33:10").timestamp()), phase="quiesce")
    assert team.updates(*moments) == [[(A, B, None)], []], "at work now"


def test_an_update_that_switched_the_files_and_stopped_later_is_in_the_gap_that_has_the_switch(team):
    team.log(INSTALLED, merge(A, B, "04:45:00"))
    team.record(A, B, started=int(at("04:12:10").timestamp()), phase="restore")
    assert team.updates(*ticks("00:00:00", "04:12:00"), *ticks("05:00:00", "11:33:00")) == [
        [], [(A, B, told("04:45:00"))]]


def test_an_update_that_was_closed_is_in_the_gap_that_its_wait_made(team):
    """The jobs are turned away while it waits for the bots, and then the record of the one before it stands again. Here all
    three were for the version that is there, so each of them only for its settings."""
    team.log(INSTALLED)
    team.record(A, A, started=int(at("09:00:00", 20).timestamp()), ended=int(at("09:10:00", 20).timestamp()))
    team.close(A, int(at("04:38:20").timestamp()), "The wait for the bots ran out.")
    team.close(A, int(at("08:00:00").timestamp()), "A file changed.")
    gaps, unread = team.gaps(*BEN)
    assert unread == [] and [gap["updates"] for gap in gaps] == [[{"from": None, "to": A, "at": None, "closed": True}]]


def test_an_earlier_update_counts_with_its_own_times_also_one_that_changed_only_settings(team):
    """Its version can be switched to again later: that switch belongs to the later update."""
    team.log(INSTALLED, merge(A, B, "04:25:00", 22), merge(B, C, "04:25:00", 24), merge(C, B, "04:25:00", 26))
    team.ended(B, B, int(at("04:13:00", 23).timestamp()), int(at("04:21:00", 23).timestamp()))
    team.ended(B, C, int(at("04:13:00", 24).timestamp()), int(at("04:38:00", 24).timestamp()))
    team.record(C, B, started=int(at("04:13:00", 26).timestamp()), ended=int(at("04:38:00", 26).timestamp()))
    moments = [at(clock, day) for day in range(22, 27) for clock in ("04:12:00", "04:39:00")]
    named = [updates for gap, updates in zip(team.gaps(*moments)[0], team.updates(*moments)) if gap["seconds"] == 1620]
    assert named == [[(C, B, told("04:25:00", 26))], [], [(B, C, told("04:25:00", 24))], [(B, B, None)],
                     [(A, B, told("04:25:00", 22))]]


def test_a_record_that_cannot_be_read_leaves_the_gaps_and_is_named(team, monkeypatch):
    gaps, unread = team.gaps(*ANN, *BEN)
    assert (gaps[0]["from"], gaps[0]["updates"]) == (told("04:12:00"), None)
    assert unread == ["Git's log of the installation, which has the updates"]
    gaps, unread = sample_gaps.team_gaps(BEN, WEEK, NOW, None)
    assert gaps[0]["updates"] is None and unread == ["the updates, because this runs from a checkout and not from an installation"]
    team.log(INSTALLED, merge(A, B, "04:25:02"))
    (team.state / "update.json").write_text("not json")
    gaps, unread = team.gaps(*BEN)
    assert gaps[0]["updates"][0]["to"] == B and unread == ["the updater's record of its newest update"]
    twice = [at("04:12:00", 27), at("04:39:00", 27), *BEN]
    assert [gap["updates"] and len(gap["updates"]) for gap in team.gaps(*twice)[0]] == [1, None, None]
    monkeypatch.setattr(sample_gaps, "read_history", lambda _: pytest.fail("nothing to look up"))
    assert team.gaps(*ticks("09:00:00", "11:57:00")) == ([], [])


@pytest.mark.parametrize("lost, named", [
    ("the updater's record", True), ("a line of Git's log", True), ("a closed update", True),
    ("the lines before the gap", False), ("lines around the gap", False)])
def test_a_gap_without_an_update_is_not_known_where_the_record_has_a_hole(team, lost, named):
    """Git drops the lines of its log after 90 days, so a gap can be older than the first line that is left."""
    log = team.source / ".git/logs/HEAD"
    team.log(INSTALLED, merge(A, B, "09:00:00", 20))
    assert team.updates(*BEN) == [[]], "all of the record is there"
    if lost == "the updater's record":
        (team.state / "update.json").write_text("not json")
    elif lost == "a line of Git's log":
        log.write_text(log.read_text() + "no line of Git\n")
    elif lost == "a closed update":
        team.close(B, "no time", "reason")
    elif lost == "the lines before the gap":
        team.log(merge(A, B, "09:00:00"))
    else:
        team.log(INSTALLED, merge(C, D, "09:00:00"))
    gaps, unread = team.gaps(*BEN)
    assert [gap["updates"] for gap in gaps] == [None] and bool(unread) is named
    assert sample_gaps.gap_lines(gaps, unread, WEEK)[1].endswith("whether an update ran in it is not known")


def test_the_words_say_what_ran_in_a_gap_and_never_that_it_was_the_cause():
    def line(updates, to=told("04:39:00")):
        gap = {"from": told("04:12:00"), "to": to, "seconds": 1620, "updates": updates}
        return sample_gaps.gap_lines([gap], [], WEEK)[1]

    first, second = ({"from": A, "to": B, "at": told("04:20:00"), "closed": False},
                     {"from": B, "to": C, "at": told("04:30:00"), "closed": False})
    when = "  2026-05-28T04:12:00Z to 2026-05-28T04:39:00Z  27m  "
    assert line([first]) == when + "an update ran in it (aaaaaaaaa to bbbbbbbbb)"
    assert line([first, second]) == when + "2 updates ran in it (aaaaaaaaa to bbbbbbbbb; bbbbbbbbb to ccccccccc)"
    assert line([{**first, "from": None}]) == when + "an update ran in it (to bbbbbbbbb)"
    assert line([{**first, "from": B, "at": None}]) == when + "an update ran in it (bbbbbbbbb, no change of version)"
    assert line([{"from": None, "to": B, "at": None, "closed": True}]) == (
        when + "an update ran in it (to bbbbbbbbb, closed, nothing changed)")
    assert line([{**first, "at": None}]) == when + "an update ran in it (aaaaaaaaa to bbbbbbbbb, the files not switched)"
    assert line([]) == when + "no update on record ran in it"
    assert line(None) == when + "whether an update ran in it is not known"
    assert line([], to=None) == "  since 2026-05-28T04:12:00Z  27m  no update on record ran in it"
    assert sample_gaps.gap_lines([], ["something"], WEEK) == ()
    assert "cause" in sample_gaps.MEANING


def test_uptime_lists_the_gaps_of_the_team_and_of_one_bot(team):
    team.log(INSTALLED, merge(A, B, "04:25:02"))
    team.serve(ann=ANN, ben=BEN)
    shared = {"from": told("04:12:00"), "to": told("04:39:00"), "seconds": 1620,
              "updates": [{"from": A, "to": B, "at": told("04:25:02"), "closed": False}]}
    named = "  2026-05-28T04:12:00Z to 2026-05-28T04:39:00Z  27m  an update ran in it (aaaaaaaaa to bbbbbbbbb)"
    data, text = team.run("uptime")
    assert (data["gaps"], data["gaps_unread"], data["gaps_meaning"]) == ([shared], [], sample_gaps.MEANING)
    assert set(data["bots"]) == {"ann", "ben"}, "the bots stay by themselves"
    assert text[text.index(HEAD) + 1] == named and text[text.index(HEAD) + 2].startswith("coverage:")
    data, text = team.run("uptime", "--bot", "ann", "--window", "24h")
    alone = {"from": told("05:51:00"), "to": told("07:00:00"), "seconds": 4140, "updates": []}
    assert data["gaps"] == [alone, shared]
    head = text.index("Not observed for more than 10 minutes, ann has no sample:")
    assert text[head + 1:head + 3] == [
        "  2026-05-28T05:51:00Z to 2026-05-28T07:00:00Z  1h09m  no update on record ran in it", named]


def test_utilization_has_the_same_list(team):
    team.log(INSTALLED, merge(A, B, "04:25:02"))
    team.serve(ann=ANN, ben=BEN)
    data, text = team.run("utilization")
    assert data["gaps"] == team.run("uptime", "--window", "7d")[0]["gaps"] and len(data["gaps"]) == 1
    assert data["gaps_unread"] == [] and data["gaps_meaning"] == sample_gaps.MEANING
    assert text[text.index(HEAD) + 1].endswith("27m  an update ran in it (aaaaaaaaa to bbbbbbbbb)")


def test_a_team_that_is_seen_down_is_observed(team):
    """keepalive looked and found no session. That is a sample, for both commands."""
    team.serve(ann=ANN, ben=BEN, down=ticks("04:12:00", "04:39:00"))
    for words in (("uptime",), ("utilization",)):
        assert team.run(*words)[0]["gaps"] == []


def test_the_text_of_uptime_shows_the_gaps_of_its_window_and_json_those_of_the_longest(team):
    team.log(INSTALLED)
    team.serve(ann=[at("09:00:00", 10), at("09:30:00", 10), at("09:00:00", 26)], ben=ticks("00:00:00", "11:57:00"))
    data, text = team.run("uptime")
    assert [one["from"] for one in data["gaps"]] == [told("09:00:00", 26), told("09:30:00", 10), told("09:00:00", 10)]
    head = text.index(HEAD)
    assert text[head + 1].startswith("  2026-05-26T09:00:00Z to 2026-05-28T00:00:00Z") and text[head + 2].startswith("coverage:")
    assert team.run("uptime", "--window", "24h")[0]["gaps"] == data["gaps"][:1]


def test_without_a_gap_there_is_no_line_and_a_lost_record_never_takes_the_answer_away(team):
    team.serve(ann=ticks("00:00:00", "11:57:00"), ben=BEN)
    for words in (("uptime",), ("utilization",)):
        data, text = team.run(*words)
        assert data["gaps"] == [] and not [line for line in text if "Not observed" in line or "an update" in line]
    data, text = team.run("uptime", "--bot", "ben")
    assert data["gaps"][0]["updates"] is None and data["bots"]["ben"]["24h"]["entries_in_window"] == len(BEN)
    assert text[-2] == "  Could not be read: Git's log of the installation, which has the updates."
