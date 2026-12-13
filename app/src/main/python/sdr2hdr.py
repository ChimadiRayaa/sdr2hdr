#!/usr/bin/env python3
"""SDR ke HDR10 - GUI di browser, jalan di Termux (hanya butuh python + ffmpeg).

Pakai:
    pkg install -y python ffmpeg
    termux-setup-storage
    python sdr2hdr.py            # lalu buka http://127.0.0.1:8080
    python sdr2hdr.py 9000       # port lain
"""
import json, os, platform, re, shutil, subprocess, sys, tarfile, threading, time, urllib.request, uuid, webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote

HOME = os.path.expanduser("~")
ANDROID = bool(os.environ.get("SDR2HDR_NATIVE"))  # diisi oleh app APK
SHARED = os.path.join(HOME, "storage", "shared")
OUT_DIR = os.environ.get("SDR2HDR_OUT") or (
    os.path.join(SHARED, "Movies", "SDR2HDR") if os.path.isdir(SHARED) else os.path.join(os.getcwd(), "hasil_hdr"))
TMP_DIR = os.environ.get("SDR2HDR_TMP") or os.path.join(HOME, ".cache", "sdr2hdr")
os.makedirs(OUT_DIR, exist_ok=True)
os.makedirs(TMP_DIR, exist_ok=True)
BIN_DIR = os.environ.get("SDR2HDR_BIN") or os.path.join(HOME, ".local", "bin")
os.makedirs(BIN_DIR, exist_ok=True)
os.environ["PATH"] = BIN_DIR + os.pathsep + os.environ.get("PATH", "")


def link_native_tools():
    """Android hanya mengizinkan eksekusi dari folder native library (lib*.so), jadi buat symlink bernama asli."""
    nd = os.environ.get("SDR2HDR_NATIVE")
    if not nd:
        return
    for name in ("ffmpeg", "ffprobe", "dovi_tool", "MP4Box"):
        s = os.path.join(nd, "lib%s.so" % name)
        d = os.path.join(BIN_DIR, name)
        if os.path.exists(s):
            try:
                if os.path.lexists(d):
                    os.remove(d)
                os.symlink(s, d)
            except OSError:
                pass


link_native_tools()

LOCK = threading.Lock()
UPLOADS = {}
JOB = {"state": "idle", "pct": 0.0, "speed": "", "eta": 0, "log": [], "out": None, "name": None, "proc": None, "cancel": False, "stage": "", "note": ""}


