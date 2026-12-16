"""Transcode an episode to HLS (1080/720/480, 6s segments) and upload it to R2.
Usage: python scripts/hls_publish.py <video_file> <video_key>
"""
import os, subprocess, sys, tempfile, mimetypes
from pathlib import Path
import boto3
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

RENDITIONS = [(1080, "1200k", "1500k", "2400k"), (720, "800k", "1000k", "1600k"), (480, "400k", "500k", "800k")]
TYPES = {".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t", ".jpg": "image/jpeg"}


def has_audio(src):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", src], capture_output=True, text=True)
    return bool(out.stdout.strip())


def source_height(src):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=height", "-of", "csv=p=0", src], capture_output=True, text=True)
    return int(out.stdout.strip())


def transcode(src, out_dir):
    # Never upscale: keep only renditions at or below the source height
    renditions = [r for r in RENDITIONS if r[0] <= source_height(src)] or RENDITIONS[-1:]
    n = len(renditions)
    split = f"[0:v]split={n}" + "".join(f"[v{i}]" for i in range(n)) + ";" + ";".join(f"[v{i}]scale=-2:{h}[v{i}o]" for i, (h, *_) in enumerate(renditions))
    cmd = ["ffmpeg", "-y", "-i", src, "-filter_complex", split]
    audio = has_audio(src)
    for i, (_, b, mx, buf) in enumerate(renditions):
        cmd += ["-map", f"[v{i}o]", f"-c:v:{i}", "libx264", f"-b:v:{i}", b, f"-maxrate:v:{i}", mx, f"-bufsize:v:{i}", buf]
        if audio:
            cmd += ["-map", "a:0"]
    if audio:
        cmd += ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
    streams = " ".join(f"v:{i},a:{i}" if audio else f"v:{i}" for i in range(n))
    cmd += ["-preset", "slow", "-tune", "animation", "-pix_fmt", "yuv420p", "-force_key_frames", "expr:gte(t,n_forced*6)", "-sc_threshold", "0",
            "-f", "hls", "-hls_time", "6", "-hls_playlist_type", "vod", "-hls_flags", "independent_segments",
            "-hls_segment_filename", f"{out_dir}/v%v_%03d.ts", "-master_pl_name", "master.m3u8", "-var_stream_map", streams, f"{out_dir}/v%v.m3u8"]
    subprocess.run(cmd, check=True)
    subprocess.run(["ffmpeg", "-y", "-ss", "3", "-i", src, "-frames:v", "1", "-vf", "scale=-2:720", f"{out_dir}/poster.jpg"], check=True)


def client():
    return boto3.client("s3", endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
                      aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"], aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"], region_name="auto")


def upload(out_dir, key):
    s3 = client()
    for f in sorted(Path(out_dir).iterdir()):
        s3.upload_file(str(f), os.environ["R2_BUCKET"], f"{key}/{f.name}",
                       ExtraArgs={"ContentType": TYPES.get(f.suffix, mimetypes.guess_type(f.name)[0] or "application/octet-stream")})
        print("subido", f"{key}/{f.name}")


if __name__ == "__main__":
    src, key = sys.argv[1], sys.argv[2].lower()
    with tempfile.TemporaryDirectory() as out, tempfile.TemporaryDirectory() as tmp:
        if src.startswith("r2:"):
            local = f"{tmp}/source"
            client().download_file(os.environ["R2_BUCKET"], src[3:], local)
            src = local
        transcode(src, out)
        if "--out" in sys.argv:
            dest = sys.argv[sys.argv.index("--out") + 1]
            os.makedirs(dest, exist_ok=True)
            for f in os.listdir(out):
                os.replace(f"{out}/{f}", f"{dest}/{f}")
        elif "--no-upload" in sys.argv:
            print(sorted(os.listdir(out)), open(f"{out}/master.m3u8").read())
        else:
            upload(out, key)
