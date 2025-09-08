\
# manager_paths.py – multi-process ristsender (one per path) + owner-based fwmark
import os, signal, subprocess, threading, socket, ipaddress, pwd
from pathlib import Path
from typing import List, Optional, Tuple, Dict
from urllib.parse import urlparse

import yaml
from fastapi import FastAPI, Response, status, Body
from fastapi.responses import HTMLResponse, PlainTextResponse

APP_DIR = Path("/opt/app")
CONFIG_PATH = Path("/data/config.yml")
MEDIAMTX_BIN = "/opt/mediamtx/mediamtx"
MEDIAMTX_CFG = "/etc/mediamtx.yml"

procs_lock = threading.Lock()
proc_mediamtx: Optional[subprocess.Popen] = None
proc_ffmpeg: Optional[subprocess.Popen] = None
procs_rist: List[subprocess.Popen] = []   # <— now a list

app = FastAPI(title="RIST Sender Manager (paths)", version="0.3")

def _ensure_default_config():
    if not CONFIG_PATH.exists():
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        default = {
            "source": {"mode": "test", "rtmp_url": "rtmp://127.0.0.1:1935/live/stream",
                       "uvc_video": "/dev/video0", "uvc_audio": "hw:1,0"},
            "encode": {"video_bitrate": "6000k", "audio_bitrate": "128k", "framerate": 25, "gop_seconds": 2},
            "rist": {
                "profile": 1, "buffer_ms": 1200, "aes": 128, "secret": "pass123", "base_udp_port": 10000,
                "paths": [
                    {"name":"path1","uid":"rist1","udp_port":10001,"url":"rist://127.0.0.1:8000?weight=5","iface":"modem1"}
                ]
            },
            "bonding": {
                "enabled": True, "iptables_chain": "RIST_MARK_OUT",
                "interfaces": [
                    {"name": "modem1", "table": 101, "mark": 0x101, "priority": 1010},
                    {"name": "modem2", "table": 102, "mark": 0x102, "priority": 1020},
                    {"name": "modem3", "table": 103, "mark": 0x103, "priority": 1030},
                    {"name": "modem4", "table": 104, "mark": 0x104, "priority": 1040},
                ],
                "gateways": {}
            },
            "logging": {"to_file": True, "dir": "/var/log/rist", "verbose": 3, "stats_ms": 1000},
        }
        CONFIG_PATH.write_text(yaml.safe_dump(default, sort_keys=False), encoding="utf-8")

def load_cfg() -> dict:
    _ensure_default_config()
    return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}

def log_files(cfg: dict):
    logdir = Path(cfg.get("logging", {}).get("dir", "/var/log/rist"))
    return (logdir / "mediamtx.log", logdir / "ffmpeg.log")

def _run(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=check, text=True, capture_output=True)

def _ip_ok(addr: str) -> bool:
    try:
        ipaddress.ip_address(addr); return True
    except Exception:
        return False

def _resolve_host(host: str) -> str:
    try:
        if _ip_ok(host): return host
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_UDP)
        for family, _, _, _, sockaddr in infos:
            ip = sockaddr[0]
            if ":" not in ip: return ip
        return infos[0][4][0] if infos else host
    except Exception:
        return host

def _parse_peer(u: str) -> Optional[Tuple[str, int]]:
    try:
        p = urlparse(u)
        if p.scheme != "rist": return None
        host = p.hostname; port = p.port
        if not host or not port: return None
        return (_resolve_host(host), int(port))
    except Exception:
        return None

# ------------- MediaMTX -------------
def start_mediamtx(cfg: dict):
    global proc_mediamtx
    if proc_mediamtx and proc_mediamtx.poll() is None: return
    logs_dir = Path(cfg.get("logging", {}).get("dir", "/var/log/rist"))
    if cfg.get("logging", {}).get("to_file", True):
        logs_dir.mkdir(parents=True, exist_ok=True)
        logf = open(logs_dir / "mediamtx.log", "ab", buffering=0)
        proc_mediamtx = subprocess.Popen([MEDIAMTX_BIN, MEDIAMTX_CFG], stdout=logf, stderr=subprocess.STDOUT)
    else:
        proc_mediamtx = subprocess.Popen([MEDIAMTX_BIN, MEDIAMTX_CFG])

