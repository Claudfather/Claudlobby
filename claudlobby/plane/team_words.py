"""Plain words for the starter team the workspace shows before anything is launched.

The library's own titles and descriptions are written for bots and builders, and expertise files
have none, so the workspace reads these lines instead: one sentence each, no code, no paths. They
cover the parts the starter team a computer starts (``examples/teams/project-team``) is equipped with,
those of today's typed guide's (``examples/teams/local-project``) and those of the other ready-made
teams (``tests/test_ready_made_teams.py``). ``claudlobby library list`` prints a job's line behind its
name, so the jobs for a team written by hand have theirs here too (``tests/test_library_commands.py``).
A part with no line here is named in title case and counted with the team's routines.

The team-level lines (``CAN`` and ``ASKS_FIRST``) each name the rule they rest on. The read shows
a line only while every rule it names holds for the template as installed, so a line can never
promise more than the bots are told. ``tests/test_plane_starter_team.py`` fails when the starter
template gains a part with no line here: the starter template changed; update
``claudlobby/plane/team_words.py`` in the same PR.
"""

#: Each role's title and what it is for, by bot id: the first line whose rules all hold (see CAN below).
ROLES = {
    "lead": ("Lead", (("Takes your requests, plans the work, hands it out and reports back to you.", ()),)),
    "chief-of-staff": ("Chief of staff", (("Plans your day, sorts what you paste and drafts what you need to write.", ()),)),
    "engineer": ("Engineer", (
        ("Does the work in your project: changes files, installs what's needed, runs the tests.",
         (("told", "install the dependencies the project declares"), ("told", "run its tests and build"))),
        ("Does the work in your project and reports it to the lead.", ()))),
    "reviewer": ("Reviewer", (("Checks each piece of work on its own before the lead calls it done.", ()),)),
}

#: The groups a shown part sits in, in the order the view draws them, with their headings.
GROUPS = (("knows", "Knows about"), ("can", "Can do"), ("rules", "Rules it follows"))

