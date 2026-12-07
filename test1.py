# language: Python 3, file: test1.py
import sys, os, time, subprocess, threading, shutil, json, signal, re
from upstash_redis import Redis

task_id, url, drm_key, title = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]

def safe_name(t):
    s = re.sub(r'[^\w\-.]', '_', t, flags=re.UNICODE).strip('._ ')
    return s[:80] or "Video"

safe_title = safe_name(title)
redis = Redis(url=os.environ["UPSTASH_REDIS_REST_URL"], token=os.environ["UPSTASH_REDIS_REST_TOKEN"])

try:
    EXTRA_HEADERS = json.loads(os.environ.get("N3U8_HEADERS", "{}"))
    if not isinstance(EXTRA_HEADERS, dict): EXTRA_HEADERS = {}
except: EXTRA_HEADERS = {}

SAFE_TIME_HOURS = float(os.environ.get("SAFE_TIME_HOURS", "5.75"))
GITHUB_SAFE_TIME = int(SAFE_TIME_HOURS * 3600)
SPLIT_LIMIT = int(3.50 * 1024 * 1024 * 1024)
MIN_VALID_SIZE = 1024 * 1024
STARTUP_GRACE = 10
WORK_DIR = f"/tmp/{task_id}"
TMP_DIR = os.path.join(WORK_DIR, "tmp")
os.makedirs(TMP_DIR, exist_ok=True)

stop_requested = False

# ⭐ FIX: Read-Modify-Write (Links safe rahenge)
def update_ui(status, msg, size_mb=0, elapsed=0, speed="0 MB/s"):
    try:
        payload = {
            "status": status, "message": msg, "size_mb": round(size_mb, 2),
            "elapsed": elapsed, "speed": speed, "updated": time.time(),
            "cut_gb": SPLIT_LIMIT / (1024 ** 3),
        }
        try:
            raw = redis.get(f"task:{task_id}")
            if raw:
                old = json.loads(raw)
                if old.get("uploaded_parts"): payload["uploaded_parts"] = old["uploaded_parts"]
                if old.get("gofile_folder_code"): payload["gofile_folder_code"] = old["gofile_folder_code"]
        except: pass
        redis.set(f"task:{task_id}", json.dumps(payload))
    except: pass

def check_signal():
    try:
        cmd = redis.get(f"cmd:{task_id}")
        if cmd:
            redis.delete(f"cmd:{task_id}")
            return cmd.decode() if isinstance(cmd, bytes) else str(cmd)
    except: pass
    return None

def disk_free_gb():
    try: return shutil.disk_usage("/").free / (1024 ** 3)
    except: return 999.0

# ⭐ FIX: Part 2 start karne se pehle disk check
def wait_for_disk(required_gb=4.0, timeout=900):
    t0 = time.time()
    while disk_free_gb() < required_gb:
        if time.time() - t0 > timeout:
            print(f"[DISK] Timeout! Free={disk_free_gb():.2f}GB", flush=True)
            return False
        print(f"[DISK] Waiting... free={disk_free_gb():.2f}GB", flush=True)
        time.sleep(5)
    return True

def current_total_size(save_name):
    total = 0
    for d in (WORK_DIR, TMP_DIR):
        if not os.path.isdir(d): continue
        for f in os.listdir(d):
            if ".tmp" in f.lower(): continue
            if f.startswith(save_name) and f.endswith((".mkv", ".mp4", ".ts", ".m4s", ".m4a")):
                try: total += os.path.getsize(os.path.join(d, f))
                except: pass
    return total

def collect_part_files(save_name):
    files = []
    for d in (WORK_DIR, TMP_DIR):
        if not os.path.isdir(d): continue
        for f in os.listdir(d):
            if ".tmp" in f.lower(): continue
            if f.startswith(save_name) and f.endswith((".mkv", ".mp4", ".ts", ".m4a", ".aac")):
                files.append(os.path.join(d, f))
    return files

def graceful_stop(proc, wait_exit=120):
    print("[STOP] SIGINT sent...", flush=True)
    try: proc.send_signal(signal.SIGINT)
    except: pass
    t0 = time.time()
    while proc.poll() is None and (time.time() - t0) < wait_exit: time.sleep(1)
    if proc.poll() is None: proc.kill(); proc.wait()

def wait_for_stable_output(save_name, timeout=90, empty_grace=15):
    prev, stable, t0 = -1, 0, time.time()
    while (time.time() - t0) < timeout:
        files = collect_part_files(save_name)
        total = sum(os.path.getsize(f) for f in files if os.path.exists(f))
        if total == 0:
            if (time.time() - t0) > empty_grace: return []
            time.sleep(2); continue
        if total == prev:
            stable += 1
            if stable >= 3: break
        else: stable = 0
        prev = total
        time.sleep(2)
    return collect_part_files(save_name)