def stop_proc(p: Optional[subprocess.Popen]):
    if p and p.poll() is None:
        try:
            p.terminate()
            try: p.wait(timeout=5)
            except subprocess.TimeoutExpired: p.kill()
        except Exception: pass

# ------------- ffmpeg -------------
def _ff_common_flags(enc: dict) -> List[str]:
    return [
        "-c:v","libx264","-preset","veryfast","-tune","zerolatency",
        "-b:v", enc.get("video_bitrate","6000k"),
        "-maxrate", enc.get("video_bitrate","6000k"),
        "-bufsize", enc.get("video_bitrate","6000k"),
        "-g", str(int(enc.get("framerate",25))*int(enc.get("gop_seconds",2))),
        "-keyint_min", str(int(enc.get("framerate",25))*int(enc.get("gop_seconds",2))),
        "-sc_threshold","0",
        "-c:a","aac","-b:a", enc.get("audio_bitrate","128k"),
        "-ar","48000","-ac","2",
    ]

def build_ffmpeg_cmd(cfg: dict) -> List[str]:
    src = cfg.get("source", {}); enc = cfg.get("encode", {})
    rist = cfg.get("rist", {}); paths = rist.get("paths") or []
    # inputs
    mode = src.get("mode","test")
    if mode == "rtmp":
        inp = ["-re","-fflags","nobuffer","-flags","low_delay","-rtmp_live","live",
               "-i", src.get("rtmp_url","rtmp://127.0.0.1:1935/live/stream"),
               "-map","0:v:0","-map","0:a?"]
    elif mode == "uvc":
        inp = ["-f","v4l2","-thread_queue_size","1024","-framerate",str(enc.get("framerate",25)),
               "-i", src.get("uvc_video","/dev/video0"),
               "-f","alsa","-thread_queue_size","1024","-i", src.get("uvc_audio","hw:1,0"),
               "-map","0:v:0","-map","1:a:0"]
    else:
        inp = ["-re","-f","lavfi","-i", f"testsrc2=size=1280x720:rate={enc.get('framerate',25)},format=yuv420p",
               "-f","lavfi","-i","sine=frequency=1000:sample_rate=48000",
               "-map","0:v:0","-map","1:a:0"]

    # outputs via tee -> multiple UDP sinks (one per path)
    tee_targets = []
    base_udp = int(rist.get("base_udp_port", 10000))
    for idx, p in enumerate(paths):
        udp_port = int(p.get("udp_port") or (base_udp + 1 + idx))
        tee_targets.append(f"[f=mpegts]udp://127.0.0.1:{udp_port}?pkt_size=1316&fifo_size=1000000&overrun_nonfatal=1")
        # store back (so ristsender builder can reuse the concrete port)
        p["__resolved_udp_port"] = udp_port

    cmd = (["ffmpeg","-nostdin","-loglevel","warning","-hide_banner","-fflags","+genpts"]
           + inp
           + _ff_common_flags(enc)
           + ["-f","tee","tee:" + "|".join(tee_targets if tee_targets else [
               "[f=mpegts]udp://127.0.0.1:%d?pkt_size=1316&fifo_size=1000000&overrun_nonfatal=1" % base_udp
             ])])
    return cmd

# ------------- ristsender (per-path) -------------
def clean_url(u: str) -> str:
    for k in ("profile","buffer"): u = u.replace(f"?{k}=","?").replace(f"&{k}=","&")
    while "&&" in u: u = u.replace("&&","&")
    if u.endswith("&"): u = u[:-1]
    return u

