"""Each stub with a pause at each step, or one step left out: does the test pass?"""
import subprocess, sys
from pathlib import Path
P = Path("tests/test_heavy_slot_render.py")
new = P.read_text()
old = subprocess.run(["git", "show", "origin/main:" + str(P)], capture_output=True, text=True, check=True).stdout
def put(text, a, b):
    assert text.count(a) == 1, (text.count(a), a)
    return text.replace(a, b)
OLD_OPEN = 'with open(os.path.join(out, "stub.json"), "w") as f:\n'
NEW_OPEN = 'with open(note + ".part", "w") as f:\n'
MOVE = 'os.replace(note + ".part", note)\n'
KILL = 'for pid in kills:\n    os.kill(pid, signal.SIGKILL)\n'
W = "time.sleep(3)\n"
cases = [
    ("old, pause before the file is opened", put(old, OLD_OPEN, W + OLD_OPEN), False),
    ("old, pause after it is opened", put(old, OLD_OPEN, OLD_OPEN + "    " + W), False),
    ("new, pause before the note is opened", put(new, NEW_OPEN, W + NEW_OPEN), True),
    ("new, pause after it is opened", put(new, NEW_OPEN, NEW_OPEN + "    " + W), True),
    ("new, pause before the move", put(new, MOVE, W + MOVE), True),
    ("new, pause before the kill", put(new, KILL, W + KILL), True),
    ("new, the kill left out", put(new, KILL, ""), False),
    ("new, as it is", new, True),
]
bad = 0
for name, text, want in cases:
    P.write_text(text)
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(P), "-k",
                        "test_a_render_whose_proxy_ends"], capture_output=True, text=True)
    why = [l for l in r.stdout.splitlines() if l.startswith(("FAILED", "ERROR")) or " passed" in l or " failed" in l]
    ok = (r.returncode == 0) is want
    bad += not ok
    print("MEASURE", "as expected" if ok else "UNEXPECTED", "|", name, "|", " ; ".join(why)[:400], flush=True)
P.write_text(new)
sys.exit(bool(bad))
