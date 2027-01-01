"""Each start of the computer goes on record once, with how the boot before it ended (#1644, #995).

The computer is made up throughout: a test states what the boot ID, the journal and the clock answer, and the
Mac answers are outputs saved in the form its tools print them. Nothing here reads this computer's own boot.
"""

from __future__ import annotations

import fcntl
import json
from pathlib import Path
import re
import subprocess

import pytest

from claudlobby import host_boot_record as boot_record
from claudlobby.__main__ import main
from claudlobby.plane import emit_api
from claudlobby.plane.registries import SYSTEM_EVENT_SEVERITY
from claudlobby.plane.retention import PRUNABLE_SYSTEM_EVENTS
from tests.plane_setup import initialize_plane

NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
A = "aaaaaaaa-0000-4000-8000-000000000001"
B = "bbbbbbbb-0000-4000-8000-000000000002"
C = "cccccccc-0000-4000-8000-000000000003"


class Computer:
    """What the computer answers, as a test states it."""

    def __init__(self, boot=A, up=100.0, synced=True, ended=("clean", "2027-01-15T07:59:00Z"), between=0,
                 shows=None):
        self.boot, self.up, self.synced, self.how, self.missed = boot, up, synced, ended, between
        self.shows = shows
        self.journal_reads, self.log_reads = [], []

    def boot_id(self):
        return self.boot

    def uptime(self):
        return self.up

    def clock_synced(self):
        return self.synced

    def ended(self, before):
        self.journal_reads.append(before)
        return self.how

    def between(self, before, current):
        return self.missed

    def log_shows(self, before):
        self.log_reads.append(before)
        return self.shows


def tick(root, computer, taken, now=NOW):
    return boot_record.tick(root, computer, record=taken.append, now=now)


def told(request):
    return request["payload"]["data"]["data"]


def refuse(request):
    raise RuntimeError("the database is locked")


def test_the_first_pass_ever_records_this_boot_and_knows_nothing_before_it(tmp_path):
    computer, taken = Computer(), []
    tick(tmp_path, computer, taken)
    (request,) = taken
    assert told(request) == {"boot_id": A, "started_at": "2027-01-15T07:58:20Z", "clock": "confirmed",
                             "before_boot_id": None, "ended": "not known", "last_wrote": None,
                             "last_wrote_by": None, "boots_between": None}
    assert computer.journal_reads == []


def test_a_second_pass_in_the_same_boot_records_nothing(tmp_path):
    taken = []
    tick(tmp_path, Computer(), taken)
    said = tick(tmp_path, Computer(up=1000.0), taken, now=NOW + 900)
    assert len(taken) == 1 and "nothing new" in said


def test_a_new_boot_is_recorded_with_how_the_one_in_the_state_file_ended(tmp_path):
    taken = []
    tick(tmp_path, Computer(boot=A), taken)
    computer = Computer(boot=B, ended=("not clean", "2027-01-15T08:10:00Z"), between=2)
    tick(tmp_path, computer, taken, now=NOW + 3600)
    assert computer.journal_reads == [A]  # the boot the state file holds, not "the one before"
    data = told(taken[1])
    assert data["boot_id"] == B and data["before_boot_id"] == A
    assert (data["ended"], data["last_wrote"], data["last_wrote_by"]) == ("not clean", "2027-01-15T08:10:00Z",
                                                                         "journal")
    assert data["boots_between"] == 2


def test_a_journal_that_says_nothing_leaves_the_last_pass_as_the_last_trace(tmp_path):
    taken = []
    tick(tmp_path, Computer(boot=A), taken)
    tick(tmp_path, Computer(boot=A, up=1000.0), taken, now=NOW + 900)
    tick(tmp_path, Computer(boot=B, ended=("not known", None)), taken, now=NOW + 3600)
    data = told(taken[1])
    assert (data["ended"], data["last_wrote"], data["last_wrote_by"]) == ("not known", "2027-01-15T08:15:00Z",
                                                                         "health check")


