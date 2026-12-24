### Changed — a render's processes start with no_new_privs set

The render scope's keeper (`heavy-slot.py run --profile render`) first sets the kernel's no_new_privs flag on itself, so nothing the render runs, COMMAND included, gains privileges through a setuid or setgid program or a file's capabilities: such a program runs with the render's own privileges. A keeper that cannot set the flag starts nothing: the render ends at exit 80, not started, and its runner says why.
