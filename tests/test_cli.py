import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1]/"scripts"/"cli.py"
spec = importlib.util.spec_from_file_location("video_debug_cli", CLI)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class SamplingTests(unittest.TestCase):
    def test_budget_and_coverage(self):
        times = [i/30 for i in range(300)]
        events = [m.candidate("possible_flash",149,151,0.8,times)]
        result = m.choose_frames(times,events,[],24)
        self.assertLessEqual(len(result),24)
        self.assertEqual(result[0],0)
        self.assertEqual(result[-1],299)
        self.assertIn(150,result)
        self.assertEqual(len(result),len(set(result)))

    def test_timestamp_lookup(self):
        self.assertEqual(m.nearest([0,.04,.11,.3],.10),2)
        self.assertEqual(m.interval_frames([0,.04,.11,.3],.03,.12,None),[1,2])
        with self.assertRaises(ValueError):
            m.interval_frames([0,.1],0,1,0)

    def test_bad_id(self):
        with self.assertRaises(ValueError):
            m.get_root(Path("."),"../../etc")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "FFmpeg/FFprobe required")
class IntegrationTests(unittest.TestCase):
    def test_recording_workflow(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root/"故障 recording.mp4"
            cache = root/"cache"
            # 30 gray frames, a single black frame at t=1, then gray.
            subprocess.run(["ffmpeg","-v","error","-y","-f","lavfi",
                            "-i","color=c=gray:s=320x240:r=30:d=2",
                            "-vf","drawbox=x=0:y=0:w=iw:h=ih:color=black:t=fill:enable=eq(n\\,30)",
                            "-c:v","mpeg4","-q:v","2",str(video)],check=True)

            def cli(*args):
                return json.loads(subprocess.check_output(
                    [sys.executable,str(CLI),"--cache",str(cache),*args]))

            first = cli("analyze",str(video),"--budget","12")
            vid = first["video_id"]
            self.assertEqual(first["frame_count"],60)
            self.assertFalse(first["cache_hit"])
            self.assertTrue(Path(first["overview"]).is_file())
            self.assertLessEqual(len(first["frames"]),12)
            events = cli("events",vid)["events"]
            self.assertTrue(any(e["type"]=="black_screen" and
                                abs(e["start"]-1)<.04 for e in events))
            self.assertTrue(any(e["type"]=="possible_flash" for e in events))
            self.assertTrue(cli("analyze",str(video),"--budget","12")["cache_hit"])
            frame = cli("seek",vid,"--time","1.0")["frames"][0]
            self.assertEqual(frame["frame"],30)
            self.assertTrue(Path(frame["path"]).is_file())
            pixels = m.cv2.imdecode(m.np.fromfile(frame["path"], dtype=m.np.uint8), m.cv2.IMREAD_GRAYSCALE)
            self.assertLess(float(pixels.mean()), 16)
            frames = cli("scan",vid,"--start",".9","--end","1.1")["frames"]
            self.assertIn(30,[f["frame"] for f in frames])
            self.assertEqual(cli("clean",vid)["removed"],vid)
            self.assertFalse((cache/vid).exists())


    def test_variable_frame_rate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root/"vfr.mp4"
            cache = root/"cache"
            subprocess.run(["ffmpeg","-v","error","-y","-f","lavfi",
                            "-i","color=c=gray:s=320x240:r=30:d=2",
                            "-vf","drawbox=x=0:y=0:w=iw:h=ih:color=black:t=fill:enable=eq(n\\,30),select=not(mod(n\\,3))+eq(n\\,1)",
                            "-fps_mode","passthrough","-c:v","mpeg4","-q:v","2",
                            str(video)],check=True)

            def cli(*args):
                return json.loads(subprocess.check_output(
                    [sys.executable,str(CLI),"--cache",str(cache),*args]))

            first = cli("analyze",str(video))
            vid = first["video_id"]
            self.assertEqual(first["frame_count"],21)
            frames = cli("scan",vid,"--start","0","--end",".2")["frames"]
            self.assertEqual([f["frame"] for f in frames],[0,1,2,3])
            self.assertAlmostEqual(frames[1]["time"],1/30,places=5)
            self.assertAlmostEqual(frames[2]["time"],.1,places=5)
            frame = cli("seek",vid,"--time","1")["frames"][0]
            self.assertEqual(frame["frame"],11)
            self.assertAlmostEqual(frame["time"],1.0,places=5)
            pixels = m.cv2.imdecode(m.np.fromfile(frame["path"],dtype=m.np.uint8),
                                    m.cv2.IMREAD_GRAYSCALE)
            self.assertLess(float(pixels.mean()),16)
            events = cli("events",vid)["events"]
            self.assertTrue(any(e["type"]=="black_screen" and e["start_frame"]==11
                                for e in events))


if __name__ == "__main__":
    unittest.main()