def test_an_unconfirmed_clock_is_waited_for_an_hour_and_then_recorded_as_such(tmp_path):
    taken = []
    assert "clock" in tick(tmp_path, Computer(synced=False, up=600.0), taken)
    assert taken == []
    tick(tmp_path, Computer(synced=False, up=3700.0), taken, now=NOW + 3100)
    assert told(taken[0])["clock"] == "not confirmed"


def test_a_clock_that_comes_right_gives_the_start_from_the_right_time(tmp_path):
    taken = []
    tick(tmp_path, Computer(synced=False, up=600.0), taken, now=NOW - 86_400)  # a day behind
    tick(tmp_path, Computer(synced=True, up=1500.0), taken, now=NOW)
    assert (told(taken[0])["started_at"], told(taken[0])["clock"]) == ("2027-01-15T07:35:00Z", "confirmed")


def test_a_clock_that_cannot_be_asked_is_not_waited_for_and_not_called_confirmed(tmp_path):
    taken = []
    tick(tmp_path, Computer(synced=None), taken)
    assert told(taken[0])["clock"] == "not confirmed"


def test_a_record_that_fails_is_tried_again_without_reading_the_journal_twice(tmp_path):
    tried = []
    tick(tmp_path, Computer(boot=A), [])

    def keep_and_refuse(request):
        tried.append(request)
        refuse(request)

    computer = Computer(boot=B)
    assert "did not take" in boot_record.tick(tmp_path, computer, record=keep_and_refuse, now=NOW + 60)
    taken = []
    tick(tmp_path, computer, taken, now=NOW + 960)
    assert computer.journal_reads == [A]
    assert taken[0]["event_id"] == tried[0]["event_id"] and told(taken[0])["before_boot_id"] == A


def test_a_boot_that_could_not_be_recorded_is_still_recorded_after_the_next_start(tmp_path):
    taken = []
    tick(tmp_path, Computer(boot=A), taken)
    boot_record.tick(tmp_path, Computer(boot=B), record=refuse, now=NOW + 3600)
    tick(tmp_path, Computer(boot=C), taken, now=NOW + 7200)
    assert [told(request)["boot_id"] for request in taken] == [A, B, C]
    assert told(taken[2])["before_boot_id"] == B


def test_a_start_that_ends_before_the_clock_is_set_is_still_recorded(tmp_path):
    taken = []
    tick(tmp_path, Computer(boot=A), taken)
    second = Computer(boot=B, synced=False, up=600.0)
    assert "clock" in tick(tmp_path, second, taken, now=NOW + 700)
    third = Computer(boot=C, ended=("not clean", "2027-01-15T08:20:00Z"))
    tick(tmp_path, third, taken, now=NOW + 2000)
    assert [told(one)["boot_id"] for one in taken] == [A, B, C]
    assert (told(taken[1])["clock"], told(taken[1])["before_boot_id"]) == ("not confirmed", A)
    assert told(taken[1])["started_at"] == "2027-01-15T08:01:40Z"
    assert told(taken[2])["before_boot_id"] == B
    assert (second.journal_reads, third.journal_reads) == ([A], [B])


def test_a_start_that_was_waited_for_is_read_about_once_and_gets_the_set_clock(tmp_path):
    taken = []
    tick(tmp_path, Computer(boot=A), taken)
    waited = Computer(boot=B, synced=False, up=600.0)
    tick(tmp_path, waited, taken, now=NOW + 700)
    waited.synced, waited.up = True, 900.0
    tick(tmp_path, waited, taken, now=NOW + 3000)
    tick(tmp_path, waited, taken, now=NOW + 6600)
    assert [told(one)["boot_id"] for one in taken] == [A, B] and waited.journal_reads == [A]
    assert (told(taken[1])["clock"], told(taken[1])["started_at"]) == ("confirmed", "2027-01-15T08:35:00Z")


def test_one_boot_has_one_event_id_whatever_is_read_about_it(tmp_path):
    first, second = [], []
    tick(tmp_path / "one", Computer(), first)
    tick(tmp_path / "two", Computer(up=900.0), second, now=NOW + 900)
    assert first[0]["event_id"] == second[0]["event_id"]


