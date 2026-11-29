"""Runtime Fortnite steering from a macOS window, camera, stream or paced file."""

import argparse
from base64 import b64encode
import json
import os
from math import dist
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
from threading import Condition, Event, Thread
from time import monotonic

import cv2
import numpy as np

from render import steering
from track import land

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from route import params, planner_source
from route.travel import LegPather, cell_of


class WindowInput:
    """Decode the ScreenCaptureKit helper protocol into gameplay frames."""

    def __init__(self, helper, selection, crop):
        self.command = [helper, selection]
        self.configured_crop = crop
        self.stopped = Event()
        self.process = None
        if not self.connect():
            raise SystemExit("Unable to start window capture. See the capture diagnostic above.")

    def connect(self):
        self.process = subprocess.Popen(self.command, stdout=subprocess.PIPE)
        header = self.process.stdout.readline().split()
        if len(header) != 3:
            self.close_process()
            return False
        self.width, self.height, self.window_id = map(int, header)
        self.crop = self.configured_crop
        if self.crop:
            w, h, x, y = self.crop
            if min(w, h) <= 0 or min(x, y) < 0 or x + w > self.width or y + h > self.height:
                self.close_process()
                raise SystemExit(f"Window crop must fit inside the {self.width}x{self.height} captured image.")
        return True

    def read(self):
        for attempt in range(7):
            if self.stopped.is_set():
                return False, None
            if self.process is None and not self.connect():
                self.stopped.wait(.4)
                continue
            count = self.width * self.height * 4
            raw = self.process.stdout.read(count)
            if len(raw) == count:
                break
            self.close_process()
            if attempt == 0 and not self.stopped.is_set():
                print("Window stream interrupted. Reopening the selected window.", file=sys.stderr, flush=True)
            self.stopped.wait(.25)
        else:
            return False, None
        frame = np.frombuffer(raw, dtype=np.uint8).reshape(self.height, self.width, 4)
        if self.crop and not self.configured_crop and self.height * 16 != self.width * 9:
            # Re-check the bars every ~3 s; switch only when two checks agree on a new crop.
            self.reads = getattr(self, "reads", 0) + 1
            if self.reads % 90 == 0:
                fresh = gameplay_rectangle(frame)
                if fresh != self.crop and fresh == getattr(self, "pending_crop", None):
                    self.crop = fresh
                    print(f"Gameplay crop changed to {fresh[0]}:{fresh[1]}:{fresh[2]}:{fresh[3]}.", file=sys.stderr, flush=True)
                self.pending_crop = fresh
        if self.crop:
            w, h, x, y = self.crop
            frame = frame[y:y + h, x:x + w]
        elif self.height * 16 != self.width * 9:
            self.crop = gameplay_rectangle(frame)
            w, h, x, y = self.crop
            print(f"Using gameplay crop {w}:{h}:{x}:{y}.", file=sys.stderr)
            frame = frame[y:y + h, x:x + w]
        return True, cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)

    def interrupt(self):
        self.stopped.set()
        process = self.process
        if process is not None and process.poll() is None:
            process.terminate()

    def close_process(self):
        process, self.process = self.process, None
        if process is not None:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
            process.stdout.close()

    def release(self):
        self.stopped.set()
        self.close_process()


