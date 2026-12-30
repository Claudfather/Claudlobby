### Fixed — the workspace message box never spins forever, and a sent message shows at once

A message the person sends now appears in the chat straight away as their own bubble marked Sending, and the box is free again at once. The single request runs in the background and the mark turns to Sent, then Delivered. A refused send says Not sent and offers Try again, which asks before sending the text again as a new message. An unknown outcome says so and offers Check, which only reads the original receipt and never resends. The composer no longer shows a pending-rows panel or an "awaiting confirmation" count.

The automatic message-access rechecks are no longer skipped while an unrelated nudge or feedback read is still in flight, and a refreshed team keeps its place in the recheck schedule rather than starting it again. After three empty answers while the connection is ready, the box stops saying it is checking and shows a plain line with a Check again button. A refusal still says the person is not allowed, and "not yet" still says messages are turning on.

The owner action server now logs one line when it refuses or fails an action, with the exception class and any refusal code and nothing else, and one line per send or receipt with the time each step took, in step names and milliseconds only.
