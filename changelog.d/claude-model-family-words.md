### Fixed — A bot on Claude Fable or Mythos is named as one, not just "Claude"

The start card and the workspace's Bots tab name the model each bot runs on. Their words covered Opus, Sonnet and Haiku only, so a bot on Fable or Mythos read just "Claude". Both now say "Claude Fable" or "Claude Mythos". A test now fails when `known_values.py` knows a model family that has no words.
