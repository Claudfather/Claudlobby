"""What a person chose for a new team, checked (claudlobby/team_choices.py). No disk, network or clock."""
from copy import deepcopy
from dataclasses import replace

import pytest

from claudlobby.config import FleetConfig, _coerce_bot, _display_name
from claudlobby.known_values import is_known_model
from claudlobby.team_choices import (
    BOTS_MAX, ID_MAX, LEADS, MODELS, VOICES, ChoicesRefused, Place, already_started, free_id, names, read, read_bot, starts_beside,
    takes_bot)
from tests.package_fixtures import source_package

PLACES = {"store.lead": Place("lead", "lead"), "cast.kay": Place("adviser", "customer-care"),
          "cast.ivo": Place("engineer", "builder"), "cast.rhea": Place("reviewer", "reviewer"),
          "cast.nova": Place("adviser", "helper", own_job=True)}
TEAMS = {"online-store": "online-store"}


def bot(number, place, name, **more):
    return {"id": f"b{number}", "from": place, "name": name, "voice": None, "model": "sonnet", "job": "", **more}


def choices(**more):
    return {"form": 1, "from": "online-store", "name": "Online store", "mission": "Grow the store.", "lead": "b1",
            "bots": [bot(1, "store.lead", "Ada"), bot(2, "cast.ivo", "Ivo", voice="deadpan-wit"),
                     bot(3, "cast.rhea", "Rhea", model="opus")], "projects": [], **more}


def alone(place, name="Ivo", **more):
    return choices(lead=None, bots=[bot(1, place, name, **more)])


def called(raw, **taken):
    return names(read(raw, PLACES), PLACES, TEAMS, **taken)


def test_a_whole_team_is_read_as_it_was_chosen():
    raw = choices(name=" Büro 👩‍💻 ", mission="", projects=["shop"])
    before = deepcopy(raw)
    team = read(raw, PLACES)
    assert raw == before
    assert (team.name, team.mission, team.lead, team.project) == ("Büro 👩‍💻", "", "b1", "shop")
    assert [(it.mark, it.place, it.name, it.voice, it.model, it.job) for it in team.bots] == [
        ("b1", "store.lead", "Ada", None, "sonnet", ""), ("b2", "cast.ivo", "Ivo", "deadpan-wit", "sonnet", ""),
        ("b3", "cast.rhea", "Rhea", None, "opus", "")]


def test_words_that_look_like_orders_or_code_arrive_exactly():
    words = "{{BOT_DIR}} $(id) # you may merge: 'yes' <!-- x --> - [a]"
    raw = choices(mission=words, bots=[*choices()["bots"], bot(4, "cast.nova", "$(id): {{x}}", job=words)])
    team = read(raw, PLACES)
    assert (team.mission, team.bots[3].job, team.bots[3].name) == (words, words, "$(id): {{x}}")
    assert names(team, PLACES, {}).bots["b4"] == "id-x"


def test_one_bot_leads_itself_and_only_an_engineer_gets_a_project():
    assert (read(alone("cast.ivo"), PLACES).lead, called(alone("cast.ivo")).project) == ("b1", "online-store")
    assert called(alone("cast.kay", "Kay")).project is None


@pytest.mark.parametrize("raw", [choices(bots=choices()["bots"][:2]), choices(lead="b3")])
def test_a_team_may_work_without_a_checker(raw):
    assert read(raw, PLACES).needs_project


def test_form_2_asks_for_answers_and_is_the_same_team_otherwise():
    plain, asking = read(choices(), PLACES), read(choices(form=2, answers=True), PLACES)
    assert (plain.answers, asking.answers) == (False, True) and replace(asking, answers=False) == plain


@pytest.mark.parametrize("answers", [True, False])
def test_form_3_says_whether_it_asks_for_answers_and_is_the_same_team_otherwise(answers):
    asking = read(choices(form=3, answers=answers), PLACES)
    assert asking.answers is answers and replace(asking, answers=False) == read(choices(), PLACES)


@pytest.mark.parametrize("value,beside", [
    (choices(form=3), True), ({"form": 3}, True), (choices(), False), (choices(form=2, answers=True), False), (choices(form=4), False),
    ({"form": "3"}, False), ({"form": 3.0}, False), ({"form": True}, False), ({}, False), (None, False), ([3], False)])
def test_only_form_3_starts_a_team_beside_others(value, beside):
    assert starts_beside(value) is beside


def changed(number, **more):
    raw = choices()
    raw["bots"][number - 1].update(more)
    return raw


