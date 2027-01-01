"""#661 read-only MCP auto-grants — reads compose, writes stay prompt-gated.

A fragment ``_permissions_contract`` that declares ``read_only_tools`` splits
its tool universe: the read subset composes into ``settings.local.json`` as
exact per-tool allows (so headless bots never wedge on a read prompt), while
every other tool keeps prompting. The server wildcard is never emitted for
such a server, the paired integration's ``tool_grants`` must mirror the read
set exactly, and no library-derived layer (integration, skill, expertise,
guardrail) may cover a write — both directions hard-fail compose. fleet.yaml
``tool_permissions.allow`` stays the operator's explicit escape hatch.

The shipped split-contract library content is pinned here too — the mechanism
guarding writes is only as good as the curated lists it enforces.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest

from claudlobby import connectors
from claudlobby.composer import (
    _resolve_integration_grants,
    _resolve_mcp_permissions,
    compose_settings_local,
)
from claudlobby.config import BotConfig, FleetConfig, ConnectorEntry
from tests.conftest import shipped_servers
from tests.package_fixtures import source_package
from claudlobby.paths import Paths

REPO_DIR = Path(__file__).resolve().parent.parent

READS = ["getProduct", "listOrders", "listProducts"]
WRITES = ["createProduct", "updateProduct"]


def _build_library(
    root: Path,
    *,
    read_only: list[str] | None = READS,
    tools: list[str] | None = None,
    integration_grants: list[str] | None = None,
    skill_grants: list[str] | None = None,
) -> Paths:
    """Stage a split-contract shopify fragment + optional integration/skill files."""
    (root / "runtime" / "bots").mkdir(parents=True)
    mcp = root / "library" / "mcp"
    mcp.mkdir(parents=True)
    contract: dict = {"tools": READS + WRITES if tools is None else tools}
    if read_only is not None:
        contract["read_only_tools"] = read_only
    (mcp / "shopify.json").write_text(
        json.dumps(
            {
                "_permissions_contract": contract,
                "shopify": {"command": "npx", "args": ["-y", "shopify-mcp"]},
            }
        )
    )
    if integration_grants is not None:
        integ = root / "library" / "integrations"
        integ.mkdir(parents=True)
        grants_yaml = "".join(f'  - "{g}"\n' for g in integration_grants)
        (integ / "shopify.md").write_text(
            f"---\ntitle: shopify\ntool_grants:\n{grants_yaml}---\n\n# shopify\n"
        )
    if skill_grants is not None:
        skill_dir = root / "library" / "skills" / "catalog"
        skill_dir.mkdir(parents=True)
        grants_yaml = "".join(f'  - "{g}"\n' for g in skill_grants)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: catalog\ntool_grants:\n{grants_yaml}---\n\n# catalog\n\nbody\n"
        )
    return Paths(root=root, fleet_dir=root,
                 package=replace(source_package(), library=root / "library"))


def _bot(
    instances: list[str] | None = None, skills: list[str] | None = None
) -> BotConfig:
    return BotConfig(
        bot_id="worker",
        name="worker",
        expertise=["eng"],
        skills=skills or [],
        connectors=[ConnectorEntry(name="shopify", instances=instances or ["default"])],
    )


def _single_bot_fleet(bot: BotConfig) -> FleetConfig:
    return FleetConfig(manager=bot.bot_id, name="t", service_prefix="p", bots={bot.bot_id: bot})


class TestReadOnlySubsetEmission:
    """_resolve_mcp_permissions: read_only_tools → per-tool entries, never a wildcard."""

    def test_read_only_emits_exact_tools_no_wildcard(self, tmp_path):
        paths = _build_library(tmp_path / "r")
        result = _resolve_mcp_permissions(_bot(), paths)
        assert sorted(result) == [
            "mcp__shopify__getProduct",
            "mcp__shopify__listOrders",
            "mcp__shopify__listProducts",
        ]

    def test_write_tools_never_emitted(self, tmp_path):
        paths = _build_library(tmp_path / "r")
        result = _resolve_mcp_permissions(_bot(), paths)
        for write in WRITES:
            assert f"mcp__shopify__{write}" not in result

    def test_multi_instance_expands_read_only(self, tmp_path):
        paths = _build_library(tmp_path / "r")
        result = _resolve_mcp_permissions(_bot(instances=["prod", "staging"]), paths)
        assert "mcp__shopify-prod__getProduct" in result
        assert "mcp__shopify-staging__getProduct" in result
        assert len(result) == 2 * len(READS)

    def test_empty_read_only_list_emits_nothing(self, tmp_path):
        """Declared-but-empty read set = a fully prompt-gated server."""
        paths = _build_library(tmp_path / "r", read_only=[])
        assert _resolve_mcp_permissions(_bot(), paths) == []

    def test_read_only_outside_tools_raises(self, tmp_path):
        """A typo'd or renamed tool must fail compose, not silently grant nothing."""
        paths = _build_library(tmp_path / "r", read_only=["getProdcut"])
        with pytest.raises(ValueError, match="getProdcut"):
            _resolve_mcp_permissions(_bot(), paths)

    def test_read_only_without_tools_universe_raises(self, tmp_path):
        paths = _build_library(tmp_path / "r", tools=[], read_only=["getProduct"])
        with pytest.raises(ValueError, match="tool universe"):
            _resolve_mcp_permissions(_bot(), paths)

    def test_no_read_only_keeps_wildcard(self, tmp_path):
        """github/notion posture unchanged: full contract without a split → wildcard."""
        paths = _build_library(tmp_path / "r", read_only=None)
        assert _resolve_mcp_permissions(_bot(), paths) == ["mcp__shopify__*"]