def test_a_state_file_that_cannot_be_read_or_written_fails_nothing(tmp_path):
    (tmp_path / boot_record.STATE).mkdir(parents=True)  # neither readable as a file nor replaceable
    taken = []
    tick(tmp_path, Computer(), taken)
    assert told(taken[0])["ended"] == "not known"


def test_a_state_file_with_other_content_is_read_as_no_state(tmp_path):
    state = tmp_path / boot_record.STATE
    state.parent.mkdir(parents=True)
    state.write_text("[1, 2")
    taken = []
    tick(tmp_path, Computer(), taken)
    assert told(taken[0])["before_boot_id"] is None
    assert json.loads(state.read_text())["boot_id"] == A


def test_a_pass_while_another_holds_the_lock_records_nothing(tmp_path):
    lock = tmp_path / boot_record.LOCK
    lock.parent.mkdir(parents=True)
    with lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        taken = []
        assert "another" in tick(tmp_path, Computer(), taken)
    assert taken == []


def test_a_computer_that_gives_no_boot_id_records_nothing(tmp_path):
    taken = []
    assert "cannot be identified" in tick(tmp_path, Computer(boot=None), taken)
    assert taken == []


def test_the_event_is_a_notice_about_the_computer_and_is_never_pruned(tmp_path):
    taken = []
    tick(tmp_path, Computer(), taken)
    (request,) = taken
    assert request["fleet"] == "_host" and request["payload"]["subject_kind"] == "host"
    assert SYSTEM_EVENT_SEVERITY["host_rebooted"] == "notice"
    assert "host_rebooted" not in PRUNABLE_SYSTEM_EVENTS


# --- Linux: what the journal and the clock answer -----------------------------------------------------------

def linux(**answers):
    """A Linux probe whose commands answer what is given, keyed by the program's name; None is a failure."""
    asked = []

    def run(argv):
        asked.append(argv)
        begun = any(part.startswith("MESSAGE_ID=") for part in argv)
        if begun:
            return answers.get("begun", "")  # no such message prints nothing
        if "_TRANSPORT=kernel" in argv:
            return answers.get("kernel")
        if "--lines=1" in argv:
            return answers.get("end")  # the last line of that boot
        return answers.get("list_boots" if "--list-boots" in argv else argv[0])

    probe = boot_record.LinuxBoot(run=run)
    probe.asked = asked
    return probe


def journal(*rows):
    return "".join(json.dumps({"__REALTIME_TIMESTAMP": str(int((NOW + i) * 1e6)), **row}) + "\n"
                   for i, row in enumerate(rows))


_WORK = {"SYSLOG_IDENTIFIER": "kernel", "MESSAGE": "usb 1-1: new device"}
_TARGET = {"_PID": "1", "SYSLOG_IDENTIFIER": "systemd", "UNIT": "poweroff.target",
           "MESSAGE": "Reached target poweroff.target - System Power Off."}
_STOPPED = {"SYSLOG_IDENTIFIER": "systemd-journald", "MESSAGE": "Journal stopped"}
_STARTED = {"SYSLOG_IDENTIFIER": "systemd-journald", "MESSAGE": "Journal started"}


@pytest.mark.parametrize("rows", [
    (_WORK, _TARGET, _WORK),
    (_WORK, _STOPPED),
    (_WORK, {"SYSLOG_IDENTIFIER": "systemd-shutdown", "MESSAGE": "Syncing filesystems and block devices."}),
])
def test_a_tail_with_a_sign_of_an_orderly_shutdown_is_clean(rows):
    ended, last = linux(journalctl=journal(*rows)).ended(A)
    assert ended == "clean" and last == f"2027-01-15T08:00:0{len(rows) - 1}Z"