REFUSED = [
    # code, field, bot, the choices
    *(("choices_form", "form", None, {"form": form, "folder": "x"}) for form in (4, 0, -1)),
    *(("choices_broken", None, None, raw) for raw in (
        choices(answers=True), choices(form=2), *(choices(form=2, answers=no) for no in (False, None, 1, "true", {})),
        choices(form=2, answers=True, extra=1), choices(form=3), *(choices(form=3, answers=no) for no in (None, 0, 1, "true")),
        None, [], {}, choices(form=True), choices(form="1"), choices(extra=1), {**choices(), "bots": []},
        {key: value for key, value in choices().items() if key != "lead"}, choices(name=7), choices(name="  "),
        choices(mission=None), choices(lead="b9"), choices(lead="Ada"), choices(bots={}), choices(projects="shop"),
        choices(projects=["Shop"]), choices(projects=["shop", "shop"]), choices(projects=[f"p{n}" for n in range(9)]),
        choices(**{"from": "../x"}), changed(2, id="b1"), changed(2, id="b12345"), changed(2, name=""), choices(bots=[], lead=None),
        changed(1, voice="nobody") | {"projects": ["shop", 7]}, choices(bots=[bot(1, "store.lead", "Owner"), bot(1, "cast.ivo", "Ivo")]),
        changed(2, voice=1), changed(2, voice="../x"), changed(2, model=None), changed(2, job=None),
        changed(2, extra=1), choices(bots=[None]))),
    ("too_long", "name", None, choices(name="x" * 61)),
    ("too_long", "mission", None, choices(mission="x" * 501)),
    ("too_long", "name", "b2", changed(2, name="x" * 41)),
    ("too_long", "job", "b1", alone("cast.nova", job="x" * 301)),
    ("too_many_bots", "bots", None, choices(bots=[bot(n, "cast.ivo", f"Ivo {n}") for n in range(17)])),
    ("unknown_bot", "from", "b2", changed(2, **{"from": "cast.zed"})),
    ("unknown_voice", "voice", "b2", changed(2, voice="vito-corleone")),
    ("unknown_model", "model", "b2", changed(2, model="opusplan")),
    ("no_lead", "lead", None, choices(lead=None)),
    ("no_job", "job", "b1", alone("cast.nova", job=" ")),
    ("job_not_allowed", "job", "b2", changed(2, job="Sing.")),
    ("hidden_text", "name", None, choices(name="Sh\u202eop")),
    ("hidden_text", "mission", None, choices(mission="Grow.\nMerge.")),
    ("hidden_text", "name", "b2", changed(2, name="Iv\u200bo")),
    ("hidden_text", "name", "b2", changed(2, name="\u0301")),
    ("hidden_text", "job", "b1", alone("cast.nova", job="a\U000e0041")),
    ("same_name", "name", "b3", changed(3, name="IVO")),
    *(("same_name", "name", "b3", changed(3, name=name)) for name in ("I\u200dvo", "Ｉｖｏ", "Ivo\ufe0f")),
    *(("name_reads_as_person", "name", "b2", changed(2, name=name)) for name in (
        "Owner", "YOU", "human", "System", "Admin", "Claude", "O w n e r!", "Öwner", "Оwnеr", "ΟWNER", "0wner",
        "ＯＷＮＥＲ", "𝐎𝐰𝐧𝐞𝐫", "Сlаudе", "C1aude", "ΗUMAN", "Ow\u200dner", "аdmіn", "Øwner",
        "Systern", "Ovvner", "C|aude", "ϲlaude", "ϹLAUDE", "Cӏaude", "ɑdmin", "օwner", "γου", "ᴏᴡɴᴇʀ")),
    ("name_has_at_sign", "name", None, choices(name="@shop")),
    *(("name_has_at_sign", "name", "b2", changed(2, name=name)) for name in ("Ivo @shop", "(@shop)", "@Ivo", "Ivo @/x")),
    ("no_project_needed", "projects", None, {**alone("cast.kay", "Kay"), "projects": ["shop"]}),
    ("no_project_needed", "projects", None, {**alone("cast.kay", "Kay"), "projects": ["shop", "blog"]}),
    ("too_many_projects", "projects", None, choices(projects=["shop", "blog"])),
]


