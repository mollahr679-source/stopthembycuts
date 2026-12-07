# language: Python 3, file: mux.py
# target: Ubuntu-latest, Python 3.11 — Mux v+a, Fix Moov, Upload, Smart Cleanup
import sys, os, time, subprocess, requests, json, hashlib
from upstash_redis import Redis

task_id, part_num, safe_title = sys.argv[1], int(sys.argv[2]), sys.argv[3]
WORK_DIR = f"/tmp/{task_id}"
TMP_DIR = os.path.join(WORK_DIR, "tmp")
MIN_VALID_SIZE = 1024 * 1024
GOFILE_TOKEN = os.environ.get("GOFILE_TOKEN", "")
redis = Redis(url=os.environ["UPSTASH_REDIS_REST_URL"], token=os.environ["UPSTASH_REDIS_REST_TOKEN"])

def format_size(b): return f"{b/(1024**3):.2f} GB" if b >= 1024**3 else f"{b/(1024**2):.1f} MB"
def short_hash(): return hashlib.md5(str(time.time()).encode()).hexdigest()[:6]

# ⭐ FIX: Read-Modify-Write (uploaded_parts preserve karo)
def update_ui(status, msg):
    try:
        raw = redis.get(f"task:{task_id}")
        if raw:
            data = json.loads(raw)
            data["status"] = status
            data["message"] = msg
            data["updated"] = time.time()
            redis.set(f"task:{task_id}", json.dumps(data))
    except: pass

def get_gofile_server():
    try: return requests.get("https://api.gofile.io/servers", timeout=10).json()["data"]["servers"][0]["name"]
    except: return "store2"

def probe_streams(fp):
    try:
        r = subprocess.run(["ffprobe","-v","error","-show_entries","stream=codec_type","-of","json",fp], capture_output=True, text=True, timeout=30)
        t = [s.get("codec_type") for s in json.loads(r.stdout or "{}").get("streams",[])]
        return "video" in t, "audio" in t
    except: return False, False

def get_duration(fp):
    try:
        r = subprocess.run(["ffprobe","-v","error","-show_entries","format=duration","-of","default=noprint_wrappers=1:nokey=1",fp], capture_output=True, text=True, timeout=30)
        return float((r.stdout or "0").strip())
    except: return 0.0

# ⭐ FIX: Exact filename match (N3U8 "Title_part1.mkv" banata hai, "Title_part1_" nahi)
def collect_part_files():
    files = []
    for d in (WORK_DIR, TMP_DIR):
        if not os.path.isdir(d): continue
        for f in os.listdir(d):
            if ".tmp" in f.lower(): continue
            # Fix: f"_part{part_num}" (no trailing underscore)
            if f.startswith(safe_title) and f"_part{part_num}" in f and f.endswith((".mkv",".mp4",".ts",".m4a",".aac")):
                files.append(os.path.join(d,f))
    return files

# ⭐ FIX: DASH Audio/Video Sync Logic
def classify_parts(files):
    merged = video = audio = None
    for f in files:
        try: size = os.path.getsize(f)
        except: continue
        if size < MIN_VALID_SIZE: continue
        base = os.path.basename(f).lower(); ext = os.path.splitext(f)[1].lower()
        
        if ext in (".m4a",".aac",".mp3",".opus"): 
            has_v, has_a = False, True
        elif ext in (".ts",".mp4",".mkv"):
            has_v, has_a = probe_streams(f)
            if not has_v and not has_a: has_v, has_a = True, True # Assume both if probe fails
        else: 
            has_v, has_a = probe_streams(f)
            
        if has_v and has_a:
            if not merged or size > os.path.getsize(merged): merged = f
        elif has_v:
            if not video or size > os.path.getsize(video): video = f
        elif has_a:
            if not audio or size > os.path.getsize(audio): audio = f
            
    print(f"[MUX CLASSIFY] merged={os.path.basename(merged) if merged else None} video={os.path.basename(video) if video else None} audio={os.path.basename(audio) if audio else None}", flush=True)
    return merged, video, audio