def gameplay_rectangle(frame):
    """Fit centrally letterboxed gameplay or trim a lone macOS title bar."""
    height, width = frame.shape[:2]
    if height * 16 > width * 9:
        game_height = width * 9 // 16
        # Prefer the picture itself: the longest run of rows that aren't black bars, if it's about 16:9 tall
        # (2026-11-29: a one-frame guess put the crop 45 px low and the compass was never read).
        dark_rows = (frame[:, :, :3].max(axis=2) < 16).mean(axis=1) > .95
        best, start = (0, 0), None
        for row in range(height + 1):
            if row < height and not dark_rows[row]:
                start = row if start is None else start
            elif start is not None:
                best, start = max(best, (row - start, start)), None
        if abs(best[0] - game_height) <= game_height * .03:
            return width, game_height, 0, min(height - game_height, max(0, best[1] + (best[0] - game_height) // 2))
        extra = height - game_height
        dark_top = np.mean(frame[:8, :, :3].max(axis=2) < 16) > .95
        dark_bottom = np.mean(frame[-8:, :, :3].max(axis=2) < 16) > .95
        y = extra // 2 if dark_top and dark_bottom else 0 if dark_bottom else extra
        if dark_bottom and not dark_top:
            # Windowed Remote Play (2026-11-29): a grey title bar on top AND a black band below the picture. Taking
            # y=0 put the compass box on the title bar (heading never read, HUD never showed). Measure the band.
            dark_rows = (frame[:, :, :3].max(axis=2) < 16).mean(axis=1) > .95
            band = 0
            while band < extra and dark_rows[height - 1 - band]:
                band += 1
            y = extra - band
        return width, game_height, 0, y
    game_width = height * 16 // 9
    return game_width, height, (width - game_width) // 2, 0


class Feed:
    """Keep only the newest capture frame so failed OCR can't queue old video."""

    def __init__(self, capture, paced):
        self.capture = capture
        self.paced = paced
        self.fps = (capture.get(cv2.CAP_PROP_FPS) or 30) if paced else 30
        self.condition = Condition()
        self.stop = Event()
        self.packet = None
        self.done = False
        self.worker = Thread(target=self.read_frames, daemon=True)
        self.worker.start()

    def read_frames(self):
        sequence = 0
        start = monotonic()
        try:
            while not self.stop.is_set():
                ok, frame = self.capture.read()
                if not ok:
                    break
                media_time = sequence / self.fps
                if self.paced and self.stop.wait(max(0, start + media_time - monotonic())):
                    break
                with self.condition:
                    self.packet = sequence, media_time, monotonic(), frame
                    self.condition.notify()
                sequence += 1
        finally:
            self.capture.release()
            with self.condition:
                self.done = True
                self.condition.notify_all()

    def after(self, sequence):
        with self.condition:
            self.condition.wait_for(
                lambda: self.done or (self.packet is not None and self.packet[0] > sequence), timeout=.5
            )
            return self.packet if self.packet is not None and self.packet[0] > sequence else None


def heading(frame, process):
    """Compass bearing from the number above the strip (Apple Vision OCR). Live test 2026-11-28 misses: white digits on
    bright sky / foam read as nothing (retry on a white-only mask), quest markers and cardinals beside the number
    ("13 205", "188 S"), and 9 read as g ("2g3")."""
    box = frame[14:46, 921:999]
    heading.raw = ""
    value = parse_heading(ocr(cv2.resize(box, (390, 160), interpolation=cv2.INTER_CUBIC), process))
    if value is None:
        lo = box.min(axis=2)
        spread = box.max(axis=2).astype(int) - lo
        ink = ((lo > 225) & (spread < 40)).astype("uint8") * 255            # the digits are pure white
        ink = cv2.dilate(ink, np.ones((2, 2), np.uint8))
        clean = cv2.cvtColor(255 - ink, cv2.COLOR_GRAY2BGR)                  # black digits on white
        raw = heading.raw
        value = parse_heading(ocr(cv2.resize(clean, (390, 160), interpolation=cv2.INTER_CUBIC), process))
        heading.raw = raw + " | " + heading.raw
    return value


def ocr(image, process, keep=True):
    ok, png = cv2.imencode(".png", image)
    if not ok:
        return ""
    process.stdin.write(b64encode(png).decode() + "\n")
    process.stdin.flush()
    reply = process.stdout.readline()
    if not reply:
        raise RuntimeError("Compass worker exited")
    if keep:
        heading.raw = reply.strip()             # kept for the metrics (why a read failed)
    return reply.strip()


def parse_heading(text):
    """The bearing is the longest number in the box (marker digits are single); g is a misread 9."""
    numbers = [n for n in re.findall(r"\d+", text.replace("g", "9")) if len(n) <= 3 and int(n) <= 360]
    if not numbers:
        return None
    longest = max(len(n) for n in numbers)
    best = {n for n in numbers if len(n) == longest}
    return int(best.pop()) % 360 if len(best) == 1 else None


def minimap_mask(mini):
    """1 where the minimap shows the map itself, 0 where something is drawn over it: place-name labels (white
    letters, black outline), the storm's magenta tint, purple/pink markers, white pins. Those flipped the land mask
    and broke the match inside named places (live test 2026-11-28, Lil' Uzi's Stronghold: 67% fixes)."""
    b, g, r = cv2.split(mini.astype("float32"))
    hi, lo = np.maximum(np.maximum(r, g), b), np.minimum(np.minimum(r, g), b)
    white = (lo > 175) & (hi - lo < 45)
    dark = hi < 70
    magenta = (r > 110) & (b > 110) & (g < .78 * np.minimum(r, b))
    covered = (white | dark | magenta).astype("uint8")
    covered = cv2.dilate(covered, np.ones((5, 5), np.uint8))
    return (1 - covered).astype("float32")


def locate(frame, atlas, prior):
    """Masked minimap match (see minimap_mask); falls back to the plain match when little of the minimap is clear."""
    mini = frame[36:276, 1638:1886]
    template = cv2.resize(land(mini), None, fx=.99, fy=.99, interpolation=cv2.INTER_AREA)
    mask = cv2.resize(minimap_mask(mini), (template.shape[1], template.shape[0]), interpolation=cv2.INTER_NEAREST)
    if mask.mean() > .97 or mask.mean() < .15:
        return locate_plain(frame, atlas, prior)
    height, width = atlas.shape

    def match(region, x0, y0):
        result = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED, mask=mask)
        result[~np.isfinite(result)] = -1
        _, score, _, (x, y) = cv2.minMaxLoc(result)
        return ((x + x0 + 122 * .99) * 1500 / width, (y + y0 + 121 * .99) * 1500 / height), score

    if prior is not None:
        x, y = round(prior[0] * width / 1500), round(prior[1] * height / 1500)
        x0, y0 = max(0, x - 185), max(0, y - 185)
        position, score = match(atlas[y0:min(height, y + 185), x0:min(width, x + 185)], x0, y0)
        if score >= .75:
            return position, score
        # Lantern Landing (2026-11-29): the match lands in the right place but scores .37-.58, so the arrow hid for
        # minutes. A weaker match that sits right where he just was (he can't move 25 m in one 0.4 s tick) counts.
        if score >= .50 and dist(position, prior) * params.METERS_PER_PX <= 25:
            return position, max(score, .70)
    return far_jump_check(match(atlas, 0, 0), prior)


def far_jump_check(found, prior, meters=60.0, need=.85):
    """A whole-map match far from where he just was is a teleport unless it's very sure: a half-covered minimap
    once matched 290 m away at 0.73 for 8 s (live test 2026-11-28)."""
    position, score = found
    if prior is not None and score < need and dist(position, prior) * params.METERS_PER_PX > meters:
        return position, min(score, .69)
    return position, score


def locate_plain(frame, atlas, prior):
    mini = frame[36:276, 1638:1886]
    template = cv2.resize(land(mini), None, fx=.99, fy=.99, interpolation=cv2.INTER_AREA)
    height, width = atlas.shape

    def match(region, x0, y0):
        _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED))
        return ((x + x0 + 122 * .99) * 1500 / width, (y + y0 + 121 * .99) * 1500 / height), score

    if prior is not None:
        x, y = round(prior[0] * width / 1500), round(prior[1] * height / 1500)
        x0, y0 = max(0, x - 185), max(0, y - 185)
        position, score = match(atlas[y0:min(height, y + 185), x0:min(width, x + 185)], x0, y0)
        if score >= .75:
            return position, score
    return far_jump_check(match(atlas, 0, 0), prior)