class TestReadOnlyGrantGuardrail:
    """Integration tool_grants for a split server must mirror the read set exactly."""

    def test_wildcard_grant_fails_compose(self, tmp_path):
        paths = _build_library(tmp_path / "r", integration_grants=["mcp__shopify__*"])
        with pytest.raises(ValueError, match="read_only_tools"):
            _resolve_integration_grants(_bot(), paths)

    def test_write_tool_grant_fails_compose(self, tmp_path):
        paths = _build_library(
            tmp_path / "r",
            integration_grants=[
                *(f"mcp__shopify__{t}" for t in READS),
                "mcp__shopify__createProduct",
            ],
        )
        with pytest.raises(ValueError, match="createProduct"):
            _resolve_integration_grants(_bot(), paths)

    def test_instance_qualified_write_grant_fails_compose(self, tmp_path):
        """A pre-qualified instance grant can't smuggle a write past the prefix rewrite."""
        paths = _build_library(
            tmp_path / "r",
            integration_grants=[
                *(f"mcp__shopify__{t}" for t in READS),
                "mcp__shopify-prod__createProduct",
            ],
        )
        with pytest.raises(ValueError, match="read_only_tools"):
            _resolve_integration_grants(_bot(), paths)

    def test_partial_read_mirror_fails_with_directional_error(self, tmp_path):
        """Forgetting to mirror a read tool names the exact fix — the net that
        keeps reads composing once the legacy resolver's superset gate is cut."""
        paths = _build_library(
            tmp_path / "r", integration_grants=["mcp__shopify__getProduct"]
        )
        with pytest.raises(ValueError, match="missing read entries"):
            _resolve_integration_grants(_bot(), paths)

    def test_exact_read_grants_pass_and_rewrite_per_instance(self, tmp_path):
        paths = _build_library(
            tmp_path / "r",
            integration_grants=[f"mcp__shopify__{t}" for t in READS],
        )
        result = _resolve_integration_grants(_bot(instances=["prod"]), paths)
        assert sorted(result) == sorted(f"mcp__shopify-prod__{t}" for t in READS)

    def test_contract_less_integration_unaffected(self, tmp_path):
        """No read_only_tools declared → wildcard grants stay legal (github posture)."""
        paths = _build_library(
            tmp_path / "r", read_only=None, integration_grants=["mcp__shopify__*"]
        )
        assert _resolve_integration_grants(_bot(), paths) == ["mcp__shopify__*"]


