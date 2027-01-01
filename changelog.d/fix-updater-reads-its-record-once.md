### Changed — an update no longer parses its own record again at every save

An update saves its record hundreds of times, and before each save it read the whole record back and checked it. Now it still reads
the file and compares it with what it wrote last. Only when they differ, or in a new process, does it parse the record again. A save
of an 800 KB record takes about a third less time. What a save refuses, and the record's format, stay the same.