def next_waypoint(terrain, player, chest, meters=12.0):
    """The point ``meters`` down the Dijkstra path (the chest itself when it's closer): what the arrow aims at.
    Far enough ahead to clear position noise, close enough to follow bends around water."""
    path = terrain.path(player, chest)
    left = meters / params.METERS_PER_PX
    for a, b in zip([tuple(player)] + list(path[1:]), path[1:]):
        step = dist(a, b)
        if step >= left and step > 0:
            return (a[0] + (b[0] - a[0]) * left / step, a[1] + (b[1] - a[1]) * left / step), path
        left -= step
    return chest, path


# Where the game's own HUD sits in a 1920x1080 frame. The same numbers place the HUD's extras.
WEAK_SCORE, WEAK_AGREE, WEAK_STEP_M = .38, int(os.environ.get("WEAK_AGREE", "3")), 15.0
# At the spot this long / walked this far off it with no +XP CHEST = no chest. 6 s -> 9 s (2026-11-29 afternoon): match 7
# (take-013923, rec 181-188 s) called NO CHEST at 6.0 s on a guaranteed RARE chest he was opening; the game's chest
# popup came 0.7 s later. 19 of 20 real opens that night came within 4.4 s of arriving, so 9 s costs little.
NO_CHEST_S = float(os.environ.get("NO_CHEST_S", "9"))
LEFT_SPOT_M = 15.0
HOLD_HEADING_S, HOLD_POSITION_S = .8, 1.6   # how long a heading / position fix stays good
MINIMAP = (1638, 36, 248, 240)          # x, y, width, height of the minimap crop
MINIMAP_PLAYER = (122, 121)             # the player's spot inside that crop
COMPASS = (958.5, 58, 3.5625)           # strip centre x, strip bottom y, pixels per degree (measured, see README)


def hud_binary():
    """Compile the Swift HUD once and reuse it until its source changes."""
    source = Path(__file__).with_name("window_hud.swift")
    binary = ROOT / "out" / "steering" / "window-hud"
    binary.parent.mkdir(parents=True, exist_ok=True)
    if not binary.exists() or binary.stat().st_mtime < source.stat().st_mtime:
        with tempfile.TemporaryDirectory(dir=binary.parent) as build:
            compiled = Path(build) / binary.name
            subprocess.run(["swiftc", "-O", str(source), "-o", compiled], check=True)
            compiled.replace(binary)
    return binary


