### Fixed — A bot on Claude Fable or Mythos is named as one, not just "Claude"

The workspace's Bots tab names the model each bot runs on. Its words covered Opus, Sonnet and Haiku only, so a bot on Fable or Mythos read just "Claude". It now says "Claude Fable" or "Claude Mythos". The start card uses the same words, for when a starter team runs on one of them. A test now fails when `known_values.py` knows a model family that has no words.