class TestComposeEndToEnd:
    """compose_settings_local lands reads in allow and keeps writes/wildcards out."""

    def _compose(self, tmp_path, bot: BotConfig | None = None, **kwargs):
        paths = _build_library(tmp_path / "r", **kwargs)
        bot = bot or _bot()
        return compose_settings_local(bot, _single_bot_fleet(bot), paths)

    def test_reads_allowed_writes_absent(self, tmp_path):
        settings = self._compose(
            tmp_path, integration_grants=[f"mcp__shopify__{t}" for t in READS]
        )
        allow = settings["permissions"]["allow"]
        for read in READS:
            assert f"mcp__shopify__{read}" in allow
        assert "mcp__shopify__*" not in allow
        for write in WRITES:
            assert f"mcp__shopify__{write}" not in allow

    def test_wildcard_integration_fails_generation(self, tmp_path):
        with pytest.raises(ValueError, match="read_only_tools"):
            self._compose(tmp_path, integration_grants=["mcp__shopify__*"])

    def test_missing_integration_grants_trips_superset_gate(self, tmp_path):
        """Split contract without a grants-bearing integration file trips the
        migration-window superset gate (the no-file case; the partial-mirror
        case fails earlier with the directional error)."""
        with pytest.raises(ValueError, match="drop legacy MCP grants"):
            self._compose(tmp_path)


class TestUnionLayerWriteGuard:
    """No library-derived layer may cover a write of a split server (#661 F1).

    Skill ``tool_grants`` join the same allow union as integration grants; the
    union-layer assert must catch a write there, while the operator's
    fleet.yaml ``tool_permissions.allow`` stays exempt.
    """

    def _compose_with_skill(self, tmp_path, skill_grants: list[str]):
        paths = _build_library(
            tmp_path / "r",
            integration_grants=[f"mcp__shopify__{t}" for t in READS],
            skill_grants=skill_grants,
        )
        bot = _bot(skills=["catalog"])
        return compose_settings_local(bot, _single_bot_fleet(bot), paths)

    def test_skill_wildcard_fails_generation(self, tmp_path):
        with pytest.raises(ValueError, match="non-read tools"):
            self._compose_with_skill(tmp_path, ["mcp__shopify__*"])

    def test_skill_write_grant_fails_generation(self, tmp_path):
        with pytest.raises(ValueError, match="createProduct"):
            self._compose_with_skill(tmp_path, ["mcp__shopify__createProduct"])

    def test_skill_read_grant_passes(self, tmp_path):
        settings = self._compose_with_skill(tmp_path, ["mcp__shopify__getProduct"])
        assert "mcp__shopify__getProduct" in settings["permissions"]["allow"]

    def test_operator_tools_allow_write_stays_exempt(self, tmp_path):
        """fleet.yaml tool_permissions.allow is appended after the guard — the escape hatch."""
        paths = _build_library(
            tmp_path / "r", integration_grants=[f"mcp__shopify__{t}" for t in READS]
        )
        bot = _bot()
        bot.tool_permissions.allow.append("mcp__shopify__createProduct")
        settings = compose_settings_local(bot, _single_bot_fleet(bot), paths)
        allow = settings["permissions"]["allow"]
        assert "mcp__shopify__createProduct" in allow
        assert "mcp__shopify__updateProduct" not in allow


#: Every shipped server whose tools are split into reads and writes — self-extending pin.
SPLIT = {name: server for name, server in shipped_servers().items() if server.read_only is not None}
SPLIT_FRAGMENTS = list(SPLIT)

# The guide of a deprecated server grants none of its tools, so the test of the
# guides covers the current servers; Printify's is pinned at the end.
MIRRORED_FRAGMENTS = [name for name, server in SPLIT.items() if server.deprecated is None]