class HudRenderer:
    """Draw the live HUD onto recorded frames with the same Swift code that draws it on the game."""

    def __init__(self, binary, size=(1280, 720)):
        self.width, self.height = size
        self.process = subprocess.Popen([binary, "--render", str(self.width), str(self.height)],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def composite(self, image, snapshot):
        self.process.stdin.write((json.dumps(snapshot) + "\n").encode())
        self.process.stdin.flush()
        count = self.width * self.height * 4
        raw = self.process.stdout.read(count)
        if len(raw) != count:
            raise RuntimeError("HUD renderer exited")
        layer = np.frombuffer(raw, dtype=np.uint8).reshape(self.height, self.width, 4)
        rows = np.flatnonzero(layer[..., 3].any(axis=1))
        if rows.size:                           # premultiplied "over", only on the rows the HUD touched
            top, bottom = rows[0], rows[-1] + 1
            part = layer[top:bottom].astype(np.uint16)
            under = image[top:bottom].astype(np.uint16) * (255 - part[..., 3:]) // 255
            image[top:bottom] = np.minimum(part[..., :3] + under, 255).astype(np.uint8)
        return image

    def close(self):
        self.process.stdin.close()
        self.process.wait(timeout=5)


HUD_OPTIONS = {}                        # look-only settings from the command line: scale, style


class FixedRoute:
    """The hand-made film route: a fixed list of chests, one after another (``--route film``)."""

    def __init__(self, chests, kinds, start, opened):
        self.chests, self.kinds, self.index = chests, kinds, start - 1
        # Chests counted as opened: the ones before the starting chest, then every one reached or marked found.
        self.opened = set(range(start - 1 if opened is None else min(opened, len(chests))))

    @property
    def done(self):
        return self.index >= len(self.chests)

    @property
    def key(self):
        return self.index

    def target(self):
        return None if self.done else self.chests[self.index]

    def kind(self):
        return "" if self.done else self.kinds[self.index]

    def fields(self):
        return {"chest": min(self.index + 1, len(self.chests)), "total": len(self.chests), "opened": len(self.opened)}

    def resolve(self, result):
        if self.done:
            return None
        if result in {"found", "reached"}:
            self.opened.add(self.index)
        self.index += 1
        return f"Chest {self.index} {result}."

    def back(self):
        if self.index > 0:
            self.index -= 1
            return f"Back to chest {self.index + 1}."

    def update(self, player, moved, now):
        return {}

    def close(self):
        pass


class LiveRoute:
    """Every chest spot on the map, re-planned about once a second from where the player is (``--route live``).

    The active chest is the first stop of the newest plan. Reaching it (the arrive rule in ``run``) or pressing
    found counts it as opened; skip or missing drops it. Standing within ``pass_meters`` of any other chest
    spot for ``pass_seconds`` counts it as checked, so the plan never sends him back (not buried spots: those
    need digging, so walking over one proves nothing). Back restores the
    last spot dealt with and keeps it first until it is dealt with again."""

    def __init__(self, terrain, budget, pass_meters=6.0, pass_seconds=1.5, mode="frozen", off_meters=25.0,
                 with_buried=False):
        from replan import LivePlanner, Planner
        # Real chests only (2026-11-29 live match 1: buried X spots made him 'reach' ~20 empty spots in 2 min; he
        # can't see whether one is there, so the route flailed). --with-buried brings them back.
        self.planner = Planner(terrain, budget=budget, skip_kinds=() if with_buried else ("buried",))
        if mode == "frozen":   # most chests in the next ``budget`` s, planned once and followed (frozen.py)
            from frozen import FrozenPlanner
            from tour import TourWorker
            self.tour = FrozenPlanner(self.planner, terrain)
            self.worker = TourWorker(self.tour)
        elif mode == "tour":   # one route through every chest spot, rerouted only when he leaves it (tour.py)
            from tour import TourPlanner, TourWorker
            self.tour = TourPlanner(self.planner, terrain, off_meters=off_meters)
            self.worker = TourWorker(self.tour)
        else:         # the most chests in the next ``budget`` seconds, re-planned every second (replan.py)
            self.tour = None
            self.worker = LivePlanner(self.planner)
        self.xy = self.planner.xy
        self.plan, self.history, self.visited = [], [], set()
        self.opened = 0
        self.sequence = 0
        self.passing = {}
        self.pass_px, self.pass_seconds = pass_meters / params.METERS_PER_PX, pass_seconds
        self.force, self.pin = True, None
        self.done = False

    @property
    def key(self):
        return self.plan[0] if self.plan else None

    def target(self):
        return tuple(float(v) for v in self.xy[self.plan[0]]) if self.plan else None

    def kind(self):
        return self.planner.kinds[self.plan[0]] if self.plan else ""

    def fields(self):
        fields = {"chest": self.opened + 1, "total": self.opened + len(self.plan), "opened": self.opened,
                  "planned": len(self.plan)}
        if self.tour is not None and self.plan and self.plan[0] == self.tour.detour:
            fields["nearby"] = True     # the next stop is a chest he's right next to, slotted in ahead of the route
        return fields

    def _deal(self, spot, opened):
        self.visited.add(spot)
        self.history.append((spot, opened))
        self.opened += opened
        self.plan = [s for s in self.plan if s != spot]
        self.passing.pop(spot, None)
        if spot == self.pin:
            self.pin = None
        self.force = True

    def resolve(self, result):
        if not self.plan:
            return None
        spot = self.plan[0]
        self._deal(spot, result in {"found", "reached"})
        return f"Chest spot {spot} ({self.planner.kinds[spot]}) {result}; {self.opened} opened."

    def back(self):
        if not self.history:
            return None
        spot, opened = self.history.pop()
        self.visited.discard(spot)
        self.opened -= opened
        self.plan = [spot] + [s for s in self.plan if s != spot]
        self.pin, self.force = spot, True
        return f"Back to chest spot {spot}."

    def update(self, player, moved, now):
        """Call on every frame. ``moved`` is True on frames with a new position fix."""
        events = {}
        if player is not None and moved:
            near = np.flatnonzero(np.hypot(*(self.xy - np.asarray(player)).T) <= self.pass_px)
            near = {int(i) for i in near if self.planner.kinds[i] != "buried"} - self.visited - {self.key}
            self.passing = {spot: since for spot, since in self.passing.items() if spot in near}
            for spot in near:
                if now - self.passing.setdefault(spot, now) >= self.pass_seconds:
                    self._deal(spot, False)
                    events.setdefault("passed", []).append(spot)
            self.worker.submit(player, self.visited, self.key, force=self.force, hold=self.pin is not None)
            self.force = False
        sequence, result = self.worker.latest()
        if sequence != self.sequence and result is not None:
            self.sequence = sequence
            order, _, rerouted, solve_ms, _ = result
            order = [s for s in order if s not in self.visited]
            if self.pin is not None:
                order = [self.pin] + [s for s in order if s != self.pin]
            if order and self.plan and order[0] != self.plan[0] and (rerouted or self.plan[0] not in self.visited):
                events["replanned"] = True
            if rerouted and self.plan:
                events["rerouted"] = True       # the whole route was re-solved (tour: he left the route)
            self.plan = order
            events["plan_ms"] = round(solve_ms, 1)
        return events

    def close(self):
        self.worker.close()


def arrive_radius(target, last_reached, meters):
    """How close counts as "at" the target. Normally ``meters``; when the chest just reached is less than two radii
    away, he has to be clearly nearer this one (under 45% of the gap, never tighter than 4 m) so standing between two neighbouring spots
    can't count both. On the first live test two spots 7.8 m apart were both "reached" 1.6 s apart this way."""
    if last_reached is None:
        return meters
    gap = dist(target, last_reached) * params.METERS_PER_PX
    return min(meters, max(4.0, .45 * gap)) if gap < 2 * meters else meters


def path_ahead(player, yaw, path, marks=(12, 30, 50)):
    """[turn, metres] at points this far down the path; stops at the chest."""
    points, walked = [], 0.0
    for a, b in zip(path, path[1:]):
        step = dist(a, b) * params.METERS_PER_PX
        while marks[len(points):] and walked + step >= marks[len(points)] and step > 0:
            f = (marks[len(points)] - walked) / step
            point = a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f
            points.append([round(steering(player, yaw, point)[1], 1), marks[len(points)]])
        walked += step
    if path and len(points) < len(marks) and walked > (points[-1][1] if points else 0) + 3:
        points.append([round(steering(player, yaw, path[-1])[1], 1), round(walked)])
    return points


def hud_snapshot(route, player, yaw, waypoint, path, tracked, atlas_width, replanned=False, rerouting=False):
    """Everything the HUD draws for one moment. Old HUD builds only read chest, turn and meters."""
    target = route.target()
    snapshot = {**route.fields(), "tracked": bool(tracked), "done": route.done, "kind": route.kind(),
                "mpu": params.METERS_PER_PX, **HUD_OPTIONS}
    if replanned:
        snapshot["replanned"] = True
    if rerouting:                       # tour route: he left the route and it was re-solved (HUD shows REROUTING)
        snapshot["rerouting"] = True
    if tracked and target is not None:
        _, turn, _ = steering(player, yaw, waypoint)
        direct, _, _ = steering(player, yaw, target)
        x, y, _, _ = MINIMAP
        snapshot.update({
            "turn": turn, "meters": round(dist(player, target) * params.METERS_PER_PX), "heading": yaw,
            "bearing": direct, "player": [round(v, 1) for v in player], "target": list(target),
            "path": [[round(px, 1), round(py, 1)] for px, py in path[:80]],
            "ahead": path_ahead(player, yaw, path),
            "mini": [x + MINIMAP_PLAYER[0], y + MINIMAP_PLAYER[1], atlas_width / 1500 / .99, x, y, x + MINIMAP[2], y + MINIMAP[3]],
            "compass": list(COMPASS),
        })
    return snapshot


def overlay(frame, renderer, snapshot):
    image = cv2.resize(frame, (1280, 720), interpolation=cv2.INTER_AREA)
    return renderer.composite(image, snapshot)


def run(args, ocr_binary, window_helper=None, hud_path=None, render_binary=None):
    atlas = land(cv2.imread(str(planner_source.MAP_IMAGE)))
    terrain = LegPather(planner_source.MAP_IMAGE, planner_source.MAP_SIZE)
    if args.route == "film":
        script = (ROOT / "planner" / "film-route.js").read_text()
        film = json.loads(script.partition("=")[2].strip().removesuffix(";"))
        chests = film["chests"]
        if not 1 <= args.chest <= len(chests):
            raise SystemExit(f"Chest must be between 1 and {len(chests)}")
        route = FixedRoute(chests, film.get("types") or ["chest"] * len(chests), args.chest, args.opened)
    else:
        route = LiveRoute(terrain, args.budget, mode=args.route, off_meters=args.off_route_meters,
                          with_buried=args.with_buried)

    marks = sorted((float(t), result) for t, result in args.mark)
    if window_helper is not None:
        selection = "--remote-play" if args.remote_play else str(args.window_id)
        capture = WindowInput(window_helper, selection, args.window_crop)
    else:
        capture = cv2.VideoCapture(args.device, cv2.CAP_AVFOUNDATION) if args.device is not None else cv2.VideoCapture(args.input)
        if not capture.isOpened():
            raise SystemExit("Couldn't open input. Check the capture device or stream and macOS camera permissions.")
    paced = args.input is not None and Path(args.input).is_file()
    if args.start:
        if not paced:
            raise SystemExit("--start is only supported for files")
        capture.set(cv2.CAP_PROP_POS_MSEC, args.start * 1000)

    encoder = None
    if args.record:
        args.record.parent.mkdir(parents=True, exist_ok=True)
        encoder = subprocess.Popen([
            "ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", "1280x720",
            "-r", str(args.record_fps), "-i", "-", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(args.record),
        ], stdin=subprocess.PIPE)
    process = subprocess.Popen([ocr_binary, "--stream"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               text=True, bufsize=1)
    hud = subprocess.Popen([hud_path], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                           bufsize=1) if hud_path else None
    renderer = HudRenderer(render_binary) if render_binary and (args.record or not args.headless) else None
    path = []
    commands = []
    if hud:
        def listen():
            for line in hud.stdout:
                if line.strip() in {"next", "back"}:
                    commands.append(line.strip())
        Thread(target=listen, daemon=True).start()
    near_since = last_reached = None
    feed = Feed(capture, paced)
    replanned_until = rerouting_until = nochest_until = float("-inf")
    weak = []                           # recent weak minimap matches (time, position)
    at_spot = None                      # route.key of the spot he stood at (waiting for +XP CHEST or NO CHEST)
    sequence = -1
    player = yaw = waypoint = route_key = None
    last_yaw = last_pos = next_head = next_pos = float("-inf")
    rows = []
    processed = frames_written = 0
    last_frame = None
    reported_lock = False
    loc_score = head_pending = None
    next_xp = last_xp = float("-inf")
    confirmed = 0
    next_hud_update = float("-inf")
    next_status, status_from = 0.0, 0
    started = monotonic()
    try:
        while not feed.stop.is_set():
            packet = feed.after(sequence)
            if packet is None:
                if hud:
                    hud.stdin.write("null\n")
                    hud.stdin.flush()
                if feed.done or (args.duration and monotonic() - started >= args.duration):
                    break
                if not args.headless and last_frame is not None:
                    waiting = hud_snapshot(route, None, None, None, [], False, atlas.shape[1])
                    cv2.imshow("Pirate Token Hunt | runtime steering", overlay(last_frame, renderer, waiting))
                    if cv2.waitKey(1) & 0xff == ord("q"):
                        break
                continue
            sequence, media_time, arrived, frame = packet
            if not paced:
                media_time = arrived - started
            if args.duration and media_time >= args.duration:
                break
            if args.input_crop:                 # e.g. a shoot take: the whole Remote Play window, bars included
                w, h, x, y = args.input_crop
                frame = frame[y:y + h, x:x + w]
            if frame.shape[:2] != (1080, 1920):
                frame = cv2.resize(frame, (1920, 1080))
            last_frame = frame
            result = None
            if marks and media_time >= marks[0][0]:
                _, result = marks.pop(0)
            head_updated = position_updated = routed = head_tried = False
            loop_start = monotonic()
            ocr_ms = loc_ms = None
            if media_time >= next_head:
                head_tried = True
                next_head = media_time + .07        # ~14 Hz (was .10); OCR ~25-45 ms live
                tick = monotonic()
                value = heading(frame, process)
                ocr_ms = (monotonic() - tick) * 1000
                if value is not None:
                    # One misread ("29" for 293) would swing the arrow: accept a read near the last one, or two reads
                    # in a row that agree (a real fast spin), or anything once the last one is old.
                    near = lambda a, b, limit: min(abs(a - b), 360 - abs(a - b)) <= limit
                    if yaw is None or arrived - last_yaw > .6 or near(value, yaw, 75) or \
                            (head_pending is not None and near(value, head_pending, 25)):
                        yaw, last_yaw, head_updated, head_pending = value, arrived, True, None
                    else:
                        head_pending = value
            if media_time >= next_pos:
                next_pos = media_time + .40
                tick = monotonic()
                value, score = locate(frame, atlas, player if arrived - last_pos < 3.0 else None)   # stale prior: free search
                loc_ms = (monotonic() - tick) * 1000
                loc_score = score
                # Weak matches that keep agreeing are real (2026-11-29 live: Lantern Landing / Cursed Cavern matched the
                # right place at .37-.58 and the arrow hid for minutes): WEAK_AGREE reads in a row >= WEAK_SCORE, each
                # within WEAK_STEP_M of the one before, count as a fix.
                if WEAK_SCORE <= score < .70:
                    weak = [w for w in weak if arrived - w[0] <= .45 * WEAK_AGREE + .2]
                    if weak and dist(weak[-1][1], value) * params.METERS_PER_PX > WEAK_STEP_M:
                        weak = []
                    weak.append((arrived, value))
                    if len(weak) >= WEAK_AGREE:
                        score = .70
                else:
                    weak = []
                if score >= .70:
                    player, last_pos, position_updated = value, arrived, True
            # The game's own "+600 XP / CHEST" popup (right of centre, ~2 s) = he really opened a chest: count it and
            # move the arrow on at once instead of waiting out the arrive timer. Read only near a chest spot.
            xp_chest = False
            if player is not None and media_time >= next_xp and route.target() is not None and \
                    dist(player, route.target()) * params.METERS_PER_PX <= 20:
                next_xp = media_time + .5
                words = ocr(frame[180:480, 1050:1570], process, keep=False).upper()
                if "CHEST" in words and media_time - last_xp > 2.5:
                    last_xp, xp_chest = media_time, True
                    confirmed += 1
                    print(f"Chest opened (game said +XP CHEST): {confirmed} confirmed.", flush=True)
                    if result is None:
                        result = "found"
            while commands:
                command = commands.pop(0)
                if command == "back":
                    message = route.back()
                    if message:
                        route_key = near_since = None
                        print(message, flush=True)
                elif command == "next" and result is None:
                    result = "skipped"
                elif command == "arrived" and result is None:
                    result = "reached"
                elif command == "nochest" and result is None:
                    result = "missing"
                    nochest_until = rerouting_until = media_time + 1.6
            if result is not None:
                if result in {"found", "reached"} and route.target() is not None:
                    last_reached = route.target()
                message = route.resolve(result)
                if message:
                    route_key = near_since = at_spot = None
                    print(message, flush=True)
            events = route.update(player if arrived - last_pos < HOLD_POSITION_S else None, position_updated, media_time)
            if events.get("replanned"):
                replanned_until = media_time + .3
                near_since = None
            if events.get("rerouted"):
                rerouting_until = media_time + 1.5
                print("Rerouting: left the route; new order from here.", flush=True)
            target = route.target()
            route_ms = 0.0
            if player is not None and target is not None and arrived - last_pos < HOLD_POSITION_S:
                key = cell_of(*player), route.key
                if key != route_key:
                    tick = monotonic()
                    waypoint, path = next_waypoint(terrain, player, target)
                    path_points = len(path)
                    route_ms = (monotonic() - tick) * 1000
                    route_key, routed = key, True
            tracked = player is not None and waypoint is not None and target is not None and yaw is not None
            now = monotonic()
            # Hold the last fix through short misses (was .35 / .85 s: two missed minimap matches = FINDING SIGNAL).
            tracked = tracked and now - last_yaw <= HOLD_HEADING_S and now - last_pos <= HOLD_POSITION_S
            if args.arrive_seconds > 0 and target is not None and player is not None and now - last_pos <= HOLD_POSITION_S:
                meters = dist(player, target) * params.METERS_PER_PX
                if meters <= arrive_radius(target, last_reached, args.arrive_meters):
                    near_since = media_time if near_since is None else near_since
                    if media_time - near_since >= args.arrive_seconds:
                        # Standing there isn't opening it (2026-11-29 live: "it keeps saying chest is open too early").
                        # Only the game's +XP CHEST popup counts as opened; NO CHEST after NO_CHEST_S there, or when he
                        # walks off (> LEFT_SPOT_M) without one. --arrive-counts restores the old rule.
                        if args.arrive_counts:
                            commands.insert(0, "arrived")
                        else:
                            at_spot = route.key
                            if media_time - near_since >= NO_CHEST_S:
                                commands.insert(0, "nochest")
                else:
                    near_since = None
                    if at_spot is not None and at_spot == route.key and meters > LEFT_SPOT_M:
                        commands.insert(0, "nochest")
            state = hud_snapshot(route, player, yaw, waypoint, path, tracked, atlas.shape[1],
                                 replanned=media_time < replanned_until, rerouting=media_time < rerouting_until)
            if media_time < nochest_until:
                state["nochest"] = True
            image = overlay(frame, renderer, {**state, "t": media_time}) if renderer else None
            latency_ms = (monotonic() - arrived) * 1000
            if tracked and not reported_lock:
                bearing, turn, _ = steering(player, yaw, waypoint)
                print(f"Tracking locked: chest {state['chest']}, heading {yaw}°, waypoint {bearing:.0f}°, turn {turn:+.0f}°.",
                      flush=True)
                reported_lock = True
            if hud and media_time >= next_hud_update:
                next_hud_update = media_time + .05
                snapshot = {**state, "window": capture.window_id}
                if capture.crop:                # where the gameplay picture sits inside the captured window
                    w, h, x, y = capture.crop
                    snapshot["game"] = [x / capture.width, y / capture.height, w / capture.width, h / capture.height]
                hud.stdin.write(json.dumps(snapshot) + "\n")
                hud.stdin.flush()
            processed += 1
            if args.metrics:
                sample = {"t": round(media_time, 3), "frame": sequence, "chest": state["chest"], "tracked": tracked,
                          "heading_update": head_updated, "position_update": position_updated, "routed": routed,
                          "route_ms": round(route_ms, 2), "frame_age_ms": round(latency_ms, 2)}
                if result:
                    sample["mark"] = result
                if loc_score is not None:
                    sample["loc_score"], loc_score = round(float(loc_score), 3), None
                if xp_chest:
                    sample["xp_chest"] = confirmed
                sample["loop_ms"] = round((monotonic() - loop_start) * 1000, 1)
                if ocr_ms is not None:
                    sample["ocr_ms"] = round(ocr_ms, 1)
                if loc_ms is not None:
                    sample["loc_ms"] = round(loc_ms, 1)
                if head_tried and not head_updated:
                    sample["head_raw"] = getattr(heading, "raw", "")
                if isinstance(route, LiveRoute):
                    sample.update({"spot": route.key, "planned": len(route.plan), "opened": route.opened})
                    for name in ("plan_ms", "replanned", "rerouted", "passed"):
                        if name in events:
                            sample[name] = events[name]
                if tracked:
                    bearing, turn, _ = steering(player, yaw, waypoint)
                    direct, _, _ = steering(player, yaw, target)
                    sample.update({"heading": yaw, "position": player, "waypoint": waypoint, "target": target,
                                   "waypoint_bearing": bearing, "direct_bearing": direct, "turn": turn,
                                   "path_points": path_points, "heading_age_ms": round((now - last_yaw) * 1000, 2),
                                   "position_age_ms": round((now - last_pos) * 1000, 2)})
                rows.append(sample)
                # One cheap line every 10 s so a watcher can read lag live from the log (metrics JSON is end-only).
                if media_time >= next_status:
                    next_status = media_time + 10
                    recent = [r for r in rows[status_from:]]
                    status_from = len(rows)
                    if recent:
                        def p(name, q):
                            values = sorted(r[name] for r in recent if name in r)
                            return round(values[min(len(values) - 1, int(q * len(values)))], 1) if values else None
                        span = max(recent[-1]["t"] - recent[0]["t"], 1e-6)
                        print("STATUS " + json.dumps({
                            "t": round(media_time, 1), "fps": round(len(recent) / span, 1),
                            "tracked": round(sum(r["tracked"] for r in recent) / len(recent), 2),
                            "head_hz": round(sum(r["heading_update"] for r in recent) / span, 1),
                            "pos_hz": round(sum(r["position_update"] for r in recent) / span, 1),
                            "loop50": p("loop_ms", .5), "loop95": p("loop_ms", .95),
                            "ocr95": p("ocr_ms", .95), "loc95": p("loc_ms", .95),
                            "age50": p("frame_age_ms", .5), "age95": p("frame_age_ms", .95),
                            "hage95": p("heading_age_ms", .95), "page95": p("position_age_ms", .95),
                            "chest": recent[-1]["chest"], "xp": confirmed}), flush=True)
            if encoder:
                desired = int(media_time * args.record_fps) + 1
                while frames_written < desired:
                    encoder.stdin.write(image.tobytes())
                    frames_written += 1
            if not args.headless:
                cv2.imshow("Pirate Token Hunt | runtime steering", image)
                key = cv2.waitKey(1) & 0xff
                if key == ord("q"):
                    break
                if key in (ord("f"), ord("m")):
                    marks.insert(0, (media_time, "found" if key == ord("f") else "missing"))
    finally:
        feed.stop.set()
        route.close()
        if isinstance(capture, WindowInput):
            capture.interrupt()
        feed.worker.join(timeout=2)
        process.stdin.close()
        process.wait(timeout=5)
        if hud:
            hud.stdin.close()
            hud.wait(timeout=5)
        if renderer:
            renderer.close()
        if encoder:
            encoder.stdin.close()
            if encoder.wait() != 0:
                raise RuntimeError("Recording encoder failed")
        if not args.headless:
            cv2.destroyAllWindows()
        if args.metrics:
            args.metrics.parent.mkdir(parents=True, exist_ok=True)
            args.metrics.write_text(json.dumps(rows, indent=2) + "\n")
    print(f"Processed {processed} frames from {'paced file' if paced else 'live input'}.")
    if not processed:
        raise SystemExit("No frames arrived from the input.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--input", help="Local gameplay file or stream URL")
    inputs.add_argument("--device", type=int, help="macOS AVFoundation video input index")
    inputs.add_argument("--remote-play", action="store_true", help="Capture only the largest visible PS Remote Play window")
    inputs.add_argument("--window-id", type=int, help="Capture only this macOS window ID")
    inputs.add_argument("--list-windows", action="store_true", help="List capturable windows and their IDs")
    parser.add_argument("--input-crop", type=lambda value: tuple(map(int, value.split(":"))), metavar="W:H:X:Y",
                        help="Gameplay rectangle in --input frames, source pixels (shoot takes: 3024:1701:0:98)")
    parser.add_argument("--window-crop", type=lambda value: tuple(map(int, value.split(":"))),
                        metavar="W:H:X:Y", help="Gameplay rectangle in the 1920px-wide captured window")
    parser.add_argument("--start", type=float, default=0)
    parser.add_argument("--duration", type=float)
    parser.add_argument("--route", choices=("frozen", "live", "tour", "film"), default="frozen",
                        help="frozen: plan the most chests in the next --budget seconds once and follow it, re-planning only "
                             "when you lose time on the route (default); live: re-plan every second; tour (prototype): one "
                             "route through every chest spot; film: the fixed 33-chest list")
    parser.add_argument("--off-route-meters", type=float, default=25,
                        help="Tour route only: re-plan when you're this far from the planned path for 3 s")
    parser.add_argument("--budget", type=float, default=120,
                        help="Live route: plan the most chests reachable in this many seconds")
    parser.add_argument("--chest", type=int, default=19, help="Film route: first active chest number")
    parser.add_argument("--with-buried", action="store_true", help="Route buried X spots too (off since 2026-11-29)")
    parser.add_argument("--arrive-counts", action="store_true",
                        help="Old rule: standing at a spot counts it as opened (off since 2026-11-29; +XP CHEST only)")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--hud", action="store_true", help="Draw a nonactivating, click-through HUD on the selected window")
    parser.add_argument("--record", type=Path)
    parser.add_argument("--record-fps", type=int, choices=(15, 30, 60), default=15,
                        help="Output recording frame rate. The capture device determines the unique input frame rate.")
    parser.add_argument("--metrics", type=Path)
    parser.add_argument("--hud-binary", type=Path, help="Use this prebuilt HUD instead of compiling window_hud.swift")
    parser.add_argument("--arrive-meters", type=float, default=8,
                        help="Move to the next chest after staying this close to the active one")
    parser.add_argument("--arrive-seconds", type=float, default=1.5,
                        help="How long to stay near a chest before moving on; 0 turns auto-advance off")
    parser.add_argument("--hud-scale", type=float, default=1.0,
                        help="Card size, 0.6 to 1.6. Above about 1.1 it can touch the game's storm banner")
    parser.add_argument("--hud-style", choices=("ribbon", "arrow", "cutlass"), default="ribbon",
                        help="Arrow look: ribbon bends with the path's next turns, arrow is one straight gold arrow, "
                             "cutlass is a pirate sword needle")
    parser.add_argument("--opened", type=int,
                        help="Chests already opened when the run starts (default: every chest before --chest)")
    parser.add_argument("--mark", nargs=2, action="append", default=[], metavar=("SECONDS", "found|missing"))
    args = parser.parse_args()
    # A script that starts us with '&' (scripts/shoot/start.sh) leaves SIGINT ignored, so STOP's kill -INT did
    # nothing and the metrics were never written (live test 2026-11-28). Re-arm it, and treat SIGTERM the same.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    if any(mark not in {"found", "missing"} for _, mark in args.mark):
        parser.error("--mark result must be found or missing")
    if args.input and args.record and Path(args.input).resolve() == args.record.resolve():
        parser.error("The input and recording output must be different files")
    window_mode = args.remote_play or args.window_id is not None or args.list_windows
    if args.window_crop is not None and (not window_mode or len(args.window_crop) != 4):
        parser.error("--window-crop requires a window and W:H:X:Y")
    if args.start and (not args.input or not Path(args.input).is_file()):
        parser.error("--start is only supported for files")
    if args.hud:
        if not window_mode or args.list_windows:
            parser.error("--hud requires a gameplay window")
        args.headless = True
    helper = None
    if window_mode:
        source = Path(__file__).with_name("window_capture.swift")
        helper = ROOT / "out" / "steering" / "window-capture"
        helper.parent.mkdir(parents=True, exist_ok=True)
        if not helper.exists() or helper.stat().st_mtime < source.stat().st_mtime:
            with tempfile.TemporaryDirectory(dir=helper.parent) as build:
                compiled = Path(build) / helper.name
                subprocess.run(["swiftc", "-parse-as-library", str(source), "-o", compiled], check=True)
                compiled.replace(helper)
        if args.list_windows:
            raise SystemExit(subprocess.run([helper, "--list"]).returncode)
    with tempfile.TemporaryDirectory(prefix="fortnite-live-") as tmp:
        binary = Path(tmp) / "ocr"
        subprocess.run(["swiftc", str(Path(__file__).with_name("read_compass.swift")), "-o", binary], check=True)
        HUD_OPTIONS.update(scale=args.hud_scale, style=args.hud_style)
        drawn = args.hud or args.record or not args.headless
        built = (args.hud_binary or hud_binary()) if drawn else None
        run(args, binary, helper, built if args.hud else None, built)


if __name__ == "__main__":
    main()
