"""Records only matches (2026-11-29): follows the running overlay's STATUS lines, starts the recorder when tracking
starts (pre-game island / landing) and stops it after 90 s with no tracking (lobby). A take runs ~7 MB/s at native
res, so lobby time isn't recorded, and it stops recording when the disk gets low. Prints one line per event."""
import json, os, shutil, signal, subprocess, sys, time
from datetime import datetime
REPO = os.path.expanduser("~/Developer/fortnite-chest-route")
STATE = os.path.expanduser("~/.cache/fortnite-shoot")
MIN_FREE_GB, END_QUIET = 4.0, 9                  # 9 STATUS lines = 90 s untracked
def say(s): print(datetime.now().strftime("%H:%M:%S ") + s, flush=True)
def alive(pid):
    try: os.kill(pid, 0); return True
    except (OSError, TypeError): return False
def read(name):
    try: return open(os.path.join(STATE, name)).read().strip()
    except OSError: return None
rec, rec_out, in_match, quiet, low, log, pos, overlay_up = None, None, False, 0, 0, None, 0, None
def start_rec():
    global rec, rec_out
    take = read("take")
    rec_out = f"{take}-m{datetime.now():%H%M%S}"
    hud = subprocess.run(["pgrep", "-f", "out/steering/window-hud"], capture_output=True, text=True).stdout.split()
    rec = subprocess.Popen([f"{REPO}/out/shoot/shoot-record", "--out", rec_out + ".mov", "--fps", "60"]
                           + (["--hud-pid", hud[0]] if hud else []), stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=open(rec_out + "-record.log", "w"))
    open(os.path.join(STATE, "record.pid"), "w").write(str(rec.pid))
    say(f"REC START {os.path.basename(rec_out)}.mov")
def stop_rec(why):
    global rec
    if rec and rec.poll() is None:
        rec.send_signal(signal.SIGTERM)          # SIGINT is ignored for background jobs
        try: rec.wait(20)
        except subprocess.TimeoutExpired: rec.kill()
        say(f"REC STOP ({why}) {os.path.basename(rec_out)}.mov {os.path.getsize(rec_out + '.mov') / 1e9:.1f} GB")
    rec = None
signal.signal(signal.SIGTERM, lambda *_: (stop_rec("director stopped"), sys.exit(0)))
while True:
    time.sleep(2)
    free = shutil.disk_usage(os.path.expanduser("~")).free / 1e9
    if rec and free < MIN_FREE_GB:
        stop_rec(f"disk low {free:.1f} GB free")
    if rec and rec.poll() is not None:
        say(f"REC DIED: {open(rec_out + '-record.log').read()[-300:]!r}"); rec = None
    take = read("take")
    if not take: continue
    if log != take + "-overlay.log":
        log, pos = take + "-overlay.log", 0
    up = alive(int(read("overlay.pid") or 0))
    if up != overlay_up:
        overlay_up = up
        say("OVERLAY UP" if up else "OVERLAY DOWN")
    if not up:
        continue                                 # overlay being restarted between matches
    try:
        with open(log) as f:
            f.seek(pos); chunk = f.read(); pos = f.tell()
    except OSError:
        continue
    for line in chunk.splitlines():
        if "Traceback" in line or "Error" in line: say("OVERLAY ERR " + line[:200])
        if not line.startswith("STATUS "): continue
        s = json.loads(line[7:])
        # In a game = tracking OR the compass is being read (lost minimap match isn't the lobby; 2026-11-29 match 1
        # stopped recording mid-game at Buggy's Beach). The lobby has no compass.
        if s["tracked"] >= .3 or s["head_hz"] >= 2:
            quiet = 0
            if not in_match:
                in_match = True
                say("MATCH START " + line[7:])
                if free >= MIN_FREE_GB: start_rec()
                else: say(f"NOT RECORDING: disk {free:.1f} GB free")
            low = low + 1 if s["tracked"] < .6 else 0
            if low == 3: say("TRACKING LOW 30s " + line[7:])
        elif in_match:
            quiet += 1
            if quiet == END_QUIET:
                in_match = False
                say("MATCH END " + line[7:])
                stop_rec("lobby")