def build_cmd(current_save_name, engine):
    binpath = "/usr/local/bin/mp4decrypt" if engine == "MP4DECRYPT" else "/usr/local/bin/shaka-packager"
    cmd = [
        "./N_m3u8DL-RE", url,
        "--ui-language", "en-US", "--disable-update-check", "--use-system-proxy", "false",
        "--decryption-engine", engine, "--decryption-binary-path", binpath,
        "--tmp-dir", TMP_DIR, "--save-dir", WORK_DIR, "--save-name", current_save_name,
        "--thread-count", "16", "--download-retry-count", "5", "--http-request-timeout", "100",
        "--auto-select", "-sv", "best", "-sa", "best",
        "-mt", "--live-real-time-merge", "--live-keep-segments", "false",
        "-M", "format=mkv:muxer=ffmpeg:keep=false",
    ]
    for k, v in EXTRA_HEADERS.items(): cmd.extend(["-H", f"{k}: {v}"])
    if drm_key and ":" in drm_key: cmd.extend(["--key", drm_key])
    return cmd

def run_part(current_save_name, part_num, engine, start_time):
    global stop_requested
    cmd = build_cmd(current_save_name, engine)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    threading.Thread(target=lambda p: [print(f"[N3U8] {l.rstrip()}", flush=True) for l in p.stdout], args=(proc,), daemon=True).start()

    part_start = time.time()
    last_size, last_check_time = 0, time.time()
    size_limit_hit = False

    while proc.poll() is None:
        time.sleep(2)
        cur_size = current_total_size(current_save_name); now = time.time()
        speed_str = "0 MB/s"
        if cur_size > last_size and (now - last_check_time) > 0:
            speed_str = f"{((cur_size - last_size) / (1024 ** 2)) / (now - last_check_time):.2f} MB/s"
        last_size, last_check_time = cur_size, now
        update_ui("downloading", f"⬇️ DASH DOWNLOADING (Part {part_num})...", size_mb=cur_size/(1024**2), elapsed=int(now-start_time), speed=speed_str)

        if cur_size >= SPLIT_LIMIT:
            size_limit_hit = True; graceful_stop(proc); break
        if (now - part_start) < STARTUP_GRACE: continue
        if check_signal() == "stop":
            print("[STOP] User stop received.", flush=True); stop_requested = True; graceful_stop(proc); break
        if (now - start_time) >= GITHUB_SAFE_TIME:
            print(f"[SAFE-TIME] {SAFE_TIME_HOURS}h reached.", flush=True); stop_requested = True; graceful_stop(proc); break

    part_files = wait_for_stable_output(current_save_name)
    print(f"[COLLECT] Part {part_num}: {len(part_files)} file(s) found", flush=True)
    return stop_requested, size_limit_hit, part_files

def main():
    global stop_requested
    start_time = time.time(); part_num = 1
    mux_processes = []

    try: redis.delete(f"cmd:{task_id}")
    except: pass

    update_ui("init", f"🚀 Recording Started (Safe Time: {SAFE_TIME_HOURS}h)")
    print(f"[INIT] Title={title} | Engine=test1.py | DRM={'YES' if drm_key else 'NO'}", flush=True)

    while not stop_requested:
        current_save_name = f"{safe_title}_part{part_num}"

        # ⭐ KEY FIX: Next part start karne se pehle disk free karo
        if part_num > 1:
            if not wait_for_disk(required_gb=4.0, timeout=900):
                print("[DISK] Not enough space, stopping.", flush=True)
                stop_requested = True; break

        if os.path.exists(TMP_DIR): shutil.rmtree(TMP_DIR, ignore_errors=True)
        os.makedirs(TMP_DIR, exist_ok=True)

        print(f"[REC] Starting Part {part_num}...", flush=True)
        engines = ["MP4DECRYPT", "SHAKA_PACKAGER"]
        user_stopped = False; split_hit = False; part_files = []

        for eng in engines:
            print(f"[REC] Trying engine: {eng}", flush=True)
            user_stopped, split_hit, part_files = run_part(current_save_name, part_num, eng, start_time)
            if part_files: break
            if user_stopped: break
            if not user_stopped and eng != engines[-1]:
                print(f"[RETRY] {eng} failed → trying next", flush=True)
                if os.path.exists(TMP_DIR): shutil.rmtree(TMP_DIR, ignore_errors=True)
                os.makedirs(TMP_DIR, exist_ok=True)

        # ⭐ PARALLEL MUX: Background mein spawn
        if part_files:
            print(f"[REC] Spawning mux.py for Part {part_num}...", flush=True)
            p = subprocess.Popen([sys.executable, "mux.py", task_id, str(part_num), safe_title])
            mux_processes.append(p)

        if user_stopped: break
        if split_hit:
            part_num += 1; time.sleep(1); continue
        break

    # ⭐ Exit se pehle saare mux jobs complete hone do
    if mux_processes:
        print(f"[REC] Waiting for {len(mux_processes)} mux.py process(es)...", flush=True)
        for p in mux_processes: p.wait()
        print("[REC] All mux.py finished.", flush=True)

    if stop_requested and (time.time() - start_time) >= GITHUB_SAFE_TIME:
        update_ui("safe_time_reached", f"⚠️ {SAFE_TIME_HOURS}h limit reached.")
    elif stop_requested:
        update_ui("done", "⏹ Stopped manually.")
    else:
        update_ui("done", "✅ Stream ended.")
    print("[REC] test1.py exiting.", flush=True)

if __name__ == "__main__":
    main()
