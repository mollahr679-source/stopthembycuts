# language: Python 3, file: test.py
# target: Ubuntu-latest, Python 3.11 — HLS live recorder, ffprobe-aware, manual stop
import sys, os, time, subprocess, requests, threading, shutil, json, signal, re, hashlib
from upstash_redis import Redis

task_id, url, drm_key, title = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]

def safe_name(t):
    s = re.sub(r'[^\w\-.]', '_', t, flags=re.UNICODE).strip('._ ')
    return s[:80] or "Video"

safe_title = safe_name(title)
redis = Redis(url=os.environ["UPSTASH_REDIS_REST_URL"], token=os.environ["UPSTASH_REDIS_REST_TOKEN"])
GOFILE_TOKEN = os.environ.get("GOFILE_TOKEN", "")

try:
    EXTRA_HEADERS = json.loads(os.environ.get("N3U8_HEADERS", "{}"))
    if not isinstance(EXTRA_HEADERS, dict): EXTRA_HEADERS = {}
except: EXTRA_HEADERS = {}

SPLIT_LIMIT       = int(3.50 * 1024 * 1024 * 1024)
MIN_VALID_SIZE    = 1024 * 1024
SAFE_TIME_HOURS = float(os.environ.get("SAFE_TIME_HOURS", "5.75"))
GITHUB_SAFE_TIME = int(SAFE_TIME_HOURS * 3600)
WORK_DIR = f"/tmp/{task_id}"
TMP_DIR  = os.path.join(WORK_DIR, "tmp")
os.makedirs(TMP_DIR, exist_ok=True)

uploaded_parts = {}
gofile_folder_id, gofile_folder_code = None, None
parts_lock = threading.Lock()
folder_lock = threading.Lock()
stop_requested = False

def short_hash(): return hashlib.md5(str(time.time()).encode()).hexdigest()[:6]
def format_size(b): return f"{b / (1024 ** 3):.2f} GB" if b >= 1024 ** 3 else f"{b / (1024 ** 2):.1f} MB"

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
                if old.get("uploaded_parts"):
                    payload["uploaded_parts"] = old["uploaded_parts"]
                if old.get("gofile_folder_code"):
                    payload["gofile_folder_code"] = old["gofile_folder_code"]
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

def get_gofile_server():
    try:
        servers = requests.get("https://api.gofile.io/servers", timeout=10).json()["data"]["servers"]
        return servers[0]["name"] if servers else "store2"
    except: return "store2"

def log_disk(tag):
    try:
        free = shutil.disk_usage("/").free / (1024 ** 3)
        used = sum(os.path.getsize(os.path.join(WORK_DIR, f)) for f in os.listdir(WORK_DIR) if os.path.isfile(os.path.join(WORK_DIR, f)))
        print(f"[DISK-{tag}] free={free:.2f}GB | WORK={used/(1024**3):.2f}GB")
    except: pass

def wait_for_disk(required_gb=5, timeout=300):
    t0 = time.time()
    while True:
        if shutil.disk_usage("/").free / (1024 ** 3) >= required_gb: return True
        if time.time() - t0 > timeout: return False
        time.sleep(3)

def probe_streams(filepath):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", filepath],
                           capture_output=True, text=True, timeout=30)
        data = json.loads(r.stdout or "{}")
        types = [s.get("codec_type") for s in data.get("streams", [])]
        return "video" in types, "audio" in types
    except: return False, False

def get_duration(filepath):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=noprint_wrappers=1:nokey=1", filepath],
                           capture_output=True, text=True, timeout=30)
        return float((r.stdout or "0").strip())
    except: return 0.0

def collect_part_files(save_name):
    files = []
    for d in (WORK_DIR, TMP_DIR):
        if not os.path.isdir(d): continue
        for f in os.listdir(d):
            if ".tmp" in f.lower(): continue
            if f.startswith(save_name) and f.endswith((".mkv", ".mp4", ".ts", ".m4s", ".m4a", ".aac", ".opus")):
                files.append(os.path.join(d, f))
    return files

