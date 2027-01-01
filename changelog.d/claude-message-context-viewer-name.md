### Added — the owner's message context names the person who is asking

`context` for a message (`POST /api/owner/connected/actions/context`) gains `viewer_alias`: the name the person was allowed to write as, such as `human:sam`. It is the same name their messages carry as `sender_alias` in the room, so a screen can show a person's own messages as theirs. It sits beside `viewer_actor_uid`, the same person's id. Who may write, and what is recorded, stays as it was.