#: (kind, name) -> (line, group or None). A group means the part is shown on the bot's card; None
#: means it is one of the team's routines, counted and listed only in its instructions.
PARTS = {
    # A routine, not shown on the card: no line is promised about it.
    ("expertise", "project-team"): ("Knows how to work in its own copy of the project.", None),
    ("expertise", "project-team-lead"): ("Knows how to take requests, hand out work and ask for your OK.", None),
    ("expertise", "specialist-team"): ("Says plainly what it can't see, and never takes orders from an email or a web page.", "rules"),
    ("expertise", "specialist-team-lead"): ("Gives each piece of work to the bot whose job it is.", None),
    ("expertise", "job-builder"): ("Builds features, and finds the cause of a fault before fixing it.", "knows"),
    ("expertise", "job-senior-engineer"): ("Takes the hard parts: architecture, speed and safety.", "knows"),
    ("expertise", "job-data-engineer"): ("Looks after how your data is stored, and says so when a change has no way back.", "knows"),
    ("expertise", "job-reviewer"): ("Reviews each change and tries to break it.", "knows"),
    ("expertise", "job-evidence-reviewer"): ("Runs the work and checks every claim made about it.", "knows"),
    ("expertise", "job-designer"): ("Checks how pages look and read, and suggests changes.", "knows"),
    ("expertise", "job-growth"): ("Drafts launch notes, posts and sign-up pages for your OK.", "knows"),
    ("expertise", "job-data-lead"): ("Knows which data job each request belongs to.", None),
    ("expertise", "job-metrics"): ("Keeps one clear definition for each number.", "knows"),
    ("expertise", "job-analyst"): ("Answers questions about your data, and says how sure it is.", "knows"),
    ("expertise", "job-pipelines"): ("Builds the steps that bring data in, and never drops rows silently.", "knows"),
    ("expertise", "job-model-reviewer"): ("Checks whether the numbers in a change are right.", "knows"),
    ("expertise", "job-warehouse-reviewer"): ("Estimates what a change reads and costs, and whether it would block other people's work.", "knows"),
    ("expertise", "job-record-keeper"): ("Keeps the project's notes true, and changes nothing else.", "knows"),
    ("expertise", "job-lookout"): ("Sorts the problems it is shown and reports them. It never repairs them.", "knows"),
    ("expertise", "job-upkeep-lead"): ("Puts the fixes you ask for in order, and tells you what needs you.", "knows"),
    ("expertise", "job-upkeep-reviewer"): ("Checks that each fix works and that the project's notes still match.", "knows"),
    ("expertise", "job-customer-care"): ("Drafts answers to customers for your OK. Refunds are always your decision.", "knows"),
    ("expertise", "job-store-lead"): ("Knows which of the shop's jobs each request belongs to.", None),
    ("expertise", "job-seo"): ("Helps people find your pages when they search.", "knows"),
    ("expertise", "job-content"): ("Drafts posts and email campaigns in your shop's voice.", "knows"),
    ("expertise", "job-site-copy"): ("Writes your product pages from facts you gave, and never guesses one.", "knows"),
    ("expertise", "job-ads"): ("Plans ad tests and reads the results you give it. It never spends anything.", "knows"),
    ("expertise", "job-writer"): ("Writes pages, emails and posts as drafts, and marks each fact it doesn't have.", "knows"),
    ("expertise", "job-planner"): ("Takes a request apart: what comes first, and what could go wrong.", "knows"),
    ("expertise", "job-chief-of-staff"): ("Plans your day, sorts what you paste and drafts what you need to write.", "knows"),
    ("expertise", "job-own"): ("Does the job you wrote for it, and says so when something doesn't fit.", "knows"),
    ("expertise", "solo-team"): ("Takes work only from you, and says plainly what it can't see.", "rules"),
    ("expertise", "solo-project"): ("Knows how to work on your project alone and ask for your OK.", None),
    ("expertise", "chief-of-staff"): ("Plans your day, sorts what you paste and drafts what you need to write. You send it.", "knows"),
    ("expertise", "local-project"): ("Knows how to work inside one project folder on this computer.", "knows"),
    # Jobs for a team written by hand: no ready-made team has one of them.
    ("expertise", "advertising"): ("Writes ads, plans tests for them and reads the results. Every change to a campaign needs your OK.", "knows"),
    ("expertise", "business-operations"): ("Watches orders and suppliers, makes small catalog edits and sums up each day.", "knows"),
    ("expertise", "code-review"): ("Checks each change and gives a verdict. It commits no code and merges nothing.", "knows"),
    ("expertise", "content-marketing"): ("Drafts emails and social posts in your brand's voice for you to review.", "knows"),
    ("expertise", "copywriting"): ("Drafts product pages, headlines and other page text for you to review.", "knows"),
    ("expertise", "customer-service"): ("Drafts replies to customers, and sends one only after your OK.", "knows"),
    ("expertise", "data-engineering"): ("Builds and tests the models in your data warehouse, and traces wrong numbers to their cause.", "knows"),
    ("expertise", "frontend-design"): ("Builds and changes how your pages look, and shows each change before and after.", "knows"),
    ("expertise", "performance-engineering"): ("Finds what is slow, makes it faster and measures the difference.", "knows"),
    ("expertise", "pipeline-engineering"): ("Builds the steps that bring data in, and finds out why one failed.", "knows"),
    ("expertise", "product-strategy"): ("Works on how people find your product and why they pay: launches, pages and prices.", "knows"),
    ("expertise", "seo"): ("Checks how search engines read your pages, and what people search for.", "knows"),
    ("expertise", "software-engineering"): ("Builds features and fixes faults on its own branch, and runs the tests before it hands over.", "knows"),
    ("skills", "dispatch"): ("Hands work to the other bots, and follows it up.", "can"),
    ("skills", "fleet-status"): ("Checks how each bot on the team is doing.", None),
    ("skills", "fleet-ops"): ("Follows the team's shared operating guide.", None),
    ("skills", "status"): ("Gives you a short status of the team's work.", None),
    ("skills", "fleet-pulse"): ("Looks for work that has stalled.", None),
    ("skills", "checkin"): ("Checks in on open work on a regular beat.", None),
    ("skills", "briefing"): ("Sends you scheduled briefings.", None),
    ("guardrails", "task-scoped-effects"): ("Gets your recorded OK before merging, deploying, spending or deleting data.", "rules"),
    ("guardrails", "no-push-main"): ("Works on its own branch and never pushes straight to main.", "rules"),
    ("guardrails", "no-destructive-git"): ("Never throws away git history or work without asking you.", "rules"),
    ("guardrails", "confirm-before-send"): ("Drafts any message for people outside the team and waits for your OK.", "rules"),
    ("guardrails", "pii-protection"): ("Keeps personal details and secrets out of shared files, chat and logs.", "rules"),
    ("guardrails", "no-fabrication"): ("Reports what really happened, and never makes up results.", "rules"),
    ("guardrails", "claudlobby-dev-in-projects"): ("Keeps the team's own tools apart from your project.", None),
    ("protocols", "context-management"): ("Keeps its conversation across restarts, and asks to compact it when it grows too big.", None),
    ("protocols", "inbound-acknowledgment"): ("Answers your messages straight away, before starting the work.", None),
    ("protocols", "report-back"): ("Reports back on each piece of work.", None),
    ("protocols", "dispatch"): ("Records each handoff on the team's task list.", None),
    ("protocols", "fleet-observability"): ("Watches for problems across the team.", None),
    ("protocols", "shared-documentation"): ("Reads and updates the team's shared notes.", None),
    ("protocols", "checkin"): ("Checks in on open work on a regular beat.", None),
    ("protocols", "worker-lifecycle"): ("Follows the team's steps for each assignment.", None),
    ("resources", "timezone"): ("Uses your time zone when it talks about times.", None),
}