class TestShippedLibraryContent:
    """Pin every shipped split-contract fragment to the read-only guardrail."""

    # how_to_use is a static documentation reader — verified side-effect-free in
    # the packaged server source, granted alongside the get_*/list_* families.
    # The default heuristic: an auto-granted tool must LOOK like a read
    # (get_*/list_*/how_to_use). A server whose naming convention doesn't fit the
    # heuristic registers its verified reads in VERIFIED_NONSTANDARD_READS below —
    # a deliberate, human-curated exception per fragment. That review friction is
    # the point: a genuinely new read must be typed in by a human who confirmed it
    # does not mutate.
    READ_NAME_RE = re.compile(r"^(get|list)[_A-Z]|^how_to_use$")

    # Writes each split server exposes that must stay prompt-gated (never
    # auto-granted). An empty list = a verified PURE-READ server: the fragment
    # exposes no write tool, because the server is read-only (e.g. the GA4 Data
    # API) or the fragment drops writes server-side (posthog's readonly=true).
    # Every split fragment needs an entry — the curated ledger the write-guard
    # enforces.
    KNOWN_WRITES = {
        "shopify": [
            "createProduct",
            "updateProduct",
            "createRefund",
            "adjustInventory",
        ],
        "printify": [
            "create_product",
            "update_product",
            "delete_product",
            "publish_product",
            "upload_image",
        ],
        # homeassistant: hass-mcp 0.6.0. entity_action and call_service_tool
        # control devices; a bot that needs them unattended grants them in its
        # fleet.yaml tool_permissions.allow. restart_ha and the dashboard tools
        # restart HA or rewrite a dashboard in one call.
        "homeassistant": [
            "entity_action",
            "call_service_tool",
            "restart_ha",
            "set_dashboard_config",
            "add_card",
            "update_card",
            "remove_card",
            "move_card",
            "add_view",
            "update_view",
            "remove_view",
            "restore_dashboard",
        ],
        "google-analytics": [],
        "posthog": [],
        "google-search-console": [
            "add_site",
            "delete_site",
            "submit_sitemap",
            "delete_sitemap",
            "manage_sitemaps",
        ],
        # meta-ads: pure-read as shipped. meta-ads-mcp-server is write-capable
        # (19 create/update/delete/pause campaign+adset+ad, budget-schedule,
        # creative, and image-upload tools), but the fragment sets
        # META_ADS_ENABLE_WRITE_TOOLS=false, so the server never registers them —
        # the same server-side write-drop as posthog's readonly=true. Empty
        # list = a verified pure-read fragment.
        "meta-ads": [],
        # meta-business: NOT pure-read, and deliberately unlike its meta-ads
        # sibling. @mcpware/instagram-mcp@1.0.4 exposes no write-disable switch,
        # so all 8 write tools ARE registered and callable — this list plus the
        # compositor grant is the ONLY layer keeping them prompt-gated, where
        # meta-ads has two. Verified against the pinned tarball's dist/client.js:
        # 15 GET-issuing tool methods (the read_only_tools set) vs POST/DELETE
        # for these 8. Count methods, not "GET" literals — a naive grep returns
        # 17, because two are cache lookups inside request().
        # send_dm is the one to watch — it messages real customers.
        "meta-business": [
            "publish_media",
            "publish_carousel",
            "publish_reel",
            "post_comment",
            "reply_to_comment",
            "delete_comment",
            "hide_comment",
            "send_dm",
        ],
        # sentry: the address asks for ``access=inspect``, so the server offers no
        # tool that changes Sentry. These two send a report or a progress note.
        "sentry": ["onboarding_status_update", "submit_feedback_to_sentry_team"],
    }

    # Verified read-only tools whose names don't match READ_NAME_RE's get_*/list_*
    # heuristic. Each is confirmed side-effect-free in the pinned server source;
    # listing it here is the deliberate human sign-off. shopify/printify need no
    # entry — their reads all fit the heuristic.
    VERIFIED_NONSTANDARD_READS = {
        # meta-business: three reads that don't fit get_*/list_*. Each confirmed
        # side-effect-free in the pinned @mcpware/instagram-mcp@1.0.4 tarball's
        # dist/client.js — all three issue a bare GET and mutate nothing:
        #   validate_access_token -> GET me?fields=id (returns a bool)
        #   search_hashtag        -> GET ig_hashtag_search
        #   business_discovery    -> GET <ig-account-id>?fields=business_discovery(...)
        "meta-business": {
            "validate_access_token",
            "search_hashtag",
            "business_discovery",
        },
        # GA4 (analytics-mcp 1.1.1): four reports. Each confirmed read-only in
        # the pinned wheel's source, where each tool is annotated readOnlyHint
        # and only calls the GA4 Data API's report methods:
        #   run_report             -> data_v1beta.BetaAnalyticsDataClient.run_report
        #   run_realtime_report    -> data_v1beta.BetaAnalyticsDataClient.run_realtime_report
        #   run_conversions_report -> data_v1alpha.AlphaAnalyticsDataClient.run_report
        #   run_funnel_report      -> data_v1alpha.AlphaAnalyticsDataClient.run_funnel_report
        # The server asks Google only for the analytics.readonly scope unless
        # started with --allow-write, which the fragment never passes.
        "google-analytics": {
            "run_report",
            "run_realtime_report",
            "run_funnel_report",
            "run_conversions_report",
        },
        # posthog uses <resource>-<action> naming; none fit get_*/list_*.
        "posthog": {
            "organizations-get",
            "organization-details-get",
            "projects-get",
            "insights-get-all",
            "insight-get",
            "insight-query",
            "query-run",
            "query-generate-hogql-from-question",
            "dashboards-get-all",
            "dashboard-get",
            "event-definitions-list",
            "property-definitions",
            "properties-list",
        },
        # GSC: period comparison, URL index inspection, batched inspection, and
        # indexing-issue checks — all read-only in the pinned server source.
        "google-search-console": {
            "compare_search_periods",
            "inspect_url_enhanced",
            "batch_url_inspection",
            "check_indexing_issues",
        },
        # homeassistant: checked in the pinned hass-mcp 0.6.0 source. Each reads
        # HA's states (and its area map, through a POST to /api/template that
        # only renders a template); none calls a service or saves a dashboard.
        "homeassistant": {
            "domain_summary_tool",
            "search_entities_tool",
            "system_overview",
        },
        # meta-ads uses meta_ads_<verb>_<object> naming; none fit get_*/list_*.
        # All 35 are confirmed side-effect-free reads in the pinned
        # meta-ads-mcp-server@1.5.1 source (its 19 write tools are gated off —
        # see KNOWN_WRITES above).
        "meta-ads": {
            "meta_ads_list_ad_accounts",
            "meta_ads_get_ad_account_details",
            "meta_ads_get_activities_by_adaccount",
            "meta_ads_get_activities_by_adset",
            "meta_ads_get_ad_by_id",
            "meta_ads_get_ads_by_adaccount",
            "meta_ads_get_ads_by_campaign",
            "meta_ads_get_ads_by_adset",
            "meta_ads_get_adset_by_id",
            "meta_ads_get_adsets_by_ids",
            "meta_ads_get_adsets_by_adaccount",
            "meta_ads_get_adsets_by_campaign",
            "meta_ads_get_campaign_by_id",
            "meta_ads_get_campaigns_by_adaccount",
            "meta_ads_get_adcreatives_by_adaccount",
            "meta_ads_get_ad_creative_by_id",
            "meta_ads_get_ad_creatives_by_ad_id",
            "meta_ads_compute_image_crops",
            "meta_ads_get_adaccount_insights",
            "meta_ads_get_campaign_insights",
            "meta_ads_get_adset_insights",
            "meta_ads_get_ad_insights",
            "meta_ads_get_ad_images",
            "meta_ads_get_ad_previews",
            "meta_ads_get_ad_video",
            "meta_ads_get_image_by_hash",
            "meta_ads_get_account_pages",
            "meta_ads_search_pages_by_name",
            "meta_ads_fetch_pagination_url",
            "meta_ads_search_interests",
            "meta_ads_get_interest_suggestions",
            "meta_ads_search_behaviors",
            "meta_ads_search_demographics",
            "meta_ads_search_geo_locations",
            "meta_ads_estimate_audience_size",
        },
        # sentry: each says readOnlyHint true in getsentry/toolkit at a7a55523.
        "sentry": {
            "find_alert_rules",
            "find_dashboards",
            "find_dropped_events",
            "find_metric_monitors",
            "find_monitors",
            "find_project_members",
            "find_projects",
            "find_related_issues",
            "find_releases",
            "find_teams",
            "find_uptime_monitors",
            "render_issue_chart",
            "render_sentry_chart",
            "search_agent_conversations",
            "search_agent_names",
            "search_attributes",
            "search_docs",
            "search_errors",
            "search_issue_events",
            "search_issues",
            "search_logs",
            "search_metrics",
            "search_profiles",
            "search_replays",
            "search_traces",
            "whoami",
        },
    }

    def _tool_grants(self, name: str) -> list[str]:
        # The production reader, which _resolve_integration_grants composes from.
        paths = Paths(root=REPO_DIR, fleet_dir=REPO_DIR, package=source_package())
        return connectors.find_guide(paths, name).tool_grants

    def test_shipped_split_fragments_discovered(self):
        assert {"shopify", "printify"} <= set(SPLIT_FRAGMENTS)

    @pytest.mark.parametrize("name", SPLIT_FRAGMENTS)
    def test_read_only_is_subset_of_tools(self, name):
        read_only, tools = set(SPLIT[name].read_only), set(SPLIT[name].tools)
        # <= not <: a PURE-READ server (KNOWN_WRITES[name] == []) legitimately has
        # read_only == tools. A write-bearing server must keep its writes out of
        # the read set, so for those the subset is strict.
        assert read_only <= tools, "read set must be within the declared tool universe"
        if self.KNOWN_WRITES[name]:
            assert read_only < tools, "write-bearing server: reads must exclude writes"

    @pytest.mark.parametrize("name", SPLIT_FRAGMENTS)
    def test_read_only_names_match_read_patterns(self, name):
        """Every auto-granted tool must look like a read — a canary against a
        mutation ever slipping into the curated list. Reads that don't fit the
        get_*/list_* heuristic must be explicitly vetted in
        VERIFIED_NONSTANDARD_READS[name]."""
        allowed = self.VERIFIED_NONSTANDARD_READS.get(name, set())
        for tool in SPLIT[name].read_only:
            assert self.READ_NAME_RE.match(tool) or tool in allowed, (
                f"{tool} is not get_*/list_* and is not vetted in "
                f"VERIFIED_NONSTANDARD_READS[{name!r}]"
            )

    @pytest.mark.parametrize("name", MIRRORED_FRAGMENTS)
    def test_a_shipped_guide_grants_its_servers_reads_and_nothing_beside_them(self, name):
        """The reads come from the server's own list, so there is no second list to
        compare. What this finds is a folder whose ``tool_grants`` adds to them."""
        expected = {f"mcp__{name}__{t}" for t in SPLIT[name].read_only}
        assert set(self._tool_grants(name)) == expected

    @pytest.mark.parametrize("name", SPLIT_FRAGMENTS)
    def test_known_writes_stay_prompt_gated(self, name):
        writes = self.KNOWN_WRITES.get(name)
        assert writes is not None, (
            f"add {name} to KNOWN_WRITES — every split fragment needs an entry "
            "([] for a verified pure-read server with no write tools)"
        )
        grants = self._tool_grants(name)
        for write in writes:
            assert write in SPLIT[name].tools, (
                "write must stay in the declared universe"
            )
            assert write not in SPLIT[name].read_only
            assert f"mcp__{name}__{write}" not in grants