def main():
    print(f"[MUX] Starting for Part {part_num}...", flush=True)
    update_ui("processing", f"🔄 Muxing Part {part_num}...")
    
    files = collect_part_files()
    print(f"[MUX] Found files: {[os.path.basename(f) for f in files]}", flush=True)
    
    if not files:
        print(f"[MUX] ERROR: No source files in {WORK_DIR}", flush=True)
        update_ui("error", f"❌ Part {part_num}: No source file found.")
        return

    merged, video, audio = classify_parts(files)
    final_path = None

    # ⭐ CASE 1: Separate Audio & Video (DASH common case) -> Merge them
    if audio and (merged or video):
        v_src = merged if merged else video
        print(f"[MUX] Muxing {os.path.basename(v_src)} + {os.path.basename(audio)} → MP4", flush=True)
        final_path = os.path.join(WORK_DIR, f"{safe_title}_part{part_num}_{short_hash()}.mp4")
        tmp_path = final_path + ".tmp"
        v_dur, a_dur = get_duration(v_src), get_duration(audio)
        extra = ["-shortest"] if (v_dur and a_dur and abs(v_dur-a_dur) > 2.0) else []
        
        cmd = ["ffmpeg","-y","-hide_banner","-loglevel","error","-fflags","+genpts+igndts",
               "-i",v_src,"-i",audio,"-map","0:v:0","-map","1:a:0"] + extra + [
               "-c","copy","-avoid_negative_ts","make_zero",
               "-f","mp4","-movflags","+faststart", tmp_path]
               
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0 and os.path.exists(tmp_path) and os.path.getsize(tmp_path) > MIN_VALID_SIZE:
            os.replace(tmp_path, final_path)
        else:
            print(f"[MUX] Mux failed rc={r.returncode} | {r.stderr.strip()[:300]}", flush=True)
            if os.path.exists(tmp_path): os.remove(tmp_path)
            final_path = v_src # Fallback to video only

    # ⭐ CASE 2: Already Merged (HLS or N3U8 did it) -> Just fix Moov Atom (Faststart)
    elif merged:
        print(f"[MUX] Remuxing merged {os.path.basename(merged)} → MP4 faststart", flush=True)
        final_path = os.path.join(WORK_DIR, f"{safe_title}_part{part_num}_{short_hash()}.mp4")
        tmp_path = final_path + ".tmp"
        cmd = ["ffmpeg","-y","-hide_banner","-loglevel","error","-fflags","+genpts+igndts",
               "-i",merged,"-c","copy","-movflags","+faststart", tmp_path]
               
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0 and os.path.exists(tmp_path) and os.path.getsize(tmp_path) > MIN_VALID_SIZE:
            os.replace(tmp_path, final_path)
            try: os.remove(merged) # Delete original to save space
            except: pass
        else:
            print(f"[MUX] Remux failed, using original", flush=True)
            if os.path.exists(tmp_path): os.remove(tmp_path)
            final_path = merged
    else:
        print(f"[MUX] No valid media", flush=True)
        update_ui("error", f"❌ Part {part_num}: No valid media")
        return

    if not os.path.exists(final_path) or os.path.getsize(final_path) < MIN_VALID_SIZE:
        update_ui("error", f"❌ Part {part_num}: Final file invalid")
        return

    # Cleanup raw segments before upload
    for f in files:
        if f and os.path.exists(f) and f != final_path:
            try: os.remove(f)
            except: pass

    size_bytes = os.path.getsize(final_path)
    update_ui("uploading", f"☁️ Uploading Part {part_num} ({format_size(size_bytes)})...")
    print(f"[MUX] Uploading {format_size(size_bytes)} to GoFile...", flush=True)
    
    upload_ok = False
    for attempt in (1,2,3):
        try:
            server = get_gofile_server()
            headers = {"Authorization": f"Bearer {GOFILE_TOKEN}"} if GOFILE_TOKEN else {}
            with open(final_path,"rb") as f:
                res = requests.post(f"https://{server}.gofile.io/contents/uploadfile", headers=headers, data={}, files={"file": f}, timeout=7200).json()
            if res.get("status") == "ok":
                link = res["data"].get("downloadPage", "")
                
                # ⭐ FIX: Read-Modify-Write for Redis (Don't lose previous parts!)
                raw = redis.get(f"task:{task_id}")
                if raw:
                    data = json.loads(raw)
                    parts = data.get("uploaded_parts", {})
                    parts[str(part_num)] = f"Part {part_num} | {format_size(size_bytes)} | <a href='{link}'>Download</a>"
                    data["uploaded_parts"] = parts
                    data["message"] = f"✅ Part {part_num} Uploaded!"
                    redis.set(f"task:{task_id}", json.dumps(data))
                    
                upload_ok = True
                print(f"[MUX] Upload OK! Link: {link}", flush=True)
                break
            print(f"[MUX] Upload attempt {attempt} bad status: {res.get('message',res)}", flush=True)
        except Exception as e:
            print(f"[MUX] Upload attempt {attempt} exc: {e}", flush=True)
        time.sleep(10)

    if upload_ok:
        try: os.remove(final_path)
        except: pass
        print(f"[MUX] Part {part_num} done & cleaned.", flush=True)
    else:
        update_ui("error", f"❌ Part {part_num} Upload Failed. File retained for retry.")
        print(f"[MUX] Upload FAILED. File kept at {final_path}", flush=True)

if __name__ == "__main__":
    main()
      