def ensure_secret(u: str, cfg: dict) -> str:
    sec = cfg.get("rist", {}).get("secret", ""); aes = cfg.get("rist", {}).get("aes", 0)
    if sec:
        if "secret=" not in u: u += f"&secret={sec}"
        if "aes-type=" not in u: u += f"&aes-type={aes}"
    return u

def _preexec_setuid(uid: int):
    def fn():
        os.setgid(uid)  # best-effort: use same id for gid if group isn't set explicitly
        os.setuid(uid)
    return fn

def build_ristsender_cmds(cfg: dict) -> List[Tuple[List[str], Optional[int], str]]:
    # returns list of (cmd, run_as_uid, name)
    out = []
    rist = cfg.get("rist", {}); paths = rist.get("paths") or []
    for p in paths:
        url = ensure_secret(clean_url(p.get("url","")), cfg)
        udp_port = int(p.get("__resolved_udp_port") or p.get("udp_port") or rist.get("base_udp_port",10000))
        cmd = [
            "ristsender",
            "-i", f"udp://127.0.0.1:{udp_port}",
            "-o", url,
            "-p", str(rist.get("profile",1)),
            "-b", str(rist.get("buffer_ms",1200)),
            "-e", str(rist.get("aes",0)),
            "-S", str(cfg.get("logging",{}).get("stats_ms", 1000)),
            "-v", str(cfg.get("logging",{}).get("verbose",3)),
        ]
        if rist.get("secret"): cmd += ["-s", str(rist.get("secret"))]
        run_as_uid = None
        uid_name = p.get("uid")
        if uid_name:
            try: run_as_uid = pwd.getpwnam(uid_name).pw_uid
            except KeyError: run_as_uid = None
        out.append((cmd, run_as_uid, p.get("name", uid_name or "rist-path")))
    return out

def start_pipeline(cfg: dict):
    global proc_ffmpeg, procs_rist
    logs = cfg.get("logging", {}); logdir = Path(logs.get("dir","/var/log/rist")); to_file = logs.get("to_file", True)
    if to_file: logdir.mkdir(parents=True, exist_ok=True)

    # ffmpeg first (producing UDP tees)
    cmd_f = build_ffmpeg_cmd(cfg)
    if to_file:
        ff = open(logdir / "ffmpeg.log", "ab", buffering=0)
        proc_ffmpeg = subprocess.Popen(cmd_f, stdout=ff, stderr=subprocess.STDOUT)
    else:
        proc_ffmpeg = subprocess.Popen(cmd_f)

    # then multiple ristsenders
    procs_rist = []
    for cmd_r, run_as_uid, name in build_ristsender_cmds(cfg):
        if to_file:
            rf = open(logdir / f"ristsender_{name}.log", "ab", buffering=0)
            p = subprocess.Popen(cmd_r, stdout=rf, stderr=subprocess.STDOUT,
                                 preexec_fn=_preexec_setuid(run_as_uid) if run_as_uid is not None else None)
        else:
            p = subprocess.Popen(cmd_r, preexec_fn=_preexec_setuid(run_as_uid) if run_as_uid is not None else None)
        procs_rist.append(p)

def stop_pipeline():
    global proc_ffmpeg, procs_rist
    for p in procs_rist: stop_proc(p)
    procs_rist = []
    stop_proc(proc_ffmpeg); proc_ffmpeg = None

# ------------- Bonding: owner-based marks -------------
def _iptables_chain_name(cfg: dict) -> str:
    return cfg.get("bonding", {}).get("iptables_chain", "RIST_MARK_OUT")

def _bond_ifaces(cfg: dict) -> List[Dict]:
    return list(cfg.get("bonding", {}).get("interfaces", []))

def _bond_enabled(cfg: dict) -> bool:
    return bool(cfg.get("bonding", {}).get("enabled", False))

def _ensure_sysctls():
    try:
        _run(["sysctl","-w","net.ipv4.conf.all.rp_filter=0"], check=False)
        _run(["sysctl","-w","net.ipv4.ip_forward=1"], check=False)
    except Exception: pass