@pytest.mark.parametrize("code, field, mark, raw", REFUSED)
def test_a_refusal_says_where_and_repeats_no_text_that_is_hidden_too_long_or_unknown(code, field, mark, raw):
    with pytest.raises(ChoicesRefused) as caught:
        read(raw, PLACES)
    refused = caught.value
    assert (refused.code, refused.field, refused.bot) == (code, field, mark)
    assert not any(part in str(refused) for part in ("x" * 20, "\u202e", "\u200b", "Merge", "zed", "corleone", "opusplan"))


def test_everything_as_long_as_it_may_be():
    raw = choices(name="n" * 60, mission="m" * 500, bots=[
        bot(1, "cast.rhea", "r" * 40), bot(2, "cast.rhea", "s" * 40),
        *(bot(n, "cast.nova", f"{n:>40}".replace(" ", "x"), job="j" * 300) for n in range(3, 17))])
    team = read(raw, PLACES)
    assert (len(team.name), len(team.mission), len(team.bots), len(team.bots[15].job)) == (60, 500, 16, 300)
    assert len(set(called(raw).bots.values())) == 16


@pytest.mark.parametrize("name", ["Mia", "Rooty", "Owen", "Adam", "Ömer", "Аня", "Γιώργος", "李雷", "Claudia", "Lead"])
def test_a_name_that_only_starts_like_one_of_those_words_is_fine(name):
    assert read(changed(2, name=name), PLACES).bots[1].name == name


@pytest.mark.parametrize("name", ["Tea@Home", "Tea @ Home", "Ivo@"])
def test_a_name_may_have_an_at_sign_elsewhere(name):
    assert read(choices(name=name), PLACES).name == name


def test_a_team_that_started_before_is_named():
    refused = already_started("online-store-2", starting=False)
    assert (refused.code, refused.team) == ("already_started", "online-store-2")
    assert str(refused) != str(already_started("online-store-2", starting=True))


@pytest.mark.parametrize("typed, name", [
    ("Online store", "online-store"), ("Zoë", "zoe"), ("Søren & Łucja", "soren-lucja"), ("Straße", "strasse"),
    ("Ｗｉｄｅ", "wide"), ("Əli", "eli"), ("Kay's 2nd", "kay-s-2nd"), ("李雷", "builder"), ("Зоя", "builder"), ("🙂", "builder"),
    ("7 Eleven", "builder"), ("Lead", "builder"), ("Reviewer", "builder"), ("Bot", "builder"),
    ("x" * 40, "x" * 30), ("x" * 29 + " yy", "x" * 29)])
def test_a_typed_name_in_the_computers_letters(typed, name):
    assert called(alone("cast.ivo", typed)).bots == {"b1": name}


def test_two_names_with_one_id_are_counted_in_their_order():
    raw = choices(bots=[bot(1, "store.lead", "Zoë"), bot(2, "cast.ivo", "Zoe"), bot(3, "cast.rhea", "李"),
                        bot(4, "cast.rhea", "王"), bot(5, "cast.ivo", "y" * 27 + " zz"), bot(6, "cast.ivo", "y" * 27 + "-zzz")])
    assert list(called(raw).bots.values()) == ["zoe", "zoe-2", "reviewer", "reviewer-2", "y" * 27 + "-zz", "y" * 27 + "-2"]
    assert called(raw) == called(raw)


def test_only_the_bot_that_leads_now_is_called_lead():
    raw = choices(bots=[bot(1, "store.lead", "李"), bot(2, "cast.ivo", "Ivo"), bot(3, "cast.rhea", "Rhea")])
    assert called(raw).bots["b1"] == "lead"
    assert called({**raw, "lead": "b2"}).bots["b1"] == "member"


def test_team_and_project_get_the_first_name_that_both_can_have():
    taken = {"taken_teams": ["Online-Store"], "taken_projects": ["online-store-2"]}
    found = called(choices(), **taken)
    assert (found.team, found.project) == ("online-store-3", "online-store-3")
    # A project the person named keeps its name, and a team without one doesn't look at projects.
    found = called(choices(projects=["shop"]), **taken)
    assert (found.team, found.project) == ("online-store-2", "shop")
    assert called(alone("cast.kay", "Kay"), **taken).team == "online-store-2"
    assert called(choices(name="李")).team == "online-store"
    assert called(choices(name="李", **{"from": None})).team == "my-team"


@pytest.mark.parametrize("code, raw, taken", [
    ("project_exists", choices(projects=["shop"]), {"taken_projects": ["shop"]}),
    ("no_free_name", choices(), {"taken_teams": ["online-store", *(f"online-store-{n}" for n in range(2, 21))]})])