def test_sentrys_address_asks_for_reading_alone_and_for_one_organization():
    """Without ``access`` the server offers a token everything it may do, and
    without an organization every one its owner belongs to."""
    wire = shipped_servers()["sentry"].entries["sentry"]
    assert wire["url"] == "https://mcp.sentry.dev/mcp/${SENTRY_ORG}?access=inspect"
    assert wire["headers"] == {"Authorization": "Sentry-Bearer ${SENTRY_ACCESS_TOKEN}"}


def test_a_tool_sentrys_guide_sends_a_bot_to_runs_without_asking():
    """The only others it names are the two it says to leave to a person."""
    text = (REPO_DIR / "library/connectors/sentry/guide.md").read_text()
    named = set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", text))
    server = shipped_servers()["sentry"]
    assert named - set(server.read_only) == set(server.tools) - set(server.read_only)


def test_the_example_for_a_teams_own_sentry_can_be_used(tmp_path):
    """Its token has a name of its own, or the hourly check would send it to sentry.io."""
    page = (REPO_DIR / "documentation/integrations.md").read_text()
    example = next(block for block in re.findall(r"```json\n(.*?)```", page, re.S) if "@sentry/mcp-server" in block)
    own = tmp_path / "library/mcp/sentry.json"
    own.parent.mkdir(parents=True)
    own.write_text(example)
    server = connectors.find_server(Paths(root=REPO_DIR, fleet_dir=tmp_path, package=source_package()), "sentry")
    assert not server.shipped
    asked = set(re.findall(r"\$\{(\w+)\}", json.dumps(server.wire)))
    assert asked == set(server.keys) == {"SENTRY_AUTH_TOKEN", "SENTRY_HOST", "SENTRY_ORG"}
    assert server.wire["args"][-3:] == ["${SENTRY_ORG}/", "--access", "inspect"]


