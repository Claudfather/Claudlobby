### Docs — heavy-slot's exit 80 names the cases it covers (#3282)

`heavy-slot.py run` exits 80 when the wrapper refused the run or a render could not start its job, and 127 or 126 when the slot was taken but the command could not be found or executed. Its docstring and the fleet.yaml schema said 80 meant any job that never started, which also fits that last case; they now name each. Four other entries in this release gave one of these refusals as exit 2 and now say 80, the code it returns since #3282.