def current_total_size(save_name):
    return sum(os.path.getsize(f) for f in collect_part_files(save_name) if os.path.exists(f))

def graceful_stop(proc, wait_exit=120):
    print("[STOP] SIGINT sent, waiting for post-download merge to finalize...")
    try: proc.send_signal(signal.SIGINT)
    except: pass
    t0 = time.time()
    while proc.poll() is None and (time.time() - t0) < wait_exit:
        time.sleep(1)
    if proc.poll() is None:
        print(f"[STOP] Merge exceeded {wait_exit}s, killing."); proc.kill(); proc.wait()
    else:
        print(f"[STOP] Process exited cleanly after {time.time()-t0:.0f}s.")

def wait_for_stable_output(save_name, timeout=60, empty_grace=15):
    prev, stable, t0 = -1, 0, time.time()
    while (time.time() - t0) < timeout:
        files = collect_part_files(save_name)
        total = sum(os.path.getsize(f) for f in files if os.path.exists(f))
        if total == 0:
            if (time.time() - t0) > empty_grace: return []
            time.sleep(2); continue
        if total == prev:
            stable += 1
            if stable >= 3:
                print(f"[STABLE] Output settled at {format_size(total)}"); break
        else: stable = 0
        prev = total
        time.sleep(2)
    return collect_part_files(save_name)

def classify_parts(files):
    merged = video = audio = None
    for f in files:
        try: size = os.path.getsize(f)
        except: continue
        if size < MIN_VALID_SIZE: continue
        has_v, has_a = probe_streams(f)
        ext = os.path.splitext(f)[1].lower()
        if ext in (".m4a", ".aac", ".mp3", ".opus"): has_a, has_v = True, False
        elif ext == ".m4s":
            if "audio" in f.lower(): has_a = True
            elif "video" in f.lower(): has_v = True
        elif ext in (".ts", ".mp4", ".mkv"):
            has_v, has_a = probe_streams(f)
        if has_v and has_a:
            if not merged or size > os.path.getsize(merged): merged = f
        elif has_v:
            if not video or size > os.path.getsize(video): video = f
        elif has_a:
            if not audio or size > os.path.getsize(audio): audio = f
    print(f"[CLASSIFY] merged={os.path.basename(merged) if merged else None} video={os.path.basename(video) if video else None} audio={os.path.basename(audio) if audio else None}")
    return merged, video, audio