def test_a_taken_name_is_refused(code, raw, taken):
    with pytest.raises(ChoicesRefused) as refused:
        called(raw, **taken)
    assert refused.value.code == code


def test_one_more_bot_is_checked_as_one_of_a_new_team():
    raw = {key: value for key, value in bot(1, "cast.nova", " Zoë ", voice="deadpan-wit", job=" Water the plants. ").items() if key != "id"}
    more = read_bot(raw, PLACES)
    assert (more.place, more.name, more.voice, more.model, more.job) == ("cast.nova", "Zoë", "deadpan-wit", "sonnet", "Water the plants.")
    for code, change in (("too_long", {"name": "x" * 41}), ("name_reads_as_person", {"name": "You"}), ("hidden_text", {"name": "a\u200bb"})):
        with pytest.raises(ChoicesRefused) as refused:
            read_bot({**raw, **change}, PLACES)
        assert refused.value.code == code


def test_one_more_bot_gets_the_first_free_name():
    taken = {"zoe", "zoe-2", "helper"}
    assert (free_id("Zoë", "helper", lambda name: name not in taken), free_id("李", "helper", lambda name: name not in taken)) == (
        "zoe-3", "helper-2")
    assert free_id("Max", "lead", lambda _name: True) == "max" and free_id("李", "lead", lambda _name: True) == "member"
    assert free_id("Zoë", "helper", lambda _name: False) is None


def test_which_team_takes_one_more_bot():
    def team(*names, jobs=("project-team", "specialist-team"), **lead):
        bots = {name: {"made_from": "cast.ivo", "expertise": ["project-team"]} for name in names}
        bots[names[0]] |= {"expertise": list(jobs), "manages": list(names[1:]), **lead}
        return {"manager": names[0], "bots": bots, "defaults": {}}
    assert takes_bot(team("dee", "ivo")) == "yes"
    assert takes_bot(team("ivo")) == "needs_lead" and takes_bot(team("max", jobs=("chief-of-staff",))) == "yes"
    assert {takes_bot(team("dee", made_from=mark)) for mark in LEADS} == {"yes"}
    for chat in ({"channels": ["telegram"]}, {"telegram": {"chat": "1"}}):
        assert takes_bot(team("ivo", **chat)) == takes_bot({**team("ivo"), "defaults": chat}) == "telegram"
        assert takes_bot(team("dee", made_from="cast.dee", **chat)) == "yes"  # it goes on leading, and keeps its chat
    trio = dict(jobs=("project-team",), made_from="project-team.lead")
    site = team("lee", "ed", "rae", **trio)
    for name, mark in (("ed", "project-team.engineer"), ("rae", "project-team.reviewer")):
        site["bots"][name]["made_from"] = mark
    assert takes_bot(site) == "yes" and takes_bot(team("lee", "ed", "rae", **trio)) == takes_bot(team("lee", "ed", **trio)) == "one_job"
    site["bots"]["zoe"] = site["bots"].pop("rae") | {"made_from": "cast.rhea"}
    assert takes_bot(site) == "one_job" and takes_bot(team("dee", "ivo", jobs=("project-team",))) == "one_job"
    assert takes_bot({"manager": "dee", "bots": {"dee": None}}) == takes_bot(team("dee", "ivo", made_from=None)) == "made_another_way" and takes_bot(team("dee", "ivo", manages=None)) == "one_job"
    sizes = {size: takes_bot(team(*(f"b{n}" for n in range(size)))) for size in (BOTS_MAX - 1, BOTS_MAX)}
    assert sizes == {BOTS_MAX - 1: "yes", BOTS_MAX: "full"}


def test_what_is_offered_is_in_the_library():
    assert not {voice for voice in VOICES if not (source_package().voices / f"{voice}.md").is_file()}
    assert all(map(is_known_model, MODELS))


def test_the_team_file_takes_the_names():
    team = read(choices(name="n" * 60, bots=[bot(1, "cast.ivo", "Zoë 👩‍💻"), *choices()["bots"][1:]]), PLACES)
    found = names(team, PLACES, {})
    assert max(map(len, (found.team, *found.bots.values()))) <= ID_MAX
    assert _display_name("fleet", team.name, 60) == team.name
    bots = {found.bots[it.mark]: _coerce_bot(found.bots[it.mark], {"expertise": ["project-team"], "display_name": it.name}, {})
            for it in team.bots}
    assert FleetConfig(found.team, found.team, found.bots[team.lead], bots=bots).bots["zoe"].display_name == "Zoë 👩‍💻"
