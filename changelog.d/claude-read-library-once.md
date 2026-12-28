### Changed — an update or a change of a team no longer parses the same library files again and again

- Rendering a team asked for the same few hundred files thousands of times and parsed the YAML at the top of each one anew. Now a program keeps what the last 1,024 of these texts held, more than the library has, and gives every caller a copy of its own. Changing a bot's voice in a team of eight took 4.1 to 4.9 seconds on a Mac mini from the yes to the answer, and now takes 2.5 to 3.3.
