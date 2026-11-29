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
rec_overlay = 0
rec, rec_out, in_match, quiet, low, log, pos, overlay_up = None, None, False, 0, 0, None, 0, None
def start_rec():
    global rec, rec_out, rec_overlay
    take = read("take")
    rec_out = f"{take}-m{datetime.now():%H%M%S}"
    hud = subprocess.run(["pgrep", "-f", "out/steering/window-hud"], capture_output=True, text=True).stdout.split()
    rec = subprocess.Popen([f"{REPO}/out/shoot/shoot-record", "--out", rec_out + ".mov", "--fps", "60"]
                           + (["--hud-pid", hud[0]] if hud else []), stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=open(rec_out + "-record.log", "w"))
    open(os.path.join(STATE, "record.pid"), "w").write(str(rec.pid))
    rec_overlay = int(read("overlay.pid") or 0)
    say(f"REC START {os.path.basename(rec_out)}.mov")
def restart_overlay():
    """Fresh overlay for the next match: new route, metrics written per match, and a new take name."""
    pid = int(read("overlay.pid") or 0)
    if alive(pid):
        os.kill(pid, signal.SIGTERM)
        for _ in range(30):
            if not alive(pid): break
            time.sleep(.5)
    subprocess.run(["pkill", "-f", "out/steering/window-hud"])
    folder = os.path.expanduser(f"~/Brand/library/raw/{datetime.now():%Y-%m-%d}-{os.environ.get('SHOOT_NAME', 'fortnite-live')}")
    os.makedirs(folder, exist_ok=True)
    take = os.path.join(folder, f"take-{datetime.now():%H%M%S}")
    open(os.path.join(STATE, "take"), "w").write(take)
    extra = os.environ.get("OVERLAY_ARGS", "").split()
    proc = subprocess.Popen([f"{REPO}/.venv/bin/python", f"{REPO}/scripts/steering/live.py", "--remote-play", "--hud",
                             "--headless", "--metrics", take + "-overlay.json"] + extra, cwd=REPO,
                            stdin=subprocess.DEVNULL, stdout=open(take + "-overlay.log", "w"), stderr=subprocess.STDOUT,
                            start_new_session=True)
    open(os.path.join(STATE, "overlay.pid"), "w").write(str(proc.pid))
    say(f"OVERLAY RESTARTED {os.path.basename(take)}")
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
        if in_match and free >= MIN_FREE_GB:   # macOS can stop a capture mid-game ("stopped by the system"): go again
            start_rec()
    take = read("take")
    if not take: continue
    if log != take + "-overlay.log":
        log, pos = take + "-overlay.log", 0
    pid_now = int(read("overlay.pid") or 0)
    up = alive(pid_now)
    if up and rec and pid_now != rec_overlay:
        # the recorder captures the HUD *process* it was started with; a new overlay = a new HUD, so restart it
        time.sleep(8)
        stop_rec("overlay restarted"); start_rec()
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
        if s["t"] < 5 or s["fps"] > 100:       # an overlay's first line divides by ~0 (head_hz 1e6): not a match
            continue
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
                restart_overlay()
