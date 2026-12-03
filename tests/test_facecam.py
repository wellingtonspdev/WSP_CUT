"""Where the webcam is in a gaming stream.

The webcam is found by the one thing a webcam always has and a game almost never has: a straight
border that stays in the same place in every frame.

Runs against the code directly, with its own empty data folder."""
import os, shutil, subprocess, sys, tempfile
os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-facecam-")
sys.path.insert(0, ".")
from studio import facecam, render
fails = []
def check(n, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"   got {got!r}")); ok or fails.append(n)

work = tempfile.mkdtemp(prefix="pc-facecam-work-")
FRAMES = "100"          # four seconds at 25 frames. Noise does not compress, so the picture stays small.
NOISE = "nullsrc=s=1280x720:r=25,noise=alls=24:allf=t"


def make(name, extra, where="0:0"):
    """A video with a moving background and one still box in it.

    The background is noise, which never repeats, so the only straight line that stays in the
    same place is the edge of the box."""
    path = os.path.join(work, name)
    subprocess.run(["ffmpeg", "-y", "-v", "error",
                    "-f", "lavfi", "-i", NOISE,
                    "-f", "lavfi", "-i", extra,
                    "-filter_complex", f"[0:v][1:v]overlay={where}[v]", "-map", "[v]",
                    "-frames:v", FRAMES,
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", path], check=True)
    return path


try:
    # ---- a webcam in the top-left: a still, lit box
    cam = make("cam.mp4", "color=c=0xC08050:size=300x170:rate=25")
    box = facecam.detect(cam)
    check("a webcam in the top-left is found", (box or {}).get("corner"), "top-left")
    # the border lies between two pixels, so the box is a pixel short of the drawn one
    check("its size is right", abs((box or {}).get("w", 0) - 300) <= 1, True)
    check("its height is right", abs((box or {}).get("h", 0) - 170) <= 1, True)
    check("it is sure of it", (box or {}).get("conf"), "high")

    # ---- the same box in another corner
    cam_br = make("cam_br.mp4", "color=c=0xC08050:size=300x170:rate=25", where="980:500")
    box = facecam.detect(cam_br)
    check("a webcam in the bottom-right is found too", (box or {}).get("corner"), "bottom-right")
    check("its position is right", abs((box or {}).get("x", 0) - 980) <= 1, True)

    # ---- a video with no webcam in it: nothing that stays still, so nothing is found
    plain = os.path.join(work, "plain.mp4")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", NOISE, "-frames:v", FRAMES,
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", plain], check=True)
    check("a video with nothing still in it finds no webcam", (facecam.detect(plain) or {}).get("conf", "none"), "none")

    # ---- a file that cannot be read must not stop a job
    check("a file that cannot be read gives nothing, not an error",
          facecam.detect(os.path.join(work, "nope.mp4")), None)

    # ---- the job hands the webcam on to the render
    from studio import jobs
    job = {"source_path": cam}
    box = jobs._facecam(job)
    check("the job finds the webcam for its clips", bool(box), True)
    check("the job keeps it on the job", "facecam" in job, True)
    check("the box is the right size", abs(box[2] - 300) <= 1 and abs(box[3] - 170) <= 1, True)
    check("a job with no video finds no webcam", jobs._facecam({"source_path": os.path.join(work, "nope.mp4")}), None)

    # ---- a webcam that is square and runs along one edge, not into a corner
    sq = make("cam_sq.mp4", "color=c=0xC08050:size=360x355:rate=25", where="920:165")
    box = facecam.detect(sq)
    check("a square webcam along an edge is found", (box or {}).get("corner"), "right")
    check("it starts where the picture starts", abs((box or {}).get("x", 0) - 920) <= 3, True)
    check("it is as tall as the picture", abs((box or {}).get("h", 0) - 355) <= 6, True)

    # ---- one frame goes to the AI, and its answer is measured again before it is used
    def say(looked, box=None):
        return lambda jpeg: {"looked": looked, "box": box}

    box = facecam.detect(sq, ask=say(True, (0.71, 0.22, 0.29, 0.44)))      # rough, as a model gives it
    check("the box the AI suggests is put onto the borders", abs((box or {}).get("x", 0) - 920) <= 3, True)
    check("a rough box is corrected to the picture's real size", abs((box or {}).get("h", 0) - 355) <= 6, True)
    check("it is still sure of it", (box or {}).get("conf"), "high")
    check("the AI saying there is no webcam is believed", facecam.detect(sq, ask=say(True, None)), None)
    box = facecam.detect(sq, ask=say(True, (0.02, 0.02, 0.06, 0.06)))      # a box on nothing at all
    check("a box that lands on nothing is thrown away and the search carries on",
          abs((box or {}).get("x", 0) - 920) <= 3, True)
    box = facecam.detect(sq, ask=say(False))                              # a model that only reads text
    check("a model that cannot look at pictures changes nothing", abs((box or {}).get("x", 0) - 920) <= 3, True)

    # ---- what the model's one line is turned into
    from unittest.mock import patch
    from studio import brain, ai as _ai
    with patch.object(_ai, "see", return_value=("CAME x=71% y=20% w=29% h=38%", 0, 0)):
        got = brain.look_for_facecam(b"jpeg")
    check("the box in the model's answer is read", [round(v, 2) for v in (got["box"] or ())],
          [0.71, 0.20, 0.29, 0.38])
    with patch.object(_ai, "see", return_value=("NO CAM", 0, 0)):
        check("'no cam' is read as no webcam", brain.look_for_facecam(b"jpeg"), {"looked": True, "box": None})
    with patch.object(_ai, "see", return_value=("I am a text model.", 0, 0)):
        check("an answer that is neither is not believed", brain.look_for_facecam(b"jpeg")["looked"], False)

    # ---- the layout: the game fills the screen and the webcam sits in the corner
    f = render._filter("gameplay", 1920, [0, 0, 300, 170])
    check("the game fills the screen", "scale=1080:1920" in f and "crop=1080:1920" in f, True)
    check("the webcam is cropped out of the source", "crop=300:170:0:0" in f, True)
    check("the webcam is put in the corner", "overlay=" in f, True)
    check("without a webcam the game simply fills the screen",
          "scale=1080:1920" in render._filter("gameplay", 1920, None) and "overlay=" not in render._filter("gameplay", 1920, None), True)
    check("the layout is offered to the user", "gameplay" in render.LAYOUTS, True)
    # the heading must not run under the webcam picture
    pip_h = 380 * 376 / 363
    check("the heading goes below the webcam picture", render._hook_y("gameplay", 300, [0, 0, 363, 376]) > 26 + pip_h, True)
    check("another picture moves the heading with it",
          render._hook_y("gameplay", 300, [0, 0, 300, 170]) < render._hook_y("gameplay", 300, [0, 0, 363, 376]), True)
    check("without a webcam the heading stays at the top", render._hook_y("crop", 300, None), 300)

    # ---- split_top & split_bottom full-screen stacked webcam layouts (45/55 default, 50/50, 40/60, crop/blur fallback)
    from studio import creators as _creators, jobs as _jobs, media as _media
    check("split_top and split_bottom offered in LAYOUTS", "split_top" in render.LAYOUTS and "split_bottom" in render.LAYOUTS, True)
    check("default creator & job layout is split_top 45/55 with crop fallback",
          (_creators.DEFAULTS["layout"], _creators.DEFAULTS["split_ratio"], _creators.DEFAULTS["split_fallback"],
           _jobs.DEFAULTS["layout"], _jobs.DEFAULTS["split_ratio"], _jobs.DEFAULTS["split_fallback"]),
          ("split_top", 45, "crop", "split_top", 45, "crop"))
    check("split_heights 45/55 produces even 864 + 1056 = 1920", render.split_heights(45), (864, 1056))
    check("split_heights 50/50 produces 960 + 960 = 1920", render.split_heights(50), (960, 960))
    check("split_heights 40/60 produces 768 + 1152 = 1920", render.split_heights(40), (768, 1152))
    g_top = render.geometry(1920, 1080, "split_top", split_ratio=45)
    g_bot = render.geometry(1920, 1080, "split_bottom", split_ratio=45)
    check("split_top puts captions right on seam y=864", (g_top[0], g_top[3]), ("split_top", 864))
    check("split_bottom puts captions right on seam y=1056", (g_bot[0], g_bot[3]), ("split_bottom", 1056))
    f_top = render._filter("split_top", 1920, [40, 60, 340, 240], split_ratio=45, src_w=1920, src_h=1080)
    f_bot = render._filter("split_bottom", 1920, [1500, 60, 340, 240], split_ratio=50, src_w=1920, src_h=1080)
    check("split_top filter uses [cam][game]vstack with full-bleed 1080x864 and 1080x1056",
          "[cam][game]vstack=inputs=2" in f_top and "crop=1080:864:" in f_top and "crop=1080:1056:" in f_top, True)
    check("split_bottom filter uses [game][cam]vstack with 50/50 960+960",
          "[game][cam]vstack=inputs=2" in f_bot and "crop=1080:960:" in f_bot, True)
    # Anti-duplication shifts gameplay crop away from an intrusive side webcam
    gx_left = render._split_game_crop_x([300, 100, 360, 240], 1056, 1920, 1080)
    check("anti-duplication shifts gameplay crop_x past intrusive left webcam", gx_left.isdigit() and int(gx_left) > 400, True)
    # Real ffmpeg render smoke test for split_top and crop/blur fallback
    from pathlib import Path
    work_p = Path(work)
    syn = work_p / "split_src.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=2",
         "-ac", "2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(syn)],
        check=True,
    )
    out_split = render.render_clip(
        syn, work_p / "out_split", "sp01",
        {"start": 0.0, "end": 1.5, "layout": "split_top", "split_ratio": 45, "split_fallback": "crop",
         "facecam": [20, 20, 260, 180], "hook": "", "captions": False},
        [], 1280, 720,
    )
    pr_sp = _media.probe(work_p / "out_split" / out_split["file"])
    check("real split_top ffmpeg render produces 1080x1920 vertical MP4", (pr_sp["width"], pr_sp["height"]), (1080, 1920))
    out_fb = render.render_clip(
        syn, work_p / "out_fb", "fb01",
        {"start": 0.0, "end": 1.5, "layout": "split_top", "split_ratio": 45, "split_fallback": "crop",
         "facecam": None, "hook": "", "captions": False},
        [], 1280, 720,
    )
    pr_fb = _media.probe(work_p / "out_fb" / out_fb["file"])
    check("real split_top fallback (no facecam) renders 1080x1920 full-screen crop", (pr_fb["width"], pr_fb["height"]), (1080, 1920))
finally:
    shutil.rmtree(work, ignore_errors=True)      # the pictures are big; they must not be left behind

print("ALL PASSED" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