def process_and_upload(part_files, part_num, current_save_name):
    global gofile_folder_id, gofile_folder_code
    merged, video, audio = classify_parts(part_files)
    if not merged and video and not audio:
        print("[CLASSIFY OVERRIDE] Forcing remux on video-only file to preserve hidden audio")
        merged = video
    if not any((merged, video, audio)):
        print(f"[UPLOAD-SKIP] Part {part_num}: no valid media")
        return
    fhash = short_hash()
    if merged:
        src_ext = os.path.splitext(merged)[1].lower()
        inputs = ["-i", merged]
        maps = ["-map", "0:v:0", "-map", "0:a?"]
        out_ext = ".mp4" if src_ext in (".ts", ".mp4") else ".mkv"
    elif video and audio:
        inputs = ["-i", video, "-i", audio]
        maps = ["-map", "0:v:0", "-map", "1:a:0"]
        out_ext = ".mp4"
    else:
        print(f"[UPLOAD-SKIP] Part {part_num}: only one stream present")
        return
    final_path = os.path.join(WORK_DIR, f"{safe_title}_part{part_num}_{fhash}{out_ext}")
    tmp_path = final_path + ".tmp"
    update_ui("processing", f"🔄 Processing Part {part_num}...", speed="Remuxing...")
    codec_args = ["-c", "copy", "-avoid_negative_ts", "make_zero", "-muxdelay", "0", "-muxpreload", "0"]
    if video and audio:
        v_dur, a_dur = get_duration(video), get_duration(audio)
        if abs(v_dur - a_dur) > 3.0:
            print(f"[THREAD] A/V mismatch {abs(v_dur-a_dur):.1f}s — adding -shortest")
            codec_args += ["-shortest"]
    if out_ext == ".mp4":
        codec_args += ["-f", "mp4", "-movflags", "+faststart"]
        if merged and merged.lower().endswith(".ts"):
            codec_args += ["-bsf:a", "aac_adtstoasc"]
    cmd_ffmpeg = (["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-fflags", "+genpts+igndts"]
                  + inputs + maps + codec_args + [tmp_path])
    remux_ok = False
    try:
        r = subprocess.run(cmd_ffmpeg, capture_output=True, text=True)
        if r.returncode == 0 and os.path.exists(tmp_path) and os.path.getsize(tmp_path) > MIN_VALID_SIZE:
            os.replace(tmp_path, final_path); remux_ok = True
        else:
            print(f"[REMUX ERROR] Part {part_num} rc={r.returncode} | stderr={r.stderr.strip()[:300]}")
    except Exception as e:
        print(f"[REMUX EXCEPTION] Part {part_num}: {e}")
    if not remux_ok:
        if os.path.exists(tmp_path):
            try: os.remove(tmp_path)
            except: pass
        fallback = merged or video
        if fallback and os.path.exists(fallback) and os.path.getsize(fallback) > MIN_VALID_SIZE:
            print(f"[FINAL FALLBACK] using raw {os.path.basename(fallback)}")
            try: os.replace(fallback, final_path)
            except: return
        else:
            print(f"[FINAL FALLBACK] Part {part_num} salvage failed"); return
    for f in part_files:
        if f and os.path.exists(f) and f != final_path:
            try: os.remove(f)
            except: pass
    size_bytes = os.path.getsize(final_path)
    update_ui("uploading", f"☁️ Uploading Part {part_num} ({format_size(size_bytes)})...", speed="Uploading...")
    upload_ok = False
    for attempt in (1, 2, 3):
        try:
            server = get_gofile_server()
            headers = {"Authorization": f"Bearer {GOFILE_TOKEN}"} if GOFILE_TOKEN else {}
            with folder_lock: folder_to_use = gofile_folder_id
            data = {"folderId": folder_to_use} if folder_to_use else {}
            with open(final_path, "rb") as f:
                res = requests.post(f"https://{server}.gofile.io/contents/uploadfile",
                                    headers=headers, data=data, files={"file": f}, timeout=7200).json()
            if res.get("status") == "ok":
                fd = res["data"]
                with folder_lock:
                    if not gofile_folder_id and fd.get("parentFolder"):
                        gofile_folder_id = fd.get("parentFolder")
                        gofile_folder_code = fd.get("parentFolderCode") or gofile_folder_id
                with parts_lock:
                    uploaded_parts[part_num] = f"Part {part_num} | {format_size(size_bytes)} | <a href='{fd.get('downloadPage','')}'>Download</a>"
                upload_ok = True; break
        except Exception as e:
            print(f"[UPLOAD EXC] Part {part_num} attempt {attempt}: {e}")
        time.sleep(10)
    if not upload_ok:
        with parts_lock:
            uploaded_parts[part_num] = f"❌ Part {part_num} | {format_size(size_bytes)} | <b>Upload failed</b>"
    if os.path.exists(final_path):
        try: os.remove(final_path)
        except: pass

def build_cmd(current_save_name):
    cmd = [
        "./N_m3u8DL-RE", url,
        "--ui-language", "en-US", "--disable-update-check", "--use-system-proxy", "false",
        "--tmp-dir", TMP_DIR, "--save-dir", WORK_DIR, "--save-name", current_save_name,
        "--thread-count", "16", "--download-retry-count", "5", "--http-request-timeout", "100",
        "--auto-select", "-sv", "best", "-sa", "best",
        "-mt", "--live-real-time-merge",
        "--live-keep-segments", "false",
        "-M", "format=mkv:muxer=ffmpeg:keep=false",
    ]
    for k, v in EXTRA_HEADERS.items(): cmd.extend(["-H", f"{k}: {v}"])
    if drm_key and ":" in drm_key: cmd.extend(["--key", drm_key])
    return cmd

