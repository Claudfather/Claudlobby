"""Provider status pages for the key check's tests (#2424, #3400).

``provider-status/`` holds pages in the shape of the two the key check reads,
``status.railway.com/api/status`` and GitHub's
``githubstatus.com/api/v2/summary.json``, as captured live on 2026-10-21. Each
holds one state of a provider's API, for testing how a refused key reads in
that state:

- ``railway-api-incident``: an open incident whose components include the API
  (PARTIAL_OUTAGE), so a refusal reads ``no_answer``.
- ``railway-builds-incident``: an open incident on builds only, so a refusal
  still reads ``rejected``.
- ``railway-operational``: no open incident, so a refusal reads ``rejected``.
- ``github-operational``: every component operational and no incident, so a
  refusal reads ``rejected``.
- ``github-api-incident``: "API Requests" in partial_outage and an open
  incident listing it, so a refusal reads ``no_answer``.
"""

from pathlib import Path

PAGES = Path(__file__).parent / "provider-status"