@pytest.mark.parametrize("rows", [
    (_WORK, _WORK),
    (_WORK, {"_PID": "1", "SYSLOG_IDENTIFIER": "systemd", "MESSAGE": "Stopping cron.service..."}),
    (_STOPPED, _STARTED, _WORK),  # the journal service was restarted, and then it just ends
    (_WORK, {**_TARGET, "_PID": "812"}),  # a user's own service manager reaching its target
])
def test_a_tail_without_one_is_not_clean(rows):
    assert linux(journalctl=journal(*rows)).ended(A)[0] == "not clean"


def test_a_shutdown_that_had_begun_is_clean_although_it_did_not_get_to_its_end():
    stopping = {"_PID": "1", "SYSLOG_IDENTIFIER": "systemd", "MESSAGE": "Stopping cron.service..."}
    begun = {"SYSLOG_IDENTIFIER": "systemd-logind", "MESSAGE": "System is powering down.",
             "MESSAGE_ID": "98268866d1d54a499c4e98921d93bc40"}
    probe = linux(journalctl=journal(_WORK, stopping), begun=journal(begun))
    assert probe.ended(A) == ("clean", "2027-01-15T08:00:01Z")
    asked = probe.asked[1]
    assert f"--boot={A.replace('-', '')}" in asked
    # asked for by its ID in the whole boot, and only of lines that root wrote
    assert "MESSAGE_ID=98268866d1d54a499c4e98921d93bc40" in asked and "_UID=0" in asked


def test_a_question_that_could_not_be_asked_is_not_known_rather_than_not_clean():
    probe = linux(journalctl=journal(_WORK), begun=None)
    assert probe.ended(A) == ("not known", "2027-01-15T08:00:00Z")


@pytest.mark.parametrize("answer", [None, "", "no journal files were found\n"])
def test_a_journal_that_cannot_be_read_is_not_known(answer):
    assert linux(journalctl=answer).ended(A) == ("not known", None)


def test_the_journal_is_asked_for_the_boot_by_its_id_and_for_the_last_lines_only():
    probe = linux(journalctl=journal(_WORK))
    probe.ended(A)
    argv = probe.asked[0]
    assert argv[0] == "journalctl" and f"--boot={A.replace('-', '')}" in argv and "--lines=200" in argv


def test_the_boots_between_are_counted_from_the_list():
    listed = "IDX BOOT ID                          FIRST ENTRY                 LAST ENTRY\n" + "".join(
        f" {i} {boot.replace('-', '')} Fri 2027-01-15 0{i} Fri 2027-01-15 0{i}\n" for i, boot in enumerate((A, B, C)))
    assert linux(list_boots=listed).between(A, C) == 1
    assert linux(list_boots=listed).between(B, C) == 0
    assert linux(list_boots=listed).between("dddddddd-0000-4000-8000-000000000004", C) is None
    assert linux(list_boots=None).between(A, C) is None


# --- Linux: what the kernel's lines show before the end -----------------------------------------------------

def line(seconds, message, **other):
    """A line as the journal gives it, `seconds` after that start: the kernel's own unless `other` says not."""
    return {"__MONOTONIC_TIMESTAMP": str(int(seconds * 1e6)), "_TRANSPORT": "kernel", "SYSLOG_FACILITY": "0",
            "SYSLOG_IDENTIFIER": "kernel", "MESSAGE": message, **other}


def shows(*rows, end=1000):
    probe = linux(end=journal(line(end, "the last line", _TRANSPORT="journal")), kernel=journal(*rows))
    return probe.log_shows(A)


_OOM = "Out of memory: Killed process 42 (made-up) total-vm:1kB, anon-rss:0kB"
_STORAGE_ERROR = "blk_update_request: I/O error, dev mmcblk0, sector 8"
_HUNG_TASK = "INFO: task made-up:123 blocked for more than 122 seconds."