def _iptables_ensure_chain(chain: str):
    _run(["iptables","-t","mangle","-N",chain], check=False)
    res = _run(["iptables","-t","mangle","-S","OUTPUT"], check=False)
    if f"-j {chain}" not in (res.stdout or ""):
        _run(["iptables","-t","mangle","-A","OUTPUT","-j",chain], check=False)

def _iptables_flush_chain(chain: str):
    _run(["iptables","-t","mangle","-F",chain], check=False)

def _iptables_del_chain(chain: str):
    try:
        while True:
            out = _run(["iptables","-t","mangle","-S","OUTPUT"], check=False).stdout or ""
            lines = [l for l in out.splitlines() if f"-j {chain}" in l]
            if not lines: break
            _run(["iptables","-t","mangle","-D","OUTPUT"] + lines[0].split()[2:], check=False)
    except Exception: pass
    _run(["iptables","-t","mangle","-F",chain], check=False)
    _run(["iptables","-t","mangle","-X",chain], check=False)

def _iproute_copy_table_for_iface(table: int, iface: str, gw: Optional[str]):
    _run(["ip","route","flush","table",str(table)], check=False)
    if gw:
        _run(["ip","route","replace","default","via",gw,"dev",iface,"table",str(table)], check=False)
    else:
        try:
            show = _run(["ip","route","show","dev",iface], check=False).stdout or ""
            for line in show.splitlines():
                if not line.strip(): continue
                _run(["sh","-lc",f"ip route add table {table} {line} || true"], check=False)
            rt = _run(["ip","route","show","table",str(table)], check=False).stdout or ""
            if "default" not in rt:
                _run(["ip","route","replace","default","dev",iface,"table",str(table)], check=False)
        except Exception:
            _run(["ip","route","replace","default","dev",iface,"table",str(table)], check=False)

def _ip_rule_set(mark: int, table: int, priority: int):
    _run(["sh","-lc",f"ip rule show | grep -E 'fwmark {mark}.*lookup {table}' | "
                     f"sed -E 's/^([0-9]+):.*/\\1/' | xargs -r -n1 ip rule del prio"], check=False)
    _run(["ip","rule","add","fwmark",str(mark),"lookup",str(table),"priority",str(priority)], check=False)

def _iface_entry_by_name(cfg: dict, name: str) -> Optional[Dict]:
    for d in _bond_ifaces(cfg):
        if d.get("name") == name: return d
    return None

def _apply_owner_marks(chain: str, cfg: dict):
    # For each RIST path: mark packets by process owner (uid) → set per-interface fwmark
    rist = cfg.get("rist", {}); paths = rist.get("paths") or []
    for p in paths:
        uid_name = p.get("uid"); iface_name = p.get("iface")
        if not uid_name or not iface_name: continue
        try:
            uid = pwd.getpwnam(uid_name).pw_uid
        except KeyError:
            # skip if user is missing
            continue
        entry = _iface_entry_by_name(cfg, iface_name)
        if not entry: continue
        mark = int(entry.get("mark"))
        # iptables: match owner uid → set mark
        _run(["iptables","-t","mangle","-A",chain,"-m","owner","--uid-owner",str(uid),
              "-j","MARK","--set-mark",str(mark)], check=False)

def apply_bonding(cfg: dict) -> Dict[str, str]:
    if not _bond_enabled(cfg): return {"status":"bonding disabled, nothing to do"}
    _ensure_sysctls()

    chain = _iptables_chain_name(cfg)
    _iptables_ensure_chain(chain)
    _iptables_flush_chain(chain)

    gateways = (cfg.get("bonding", {}) or {}).get("gateways", {}) or {}
    for entry in _bond_ifaces(cfg):
        iface = entry.get("name"); table = int(entry.get("table")); mark = int(entry.get("mark"))
        prio = int(entry.get("priority", table)); gw = gateways.get(iface)
        if not iface or not table or not mark: continue
        _iproute_copy_table_for_iface(table, iface, gw)
        _ip_rule_set(mark, table, prio)

    _apply_owner_marks(chain, cfg)
    return {"status":"bonding applied"}