def check_tools():
    info = {"ffmpeg": False, "zscale": False, "x265": False, "outdir": OUT_DIR}
    ff = shutil.which("ffmpeg")
    if not ff:
        return info
    info["ffmpeg"] = True
    try:
        f = subprocess.run([ff, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=30).stdout
        e = subprocess.run([ff, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=30).stdout
        info["zscale"] = " zscale " in f
        info["x265"] = "libx265" in e
    except Exception:
        pass
    return info


TOOLS = check_tools()


def find_bin(*names):
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return None


def refresh_tools():
    TOOLS["dovi"] = bool(find_bin("dovi_tool"))
    TOOLS["mp4box"] = bool(find_bin("MP4Box", "mp4box"))
    return TOOLS


refresh_tools()


def duration(path):
    p = shutil.which("ffprobe")
    try:
        r = subprocess.run([p, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                           capture_output=True, text=True, timeout=60)
        return float(r.stdout.strip())
    except Exception:
        return 0.0


def pq(nits):
    y = max(nits, 0.0) / 10000.0
    m1, m2 = 2610 / 16384, 2523 / 4096 * 128
    c1, c2, c3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
    return ((c1 + c2 * y ** m1) / (1 + c3 * y ** m1)) ** m2


def num(v, lo, hi, d):
    try:
        return min(hi, max(lo, float(v)))
    except Exception:
        return d


def clean_params(d):
    return {
        "peak": num(d.get("peak"), 100, 4000, 600),
        "white": num(d.get("white"), 100, 600, 203),
        "boost": num(d.get("boost"), 0, 1, 0.6),
        "thr": num(d.get("thr"), 0.3, 0.95, 0.6),
        "contrast": num(d.get("contrast"), 0.8, 1.4, 1.05),
        "gam": num(d.get("gam"), 0.7, 1.4, 1.0),
        "lift": num(d.get("lift"), 0, 1, 0.2),
        "sat": num(d.get("sat"), 0, 2, 1.1),
        "gamut": num(d.get("gamut"), 0, 1, 0.4),
        "crf": int(num(d.get("crf"), 10, 35, 20)),
        "preset": d.get("preset") if d.get("preset") in ("ultrafast", "superfast", "veryfast", "faster", "medium") else "veryfast",
        "scale": int(num(d.get("scale"), 0, 2160, 0)),
        "dv": bool(d.get("dv")),
    }


# Anggap input SDR BT.709 (tag eksplisit, supaya video tanpa tag warna juga jalan)
IN = "zscale=tin=bt709:min=bt709:pin=bt709:rin=tv:t=linear:p=bt709:npl=100"


def build_vf(p, advanced):
    f = []
    if p["scale"]:
        f.append("scale=-2:'min(%d,ih)'" % p["scale"])
    sat = p["sat"] * (1 + p["gamut"] * 0.3)
    f.append("eq=contrast=%.3f:gamma=%.3f:saturation=%.3f" % (p["contrast"], p["gam"], sat))
    if advanced:
        wn = p["white"]
        w = pq(wn) * 65535
        t = pq(wn + max(p["peak"] - wn, 0) * p["boost"]) * 65535
        pv = pq(wn * p["thr"] ** 2.4) * 65535
        q = pq(5) * 65535
        d = max(t - w, 0)
        lf = p["lift"] * 0.012 * 65535
        e = "val+if(gte(val,%.0f),%.0f*pow((val-%.0f)/(%.0f-%.0f),2),0)+if(lt(val,%.0f),%.0f*pow(1-val/%.0f,2),0)" % (pv, d, pv, w, pv, q, lf, q)
        f.append(IN + ",format=gbrpf32le,zscale=p=bt2020,zscale=t=smpte2084:npl=%d,format=gbrp16le" % p["white"])
        f.append("lutrgb=r='%s':g='%s':b='%s'" % (e, e, e))
        f.append("zscale=t=smpte2084:p=bt2020:m=bt2020nc:r=tv,format=yuv420p10le")
    else:
        f.append(IN + ",format=gbrpf32le,zscale=p=bt2020,zscale=t=smpte2084:m=bt2020nc:r=tv:npl=%d,format=yuv420p10le" % p["white"])
    return ",".join(f)


def log(line):
    with LOCK:
        JOB["log"].append(line)
        JOB["log"] = JOB["log"][-25:]


def attempt(src, out, p, advanced, dur, pbase=0.0, pspan=100.0):
    peak = int(max(p["peak"], p["white"]))
    x265 = ("log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:hdr10=1:repeat-headers=1:"
            "max-cll=%d,400:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(%d0000,1)" % (peak, peak))
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning", "-nostats", "-progress", "pipe:1",
           "-i", src, "-map", "0:v:0", "-map", "0:a?", "-vf", build_vf(p, advanced),
           "-c:v", "libx265", "-crf", str(p["crf"]), "-preset", p["preset"], "-tag:v", "hvc1", "-x265-params", x265,
           "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    with LOCK:
        JOB["proc"] = proc
    for line in proc.stdout:
        line = line.strip()
        if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
            try:
                t = int(line.split("=")[1]) / 1e6
                with LOCK:
                    if dur:
                        JOB["pct"] = min(pbase + pspan - 1, pbase + t / dur * pspan)
                    sp = JOB["speed"].rstrip("x")
                    try:
                        s = float(sp)
                        JOB["eta"] = max(0, (dur - t) / s) if s > 0 and dur else 0
                    except Exception:
                        pass
            except Exception:
                pass
        elif line.startswith("speed="):
            with LOCK:
                JOB["speed"] = line.split("=")[1].strip()
        elif "=" not in line.split(" ")[0] and line:
            log(line)
    proc.wait()
    return proc.returncode == 0


def pq_inv(e):
    m1, m2 = 2610 / 16384, 2523 / 4096 * 128
    c1, c2, c3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
    e = min(max(e, 0.0), 0.9999)
    ep = e ** (1 / m2)
    return 10000.0 * (max(ep - c1, 0.0) / (c2 - c3 * ep)) ** (1 / m1)


def stage(text, pct=None):
    with LOCK:
        JOB["stage"] = text
        if pct is not None:
            JOB["pct"] = pct


def run_cmd(cmd):
    """Jalankan perintah, kembalikan (kode, output). Bisa dibatalkan lewat JOB['cancel']."""
    if JOB["cancel"]:
        return -1, ""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    with LOCK:
        JOB["proc"] = proc
    out = proc.communicate()[0] or ""
    return proc.returncode, out


def probe_fps(path):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=r_frame_rate", "-of", "csv=p=0", path], capture_output=True, text=True, timeout=60)
        txt = r.stdout.strip().split("\n")[0]
        a, _, b = txt.partition("/")
        fps = float(a) / float(b or 1)
        return txt, fps
    except Exception:
        return "24", 24.0


def analyze(path, dur, pbase, pspan):
    """Ukur kecerahan (min/maks/rata-rata luma) tiap frame dari file HDR10 hasil encode."""
    cmd = ["ffmpeg", "-v", "error", "-nostats", "-i", path, "-map", "0:v:0", "-vf",
           "scale=480:-2:flags=fast_bilinear,signalstats,metadata=print:file=-", "-an", "-f", "null", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
    with LOCK:
        JOB["proc"] = proc
    frames, cur = [], None
    for line in proc.stdout:
        if line.startswith("frame:"):
            cur = [64.0, 64.0, 64.0]
            frames.append(cur)
            m = re.search(r"pts_time:([\d.]+)", line)
            if m and dur and len(frames) % 20 == 0:
                with LOCK:
                    JOB["pct"] = min(pbase + pspan - 1, pbase + float(m.group(1)) / dur * pspan)
        elif cur is not None and line.startswith("lavfi.signalstats."):
            k, _, v = line.strip().partition("=")
            idx = {"YMIN": 0, "YMAX": 1, "YAVG": 2}.get(k[18:])
            if idx is not None:
                try:
                    cur[idx] = float(v)
                except ValueError:
                    pass
    proc.wait()
    return frames


def y2pq(y):
    return int(round(min(max((y - 64.0) / 876.0, 0.0), 1.0) * 4095))


def build_dv_config(frames, shot_len):
    shots = []
    for st in range(0, len(frames), shot_len):
        ch = frames[st:st + shot_len]
        mn, mx = min(f[0] for f in ch), max(f[1] for f in ch)
        av = sum(f[2] for f in ch) / len(ch)
        mn_q, mx_q, av_q = y2pq(mn), y2pq(mx), y2pq(av)
        mx_q = max(mx_q, mn_q + 2)
        av_q = min(max(av_q, mn_q + 1), mx_q - 1)
        if shots and len(ch) < max(1, shot_len // 2):
            prev = shots[-1]
            blk = prev["metadata_blocks"][0]["Level1"]
            blk["max_pq"] = max(blk["max_pq"], mx_q)
            prev["duration"] += len(ch)
            continue
        shots.append({"start": st, "duration": len(ch),
                      "metadata_blocks": [{"Level1": {"min_pq": mn_q, "max_pq": mx_q, "avg_pq": av_q}}]})
    top = max(s_["metadata_blocks"][0]["Level1"]["max_pq"] for s_ in shots)
    avg_top = max(s_["metadata_blocks"][0]["Level1"]["avg_pq"] for s_ in shots)
    mcll = int(min(max(pq_inv(top / 4095.0), 100), 4000))
    mfall = int(min(max(pq_inv(avg_top / 4095.0), 10), mcll))
    return {
        "cm_version": "V29", "profile": "8.1", "length": len(frames),
        "level5": {"active_area_left_offset": 0, "active_area_right_offset": 0,
                   "active_area_top_offset": 0, "active_area_bottom_offset": 0},
        "level6": {"max_display_mastering_luminance": 4000 if mcll > 1000 else 1000, "min_display_mastering_luminance": 1,
                   "max_content_light_level": mcll, "max_frame_average_light_level": mfall},
        "shots": shots,
    }


def make_dv(hdr, out, dur):
    """HDR10 -> Dolby Vision profil 8.1 (dasar HDR10) dengan dovi_tool + MP4Box."""
    dovi, mp4 = find_bin("dovi_tool"), find_bin("MP4Box", "mp4box")
    if not dovi or not mp4:
        log("Alat Dolby Vision (dovi_tool / MP4Box) belum terpasang.")
        return False
    w = os.path.join(TMP_DIR, "dv_" + uuid.uuid4().hex[:8])
    os.makedirs(w)
    try:
        fps_txt, fps = probe_fps(hdr)
        stage("Mengukur kecerahan tiap frame", 80)
        frames = analyze(hdr, dur, 80, 10)
        if JOB["cancel"]:
            return False
        if not frames:
            log("Analisis kecerahan tidak menghasilkan data.")
            return False
        cfg = build_dv_config(frames, max(1, int(round(fps * 2))))
        cfgp, hevc, rpu = os.path.join(w, "cfg.json"), os.path.join(w, "v.hevc"), os.path.join(w, "rpu.bin")
        hevc_dv, audio = os.path.join(w, "v_dv.hevc"), os.path.join(w, "a.m4a")
        with open(cfgp, "w") as f:
            json.dump(cfg, f)
        steps = [
            ("Menyiapkan stream video", 91, ["ffmpeg", "-y", "-v", "error", "-i", hdr, "-map", "0:v:0", "-c:v", "copy",
                                              "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", hevc]),
            ("Membuat metadata Dolby Vision", 94, [dovi, "generate", "-j", cfgp, "-o", rpu]),
            ("Menyisipkan metadata ke video", 96, [dovi, "inject-rpu", "-i", hevc, "--rpu-in", rpu, "-o", hevc_dv]),
        ]
        for label, pct, cmd in steps:
            stage(label, pct)
            rc, txt = run_cmd(cmd)
            if JOB["cancel"]:
                return False
            if rc != 0:
                log("%s gagal: %s" % (label, " | ".join(txt.strip().split("\n")[-2:])))
                return False
        rc, _ = run_cmd(["ffmpeg", "-y", "-v", "error", "-i", hdr, "-map", "0:a:0", "-vn", "-c", "copy", audio])
        has_audio = rc == 0 and os.path.exists(audio)
        stage("Menggabungkan jadi MP4 Dolby Vision", 98)
        cmd = [mp4, "-add", "%s:dvp=8.1:xps_inband:hdr=none:fps=%s" % (hevc_dv, fps_txt)]
        if has_audio:
            cmd += ["-add", audio]
        cmd += ["-brand", "mp42isom", "-ab", "dby1", "-new", out]
        rc, txt = run_cmd(cmd)
        if JOB["cancel"]:
            return False
        if rc != 0 or not os.path.exists(out) or os.path.getsize(out) == 0:
            log("MP4Box gagal: %s" % " | ".join(txt.strip().split("\n")[-2:]))
            return False
        return True
    finally:
        shutil.rmtree(w, ignore_errors=True)


def unique_out(stem, tag):
    out, i = os.path.join(OUT_DIR, "%s_%s.mp4" % (stem, tag)), 1
    while os.path.exists(out):
        i += 1
        out = os.path.join(OUT_DIR, "%s_%s_%d.mp4" % (stem, tag, i))
    return out


def run_job(src, p, base):
    dur = duration(src)
    stem = re.sub(r"[^\w.\-]+", "_", os.path.splitext(base)[0]) or "video"
    out_hdr = unique_out(stem, "HDR")
    hdr_file = os.path.join(TMP_DIR, uuid.uuid4().hex[:8] + "_hdr10.mp4") if p["dv"] else out_hdr
    span = 80.0 if p["dv"] else 100.0
    try:
        stage("Mengonversi ke HDR10", 0)
        adv = p["boost"] > 0 or p["lift"] > 0
        ok = attempt(src, hdr_file, p, adv, dur, 0.0, span)
        if not ok and adv and not JOB["cancel"]:
            log("Mode lanjutan gagal, mengulang dengan mode dasar (tanpa dorongan highlight).")
            with LOCK:
                JOB["pct"] = 0
            ok = attempt(src, hdr_file, p, False, dur, 0.0, span)
        final, note = None, ""
        if ok and not JOB["cancel"]:
            final = out_hdr
            if p["dv"]:
                out_dv = unique_out(stem, "DV")
                try:
                    dv_ok = make_dv(hdr_file, out_dv, dur)
                except Exception as ex:
                    log("Error Dolby Vision: %s" % ex)
                    dv_ok = False
                if JOB["cancel"]:
                    final = None
                elif dv_ok:
                    final, note = out_dv, "Dolby Vision profil 8.1 aktif (dasar HDR10, tetap bisa diputar sebagai HDR10)."
                    os.remove(hdr_file)
                else:
                    shutil.move(hdr_file, out_hdr)
                    note = "Dolby Vision gagal dibuat, jadi hasil disimpan sebagai HDR10 biasa."
                    if os.path.exists(out_dv):
                        os.remove(out_dv)
        with LOCK:
            if JOB["cancel"]:
                JOB["state"] = "cancelled"
            elif final:
                JOB.update(state="done", pct=100.0, out=os.path.basename(final), note=note, stage="Selesai")
            else:
                JOB["state"] = "error"
        if not final:
            for f in (hdr_file, out_hdr):
                if os.path.exists(f):
                    os.remove(f)
    except Exception as ex:
        log("Error: %s" % ex)
        with LOCK:
            JOB["state"] = "error"
    finally:
        try:
            os.remove(src)
        except OSError:
            pass


INSTALL = {"state": "idle", "log": []}


def ilog(t):
    INSTALL["log"].append(t)
    INSTALL["log"] = INSTALL["log"][-30:]


def install_dv():
    INSTALL.update(state="running", log=[])
    if ANDROID:
        ilog("Dolby Vision belum tersedia di versi APK ini.")
        INSTALL["state"] = "error"
        return
    try:
        if not find_bin("MP4Box", "mp4box"):
            if shutil.which("pkg"):
                ilog("Memasang gpac (MP4Box)... ini bisa beberapa menit.")
                r = subprocess.run(["pkg", "install", "-y", "gpac"], capture_output=True, text=True)
                ilog("gpac selesai" if r.returncode == 0 else "gpac gagal: " + (r.stdout + r.stderr).strip()[-200:])
            else:
                ilog("Pasang MP4Box (paket gpac) secara manual.")
        if not find_bin("dovi_tool"):
            mach = platform.machine().lower()
            key = "aarch64" if mach in ("aarch64", "arm64") else "x86_64" if mach in ("x86_64", "amd64") else None
            if not key:
                raise RuntimeError("arsitektur %s tidak didukung" % mach)
            ilog("Mengunduh dovi_tool...")
            req = urllib.request.Request("https://api.github.com/repos/quietvoid/dovi_tool/releases/latest",
                                         headers={"User-Agent": "sdr2hdr"})
            rel = json.load(urllib.request.urlopen(req, timeout=30))
            asset = next(a for a in rel["assets"] if key + "-unknown-linux-musl" in a["name"] and a["name"].endswith(".tar.gz"))
            tgz = os.path.join(TMP_DIR, "dovi_tool.tar.gz")
            urllib.request.urlretrieve(asset["browser_download_url"], tgz)
            with tarfile.open(tgz) as t:
                m = next(m for m in t.getmembers() if os.path.basename(m.name) == "dovi_tool" and m.isfile())
                dest = os.path.join(BIN_DIR, "dovi_tool")
                with open(dest, "wb") as f:
                    shutil.copyfileobj(t.extractfile(m), f)
            os.chmod(dest, 0o755)
            os.remove(tgz)
            r = subprocess.run([dest, "--version"], capture_output=True, text=True, timeout=20)
            if r.returncode != 0:
                raise RuntimeError("dovi_tool tidak bisa dijalankan: " + (r.stderr or r.stdout).strip()[-150:])
            ilog("dovi_tool terpasang: " + r.stdout.strip())
        refresh_tools()
        ok = TOOLS["dovi"] and TOOLS["mp4box"]
        INSTALL["state"] = "done" if ok else "error"
        if not ok:
            ilog("Masih ada alat yang belum terpasang.")
    except Exception as ex:
        ilog("Gagal: %s" % ex)
        INSTALL["state"] = "error"


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            b = HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == "/info":
            self.send_json(refresh_tools())
        elif u.path == "/install-status":
            self.send_json(INSTALL)
        elif u.path == "/status":
            with LOCK:
                self.send_json({k: v for k, v in JOB.items() if k not in ("proc", "cancel")})
        elif u.path.startswith("/download/"):
            name = os.path.basename(unquote(u.path[10:]))
            path = os.path.join(OUT_DIR, name)
            if not os.path.isfile(path):
                return self.send_json({"error": "tidak ada"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(os.path.getsize(path)))
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
            self.end_headers()
            with open(path, "rb") as f:
                shutil.copyfileobj(f, self.wfile, 1 << 20)
        else:
            self.send_json({"error": "tidak ada"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/upload":
            name = parse_qs(u.query).get("name", ["video.mp4"])[0]
            safe = re.sub(r"[^\w.\-]+", "_", os.path.basename(name)) or "video.mp4"
            uid = uuid.uuid4().hex[:10]
            path = os.path.join(TMP_DIR, uid + "_" + safe)
            left = int(self.headers.get("Content-Length") or 0)
            with open(path, "wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            UPLOADS[uid] = (path, safe)
            self.send_json({"id": uid})
        elif u.path == "/convert":
            d = self.body_json()
            item = UPLOADS.pop(d.get("id"), None)
            if not item:
                return self.send_json({"error": "file tidak ditemukan"}, 400)
            if not (TOOLS["ffmpeg"] and TOOLS["zscale"] and TOOLS["x265"]):
                return self.send_json({"error": "ffmpeg belum lengkap (butuh zscale dan libx265)"}, 400)
            params = clean_params(d)
            if params["dv"] and not (find_bin("dovi_tool") and find_bin("MP4Box", "mp4box")):
                return self.send_json({"error": "alat Dolby Vision belum terpasang"}, 400)
            with LOCK:
                if JOB["state"] == "running":
                    return self.send_json({"error": "masih ada proses berjalan"}, 409)
                JOB.update(state="running", pct=0.0, speed="", eta=0, log=[], out=None, name=item[1], proc=None,
                           cancel=False, stage="", note="")
            threading.Thread(target=run_job, args=(item[0], params, item[1]), daemon=True).start()
            self.send_json({"ok": True})
        elif u.path == "/install-dv":
            if INSTALL["state"] != "running":
                threading.Thread(target=install_dv, daemon=True).start()
            self.send_json({"ok": True})
        elif u.path == "/cancel":
            with LOCK:
                JOB["cancel"] = True
                pr = JOB["proc"]
            if pr and pr.poll() is None:
                pr.terminate()
            self.send_json({"ok": True})
        else:
            self.send_json({"error": "tidak ada"}, 404)


HTML = r'''<!DOCTYPE html>
<html lang="id"><head><meta charset="utf-8"><title>SDR ke HDR</title>
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<style>
:root{--bg:#12151c;--sf:#1a1f2a;--sf2:#232937;--line:#2d3445;--text:#eef1f6;--mute:#8f9ab0;--acc:#ffb84d;--ink:#241700;--ok:#6fd08c;--bad:#ff8a7a;color-scheme:dark}
@media (prefers-color-scheme:light){:root{--bg:#f3f4f8;--sf:#fff;--sf2:#eef0f5;--line:#dfe3ec;--text:#171b26;--mute:#667089;--acc:#c97800;--ink:#fff;--ok:#1e8a46;--bad:#c4402f;color-scheme:light}}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
.app{max-width:1120px;margin:0 auto;padding:14px 16px 120px}
.top{display:flex;align-items:center;justify-content:space-between;margin-bottom:14px}
.brand{font-size:19px;font-weight:700;letter-spacing:-.01em}.brand i{font-style:normal;color:var(--acc);margin:0 4px}
button,.btn{font:inherit;color:var(--text);background:var(--sf);border:1px solid var(--line);border-radius:12px;padding:9px 16px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:8px;text-decoration:none}
button:hover,.btn:hover{border-color:var(--acc)}button:disabled{opacity:.45;cursor:not-allowed}button:disabled:hover{border-color:var(--line)}
button:focus-visible,input:focus-visible,summary:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
.primary{background:var(--acc);border-color:var(--acc);color:var(--ink);font-weight:600}.primary:hover{filter:brightness(1.06)}
.ghost{background:transparent}
[hidden]{display:none!important}
.warn{background:var(--sf);border:1px solid var(--bad);color:var(--text);border-radius:12px;padding:10px 14px;margin-bottom:14px;font-size:13px}
.layout{display:grid;grid-template-columns:minmax(0,1fr);gap:16px;align-items:start}
@media(min-width:960px){.layout{grid-template-columns:minmax(0,1fr) 360px}.left{position:sticky;top:14px}}
.stage{background:#000;border-radius:16px;overflow:hidden;display:grid;place-items:center;position:relative}
.frame{position:relative;width:100%;aspect-ratio:var(--ar,1.7778);touch-action:none}
.stage:fullscreen{width:100vw;height:100vh;border-radius:0}
.stage:fullscreen .frame{width:min(100vw,calc(100vh * var(--ar,1.7778)))}
canvas{position:absolute;inset:0;width:100%;height:100%;display:block}
.empty{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;background:var(--sf);color:var(--text);text-align:center;padding:20px;border:1.5px dashed var(--line);border-radius:16px}
.empty h2{margin:0;font-size:18px}.empty p{margin:0;color:var(--mute);font-size:14px}
.stage.over .empty{border-color:var(--acc)}
.div{position:absolute;top:0;bottom:0;width:2px;background:#fff;box-shadow:0 0 0 1px rgba(0,0,0,.3);pointer-events:none}
.div::after{content:"";position:absolute;top:50%;left:50%;width:28px;height:28px;margin:-14px;border-radius:50%;background:#fff;box-shadow:0 1px 6px rgba(0,0,0,.5)}
.tag{position:absolute;top:10px;padding:2px 9px;border-radius:99px;background:rgba(0,0,0,.55);color:#fff;font-size:12px;pointer-events:none}
.bar{position:absolute;left:0;right:0;bottom:0;display:flex;align-items:center;gap:8px;padding:22px 10px 8px;background:linear-gradient(transparent,rgba(0,0,0,.65));color:#fff}
.bar button{background:transparent;border:0;color:#fff;padding:6px;border-radius:8px;min-width:36px}
.bar svg{width:20px;height:20px;fill:currentColor;stroke:currentColor}
.bar .t{font-size:12px;font-variant-numeric:tabular-nums;min-width:78px;text-align:center;opacity:.9}
.modes{display:flex;gap:2px;margin-top:12px;background:var(--sf);border:1px solid var(--line);padding:3px;border-radius:12px}
.modes button{flex:1;border:0;background:transparent;padding:7px 4px;font-size:14px;border-radius:9px}
.modes button[aria-pressed=true]{background:var(--sf2);color:var(--acc);font-weight:600}
.fine{color:var(--mute);font-size:12px;margin:8px 4px 0}
.tabs{display:flex;gap:4px;border-bottom:1px solid var(--line);margin-bottom:14px}
.tabs button{background:transparent;border:0;border-bottom:2px solid transparent;border-radius:0;padding:10px 14px;color:var(--mute);margin-bottom:-1px}
.tabs button[aria-selected=true]{color:var(--text);border-bottom-color:var(--acc);font-weight:600}
.chips{display:flex;gap:6px;flex-wrap:wrap}
.chips button{padding:6px 13px;font-size:14px;border-radius:99px}
.chips button[aria-pressed=true]{background:var(--acc);border-color:var(--acc);color:var(--ink);font-weight:600}
.sl{margin-top:16px}
.sl-top{display:flex;justify-content:space-between;align-items:baseline;font-size:14px}
.sl-top output{color:var(--acc);font-weight:600;font-variant-numeric:tabular-nums}
.sl small{display:block;color:var(--mute);font-size:12px;margin-top:-2px}
input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:30px;background:transparent;margin:0}
input[type=range]::-webkit-slider-runnable-track{height:4px;border-radius:4px;background:linear-gradient(to right,var(--acc) var(--p,50%),var(--line) var(--p,50%))}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:22px;height:22px;border-radius:50%;background:var(--acc);margin-top:-9px;border:3px solid var(--bg)}
input[type=range]::-moz-range-track{height:4px;border-radius:4px;background:linear-gradient(to right,var(--acc) var(--p,50%),var(--line) var(--p,50%))}
input[type=range]::-moz-range-thumb{width:18px;height:18px;border-radius:50%;background:var(--acc);border:3px solid var(--bg)}
.bar input[type=range]{flex:1}
details.adv{margin-top:18px;border-top:1px solid var(--line);padding-top:4px}
details.adv summary{cursor:pointer;color:var(--mute);padding:10px 0;font-size:14px;list-style:none}
details.adv summary::before{content:"+ ";color:var(--acc)}details.adv[open] summary::before{content:"− "}
.row{display:flex;align-items:center;justify-content:space-between;gap:14px;padding:4px 0}
.row b{font-weight:600}.row small{display:block;color:var(--mute);font-size:12px;line-height:1.35}
.switch{-webkit-appearance:none;appearance:none;width:48px;height:28px;border-radius:99px;background:var(--sf2);border:1px solid var(--line);position:relative;cursor:pointer;flex:none;margin:0}
.switch::after{content:"";position:absolute;top:3px;left:3px;width:20px;height:20px;border-radius:50%;background:var(--mute);transition:left .15s}
.switch:checked{background:var(--acc);border-color:var(--acc)}.switch:checked::after{left:23px;background:var(--ink)}.switch:disabled{opacity:.45}
.grp{margin-top:20px}.grp>span{display:block;font-size:13px;color:var(--mute);margin-bottom:8px}
.where{margin-top:20px;font-size:12px;color:var(--mute);word-break:break-all}
pre{margin:10px 0 0;padding:10px;background:var(--sf);border:1px solid var(--line);border-radius:10px;font:12px/1.45 ui-monospace,Menlo,monospace;white-space:pre-wrap;max-height:130px;overflow:auto}
.dock{position:fixed;left:0;right:0;bottom:0;padding:10px 0 calc(10px + env(safe-area-inset-bottom,0px));background:color-mix(in srgb,var(--bg) 88%,transparent);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);border-top:1px solid var(--line);z-index:5}
.dock-in{max-width:1120px;margin:0 auto;padding:0 16px;display:flex;align-items:center;gap:12px}
.dinfo{flex:1;min-width:0}.dinfo b{display:block;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dinfo small{display:block;color:var(--mute);font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pbar{height:4px;border-radius:4px;background:var(--line);margin-top:6px;overflow:hidden}.pbar i{display:block;height:100%;width:0;background:var(--acc);transition:width .4s}
.dock .btn,.dock button{padding:11px 20px}
</style></head><body>
<div class="app">
<header class="top"><div class="brand">SDR<i>→</i>HDR</div>
<label class="btn ghost" id="pick" hidden>Ganti video<input id="file" type="file" accept="video/*" hidden></label></header>
<div class="warn" id="warn" hidden></div>
<main class="layout">
<section class="left">
 <div class="stage" id="stage"><div class="frame" id="frame"><canvas id="cv"></canvas>
  <div class="div" id="divider" hidden></div><span class="tag" id="tagL" style="left:10px" hidden>Asli</span><span class="tag" id="tagR" style="right:10px">HDR</span>
  <div class="bar"><button id="play" aria-label="Putar atau jeda"><svg viewBox="0 0 24 24"><path id="playicon" d="M8 5v14l11-7z"/></svg></button>
   <input id="seek" type="range" min="0" max="1000" value="0" aria-label="Posisi video"><span class="t" id="time">0:00 / 0:00</span>
   <button id="fs" aria-label="Layar penuh"><svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/></svg></button></div>
  <div class="empty" id="empty"><h2>Pilih video untuk mulai</h2><p>Atau seret file ke sini</p>
   <label class="btn primary">Pilih video<input id="file2" type="file" accept="video/*" hidden></label><button class="ghost" id="demoBtn">Coba video contoh</button></div>
 </div></div>
 <div class="modes" role="group" aria-label="Mode tampilan"><button data-m="hdr" aria-pressed="true">HDR</button><button data-m="sdr" aria-pressed="false">Asli</button><button data-m="split" aria-pressed="false">Banding</button><button data-m="nits" aria-pressed="false">Peta nits</button></div>
 <p class="fine">Preview adalah simulasi di layar SDR. HDR sungguhan terlihat di file hasil.</p>
</section>
<section class="right">
 <nav class="tabs" role="tablist"><button data-t="set" aria-selected="true">Pengaturan</button><button data-t="exp" aria-selected="false">Ekspor</button></nav>
 <div id="t-set">
  <div class="chips" id="presets"></div>
  <div id="basic"></div>
  <details class="adv"><summary>Pengaturan lanjutan</summary><div id="adv"></div></details>
 </div>
 <div id="t-exp" hidden>
  <div class="row"><div><b>Dolby Vision</b><small id="dvnote">Memeriksa alat...</small></div><input type="checkbox" class="switch" id="dv" aria-label="Dolby Vision" disabled></div>
  <button class="ghost" id="dvinst" style="margin-top:10px" hidden>Pasang alat Dolby Vision</button><pre id="instlog" hidden></pre>
  <div class="grp"><span>Kualitas</span><div class="chips" data-k="crf"><button data-v="24" aria-pressed="false">Hemat</button><button data-v="20" aria-pressed="true">Seimbang</button><button data-v="16" aria-pressed="false">Tinggi</button></div></div>
  <div class="grp"><span>Kecepatan</span><div class="chips" data-k="preset"><button data-v="ultrafast" aria-pressed="false">Super cepat</button><button data-v="veryfast" aria-pressed="true">Cepat</button><button data-v="medium" aria-pressed="false">File kecil</button></div></div>
  <div class="grp"><span>Resolusi maksimal</span><div class="chips" data-k="scale"><button data-v="0" aria-pressed="true">Asli</button><button data-v="1080" aria-pressed="false">1080p</button><button data-v="720" aria-pressed="false">720p</button></div></div>
  <p class="where" id="where"></p>
 </div>
</section>
</main></div>
<footer class="dock"><div class="dock-in">
 <div class="dinfo"><b id="dtitle">Pilih video untuk mulai</b><small id="dsub"></small><div class="pbar" id="pbar" hidden><i id="pfill"></i></div></div>
 <button id="cancel" hidden>Batal</button><a class="btn primary" id="dl" hidden>Unduh</a><button class="primary" id="go" disabled>Konversi</button>
</div><div class="dock-in"><pre id="logbox" hidden style="width:100%"></pre></div></footer>
<script>
const $=s=>document.querySelector(s);
const P=[
{id:'peak',g:'b',l:'Kecerahan puncak',h:'Bagian paling terang, seperti lampu dan matahari',min:100,max:4000,step:50,v:600,u:' nits'},
{id:'white',g:'b',l:'Kecerahan putih SDR',h:'Naikkan kalau hasil terasa gelap',min:100,max:600,step:5,v:203,u:' nits'},
{id:'boost',g:'b',l:'Dorongan highlight',h:'Seberapa kuat bagian terang diperluas',min:0,max:1,step:.01,v:.6},
{id:'thr',g:'a',l:'Batas highlight',h:'Kecil = bagian terang lebih luas',min:.3,max:.95,step:.01,v:.6},
{id:'contrast',g:'a',l:'Kontras',h:'',min:.8,max:1.4,step:.01,v:1.05},
{id:'gam',g:'a',l:'Kecerahan tengah',h:'Gamma area abu-abu',min:.7,max:1.4,step:.01,v:1},
{id:'lift',g:'a',l:'Angkat bayangan',h:'Buka detail di area gelap',min:0,max:1,step:.01,v:.2},
{id:'sat',g:'b',l:'Saturasi',h:'',min:0,max:2,step:.01,v:1.1},
{id:'gamut',g:'a',l:'Warna lebih luas',h:'Simulasi gamut BT.2020 / P3',min:0,max:1,step:.01,v:.4}];
const PRE={Natural:[400,203,.4,.7,1.03,1,.1,1.05,.3],Vivid:[1000,260,.9,.5,1.15,.95,.2,1.3,.7],Sinematik:[600,203,.6,.6,1.12,1.05,.35,.95,.4]};
const S={};P.forEach(p=>S[p.id]=p.v);
P.forEach(p=>{const d=document.createElement('div');d.className='sl';
d.innerHTML='<div class="sl-top"><label for="s_'+p.id+'">'+p.l+'</label><output id="o_'+p.id+'"></output></div><input type="range" id="s_'+p.id+'" min="'+p.min+'" max="'+p.max+'" step="'+p.step+'" value="'+p.v+'">'+(p.h&&p.g==='b'?'<small>'+p.h+'</small>':'');
$(p.g==='b'?'#basic':'#adv').appendChild(d);d.querySelector('input').addEventListener('input',e=>{S[p.id]=+e.target.value;sync()})});
function fill(el){el.style.setProperty('--p',((el.value-el.min)/(el.max-el.min)*100)+'%')}
function sync(){P.forEach(p=>{const el=$('#s_'+p.id);el.value=S[p.id];fill(el);$('#o_'+p.id).textContent=(p.step>=1?Math.round(S[p.id]):(+S[p.id]).toFixed(2))+(p.u||'')})}
Object.keys(PRE).concat(['Reset']).forEach(n=>{const b=document.createElement('button');b.textContent=n;b.onclick=()=>{P.forEach((p,i)=>S[p.id]=n==='Reset'?p.v:PRE[n][i]);sync()};$('#presets').appendChild(b)});
document.querySelectorAll('.tabs button').forEach(b=>b.onclick=()=>{document.querySelectorAll('.tabs button').forEach(o=>o.setAttribute('aria-selected',o===b));$('#t-set').hidden=b.dataset.t!=='set';$('#t-exp').hidden=b.dataset.t!=='exp'});
const X={crf:20,preset:'veryfast',scale:0};
document.querySelectorAll('.chips[data-k]').forEach(g=>g.querySelectorAll('button').forEach(b=>b.onclick=()=>{X[g.dataset.k]=isNaN(b.dataset.v)?b.dataset.v:+b.dataset.v;g.querySelectorAll('button').forEach(o=>o.setAttribute('aria-pressed',o===b))}));

const cv=$('#cv');const gl=cv.getContext('webgl');
const VS='attribute vec2 p;varying vec2 uv;void main(){uv=p*.5+.5;gl_Position=vec4(p,0.,1.);}';
const FS=`precision highp float;varying vec2 uv;uniform sampler2D tex;
uniform float split,fc,peak,boost,thr,contrast,lift,sat,gamut,gam;
float Y(vec3 c){return dot(c,vec3(.2126,.7152,.0722));}
vec3 lin(vec3 c){return mix(c/12.92,pow((c+.055)/1.055,vec3(2.4)),step(.04045,c));}
vec3 enc(vec3 c){c=clamp(c,0.,1.);return mix(c*12.92,1.055*pow(c,vec3(1./2.4))-.055,step(.0031308,c));}
void main(){
vec3 s=texture2D(tex,vec2(uv.x,1.-uv.y)).rgb;
vec3 c=lin(s);float L=Y(c);
c+=lift*.02*(1.-smoothstep(0.,.2,L));L=Y(c);
float k=smoothstep(pow(thr,2.2),1.,L);float Wp=peak/100.;
c*=1.+(Wp-1.)*boost*k*k;
float L2=Y(c);float cs=max(c.r,max(c.g,c.b))-min(c.r,min(c.g,c.b));
float sc=sat*(1.+gamut*.6*(1.-clamp(cs/max(L2,1e-3)*.5,0.,1.)));
c=max(mix(vec3(L2),c,sc),0.);float Lh=Y(c)*100.;
float kn=.8;vec3 hi=kn+(1.-kn)*(1.-exp(-max(c-kn,0.)/(1.-kn)/(.5+.5*Wp)));
vec3 d=mix(c,hi,step(kn,c));
vec3 o=enc(d);o=(o-.5)*contrast+.5;o=pow(clamp(o,0.,1.),vec3(1./gam));
if(fc>.5){float t=clamp(log2(max(Lh,1.))/log2(1000.),0.,1.);
vec3 a=mix(vec3(.05,.1,.3),vec3(.1,.6,.7),smoothstep(0.,.33,t));
a=mix(a,vec3(.95,.8,.2),smoothstep(.33,.6,t));a=mix(a,vec3(1.,.3,.1),smoothstep(.6,.85,t));
o=mix(a,vec3(1.),smoothstep(.85,1.,t));}
if(uv.x<split)o=s;gl_FragColor=vec4(o,1.);}`;
const U={};let tex;
if(gl){const sh=(t,s)=>{const o=gl.createShader(t);gl.shaderSource(o,s);gl.compileShader(o);return o};
const pr=gl.createProgram();gl.attachShader(pr,sh(gl.VERTEX_SHADER,VS));gl.attachShader(pr,sh(gl.FRAGMENT_SHADER,FS));gl.linkProgram(pr);gl.useProgram(pr);
const b=gl.createBuffer();gl.bindBuffer(gl.ARRAY_BUFFER,b);gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,1,-1,-1,1,1,1]),gl.STATIC_DRAW);
const a=gl.getAttribLocation(pr,'p');gl.enableVertexAttribArray(a);gl.vertexAttribPointer(a,2,gl.FLOAT,false,0,0);
['split','fc','peak','boost','thr','contrast','lift','sat','gamut','gam'].forEach(n=>U[n]=gl.getUniformLocation(pr,n));
tex=gl.createTexture();gl.bindTexture(gl.TEXTURE_2D,tex);
[[gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE],[gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE],[gl.TEXTURE_MIN_FILTER,gl.LINEAR],[gl.TEXTURE_MAG_FILTER,gl.LINEAR]].forEach(x=>gl.texParameteri(gl.TEXTURE_2D,x[0],x[1]));}
else{$('#warn').hidden=false;$('#warn').textContent='Browser tidak mendukung WebGL, jadi preview tidak tampil. Konversi tetap bisa jalan.'}

const vid=document.createElement('video');vid.playsInline=true;vid.loop=true;
const demo=document.createElement('canvas');demo.width=1280;demo.height=720;const x=demo.getContext('2d');
let src='none',demoT=0,demoPlay=true,last=performance.now(),curFile=null,busyNow=false;
function drawDemo(t){const W=1280,H=720,ph=(t/12)%1;
let g=x.createLinearGradient(0,0,0,H*.62);g.addColorStop(0,'#1c3a6b');g.addColorStop(.6,'#e58a5a');g.addColorStop(1,'#ffd9a0');x.fillStyle=g;x.fillRect(0,0,W,H);
const sx=W*(.2+.6*ph),sy=H*.5-Math.sin(ph*Math.PI)*H*.18;
g=x.createRadialGradient(sx,sy,0,sx,sy,260);g.addColorStop(0,'#fff');g.addColorStop(.08,'#fffbe8');g.addColorStop(.25,'rgba(255,200,120,.55)');g.addColorStop(1,'rgba(255,160,80,0)');x.fillStyle=g;x.fillRect(0,0,W,H);
g=x.createLinearGradient(0,H*.62,0,H);g.addColorStop(0,'#2b4a73');g.addColorStop(1,'#0c1a2e');x.fillStyle=g;x.fillRect(0,H*.62,W,H*.38);
for(let i=0;i<40;i++){const w=60+(40-i)*5+Math.sin(t*2+i)*30;x.fillStyle='rgba(255,235,190,'+(.7-i*.016)+')';x.fillRect(sx-w/2+Math.sin(t*3+i)*8,H*.62+i*i*.22+4,w,3)}
for(let i=0;i<9;i++){x.fillStyle='#fff';x.beginPath();x.arc(80+i*140,H*.62-6,5,0,7);x.fill()}
x.fillStyle='#07101c';x.beginPath();x.moveTo(0,H*.62);x.lineTo(160,H*.5);x.lineTo(330,H*.62);x.fill();}
function setAR(w,h){const ar=w/h;$('#frame').style.setProperty('--ar',ar);$('#stage').style.setProperty('--ar',ar);const s=Math.min(1,1920/w);cv.width=Math.round(w*s);cv.height=Math.round(h*s);if(gl)gl.viewport(0,0,cv.width,cv.height)}
setAR(1280,720);
function setSrc(v){src=v;$('#empty').hidden=v!=='none';$('#pick').hidden=v==='none';document.querySelector('.bar').hidden=v==='none';ui()}
function loadVideo(f){if(!f||!f.type.startsWith('video/'))return;curFile=f;vid.src=URL.createObjectURL(f);
vid.onloadedmetadata=()=>{setSrc('video');setAR(vid.videoWidth,vid.videoHeight);vid.play().catch(()=>{});setPlay()};
vid.onerror=()=>{$('#dsub').textContent='Preview tidak bisa memutar codec ini, tapi konversi tetap bisa dijalankan.'};idle()}
$('#file').onchange=e=>loadVideo(e.target.files[0]);$('#file2').onchange=e=>loadVideo(e.target.files[0]);
$('#demoBtn').onclick=()=>{vid.pause();setSrc('demo');setAR(1280,720);demoPlay=true;setPlay()};
const st=$('#stage');
['dragenter','dragover'].forEach(n=>st.addEventListener(n,e=>{e.preventDefault();st.classList.add('over')}));
['dragleave','drop'].forEach(n=>st.addEventListener(n,e=>{e.preventDefault();st.classList.remove('over')}));
st.addEventListener('drop',e=>loadVideo(e.dataTransfer.files[0]));
const isPlaying=()=>src==='demo'?demoPlay:!vid.paused;
function setPlay(){$('#playicon').setAttribute('d',isPlaying()?'M6 5h4v14H6zM14 5h4v14h-4z':'M8 5v14l11-7z')}
$('#play').onclick=()=>{if(src==='demo')demoPlay=!demoPlay;else vid.paused?vid.play():vid.pause();setPlay()};
vid.onplay=vid.onpause=setPlay;
const dur=()=>src==='demo'?12:(vid.duration||0),cur=()=>src==='demo'?demoT%12:vid.currentTime;
const fmt=t=>{t=Math.max(0,t|0);const h=t/3600|0,m=(t%3600)/60|0,s=t%60;return(h?h+':'+String(m).padStart(2,'0'):m)+':'+String(s).padStart(2,'0')};
let seeking=false;
$('#seek').addEventListener('input',e=>{seeking=true;fill(e.target);const t=e.target.value/1000*dur();if(src==='demo')demoT=t;else vid.currentTime=t});
$('#seek').addEventListener('change',()=>seeking=false);
$('#fs').onclick=()=>document.fullscreenElement?document.exitFullscreen():st.requestFullscreen&&st.requestFullscreen();
let mode='hdr',splitPos=.5;
document.querySelectorAll('.modes button').forEach(b=>b.onclick=()=>{mode=b.dataset.m;document.querySelectorAll('.modes button').forEach(o=>o.setAttribute('aria-pressed',o===b));ui()});
function ui(){const sp=mode==='split',on=src!=='none';$('#divider').hidden=!(sp&&on);$('#tagL').hidden=!(on&&(sp||mode==='sdr'));$('#tagR').hidden=!(on&&(sp||mode==='hdr'||mode==='nits'));$('#tagR').textContent=mode==='nits'?'Peta nits':'HDR';$('#divider').style.left=splitPos*100+'%'}
const fr=$('#frame');let drag=false;
function mv(e){const r=fr.getBoundingClientRect();splitPos=Math.min(1,Math.max(0,(e.clientX-r.left)/r.width));ui()}
fr.addEventListener('pointerdown',e=>{if(mode==='split'&&src!=='none'&&!e.target.closest('.bar')){drag=true;mv(e)}});
addEventListener('pointermove',e=>{if(drag)mv(e)});addEventListener('pointerup',()=>drag=false);
function loop(now){const dt=(now-last)/1000;last=now;
if(src==='demo'){if(demoPlay&&!seeking)demoT+=dt;drawDemo(demoT%12)}
if(gl&&src!=='none'&&(src==='demo'||vid.readyState>=2)){gl.bindTexture(gl.TEXTURE_2D,tex);
try{gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,src==='demo'?demo:vid)}catch(e){}
gl.uniform1f(U.split,mode==='sdr'?1:mode==='split'?splitPos:0);gl.uniform1f(U.fc,mode==='nits'?1:0);
['peak','boost','thr','contrast','lift','sat','gamut','gam'].forEach(n=>gl.uniform1f(U[n],S[n]));gl.drawArrays(gl.TRIANGLE_STRIP,0,4)}
if(src!=='none'&&!seeking){const d=dur(),sk=$('#seek');sk.value=d?cur()/d*1000:0;fill(sk)}
$('#time').textContent=fmt(cur())+' / '+fmt(dur());requestAnimationFrame(loop)}

/* Dock: status dan tombol utama */
function dock(o){$('#dtitle').textContent=o.t||'';$('#dsub').textContent=o.s||'';$('#pbar').hidden=o.p==null;if(o.p!=null)$('#pfill').style.width=o.p+'%';
$('#go').hidden=!!o.hideGo;$('#cancel').hidden=!o.cancel;$('#dl').hidden=!o.dl;if(o.dl)$('#dl').href=o.dl;$('#go').textContent=o.goText||'Konversi'}
function idle(){if(busyNow)return;dock({t:curFile?curFile.name:'Pilih video untuk mulai',s:curFile?(curFile.size/1048576).toFixed(0)+' MB':'',goText:'Konversi'});$('#go').disabled=!curFile}
let poller=null,xhr=null,TOOLS={outdir:''};
$('#go').onclick=()=>{if(!curFile)return;busyNow=true;$('#logbox').hidden=true;dock({t:'Menyalin video',s:'0%',p:0,cancel:true,hideGo:true});
xhr=new XMLHttpRequest();xhr.open('POST','/upload?name='+encodeURIComponent(curFile.name));
xhr.upload.onprogress=e=>{if(e.lengthComputable){const v=e.loaded/e.total*100;dock({t:'Menyalin video',s:Math.round(v)+'%',p:v,cancel:true,hideGo:true})}};
xhr.onerror=()=>{busyNow=false;idle();$('#dsub').textContent='Gagal menyalin file. Pastikan script masih jalan di Termux.'};
xhr.onabort=()=>{busyNow=false;idle()};
xhr.onload=()=>{const r=JSON.parse(xhr.responseText);const body=Object.assign({id:r.id,crf:X.crf,preset:X.preset,scale:X.scale,dv:$('#dv').checked},S);
fetch('/convert',{method:'POST',body:JSON.stringify(body)}).then(r=>r.json()).then(j=>{if(j.error){busyNow=false;idle();$('#dsub').textContent=j.error}else{dock({t:'Memulai',p:0,cancel:true,hideGo:true});poll()}})};
xhr.send(curFile)};
$('#cancel').onclick=()=>{if(xhr&&xhr.readyState!==4)xhr.abort();fetch('/cancel',{method:'POST'})};
function poll(){clearInterval(poller);poller=setInterval(async()=>{const s=await (await fetch('/status')).json();
if(s.state==='running'){busyNow=true;dock({t:(s.stage||'Mengonversi')+' '+s.pct.toFixed(0)+'%',s:[s.speed,s.eta?'sisa '+fmt(s.eta):''].filter(Boolean).join(' · '),p:s.pct,cancel:true,hideGo:true})}
else{clearInterval(poller);busyNow=false;
if(s.state==='done'){dock({t:'Selesai',s:s.note||('Disimpan di '+TOOLS.outdir),p:100,dl:'/download/'+encodeURIComponent(s.out),goText:'Konversi lagi'});$('#go').disabled=!curFile}
else if(s.state==='cancelled'){idle();$('#dsub').textContent='Dibatalkan.'}
else if(s.state==='error'){dock({t:'Konversi gagal',s:'Lihat log di bawah',goText:'Coba lagi'});$('#go').disabled=!curFile}
if(s.log&&s.log.length&&s.state!=='done'){$('#logbox').hidden=false;$('#logbox').textContent=s.log.join('\n')}}},1000)}
function dvState(){const ok=TOOLS.dovi&&TOOLS.mp4box;$('#dv').disabled=!ok;if(!ok)$('#dv').checked=false;$('#dvinst').hidden=!!ok;
$('#dvnote').textContent=ok?'Tambah metadata Dolby Vision di atas HDR10. Proses lebih lama.':'Butuh dovi_tool dan MP4Box. Ketuk tombol di bawah untuk memasangnya.'}
$('#dvinst').onclick=async()=>{$('#dvinst').disabled=true;$('#instlog').hidden=false;$('#instlog').textContent='Memulai...';await fetch('/install-dv',{method:'POST'});
const iv=setInterval(async()=>{const s=await (await fetch('/install-status')).json();$('#instlog').textContent=s.log.join('\n');
if(s.state!=='running'){clearInterval(iv);$('#dvinst').disabled=false;TOOLS=await (await fetch('/info')).json();dvState()}},1500)};
fetch('/info').then(r=>r.json()).then(t=>{TOOLS=t;dvState();$('#where').textContent='Hasil disimpan di: '+t.outdir;const w=[];
if(!t.ffmpeg)w.push('ffmpeg belum terpasang. Jalankan: pkg install ffmpeg');
else{if(!t.zscale)w.push('ffmpeg kamu tidak punya filter zscale. Coba: pkg upgrade ffmpeg.');if(!t.x265)w.push('ffmpeg kamu tidak punya encoder libx265.')}
if(w.length){$('#warn').hidden=false;$('#warn').textContent=w.join(' ')}});
fetch('/status').then(r=>r.json()).then(s=>{if(s.state==='running'){busyNow=true;dock({t:'Proses berjalan',p:s.pct,cancel:true,hideGo:true});poll()}});
document.addEventListener('fullscreenchange',()=>{});
sync();setSrc('none');setPlay();idle();requestAnimationFrame(loop);
</script></body></html>'''


SRV = {"srv": None, "port": 0}


def start_server(port=18080):
    """Dipanggil dari app Android: jalankan server di thread, kembalikan port yang dipakai."""
    if SRV["srv"]:
        return SRV["port"]
    for p in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), H)
        except OSError:
            continue
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        SRV.update(srv=srv, port=p)
        return p
    raise RuntimeError("tidak ada port kosong")


def open_browser(url):
    try:
        if shutil.which("termux-open-url"):
            subprocess.Popen(["termux-open-url", url])
        else:
            webbrowser.open(url)
    except Exception:
        pass


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    srv = None
    for p in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), H)
            port = p
            break
        except OSError:
            continue
    if not srv:
        print("Tidak ada port kosong, coba: python sdr2hdr.py 9000")
        sys.exit(1)
    srv.daemon_threads = True
    url = "http://127.0.0.1:%d" % port
    print("\n=== SDR ke HDR ===")
    print("Buka di browser: %s" % url)
    print("Hasil disimpan di: %s" % OUT_DIR)
    if not TOOLS["ffmpeg"]:
        print("PERINGATAN: ffmpeg belum terpasang -> pkg install ffmpeg")
    elif not TOOLS["zscale"] or not TOOLS["x265"]:
        print("PERINGATAN: ffmpeg tanpa zscale/libx265 (zscale=%s, x265=%s)" % (TOOLS["zscale"], TOOLS["x265"]))
    print("Tekan Ctrl+C untuk berhenti.\n")
    threading.Timer(0.8, open_browser, [url]).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nBerhenti.")
        with LOCK:
            pr = JOB["proc"]
        if pr and pr.poll() is None:
            pr.terminate()


if __name__ == "__main__":
    main()