@pytest.mark.parametrize("message, said", [
    (_OOM, ["out of memory"]),
    ("Out of memory (oom_kill_allocating_task): Killed process 42 (made-up)", ["out of memory"]),
    ("Kernel panic - not syncing: Out of memory and no killable processes...", ["out of memory"]),
    # without the panic it can be one service's limit, or a request by hand
    ("Out of memory and no killable processes...", []),
    ("Kernel panic - not syncing: System is deadlocked on memory", ["out of memory"]),
    (_HUNG_TASK, ["a hung task"]),
    ("INFO: task made-up:123 blocked in I/O wait for more than 122 seconds.", ["a hung task"]),
    # the line carries the process's name, which is not to be read as an error
    ("INFO: task I/O error:7 blocked for more than 122 seconds.", ["a hung task"]),
    ("Out of memory: Killed process 7 (I/O error) total-vm:1kB", ["out of memory"]),
    ("Memory cgroup out of memory: Killed process 42 (made-up)", []),  # one service's limit, not the computer's
    ("made-up 0000:01:00.0: Out of memory", []),  # a driver's own words
    ("usb 1-1: new full-speed USB device", []),
])
def test_a_line_of_the_kernel_is_named_in_the_words_of_the_list(message, said):
    assert shows(line(990, message)) == said


_MMCBLK, _OTHER = "EXT4-fs (mmcblk0p2): ", "EXT4-fs (sda2): "
_DELAYED = "Delayed block allocation failed for inode 12 at logical offset 0 with max blocks 1 with error 5"
# The kernel's own messages, with made-up values. Each is a real error of a disk or a card.
_ERRORS = (
    _STORAGE_ERROR,
    "critical medium error, dev sda, sector 8 op 0x0:(READ) flags 0x0 phys_seg 1 prio class 2",
    "mmc0: Timeout waiting for hardware interrupt.",
    "mmcblk0: error -110 transferring data",
    "mmcblk0: Card stuck in programming state!",
    "mmc_host mmc1: Timeout sending command (cmd 0x202000 arg 0x0 status 0x80202000)",
    "EXT4-fs error (device mmcblk0p2): made_up:12: comm made-up: made up",
    _MMCBLK + _DELAYED, _OTHER + _DELAYED,
    _MMCBLK + "error loading journal", _OTHER + "error loading journal",
    "FAT-fs (mmcblk0p1): error, corrupted directory (invalid entries)",
    "FAT-fs (sda1): error, corrupted directory (invalid entries)",
    "BTRFS error (device sda1): bdev /dev/sda1 errs: wr 1, rd 0, flush 0, corrupt 0, gen 0",
    "BTRFS critical (device sda1): corrupt leaf: made up",
    "BTRFS: error (device sda1) in made_up:12: errno=-5 IO failure",
    "BTRFS warning (device sda1): csum failed root 5 ino 257 off 0 csum 0x1a expected csum 0x2b mirror 1",
    "BTRFS warning (device sda1): checksum verify failed on logical 8 mirror 1 wanted 0x1a found 0x2b level 0",
)
# None of these is an error of a disk or a card, though each names one or speaks of an error.
_ORDINARY = (
    "brcmfmac mmc1:0001:1: Direct firmware load for made-up.bin failed with error -2",
    "mmc1: error -110 whilst initialising SDIO card",
    "mmc0: unspecified timeout for CMD6 - use generic",
    _MMCBLK + "mounted filesystem with ordered data mode. Opts: errors=remount-ro. Quota mode: none.",
    _MMCBLK + "re-mounted. Opts: errors=remount-ro. Quota mode: none.",
    "Kernel command line: root=/dev/mmcblk0p2 rootflags=errors=remount-ro",
    'Unknown kernel command line parameters "made.up=/dev/mmcblk0p2 timeout=5", will be passed to user space.',
    "FAT-fs (mmcblk0p1): Volume was not properly unmounted. Some data may be corrupt. Please run fsck.",
    "BTRFS info (device sda1): bdev /dev/sda1 errs: wr 0, rd 0, flush 0, corrupt 3, gen 0",
    "operation not supported error, dev loop0, sector 0 op 0x9:(WRITE_ZEROES) flags 0x800 phys_seg 0 prio class 2",
    "critical target error, dev sda, sector 8 op 0x3:(DISCARD) flags 0x800 phys_seg 1 prio class 2",
)
# Old errors that an ext4 file system tells of again and again until it is repaired: a reason for the check to
# warn, but no sign of trouble in the minutes before a stop.
_TOLD_AGAIN = tuple(disk + told for disk in (_MMCBLK, _OTHER) for told in (
    "error count since last fsck: 1", "initial error at time 1: made_up:12", "last error at time 1: made_up:12",
    "warning: mounting fs with errors, running e2fsck is recommended"))