def smart_watchdog(proc, save_prefix, stall_timeout=300):
    last_size, last_check = 0, time.time()
    while proc.poll() is None:
        time.sleep(15)
        cur = current_total_size(save_prefix); now = time.time()
        if cur > last_size: last_size, last_check = cur, now
        elif now - last_check > stall_timeout:
            print(f"[WATCHDOG] No progress {stall_timeout}s, killing."); proc.kill(); break

def main():
    global stop_requested
    start_time = time.time(); part_num = 1; upload_threads = []
    try: redis.delete(f"cmd:{task_id}")
    except: pass
    update_ui("init", f"🚀 V2.1 HLS Engine Started (Safe Time: {SAFE_TIME_HOURS}h)")
    log_disk("INIT")
    while not stop_requested:
        if not wait_for_disk(required_gb=5): break
        current_save_name = f"{safe_title}_part{part_num}"
        for t in upload_threads: t.join(timeout=10)
        upload_threads.clear()
        if os.path.exists(TMP_DIR): shutil.rmtree(TMP_DIR, ignore_errors=True)
        os.makedirs(TMP_DIR, exist_ok=True)
        cmd = build_cmd(current_save_name)
        log_disk(f"DL-START-P{part_num}")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        threading.Thread(target=lambda p:[print(f"[N3U8] {l.rstrip()}") for l in p.stdout], args=(proc,), daemon=True).start()
        threading.Thread(target=smart_watchdog, args=(proc, current_save_name), daemon=True).start()
        size_limit_hit = False
        last_size, last_check_time = 0, time.time()
        while proc.poll() is None:
            time.sleep(2)
            if check_signal() == "stop":
                stop_requested = True; graceful_stop(proc); break
            if (time.time() - start_time) >= GITHUB_SAFE_TIME:
                print(f"[SAFE-TIME] {SAFE_TIME_HOURS}h reached. Stopping gracefully.")
                stop_requested = True; graceful_stop(proc); break
            cur_size = current_total_size(current_save_name); now = time.time()
            speed_str = "0 MB/s"
            if cur_size > last_size and (now - last_check_time) > 0:
                speed_str = f"{((cur_size - last_size) / (1024 ** 2)) / (now - last_check_time):.2f} MB/s"
            last_size, last_check_time = cur_size, now
            if cur_size >= SPLIT_LIMIT:
                size_limit_hit = True; graceful_stop(proc); break
            update_ui("downloading", f"⬇️ DOWNLOADING (Part {part_num})...", size_mb=cur_size/(1024**2), elapsed=int(now-start_time), speed=speed_str)
        part_files = wait_for_stable_output(current_save_name)
        print(f"[COLLECT] Part {part_num}: {len(part_files)} file(s) found")
        if part_files:
            t = threading.Thread(target=process_and_upload, args=(part_files, part_num, current_save_name))
            t.start(); upload_threads.append(t)
        else:
            print(f"[COLLECT] Part {part_num}: EMPTY")
        if stop_requested: break
        if size_limit_hit: part_num += 1; time.sleep(2); continue
        break
    update_ui("uploading", "☁️ Waiting for final uploads...", speed="Finalizing...")
    for t in upload_threads: t.join()
    if uploaded_parts:
        body = "\n".join(uploaded_parts[k] for k in sorted(uploaded_parts))
        final_msg = f"✅ <b>Task Completed!</b>\n\n{body}"
        if gofile_folder_code: final_msg += f"\n\n📁 <a href='https://gofile.io/d/{gofile_folder_code}'>Download all (one page)</a>"
    elif stop_requested:
        final_msg = "⏹ <b>Stopped manually</b> — no parts saved."
    else:
        final_msg = "❌ No valid parts."
    update_ui("done", final_msg, speed="Finished")
    shutil.rmtree(WORK_DIR, ignore_errors=True)

if __name__ == "__main__":
    main()
      
