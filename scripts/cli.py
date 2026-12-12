"""Local, evidence-first video debugger. Python 3.10+."""
import argparse
import bisect
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import cv2
import numpy as np

VERSION = "1.0.1"
WIDTH, HEIGHT = 640, 360
LIMIT = 240
FORMATS = {".mp4", ".webm", ".mov", ".mkv"}


def run(args):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE).stdout


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def write_json(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def probe(path):
    data = json.loads(run([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
        "-select_streams", "v:0", "-show_streams", "-show_frames",
        "-show_entries",
        "stream=width,height,avg_frame_rate,duration:frame=best_effort_timestamp_time",
        "-of", "json", str(path)]))
    if not data.get("streams") or not data.get("frames"):
        raise ValueError("No decodable video frames")
    stream = data["streams"][0]
    try:
        raw = [float(f["best_effort_timestamp_time"]) for f in data["frames"]]
    except (KeyError, ValueError):
        raise ValueError("Missing presentation timestamp; cannot index reliably")
    times = [round(t - raw[0], 6) for t in raw]
    if any(not math.isfinite(t) for t in times) or any(
            b < a for a, b in zip(times, times[1:])):
        raise ValueError("Invalid presentation timestamps")
    intervals = [b-a for a,b in zip(times,times[1:]) if b>a]
    step = float(np.median(intervals)) if intervals else 1/30
    return {"width": stream["width"], "height": stream["height"],
            "fps": stream.get("avg_frame_rate", "0/0"),
            "duration": round(times[-1] + step, 6),
            "timestamps": times}


def nearest(times, t):
    i = bisect.bisect_left(times, t)
    if i == 0:
        return 0
    if i == len(times):
        return i - 1
    return i if times[i]-t < t-times[i-1] else i-1


def candidate(kind, start, end, score, times):
    return {"type": kind, "start_frame": start, "end_frame": end,
            "start": times[start], "end": times[end],
            "score": round(float(score), 5), "status": "unverified"}


def detect(path, times):
    """Decode every frame in presentation order, keeping only recent pixels."""
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist",
           "file,pipe", "-i", str(path), "-map", "0:v:0", "-an", "-sn",
           "-vf", "scale=640:360:force_original_aspect_ratio=decrease,"
                  "pad=640:360:(ow-iw)/2:(oh-ih)/2,format=gray",
           "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray",
           "-threads", "1", "pipe:1"]
    events, changes = [], []
    previous = older = None
    still_start = 0
    black_start = None
    index = 0
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errors) as p:
            try:
                while True:
                    data = p.stdout.read(WIDTH * HEIGHT)
                    if not data:
                        break
                    if len(data) != WIDTH * HEIGHT or index >= len(times):
                        raise ValueError("Decoded frames do not match timestamp index")
                    frame = np.frombuffer(data, dtype=np.uint8).reshape(HEIGHT, WIDTH)
                    # Ignore black padding for black-screen test by cropping its
                    # center; the source may be a portrait or landscape recording.
                    center = frame[HEIGHT//3:2*HEIGHT//3, WIDTH//3:2*WIDTH//3]
                    dark = float(np.mean(center < 16)) >= .98
                    if dark and black_start is None:
                        black_start = index
                    elif not dark and black_start is not None:
                        events.append(candidate("black_screen", black_start,
                                                index-1, 1, times))
                        black_start = None
                    if previous is not None:
                        diff = cv2.absdiff(frame, previous)
                        mean = float(diff.mean()) / 255
                        # Local tile changes catch small UI discontinuities.
                        local = float(diff.reshape(6,60,8,80).mean(axis=(1,3)).max()) / 255
                        score = max(mean, local * .65)
                        if score >= .12:
                            changes.append((score, index))
                        if score >= .20:
                            events.append(candidate("visual_change", index-1,
                                                    index, score, times))
                        if mean > .002:
                            if times[index-1]-times[still_start] >= 1.0:
                                events.append(candidate("possible_freeze", still_start,
                                                        index-1, 1, times))
                            still_start = index
                        if older is not None and index > 1:
                            back = float(cv2.absdiff(frame, older).mean()) / 255
                            jump = float(cv2.absdiff(previous, older).mean()) / 255
                            if back < .008 and min(mean, jump) >= .025:
                                events.append(candidate("possible_flash", index-2,
                                                        index, min(mean,jump), times))
                    older, previous = previous, frame
                    index += 1
                if p.wait() or index != len(times):
                    errors.seek(0)
                    raise ValueError("Decode/index mismatch: " +
                                     errors.read().decode("utf-8", "replace")[-1000:])
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
    if black_start is not None:
        events.append(candidate("black_screen", black_start, index-1, 1, times))
    if times[-1]-times[still_start] >= 1:
        events.append(candidate("possible_freeze", still_start, index-1, 1, times))
    events.sort(key=lambda e: (e["start_frame"], e["type"]))
    for i, event in enumerate(events):
        event["id"] = f"evt_{i+1:06}"
    return events, changes


def choose_frames(times, events, changes, budget):
    budget = min(budget, len(times))
    if budget == 1:
        return [0]
    if budget == 2:
        return [0, len(times)-1]
    # Reserve at least half of the budget for coverage across the recording.
    uniform = max(2, budget//2)
    picked = {nearest(times, t) for t in np.linspace(0, times[-1], uniform)}
    ranked = sorted(events, key=lambda e: (
        e["type"] in ("possible_flash", "black_screen"), e["score"]), reverse=True)
    priority = []
    for event in ranked:
        a, b = event["start_frame"], event["end_frame"]
        priority.extend([(a+b)//2, a, b, max(0,a-1), min(len(times)-1,b+1)])
    priority.extend(i for _, i in sorted(changes, reverse=True))
    priority.extend(nearest(times,t) for t in np.linspace(0,times[-1],budget))
    for i in priority:
        if len(picked) >= budget:
            break
        picked.add(i)
    return sorted(picked)


def evidence(root, times, indices):
    return [{"frame": i, "time": times[i],
             "path": str(root / "frames" / f"{i:09}.png")} for i in indices]


def extract(path, root, indices):
    indices = sorted(set(indices))
    folder = root / "frames"
    folder.mkdir(exist_ok=True)
    missing = [i for i in indices if not (folder/f"{i:09}.png").is_file()]
    if not missing:
        return
    # One streaming decode for the requested frames. Batch size limits
    # command length (particularly on Windows). Keep source resolution.
    for start in range(0, len(missing), 120):
        batch = missing[start:start+120]
        expr = "+".join(f"eq(n\\,{i})" for i in batch)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            run(["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist",
                 "file,pipe", "-i", str(path), "-map", "0:v:0",
                 "-vf", "select="+expr, "-fps_mode", "passthrough", "-frames:v",
                 str(len(batch)), "-threads", "1", str(Path(tmp)/"%06d.png")])
            outputs = sorted(Path(tmp).glob("*.png"))
            if len(outputs) != len(batch):
                raise ValueError("Frame extraction count mismatch")
            for i, output in zip(batch, outputs):
                os.replace(output, folder/f"{i:09}.png")


def overview(root, entries):
    # Four columns; individual original-size images remain available.
    cols, w, h = 4, 320, 206
    rows = math.ceil(len(entries)/cols)
    sheet = np.full((rows*h, cols*w, 3), 24, dtype=np.uint8)
    for n, item in enumerate(entries):
        frame = cv2.imdecode(np.fromfile(item["path"], dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError("Cannot read cached frame")
        scale = min(w/frame.shape[1], (h-26)/frame.shape[0])
        image = cv2.resize(frame, (max(1,int(frame.shape[1]*scale)),
                                    max(1,int(frame.shape[0]*scale))))
        y, x = (n//cols)*h, (n%cols)*w
        sheet[y:y+image.shape[0], x:x+image.shape[1]] = image
        cv2.putText(sheet, f'{item["time"]:.3f}s  #{item["frame"]}',
                    (x+6,y+h-7), cv2.FONT_HERSHEY_SIMPLEX,.5,(230,230,230),1)
    output = root/"overview.jpg"
    ok, encoded = cv2.imencode(".jpg", sheet, [cv2.IMWRITE_JPEG_QUALITY, 88])
    if not ok:
        raise ValueError("Cannot encode overview")
    encoded.tofile(output)
    return str(output)


def get_root(cache, video_id):
    if not re.fullmatch(r"[a-f0-9]{64}", video_id):
        raise ValueError("Invalid video ID")
    root = cache/video_id
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Unknown video ID")
    return root


def load(root):
    return json.loads((root/"index.json").read_text(encoding="utf-8"))


def analyze(cache, filename, budget):
    path = Path(filename).expanduser().resolve(strict=True)
    if not path.is_file() or path.suffix.lower() not in FORMATS:
        raise ValueError("Expected local MP4, WebM, MOV or MKV")
    if not 1 <= budget <= 64:
        raise ValueError("Budget must be 1..64")
    source_hash = digest(path)
    video_id = hashlib.sha256(f"{source_hash}:{VERSION}:{budget}".encode()).hexdigest()
    root = cache/video_id
    cache.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise ValueError("Invalid cache directory")
    if (root/"index.json").is_file():
        data = load(root)
        data["source"] = str(path)
        write_json(root/"index.json", data)
        extract(path, root, data["overview_frames"])
        if not (root/"overview.jpg").is_file():
            overview(root, evidence(root,data["timestamps"],data["overview_frames"]))
        return summary(root, data, True)
    root.mkdir(exist_ok=True)
    data = probe(path)
    events, changes = detect(path, data["timestamps"])
    selected = choose_frames(data["timestamps"], events, changes, budget)
    extract(path, root, selected)
    overview(root, evidence(root, data["timestamps"], selected))
    if digest(path) != source_hash:
        raise ValueError("Source changed during analysis")
    data.update(video_id=video_id, source=str(path), source_hash=source_hash,
                version=VERSION, budget=budget, events=events,
                overview_frames=selected)
    write_json(root/"index.json", data)
    return summary(root, data, False)


def summary(root, data, hit):
    return {"video_id":data["video_id"], "duration":data["duration"],
            "fps":data["fps"], "resolution":[data["width"],data["height"]],
            "frame_count":len(data["timestamps"]), "event_count":len(data["events"]),
            "cache_hit":hit, "overview":str(root/"overview.jpg"),
            "frames":evidence(root,data["timestamps"],data["overview_frames"])}


def source(data):
    path = Path(data["source"])
    if not path.is_file() or digest(path) != data["source_hash"]:
        raise ValueError("Original video missing or changed; analyze again")
    return path


def interval_frames(times, start, end, fps):
    if not all(math.isfinite(t) for t in (start,end)) or start < 0 or end < start:
        raise ValueError("Invalid time interval")
    if fps is not None and (not math.isfinite(fps) or fps <= 0 or fps > 240):
        raise ValueError("FPS must be >0 and <=240")
    if start > times[-1]:
        raise ValueError("Interval begins after last frame")
    a, b = bisect.bisect_left(times,start), bisect.bisect_right(times,end)
    if a == b:
        return [nearest(times,start)]
    if fps is None:
        if b-a > LIMIT:
            raise ValueError("Too many frames; shorten interval or specify --fps")
        return list(range(a,b))
    # Sample actual timestamps, never invent frames or use nominal FPS.
    selected = [a]
    target = start+1/fps
    for i in range(a+1,b):
        if times[i] >= target:
            selected.append(i)
            target = times[i]+1/fps
            if len(selected) > LIMIT:
                raise ValueError("Too many frames; shorten interval or lower --fps")
    return selected


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cache", default=os.environ.get("VIDEO_DEBUG_CACHE",
                   str(Path.home()/".cache"/"video-debug")))
    sub = p.add_subparsers(dest="command", required=True)
    a = sub.add_parser("analyze")
    a.add_argument("video")
    a.add_argument("--budget", type=int, default=24)
    for name in ("overview","events","seek","scan","clean"):
        s = sub.add_parser(name)
        s.add_argument("video_id")
        if name == "seek":
            s.add_argument("--time", type=float, required=True)
        if name == "scan":
            s.add_argument("--start", type=float, required=True)
            s.add_argument("--end", type=float, required=True)
            s.add_argument("--fps", type=float, help="Omit for original frames")
        if name == "events":
            s.add_argument("--offset", type=int, default=0)
            s.add_argument("--limit", type=int, default=100)
    args = p.parse_args(argv)
    cache = Path(args.cache).expanduser().resolve()
    try:
        if args.command == "analyze":
            result = analyze(cache,args.video,args.budget)
        else:
            root = get_root(cache,args.video_id)
            if args.command == "clean":
                shutil.rmtree(root)
                result = {"removed":args.video_id}
            else:
                data = load(root)
                times = data["timestamps"]
                if args.command == "overview":
                    result = summary(root,data,True)
                elif args.command == "events":
                    if args.offset < 0 or not 1 <= args.limit <= 1000:
                        raise ValueError("Invalid pagination")
                    result = {"total":len(data["events"]), "offset":args.offset,
                              "events":data["events"][args.offset:args.offset+args.limit]}
                else:
                    if args.command == "seek":
                        if not math.isfinite(args.time) or not 0 <= args.time <= data["duration"]:
                            raise ValueError("Time outside video")
                        indices = [nearest(times,args.time)]
                    else:
                        indices = interval_frames(times,args.start,args.end,args.fps)
                    extract(source(data),root,indices)
                    result = {"frames":evidence(root,times,indices)}
        print(json.dumps(result,ensure_ascii=True,allow_nan=False))
        return 0
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        detail = getattr(exc,"stderr",None)
        if isinstance(detail,bytes):
            detail = detail.decode("utf-8","replace")[-1000:]
        print(json.dumps({"error":str(exc),"detail":detail},ensure_ascii=True),file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
