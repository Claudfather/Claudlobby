"""Finite mission request shapes shared by direct, connected and SSH owner transports."""
from ..git_update import valid_mission_target

FIELDS = {"mission-read": (), "mission-preview": ("mission",),
          "mission-recompose": ("mission", "request_id", "review"), "mission-status": ("request_id",)}


def valid_request(action, payload):
    if type(payload) is not dict or action not in FIELDS:
        return False
    required = {"room", *FIELDS[action]}
    if "target" in payload:
        if action == "mission-status" or not valid_mission_target(payload["target"]):
            return False
        required.add("target")
    return set(payload) == required