def _health_checks(name):
    """One of the health check's two expressions, or its one about a hung task, as its script has it."""
    script = Path(boot_record.__file__).parent / "_runtime_scripts" / "host-health-check.sh"
    (expression,) = re.findall(rf"^{name}='([^']+)'$", script.read_text(encoding="utf-8"), re.MULTILINE)
    return expression


def _grep(expression, message):
    ran = subprocess.run(["grep", "-iE", expression], input=f"Jul 24 10:00:00 host kernel: {message}\n",
                         capture_output=True, text=True, check=False)
    assert ran.returncode in (0, 1), ran.stderr
    return ran.returncode == 0


@pytest.mark.parametrize("message, warns, on_record", [
    *((message, True, True) for message in _ERRORS),
    *((message, False, False) for message in _ORDINARY),
    *((message, True, False) for message in _TOLD_AGAIN),
])
def test_an_error_of_the_storage_is_told_from_an_ordinary_line_by_the_check_and_by_the_record(
        message, warns, on_record):
    assert (_grep(_health_checks("STORAGE_LINES"), message)
            and not _grep(_health_checks("ORDINARY_LINES"), message)) is warns
    assert shows(line(990, message)) == (["storage errors"] if on_record else [])


def test_the_record_and_the_health_check_have_the_same_expressions():
    # each has a copy, so that the warning needs nothing but its script
    assert _health_checks("HUNG_LINES") == boot_record._HUNG
    assert _health_checks("STORAGE_LINES") == boot_record._STORAGE
    # the one difference: what a file system tells of again counts for the warning, not for the end of a boot
    assert f'{_health_checks("ORDINARY_LINES")}|{boot_record._TOLD_AGAIN}' == boot_record._ORDINARY


def test_all_that_the_log_shows_is_named_once_each_in_the_order_of_the_list():
    rows = (line(700, _HUNG_TASK), line(800, _STORAGE_ERROR), line(900, _STORAGE_ERROR), line(990, _OOM))
    assert shows(*rows) == ["out of memory", "storage errors", "a hung task"]


@pytest.mark.parametrize("other", [
    {"_TRANSPORT": "syslog"},  # a program that calls itself the kernel
    {"_TRANSPORT": "stdout"},
    {"SYSLOG_FACILITY": "1"},  # a program's write to the kernel log
    {"MESSAGE": [79, 117, 116]},  # not text
])
def test_only_the_kernels_own_lines_are_counted(other):
    assert shows(line(990, _OOM, **other)) == []


def test_only_the_last_ten_minutes_before_the_end_are_read():
    assert shows(line(399, _STORAGE_ERROR), line(400, _HUNG_TASK), end=1000) == ["a hung task"]


@pytest.mark.parametrize("end, kernel", [
    (None, ""),  # the end could not be asked for
    ("", ""),  # the journal holds nothing of that start
    (json.dumps({"MESSAGE": "no time on it"}), ""),
    (journal(line(1000, "the last line")), None),  # the kernel's lines could not be asked for
])
def test_a_log_that_did_not_answer_is_none_rather_than_nothing(end, kernel):
    assert linux(end=end, kernel=kernel).log_shows(A) is None


def test_the_kernels_lines_are_asked_for_the_boot_before_and_no_more_than_the_last_of_them():
    probe = linux(end=journal(line(1000, "the last line")), kernel="")
    assert probe.log_shows(A) == []
    end, kernel = probe.asked
    assert all(f"--boot={A.replace('-', '')}" in argv and argv[:2] == ["journalctl", "--system"]
               for argv in (end, kernel))
    assert "--lines=1" in end and "--lines=2000" in kernel
    assert "_TRANSPORT=kernel" in kernel and "SYSLOG_FACILITY=0" in kernel