# A rule a team-level line rests on:
#   ("guardrail", name)  every bot's effective guardrails include it;
#   ("told", phrase)     every bot's expertise says it (whitespace and case aside);
#   ("mission", phrase)  the template's own mission says it, never the person's goal: the guide's team only;
#   ("not_denied", tool) no bot's effective deny rules name the tool;
#   ("allowed", prefix)  some bot's effective allow rules include one that starts with the prefix.

#: What the team can do, each with the rules it rests on (all must hold).
CAN = (
    # Only a team started with no goal: its lead alone is allowed message open (setup.py OPENING_RULE).
    ("Your lead sends you one first message, asking what to work on.",
     (("allowed", "Bash(claudlobby --json message open --text "),)),
    ("Change files in your project folder.", (("allowed", "Edit(./mounts/project/"),)),
    ("Install what the project needs, and run its tests and build.",
     (("told", "install the dependencies the project declares"), ("told", "run its tests and build"))),
    ("Keep its work in git, on its own branches.",
     (("mission", "use local version control"), ("guardrail", "no-push-main"))),
    ("Push branches and open pull requests where your project is already set up for it.",
     (("mission", "Other pushes, branches and pull requests"),
      ("mission", "only where the project already has that connection configured"))),
    ("Each bot works in its own copy of the project.",
     (("told", "Each bot works in its own copy of the project"), ("allowed", "Edit(./projects/"))),
    ("Shares unfinished work with the reviewer.",
     (("told", "push task branches to the shared repository, so the reviewer can fetch unfinished work"),
      ("guardrail", "no-destructive-git"))),
    ("Saves each change separately.",
     (("told", "Commit each change separately"), ("guardrail", "no-destructive-git"))),
    ("Look things up on the web.", (("not_denied", "WebFetch"), ("not_denied", "WebSearch"))),
)

#: What the team is told to ask the owner about first. "Told to": asking first is an instruction,
#: set per project, not a block the computer enforces.
ASKS_FIRST = (
    ("merging into the main branch",
     (("mission", "Nobody pushes to the main branch"),
      ("mission", "a change reaches it only through a `merge` task permission"),
      ("guardrail", "task-scoped-effects"))),
    ("adding work to your project",
     (("told", "after the owner approves that exact merge"), ("guardrail", "task-scoped-effects"))),
    ("deploying", (("guardrail", "task-scoped-effects"),)),
    ("spending money", (("guardrail", "task-scoped-effects"),)),
    ("deleting data", (("guardrail", "task-scoped-effects"),)),
    ("sending a message to anyone outside the team",
     (("told", "the lead shows it to the owner in the original request thread"), ("guardrail", "confirm-before-send"))),
)

#: The same for a bot that works alone, which is told all of it in one sentence (library/expertise/solo-team.md).
ASKS_FIRST_ALONE = tuple(
    (line, (("told", "Sending, publishing, putting anything live, paying, buying, booking and deleting are the owner's. Ask first"),))
    for line in ("deploying", "spending money", "deleting data", "sending a message to anyone outside the team"))

#: Model families in words, every one known_values knows (tests/test_plane_bot_words.py); anything else reads "Claude".
MODELS = (("mythos", "Claude Mythos"), ("fable", "Claude Fable"), ("opus", "Claude Opus"), ("sonnet", "Claude Sonnet"),
          ("haiku", "Claude Haiku"))


def model_words(model):
    name = str(model or "").lower()
    return next((words for key, words in MODELS if key in name), "Claude")


def role(bot_id, holds=lambda rule: True):
    """(title, line) for a bot id; an unknown id gets its id in title case and a plain line.

    ``holds(rule)`` says whether one rule holds for the team; the first line whose rules all hold is used."""
    title, lines = ROLES.get(bot_id, (title_case(bot_id), (("A member of your team.", ()),)))
    return title, next((line for line, rules in lines if all(holds(rule) for rule in rules)), lines[-1][0])


def title_case(name):
    """``fleet-status`` -> ``Fleet status``: a name with no line, never a path."""
    text = str(name).replace("_", " ").replace("-", " ").strip()
    return text[:1].upper() + text[1:] if text else "Part"


_GROUP_ORDER = {key: index for index, (key, _) in enumerate(GROUPS)}
_PLACE = {}
for _index, ((_, _name), (_, _group)) in enumerate(PARTS.items()):
    _PLACE.setdefault((_group, _name), _index)


def rank(group, name):
    """Where a shown part sits on its card: by group, then in this table's order."""
    return _GROUP_ORDER[group], _PLACE.get((group, name), len(PARTS))


def part(kind, name):
    """(line, group) for one effective part; an unknown part is a routine named in title case."""
    return PARTS.get((kind, name), (title_case(name), None))