class TestShippedHomeAssistantGrant:
    """The shipped Home Assistant grant: hass-mcp's 17 reads, never the server.

    hass-mcp 0.6.0 serves 29 tools. The library grants the 17 that only read;
    the 12 that change HA prompt unless a bot's fleet.yaml grants them in
    ``tool_permissions.allow``. A bot that controls devices grants
    ``entity_action`` and ``call_service_tool`` there and composes exactly 19.
    Composed from the shipped library, so the wildcard coming back by either
    path (the server's ``tools`` going back to ``all``, or a ``tool_grants`` of
    ``mcp__homeassistant__*``) fails these tests.
    """

    READS = {
        "domain_summary_tool",
        "get_dashboard_config",
        "get_entities_by_area",
        "get_entity",
        "get_error_log",
        "get_history",
        "get_history_range",
        "get_statistics",
        "get_statistics_range",
        "get_version",
        "list_automations",
        "list_dashboard_backups",
        "list_dashboards",
        "list_entities",
        "list_view_sections",
        "search_entities_tool",
        "system_overview",
    }
    DEVICE_CONTROL = {"call_service_tool", "entity_action"}
    PROMPTING = {
        "restart_ha",
        "set_dashboard_config",
        "add_card",
        "update_card",
        "remove_card",
        "move_card",
        "add_view",
        "update_view",
        "remove_view",
        "restore_dashboard",
    }

    @staticmethod
    def _names(tools) -> list[str]:
        return sorted(f"mcp__homeassistant__{t}" for t in tools)

    def _composed(self, tmp_path, operator_allow: list[str]) -> list[str]:
        """The bot's composed ``mcp__homeassistant`` allows, from the shipped library."""
        (tmp_path / "runtime" / "bots").mkdir(parents=True)
        paths = Paths(root=tmp_path, fleet_dir=tmp_path, package=source_package())
        bot = BotConfig(
            bot_id="worker",
            name="worker",
            expertise=["eng"],
            connectors=[ConnectorEntry(name="homeassistant", instances=["default"])],
        )
        bot.tool_permissions.allow.extend(operator_allow)
        settings = compose_settings_local(bot, _single_bot_fleet(bot), paths)
        return sorted(
            p for p in settings["permissions"]["allow"] if p.startswith("mcp__homeassistant")
        )

    def test_contract_splits_the_29_tools(self):
        universe = self.READS | self.DEVICE_CONTROL | self.PROMPTING
        assert len(universe) == 29
        assert set(SPLIT["homeassistant"].tools) == universe
        assert set(SPLIT["homeassistant"].read_only) == self.READS

    def test_library_grants_the_17_reads_and_no_wildcard(self, tmp_path):
        composed = self._composed(tmp_path, [])
        assert "mcp__homeassistant__*" not in composed
        assert composed == self._names(self.READS)

    def test_device_control_grant_composes_exactly_the_19(self, tmp_path):
        composed = self._composed(tmp_path, self._names(self.DEVICE_CONTROL))
        assert "mcp__homeassistant__*" not in composed
        assert composed == self._names(self.READS | self.DEVICE_CONTROL)
        assert not set(composed) & set(self._names(self.PROMPTING))


