### Changed — each test worker gets its next test one at a time

The Linux groups and the Mac halves hand each worker one test at a time instead of a
block. A worker no longer ends with a block of slow tests while the others wait.
