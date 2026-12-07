import os
import subprocess
import sys


def start_recording(
    task_id: str,
    stream_url: str,
    drm_key: str,
    title: str,
    mode: str = "hls",
    headers_json: str = "{}",
):
    script = "test1.py" if mode.lower() == "dash" else "test.py"
    env = os.environ.copy()
    env["N3U8_HEADERS"] = headers_json or "{}"
    env["PYTHONUNBUFFERED"] = "1"

    cmd = [
        sys.executable,
        script,
        task_id,
        stream_url,
        drm_key or "none",
        title,
    ]
    return subprocess.Popen(cmd, env=env)