class TestShippedPrintifyIsDeprecated:
    """The shipped Printify MCP fragment is deprecated; the integration is the API.

    The integration grants no ``mcp__printify__`` tool. A bot that still lists
    the fragment composes exactly the fragment's read set from its own contract:
    never the wildcard, never a write.
    """

    @staticmethod
    def _paths(root: Path) -> Paths:
        (root / "runtime" / "bots").mkdir(parents=True)
        return Paths(root=root, fleet_dir=root, package=source_package())

    def test_the_fragment_is_marked_and_names_its_replacement(self, tmp_path):
        note = connectors.find_server(self._paths(tmp_path), "printify").deprecated
        assert note is not None
        assert "skills: [printify]" in note and "printify: {server: false}" in note

    def test_the_integration_keeps_its_env_contract_and_grants_no_mcp_tool(self, tmp_path):
        guide = connectors.find_guide(self._paths(tmp_path), "printify")
        assert {k: v["secret"] for k, v in guide.keys.items()} == {
            "PRINTIFY_API_KEY": True,
            "PRINTIFY_SHOP_ID": False,
        }
        assert guide.tool_grants == []

    def test_a_bot_that_still_lists_it_composes_exactly_its_reads(self, tmp_path):
        paths = self._paths(tmp_path)
        bot = BotConfig(
            bot_id="worker",
            name="worker",
            expertise=["eng"],
            connectors=[ConnectorEntry(name="printify", instances=["default"])],
        )
        settings = compose_settings_local(bot, _single_bot_fleet(bot), paths)
        composed = sorted(
            p for p in settings["permissions"]["allow"] if p.startswith("mcp__printify")
        )
        reads = SPLIT["printify"].read_only
        assert len(reads) == 10
        assert composed == sorted(f"mcp__printify__{tool}" for tool in reads)