@pytest.mark.parametrize("answer, synced", [("yes\n", True), ("no\n", False), ("", None), (None, None)])
def test_the_clock_is_asked_of_the_service_manager(answer, synced):
    assert linux(timedatectl=answer).clock_synced() is synced


def test_the_boot_id_and_the_time_up_are_read_from_proc(tmp_path):
    (tmp_path / "sys/kernel/random").mkdir(parents=True)
    (tmp_path / "sys/kernel/random/boot_id").write_text(A + "\n")
    (tmp_path / "uptime").write_text("100.25 350.00\n")
    probe = boot_record.LinuxBoot(run=lambda argv: None, proc=tmp_path)
    assert (probe.boot_id(), probe.uptime()) == (A, 100.25)
    empty = boot_record.LinuxBoot(run=lambda argv: None, proc=tmp_path / "none")
    assert (empty.boot_id(), empty.uptime()) == (None, None)


# --- Mac: outputs in the form its tools print ---------------------------------------------------------------

def mac(last=None, uuid="0A000000-0000-4000-8000-00000000000F\n",
        boottime="{ sec = 1799999900, usec = 250000 } Fri Jan 15 08:58:20 2027\n"):
    answers = {"kern.bootsessionuuid": uuid, "kern.boottime": boottime, "reboot": last}
    return boot_record.MacBoot(run=lambda argv: answers.get(argv[-2 if argv[-1] == "shutdown" else -1]),
                               clock=lambda: NOW)


def test_a_mac_gives_its_boot_id_and_the_time_since_its_start():
    probe = mac()
    assert (probe.boot_id(), probe.uptime()) == ("0A000000-0000-4000-8000-00000000000F", 100.0)
    assert probe.clock_synced() is None and probe.between("x", "y") is None
    assert mac(uuid=None).boot_id() is None and mac(boottime="nothing\n").uptime() is None


@pytest.mark.parametrize("lines, ended", [
    (("reboot time", "shutdown time", "reboot time"), "clean"),
    (("reboot time", "reboot time", "shutdown time"), "not clean"),
    (("reboot time",), "not known"),
    ((), "not known"),
])
def test_a_mac_tells_from_last_whether_a_shutdown_came_before_this_start(lines, ended):
    printed = "".join(f"{kind:<41}Thu Jan 14 09:12\n" for kind in lines) + "\nwtmp begins Thu Jan  7 10:00\n"
    assert mac(last=printed).ended("x") == (ended, None)


# --- `host boots` -------------------------------------------------------------------------------------------

def said(capsys, *argv):
    assert main(list(argv)) == 0
    return capsys.readouterr().out


def recorded(root, computer, now):
    boot_record.tick(root, computer, now=now,
                     record=lambda request: emit_api.emit_batch(root, [request], require_commit=True))


def test_host_boots_lists_the_starts_newest_first_and_since_when(tmp_path, capsys):
    initialize_plane(tmp_path)
    recorded(tmp_path, Computer(boot=A), NOW)
    recorded(tmp_path, Computer(boot=B, synced=None, ended=("not clean", "2027-01-15T08:30:00Z"), between=1),
             NOW + 3600)
    printed = said(capsys, "--root", str(tmp_path), "host", "boots").splitlines()
    assert printed[0] == "Starts of this computer on record since 2027-01-15T07:58:20Z, newest first:"
    assert printed[1] == ("2027-01-15T08:58:20Z (clock not confirmed)  before it: not clean, last wrote "
                          "2027-01-15T08:30:00Z (journal), 1 start between not on record")
    assert printed[2] == "2027-01-15T07:58:20Z  before it: not known"
    data = json.loads(said(capsys, "--root", str(tmp_path), "host", "boots", "--json"))["data"]
    assert [boot["boot_id"] for boot in data["boots"]] == [B, A] and data["since"] == "2027-01-15T07:58:20Z"