def clear_bonding(cfg: dict) -> Dict[str, str]:
    chain = _iptables_chain_name(cfg)
    _iptables_del_chain(chain)
    for entry in _bond_ifaces(cfg):
        table = entry.get("table"); mark = entry.get("mark")
        if table and mark:
            _run(["sh","-lc",f"ip rule show | grep -E 'fwmark {int(mark)}.*lookup {int(table)}' | "
                             f"sed -E 's/^([0-9]+):.*/\\1/' | xargs -r -n1 ip rule del prio"], check=False)
            _run(["ip","route","flush","table",str(int(table))], check=False)
    return {"status":"bonding cleared"}

def status_bonding(cfg: dict) -> Dict[str, str]:
    chain = _iptables_chain_name(cfg)
    out_rules = _run(["sh","-lc","ip rule show || true"], check=False).stdout or ""
    out_rttbl = _run(["sh","-lc","for t in $(ip -j rule | jq -r '.[].table' 2>/dev/null | sort -u); "
                                "do echo \"### table $t\"; ip route show table $t; done || true"], check=False).stdout or ""
    out_ipt = _run(["sh","-lc",f"iptables -t mangle -S {chain} 2>/dev/null || true"], check=False).stdout or ""
    return {"ip_rule": out_rules, "ip_route_tables": out_rttbl, "iptables_mangle": out_ipt}

# ------------- FastAPI endpoints -------------
@app.on_event("startup")
def _startup():
    _ensure_default_config()
    cfg = load_cfg()
    Path(cfg.get("logging", {}).get("dir","/var/log/rist")).mkdir(parents=True, exist_ok=True)
    with procs_lock:
        if _bond_enabled(cfg):
            try:
                apply_bonding(cfg)
            except Exception:
                pass
        start_mediamtx(cfg)
        start_pipeline(cfg)

@app.get("/", response_class=HTMLResponse)
def index():
    return "<h1>RIST Sender Manager (paths)</h1>"

@app.get("/api/config/raw", response_class=PlainTextResponse)
def get_config_raw():
    _ensure_default_config()
    return CONFIG_PATH.read_text(encoding="utf-8")

@app.post("/api/config/raw", response_class=Response)
def set_config_raw(body: str = Body(..., media_type="text/plain")):
    try: yaml.safe_load(body)
    except Exception as e:
        return Response(f"YAML error: {e}", status_code=status.HTTP_400_BAD_REQUEST)
    CONFIG_PATH.write_text(body, encoding="utf-8")
    return Response("OK", status_code=200)

@app.post("/api/apply", response_class=PlainTextResponse)
def apply_config():
    cfg = load_cfg()
    with procs_lock:
        if _bond_enabled(cfg):
            try:
                clear_bonding(cfg); apply_bonding(cfg)
            except Exception:
                pass
        stop_pipeline(); start_pipeline(cfg)
    return "reloaded"

@app.post("/api/bonding/apply", response_class=PlainTextResponse)
def api_bond_apply():
    cfg = load_cfg(); res = apply_bonding(cfg); return res.get("status","ok")

@app.post("/api/bonding/clear", response_class=PlainTextResponse)
def api_bond_clear():
    cfg = load_cfg(); res = clear_bonding(cfg); return res.get("status","ok")

@app.get("/api/bonding/status", response_class=PlainTextResponse)
def api_bond_status():
    cfg = load_cfg(); st = status_bonding(cfg)
    return ("=== ip rule ===\n"+st["ip_rule"]
            +"\n=== ip route tables ===\n"+st["ip_route_tables"]
            +"\n=== iptables mangle ===\n"+st["iptables_mangle"])
