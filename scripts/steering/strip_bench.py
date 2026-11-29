# Compass-strip shift vs OCR heading on a recording. Usage: strip_bench.py VIDEO START DURATION OUT.json
import json, subprocess, sys, numpy as np, cv2
sys.path.insert(0, "/Users/silas/Developer/fortnite-chest-route/scripts/steering"); import live
video, start, dur, out = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), sys.argv[4]
S = "/private/tmp/claude-501/-Users-silas-Developer-fortnite-chest-route/f00e952e-6123-4206-87ef-122f69501d8b/scratchpad/"
subprocess.run(["swiftc", "/Users/silas/Developer/fortnite-chest-route/scripts/steering/read_compass.swift", "-o", S + "ocrbin"], check=True)
proc = subprocess.Popen([S + "ocrbin", "--stream"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
ff = subprocess.Popen(["/opt/homebrew/bin/ffmpeg", "-v", "error", "-ss", str(start), "-i", video, "-t", str(dur),
                       "-vf", "fps=30,crop=3024:1701:0:98,scale=1920:1080", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                      stdout=subprocess.PIPE)
rows, prev = [], None
win = cv2.createHanningWindow((800, 26), cv2.CV_32F)
while True:
    raw = ff.stdout.read(1920 * 1080 * 3)
    if len(raw) < 1920 * 1080 * 3: break
    f = np.frombuffer(raw, np.uint8).reshape(1080, 1920, 3)
    head = live.heading(f, proc)
    band = f[52:78, 560:1360]
    lo = band.min(axis=2).astype(np.float32)
    strip = np.clip((lo - 150) / 80, 0, 1).astype(np.float32)        # white letters/ticks
    dx = resp = None
    if prev is not None:
        (dx, _), resp = cv2.phaseCorrelate(prev, strip, win)
    prev = strip
    rows.append({"i": len(rows), "head": head, "dx": dx, "resp": resp})
json.dump(rows, open(out, "w"))
print(len(rows), "frames;", sum(r["head"] is not None for r in rows), "ocr reads")