@pytest.mark.parametrize("answer, kept", [
    (["storage errors", "a hung task"], ["storage errors", "a hung task"]),
    ([], []),  # asked, and the log shows none of the list
    (None, "not there"),  # not asked, or not answered: not the same as none
])
def test_a_stop_that_was_not_clean_is_recorded_with_what_the_log_shows(tmp_path, answer, kept):
    tick(tmp_path, Computer(boot=A), [])
    computer, taken = Computer(boot=B, ended=("not clean", "2027-01-15T07:00:00Z"), shows=answer), []
    tick(tmp_path, computer, taken)
    assert computer.log_reads == [A]
    assert told(taken[0]).get("log_shows_before_end", "not there") == kept


@pytest.mark.parametrize("how", ["clean", "not known"])
def test_the_log_is_not_asked_about_a_stop_that_was_clean_or_is_not_known(tmp_path, how):
    tick(tmp_path, Computer(boot=A), [])
    computer, taken = Computer(boot=B, ended=(how, "2027-01-15T07:00:00Z"), shows=["out of memory"]), []
    tick(tmp_path, computer, taken)
    assert computer.log_reads == [] and "log_shows_before_end" not in told(taken[0])


def test_a_mac_has_nothing_that_says_what_came_before_the_end():
    assert mac().log_shows(A) is None


@pytest.mark.parametrize("ended, said, printed", [
    ("not clean", ["out of memory"], " (the log shows out of memory before the end)"),
    ("not clean", ["a hung task", "storage errors"], " (the log shows storage errors and a hung task before the end)"),
    ("not clean", ["out of memory", "storage errors", "a hung task"],
     " (the log shows out of memory, storage errors and a hung task before the end)"),
    ("not clean", [], ""),
    ("not clean", None, ""),
    ("not clean", "storage errors", ""),  # another writer's event can be anything
    ("not clean", ["/var/made-up", 5, "a hung task"], " (the log shows a hung task before the end)"),
    ("clean", ["storage errors"], ""),
])
def test_host_boots_says_what_the_log_shows_only_in_the_words_of_the_list(ended, said, printed):
    boot = {"boot_id": B, "started_at": "2027-01-15T07:58:20Z", "clock": "confirmed", "ended": ended,
            "last_wrote": "2027-01-15T07:00:00Z", "last_wrote_by": "journal", "log_shows_before_end": said}
    assert boot_record.boot_lines([boot])[1] == (f"2027-01-15T07:58:20Z  before it: {ended}{printed}, "
                                                 "last wrote 2027-01-15T07:00:00Z (journal)")


def test_host_boots_gives_what_the_log_shows_to_a_script_too(tmp_path, capsys):
    initialize_plane(tmp_path)
    recorded(tmp_path, Computer(boot=A), NOW)
    recorded(tmp_path, Computer(boot=B, ended=("not clean", "2027-01-15T08:30:00Z"), shows=["storage errors"]),
             NOW + 3600)
    printed = said(capsys, "--root", str(tmp_path), "host", "boots").splitlines()
    assert "before it: not clean (the log shows storage errors before the end), last wrote" in printed[1]
    newest, oldest = json.loads(said(capsys, "--root", str(tmp_path), "host", "boots", "--json"))["data"]["boots"]
    assert newest["log_shows_before_end"] == ["storage errors"] and "log_shows_before_end" not in oldest


def test_a_row_whose_start_is_not_text_is_left_out_of_the_list(tmp_path, capsys):
    initialize_plane(tmp_path)
    recorded(tmp_path, Computer(boot=A), NOW)
    odd = []
    tick(tmp_path / "other", Computer(boot=B), odd)
    odd[0]["payload"]["data"]["data"]["started_at"] = 5
    emit_api.emit_batch(tmp_path, odd, require_commit=True)
    printed = said(capsys, "--root", str(tmp_path), "host", "boots").splitlines()
    assert len(printed) == 2 and printed[1].startswith("2027-01-15T07:58:20Z")


def test_host_boots_says_when_nothing_is_on_record_yet(tmp_path, capsys):
    initialize_plane(tmp_path)
    assert "No start of this computer is on record" in said(capsys, "--root", str(tmp_path), "host", "boots")
