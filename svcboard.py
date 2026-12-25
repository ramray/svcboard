# -*- coding: utf-8 -*-
"""svcboard - mini app: status lights + restart buttons for fleet services.

Run:
    python svcboard.py             opens browser at http://127.0.0.1:49480
    python svcboard.py --no-open   headless (for tests)

Own SSH tunnel (local ports 2333-2336) through host 'lab'.
Status checks are read-only; restart requires a browser confirm
(the click itself is the user's explicit consent).
"""
import base64
import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import paramiko

def _load_creds():
    """Secrets from creds.json next to this file (gitignored; template: creds.example.json)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "creds.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        sys.exit("svcboard: creds.json not found - copy creds.example.json to creds.json and fill it")

CREDS = _load_creds()
HTTP_PORT = 49480
BIND = "0.0.0.0"        # HTTP listen: all interfaces (LAN + port-forwarded internet)
WEB_USER = CREDS["web_user"]
WEB_PASS = CREDS["web_pass"]  # Basic auth for every request except this PC's loopback
# cookie-токен для входа формой: современный Chromium не показывает basic-диалог
LOGIN_TOKEN = hashlib.sha256((WEB_USER + ":" + WEB_PASS).encode("utf-8")).hexdigest()
SSH_USER = CREDS["ssh_user"]
SSH_PASS = CREDS["ssh_pass"]
MONGO_USER = CREDS["mongo_user"]
MONGO_PASS = CREDS["mongo_pass"]
TUNNEL_HOST = "lab"
# --direct (запуск на ноутбуке lab/roman): без ssh-туннелей через этот
# компьютер - paramiko ходит на ноды напрямую (ip:22); туннели не нужны.
DIRECT = "--direct" in sys.argv
NODES = [
    {"label": "na-22", "ip": "10.228.147.22", "lport": 2333,
     "units": ["mongod", "sbm-agent", "beholder"]},
    {"label": "na-23", "ip": "10.228.147.23", "lport": 2334,
     "units": ["mongod", "sbm-agent", "beholder"]},
    {"label": "na-24", "ip": "10.228.147.24", "lport": 2335,
     "units": ["mongod", "sbm-agent", "beholder"]},
    {"label": "na-57", "ip": "10.228.147.57", "lport": 2336,
     "units": ["visordb-proxy"]},
]
BY_LABEL = {n["label"]: n for n in NODES}
CREATE_NO_WINDOW = 0x08000000

if DIRECT:
    # ноутбук: свой профиль (USERPROFILE\ssh-lab) и свой интерпретатор
    # (тот же, куда поставлен paramiko)
    PYTHON = sys.executable
    if os.name == "nt":
        SSH_LAB = os.path.join(os.environ.get("USERPROFILE", r"C:\Users\User"),
                               "ssh-lab")
    else:
        # Linux: папка ssh-lab рядом с репозиторием (../ssh-lab от svcboard.py)
        SSH_LAB = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "ssh-lab")
else:
    PYTHON = r"C:\Users\User\miniconda3\python.exe"
    SSH_LAB = r"C:\Users\User\Documents\Default Project\ssh-lab"
RUNNER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "run_tests.py")
RUNNER_LOG = os.path.join(os.path.dirname(RUNNER), "runbook-log.txt")
RUNNER_OUT = os.path.join(SSH_LAB, "tests-runner.out")
TEST_LPORT = 2222          # same convention as the /tests slash command
TEST_DEV02 = "10.228.147.28"

tunnel_proc = None
tunnel_lock = threading.Lock()
action_lock = threading.Lock()
tests_ctl = threading.Lock()
TESTS = {"state": "idle", "started": None, "started_ts": None, "ended": None,
         "rc": None, "pytest_rc": None, "summary": [], "tail": "",
         "failed": [], "error": ""}

# DR-сценарии (ssh-lab\dr_easy.py): сборка кластера с кнопки.
# Туннели свои (127.0.0.1:2242-2245[,2248] -> ноды:22 через lab), НЕ трогают
# статус-туннель 2333-2336 и тестовый 2222; уже поднятые порты переиспользуются.
DR_EASY = os.path.join(SSH_LAB, "dr_easy.py")
DR_OUT = os.path.join(SSH_LAB, "dr-easy.out")
DR_PORTS = {2242: "10.228.147.22", 2243: "10.228.147.23",
            2244: "10.228.147.24", 2245: "10.228.147.57",
            2248: "10.228.147.28"}
DR_MODE_PORTS = {"fresh": [2242, 2243, 2244, 2245],
                 "restore": [2242, 2243, 2244, 2245, 2248]}
DR_NAME_RE = re.compile(r"^[A-Za-z0-9:._-]+$")   # дубль safe_name из dr_run
dr_ctl = threading.Lock()
DR = {"state": "idle", "mode": None, "backup": None, "started": None,
      "started_ts": None, "ended": None, "rc": None, "error": "",
      "tunnels": ""}

# E2E-тест ТК-СКЗ-001 (ssh-lab\e2e_test.py): сквозной сценарий
# бэкап -> инцидент -> блокировка -> восстановление (этапы 2-8 кейса).
# Туннели переиспользуют DR-порты 2242-2245 (ноды 22/23/24/57), с DR и
# автотестами одновременно не запускается.
E2E_TEST = os.path.join(SSH_LAB, "e2e_test.py")
E2E_OUT = os.path.join(SSH_LAB, "e2e-test.out")
E2E_TIMEOUT = 1800              # 30 минут (опрос обнаружения до 8 мин)
e2e_ctl = threading.Lock()
E2E = {"state": "idle", "started": None, "started_ts": None, "ended": None,
       "rc": None, "result": None, "summary": [], "error": ""}

# ТК-РКВ-007 (ssh-lab\dr_rkv007.py): восстановление после полного удаления
# данных. fresh - новый кластер без восстановления, restore - новый кластер
# + восстановление из инкрементального бэкапа. С DR/автотестами/E2E
# одновременно не запускается (тот же ресурс - ноды rs0).
RK_TEST = os.path.join(SSH_LAB, "dr_rkv007.py")
RK_OUT = os.path.join(SSH_LAB, "dr-rkv007.out")
RK_TIMEOUT = 2400               # 40 минут (restore ~2-15 мин + сборка)
rk_ctl = threading.Lock()
RK = {"state": "idle", "mode": None, "started": None, "started_ts": None,
      "ended": None, "rc": None, "result": None, "summary": [], "error": ""}

# Разблокировка БД (ssh-lab\unlock_dbs.py): снятие блоков в
# visordb_control.maintenance/userLockout и admin.sbmLock. Быстро (~3 с),
# выполняется синхронно; взаимоисключается с автотестами/DR/E2E/ТК-РКВ-007.
UNLOCK_TEST = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "unlock_dbs.py")
UNLOCK_TIMEOUT = 120               # сек, скрипт занимает ~3 с
unlock_ctl = threading.Lock()
UNLOCK = {"state": "idle"}

# События безопасности (sec_events.py): по одному событию за запуск —
# триггер через прокси (na-57), ответ из audit.log прокси, тихая уборка
# артефактов. Выполняется синхронно (~15-30 с), взаимоисключается с
# автотестами/DR/E2E/ТК-РКВ-007 (lockDBMS/lockDatabase на время блокируют).
SEC_EVENTS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "sec_events.py")
SEC_TIMEOUT = 240                  # сек, проверка события ~15-30 с
sec_ctl = threading.Lock()
SEC_CACHE = {}

# ================= Нагрузочный стенд (load-stands) =================
# YCSB живёт на 10.228.147.51 и шлёт в .61:27017 (direct) или
# .62:27018 (proxy). С ПК хосты стенда достижимы только через ноут lab,
# поэтому свой туннель 127.0.0.1:2351 -> .51:22 (2351 не занят: статус
# держит 2333-2336, тесты 2222, DR 2242-2248).
# Команды дословно из /opt/ST/stress-test/YCSB_SETUP.md (см. REPORT-inventory.md).
LS_LPORT = 2351
LS_SSH = "10.228.147.51"
LS_HOME = "/opt/ST/ycsb-mongodb"
# Вывод прогона пишется ЛОКАЛЬНО рядом с tests-runner.out / dr-easy.out:
# так виден даже если SSH оборвался, и tail не требует отдельного подключения.
LS_OUT = os.path.join(SSH_LAB, "ycsb-load.out")
# Туннели стенда: порт -> хост (все через lab; в DIRECT-режиме не нужны).
LS_PORTS = {2351: "10.228.147.51", 2352: "10.228.147.61",
            2353: "10.228.147.62", 2354: "10.228.147.63",
            2355: "10.228.147.52"}
# Карточки вкладки — РЕАЛЬНЫЕ хосты стенда (load-stands), не флот na-22..57.
# Юниты — по load-stands\REPORT-inventory.md (инвентаризация 04.10).
# ТОЛЬКО чтение: никаких кнопок действий на этих карточках (бриф load-stands).
LS_HOSTS = [
    {"label": "na-61", "ip": "10.228.147.61", "lport": 2352,
     "extra": True,          # блок extra: диски + I/O + кэш монги
     "role_hint": "MongoDB rs0", "units": ["mongod"]},
    {"label": "na-62", "ip": "10.228.147.62", "lport": 2353,
     "extra": True,          # блок extra: диски + I/O + кэш монги
     "role_hint": "visordb-proxy → na-61",
     "units": ["visordb-proxy", "mongod", "beholder"]},
    {"label": "na-51", "ip": "10.228.147.51", "lport": 2351,
     "extra": True,          # загрузка дисков (место + I/O) и кэш монги — просьба 07.10
     "role_hint": "YCSB + Web UI :8080",
     "units": ["mongod", "visordb-proxy", "beholder"]},
    # .63 снова в составе (запрос 05.11): юнитов ycsb-gen1/2 уже нет —
    # генераторы сняты при «stand rework» (коммит 09.10). Установлены docker
    # (daemon active, контейнеров нет), mongod 8.3.2 и beholder — но все
    # disabled/не запущены; visordb-proxy отсутствует (проверено 05.11).
    {"label": "na-63", "ip": "10.228.147.63", "lport": 2354,
     "extra": True,          # диски + I/O (дельта diskstats — как iostat) — запрос 05.11
     "role_hint": "docker-хост; mongod/beholder установлены, не запущены",
     "units": ["docker", "mongod", "beholder"]},
    # na-52 (запрос 06.11): YCSB Web Runner (stress-test, юзер dkharisov, :8080)
    # + docker работают; mongod/sbm-agent/visordb-proxy/visord установлены и
    # лежат, beholder failed (проверено 06.11).
    {"label": "na-52", "ip": "10.228.147.52", "lport": 2355,
     "extra": True,          # диски + I/O (дельта diskstats) — как у всех на вкладке
     "role_hint": "YCSB Web Runner (stress-test) :8080 + docker",
     "units": ["stress-test", "docker", "mongod", "sbm-agent", "beholder",
               "visordb-proxy", "visord"]},
]
# цель -> host:port, куда шлётся mongodb.url
LS_TARGETS = {"direct": "10.228.147.61:27017", "proxy": "10.228.147.62:27018"}
LS_WORKLOADS = ("workloada", "workloadb", "workloadc", "workloadd",
                "workloade", "workloadf", "tsworkloada")
# [l]/[r] — чтобы pgrep/pkill не убили собственную оболочку (см. ls_running)
LS_PROC_RE = "bin/ycsb [l]oad|bin/ycsb [r]un"
ls_ctl = threading.Lock()
LS = {"state": "idle", "mode": None, "target": None, "workload": None,
      "threads": 4, "records": 10000, "started": None, "started_ts": None,
      "ended": None, "summary": "", "error": ""}
ls_tun_ctl = threading.Lock()
ls_tunnel_proc = None
_ls_status_cache = {"ts": 0.0, "data": None}


def log(msg):
    sys.stdout.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stdout.flush()


def port_listening(port):
    import socket
    s = socket.socket()
    s.settimeout(1)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def kill_stale_listeners():
    if DIRECT:
        return                      # туннелей нет - и слушателей не бывает
    busy = [n["lport"] for n in NODES if port_listening(n["lport"])]
    if not busy:
        return
    ports = ",".join(str(p) for p in busy)
    ps = ("(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | "
          "Where-Object { $_.LocalPort -in @(%s) }).OwningProcess | "
          "ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }") % ports
    subprocess.run(["powershell", "-NoProfile", "-c", ps],
                   capture_output=True, timeout=15)
    time.sleep(0.5)


def ensure_tunnel(force=False):
    global tunnel_proc
    if DIRECT:
        return True                # режим --direct: ноды доступны напрямую
    with tunnel_lock:
        alive = tunnel_proc is not None and tunnel_proc.poll() is None
        if alive and not force:
            return True
        if alive and force:
            try:
                tunnel_proc.kill()
            except Exception:
                pass
            tunnel_proc = None
            time.sleep(0.5)
        kill_stale_listeners()
        args = ["ssh", "-N", "-o", "ExitOnForwardFailure=yes",
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]
        for n in NODES:
            args += ["-L", "%s:%d:%s:22" % (BIND, n["lport"], n["ip"])]
        args += [TUNNEL_HOST]
        try:
            tunnel_proc = subprocess.Popen(args, creationflags=CREATE_NO_WINDOW)
        except Exception as e:
            log("tunnel spawn FAIL: %r" % e)
            return False
        time.sleep(3)
        ok = tunnel_proc.poll() is None
        log("tunnel %s" % ("up pid=%d" % tunnel_proc.pid if ok else "FAILED"))
        return ok


def ssh_connect(target, timeout=8):
    """target: int = локальный порт туннеля (режим с пробросом),
    str = IP ноды (режим --direct, подключение на :22 напрямую)."""
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    host = target if isinstance(target, str) else "127.0.0.1"
    port = 22 if isinstance(target, str) else target
    cli.connect(host, port=port, username=SSH_USER, password=SSH_PASS,
                look_for_keys=False, allow_agent=False,
                timeout=timeout, banner_timeout=timeout, auth_timeout=timeout)
    return cli


def run_cmd(cli, cmd, timeout=20):
    si, so, se = cli.exec_command(cmd, timeout=timeout)
    out = so.read().decode("utf-8", "replace")
    err = se.read().decode("utf-8", "replace")
    rc = si.channel.recv_exit_status()
    return rc, out, err


def active_state(cli, unit, timeout=10):
    rc, out, err = run_cmd(cli, "systemctl is-active %s" % unit, timeout=timeout)
    out = out.strip()
    return out.splitlines()[-1] if out else "?"


def probe_role(cli, timeout=8):
    """Read-only: replica-set stateStr of this node's mongod (PRIMARY/...).

    Returns None when mongod is down, unreachable or the answer is unknown;
    never raises (a slow/failed probe must not fail the whole node check).
    """
    js = (
        'try{var h=db.hello();var s=rs.status();'
        'var me=s.members.filter(function(m){return m.name===h.me;})[0];'
        'print("ROLE="+(me?me.stateStr:"NO_SELF"));}'
        'catch(e){print("ROLE=ERR:"+e);}')
    try:
        rc, out, err = run_cmd(
            cli,
            "mongosh -u %s -p %s --authenticationDatabase admin"
            " --quiet --eval '%s' 2>/dev/null" % (MONGO_USER, MONGO_PASS, js),
            timeout=timeout)
        for line in reversed(out.strip().splitlines()):
            if line.startswith("ROLE="):
                v = line.partition("=")[2].strip()
                if v and not v.startswith("ERR") and v != "NO_SELF":
                    return v
                return None
    except Exception:
        pass
    return None


def check_node(n):
    res = {"label": n["label"], "ok": False, "error": "", "units": {}}
    try:
        cli = ssh_connect(n["ip"] if DIRECT else n["lport"])
    except Exception as e:
        res["error"] = repr(e)
        return res
    try:
        chk = 'for u in %s; do echo "$u=$(systemctl is-active $u)"; done' % " ".join(n["units"])
        rc, out, err = run_cmd(cli, chk, timeout=15)
        states = {}
        for line in out.splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                states[k.strip().replace(".service", "")] = v.strip()
        missing = [u for u in n["units"] if u not in states]
        if missing and not states:
            res["error"] = (err.strip() or out.strip() or "no output")[:300]
        elif missing:
            res["error"] = "missing states: " + ", ".join(missing)
        res["units"] = states
        res["ok"] = not missing
        if states.get("mongod") == "active":
            res["role"] = probe_role(cli)   # e.g. PRIMARY / SECONDARY
    except Exception as e:
        res["error"] = repr(e)
    finally:
        cli.close()
    return res


def _cpu_busy(a, b):
    """CPU%% из двух снимков строки `cpu` /proc/stat (дельта за sleep 1)."""
    try:
        fa = [int(x) for x in a.split()[1:9]]
        fb = [int(x) for x in b.split()[1:9]]
        if len(fa) < 5 or len(fb) < 5:
            return None
        dt = sum(fb) - sum(fa)
        if dt <= 0:
            return None
        di = (fb[3] + fb[4]) - (fa[3] + fa[4])   # idle + iowait
        return round(max(0.0, min(100.0, (1.0 - di / float(dt)) * 100.0)), 1)
    except Exception:
        return None


def probe_load(cli, timeout=15):
    """Read-only: load average, CPU%% за последнюю секунду, память.

    Одна команда на всё (sleep 1 внутри нужен для дельты /proc/stat).
    Возвращает dict либо None; сбой нагрузки НЕ должен ломать статус ноды.
    """
    cmd = ("echo L=$(cut -d' ' -f1-3 /proc/loadavg); "
           "echo N=$(nproc); "
           "A=$(grep '^cpu ' /proc/stat); sleep 1; B=$(grep '^cpu ' /proc/stat); "
           "echo A=$A; echo B=$B; "
           "free -m | awk '/^Mem:/{av=($7==\"\"?$4:$7); "
           "print \"M=\" $3 \",\" $2 \",\" av}'")
    try:
        rc, out, err = run_cmd(cli, cmd, timeout=timeout)
        d = {}
        for line in out.splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                d[k.strip()] = v.strip()
        l = d.get("L", "").split()
        m = d.get("M", "").split(",")
        if len(l) < 3 or len(m) < 3:
            return None
        used, total, avail = int(m[0]), int(m[1]), int(m[2])
        cores = int(d.get("N") or 0)
        if not cores or not total:
            return None
        pct = (total - avail) * 100.0 / total if total else 0.0
        return {"l1": float(l[0]), "l5": float(l[1]), "l15": float(l[2]),
                "cores": cores,
                "cpu": _cpu_busy(d.get("A", ""), d.get("B", "")),
                "mem_used": used, "mem_total": total,
                "mem_pct": round(pct, 1)}
    except Exception:
        return None


def probe_extra(cli, wt=False, timeout=8):
    """Карточки с флагом extra: диски (df -PT), I/O корня (дельта /proc/diskstats,
    как iostat — код не зависит от sysstat; сам iostat на стенде с 05.11) + кэш WiredTiger монги.

    Только чтение; таймауты малы (8 с) — висящий хост не должен ронять
    карточку целиком, сбой вернёт пустые поля. wt=True — только когда
    mongod активен.
    """
    res = {"disk": [], "io": None, "wt": None}
    rootfs = ""
    try:
        rc, out, err = run_cmd(cli, "df -PT 2>/dev/null", timeout=timeout)
        for line in out.splitlines()[1:]:
            p = line.split()
            if len(p) < 7 or not p[0].startswith("/dev/"):
                continue
            if p[1] not in ("ext2", "ext3", "ext4", "xfs", "btrfs", "zfs"):
                continue
            if p[6].startswith(("/boot", "/snap", "/efi")):
                continue
            try:
                size, used, pct = int(p[2]), int(p[3]), int(p[5].rstrip("%"))
            except ValueError:
                continue
            if p[6] == "/":
                rootfs = p[0]
            res["disk"].append({"mount": p[6],
                                "size_gb": round(size / 1048576.0, 1),
                                "used_gb": round(used / 1048576.0, 1),
                                "pct": pct})
        res["disk"] = sorted(res["disk"], key=lambda m: -m["size_gb"])[:3]
    except Exception:
        pass
    # I/O корня: дельта /proc/diskstats за ~1 с (работает и без iostat;
    # сам sysstat/iostat появился на стенде 05.11, apt-mark hold)
    if rootfs:
        try:
            cmd = ("echo ROOTDEV=$(basename $(readlink -f '%s')); "
                   "echo U1=$(cut -d' ' -f1 /proc/uptime); "
                   "echo ---DA; cat /proc/diskstats; sleep 1; "
                   "echo U2=$(cut -d' ' -f1 /proc/uptime); "
                   "echo ---DB; cat /proc/diskstats") % rootfs
            rc, out, err = run_cmd(cli, cmd, timeout=timeout + 4)
            dev, sec, t1, t2 = "", None, 0.0, 0.0
            snap = {"A": {}, "B": {}}
            for line in out.splitlines():
                if line.startswith("ROOTDEV="):
                    dev = line.partition("=")[2].strip()
                elif line.startswith("U1="):
                    t1 = float(line[3:])
                elif line.startswith("U2="):
                    t2 = float(line[3:])
                elif line.startswith("---DA"):
                    sec = "A"
                elif line.startswith("---DB"):
                    sec = "B"
                elif sec and len(line.split()) >= 14:
                    p = line.split()
                    snap[sec][p[2]] = [int(x) for x in p[3:14]]
            a, b = snap["A"].get(dev), snap["B"].get(dev)
            if a and b and t2 > t1:
                t = t2 - t1
                d = [max(0, y - x) for x, y in zip(a, b)]
                res["io"] = {
                    "rs": round(d[0] / t, 1), "ws": round(d[4] / t, 1),
                    "rmb": round(d[2] * 512.0 / 1048576.0 / t, 2),
                    "wmb": round(d[6] * 512.0 / 1048576.0 / t, 2),
                    "util": round(max(0.0, min(100.0, d[9] / t / 10.0)), 1)}
        except Exception:
            pass
    if wt:
        js = ('try{var c=db.serverStatus().wiredTiger.cache;'
              'print("WTC="+c["bytes currently in the cache"]+","+'
              'c["maximum bytes configured"]);}catch(e){print("WTC=ERR");}')
        try:
            rc, out, err = run_cmd(
                cli,
                "mongosh -u %s -p %s --authenticationDatabase admin"
                " --quiet --eval '%s' 2>/dev/null" % (MONGO_USER, MONGO_PASS, js),
                timeout=timeout)
            for line in reversed(out.strip().splitlines()):
                if not line.startswith("WTC="):
                    continue
                a = line.partition("=")[2].split(",")
                if len(a) == 2:
                    cur, mx = int(a[0]), int(a[1])
                    if mx > 0:
                        res["wt"] = {"used": cur, "max": mx,
                                     "pct": round(cur * 100.0 / mx, 1)}
                break
        except Exception:
            pass
    return res


def probe_all():
    results = [None] * len(NODES)

    def worker(i, n):
        results[i] = check_node(n)

    threads = [threading.Thread(target=worker, args=(i, n))
               for i, n in enumerate(NODES)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return [r if r is not None
            else {"label": n["label"], "ok": False, "error": "probe timeout", "units": {}}
            for r, n in zip(results, NODES)]


def get_status():
    last_probe_ts[0] = time.time()
    up = ensure_tunnel()
    results = probe_all()
    if up and not any(r["ok"] for r in results) and not DIRECT:
        log("all nodes failed -> respawning tunnel once")
        up = ensure_tunnel(force=True)
        results = probe_all()
    record_states(results)
    return {"ts": time.strftime("%H:%M:%S"),
            "tunnel": "up" if up else "down",
            "nodes": results}


# ================= Нагрузочный стенд: туннель и SSH =================

def ensure_ls_tunnel():
    """Туннели стенда 2351-2355 -> .51/.61/.62/.63/.52:22 через lab.

    Не трогает статус-туннель 2333-2336 и тестовый 2222. Поднимает только
    недостающие порты (уже поднятые переиспользует — как у DR).
    В DIRECT-режиме (ноут) туннели не нужны: хосты достижимы напрямую.
    """
    global ls_tunnel_proc
    if DIRECT:
        return True
    need = [p for p in LS_PORTS if not port_listening(p)]
    if not need:
        return True
    with ls_tun_ctl:
        need = [p for p in LS_PORTS if not port_listening(p)]
        if not need:
            return True
        args = ["ssh", "-N", "-o", "ExitOnForwardFailure=yes",
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]
        for p in need:
            args += ["-L", "127.0.0.1:%d:%s:22" % (p, LS_PORTS[p])]
        args += [TUNNEL_HOST]
        try:
            ls_tunnel_proc = subprocess.Popen(args, creationflags=CREATE_NO_WINDOW)
        except Exception as e:
            log("ls tunnel spawn FAIL: %r" % e)
            return False
        for _ in range(15):
            time.sleep(1)
            if ls_tunnel_proc.poll() is not None:
                log("ls tunnel died rc=%s" % ls_tunnel_proc.returncode)
                return False
            if all(port_listening(p) for p in need):
                log("ls tunnel up pid=%d ports=%s" % (ls_tunnel_proc.pid, need))
                return True
        return all(port_listening(p) for p in need)


def ls_connect(lport=None, timeout=20):
    """SSH на хост стенда. lport=None -> .51 (порт 2351)."""
    lp = LS_LPORT if lport is None else lport
    if not ensure_ls_tunnel():
        raise RuntimeError("нет туннеля до стенда (порт %d)" % lp)
    target = LS_PORTS[lp] if DIRECT else lp
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    host = target if isinstance(target, str) else "127.0.0.1"
    port = 22 if isinstance(target, str) else target
    cli.connect(host, port=port, username=SSH_USER, password=SSH_PASS,
                look_for_keys=False, allow_agent=False,
                timeout=timeout, banner_timeout=timeout, auth_timeout=timeout)
    return cli


def ls_run(cmd, timeout=30, lport=None):
    """Одна команда на хост стенда: (rc, stdout, stderr). Соединение закрывается."""
    cli = ls_connect(lport)
    try:
        return run_cmd(cli, cmd, timeout=timeout)
    finally:
        cli.close()


# ================= Нагрузочный стенд: статус (read-only) =================

def ls_status(force=False):
    """Доступность целей и наличие YCSB — только чтение, кэш 20 с."""
    now = time.time()
    if not force and _ls_status_cache["data"] and now - _ls_status_cache["ts"] < 20:
        return _ls_status_cache["data"]
    out = {"ok": False, "error": "", "ycsb": "", "targets": {},
           "procs": [], "ui": "?"}
    # Стрелки НЕ нужны: bash даёт /dev/tcp и nc; проверяем через nc (есть на .51)
    cmd = ("echo YCSB=$(test -x %s/bin/ycsb && echo yes || echo no); "
           "echo UI=$(nc -z -w2 10.228.147.51 8080 && echo up || echo down); "
           "echo T_direct=$(nc -z -w3 10.228.147.61 27017 && echo up || echo down); "
           "echo T_proxy=$(nc -z -w3 10.228.147.62 27018 && echo up || echo down); "
           "pgrep -af 'bin/ycsb [l]oad|bin/ycsb [r]un' | head -3"
           ) % LS_HOME
    try:
        rc, o, e = ls_run(cmd, timeout=30)
        out["ok"] = True
        for line in o.splitlines():
            if line.startswith("YCSB="):
                out["ycsb"] = line.partition("=")[2]
            elif line.startswith("UI="):
                out["ui"] = line.partition("=")[2]
            elif line.startswith("T_"):
                k, _, v = line.partition("=")
                out["targets"][k[2:]] = v
            elif "bin/ycsb" in line:
                out["procs"].append(line.strip())
    except Exception as e:
        out["error"] = repr(e)
    _ls_status_cache.update(ts=now, data=out)
    return out


# ================= Нагрузочный стенд: карточки хостов =================

_ls_cards_cache = {"ts": 0.0, "data": None}
LS_CARDS_TTL = 20          # сек: не дёргаем SSH на каждый тик фронта


def ls_card(h):
    """Карточка одного хоста стенда: юниты + метрики. Только чтение."""
    card = {"label": h["label"], "ip": h["ip"], "hint": h.get("role_hint", ""),
            "ok": False, "error": "", "units": {}, "role": None, "load": None,
            "extra": None}
    if h.get("off"):
        card["error"] = "выключен (VMware — поднимается из панели гипервизора)"
        return card
    try:
        cli = ls_connect(h["lport"])
    except Exception as e:
        card["error"] = repr(e)
        return card
    try:
        units = h.get("units") or []
        if units:
            chk = 'for u in %s; do echo "$u=$(systemctl is-active $u)"; done' \
                  % " ".join(units)
            rc, out, err = run_cmd(cli, chk, timeout=15)
            states = {}
            for line in out.splitlines():
                if "=" in line:
                    k, _, v = line.partition("=")
                    states[k.strip().replace(".service", "")] = v.strip()
            missing = [u for u in units if u not in states]
            if missing and not states:
                card["error"] = (err.strip() or out.strip() or "no output")[:300]
            elif missing:
                card["error"] = "missing states: " + ", ".join(missing)
            card["units"] = states
            card["ok"] = not missing
            if states.get("mongod") == "active":
                card["role"] = probe_role(cli)     # rs0: PRIMARY/SECONDARY
        card["load"] = probe_load(cli)             # sleep 1 внутри — по 1 с/хост
        if h.get("extra"):                         # флаг extra: диски, I/O, кэш WT
            card["extra"] = probe_extra(
                cli, wt=card["units"].get("mongod") == "active")
        if not card["units"] and card["load"]:
            card["ok"] = True      # юнитов нет (не наш случай) — метрики есть
    except Exception as e:
        card["error"] = repr(e)
    finally:
        cli.close()
    return card


def ls_cards(force=False):
    """Карточки всех хостов стенда параллельно; кэш LS_CARDS_TTL сек."""
    now = time.time()
    if not force and _ls_cards_cache["data"] \
            and now - _ls_cards_cache["ts"] < LS_CARDS_TTL:
        return _ls_cards_cache["data"]
    results = [None] * len(LS_HOSTS)

    def worker(i, h):
        results[i] = ls_card(h)

    threads = [threading.Thread(target=worker, args=(i, h))
               for i, h in enumerate(LS_HOSTS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    cards = [r if r is not None else
             {"label": h["label"], "ip": h["ip"], "hint": h.get("role_hint", ""),
              "ok": False, "error": "probe timeout", "units": {},
              "role": None, "load": None}
             for r, h in zip(results, LS_HOSTS)]
    data = {"ts": time.strftime("%H:%M:%S"), "cards": cards}
    _ls_cards_cache.update(ts=now, data=data)
    return data


# ================= Нагрузочный стенд: запуск =================

def ls_snapshot():
    d = dict(LS)
    if d.get("started_ts") and d["state"] in ("running", "starting"):
        d["elapsed_s"] = int(time.time() - d["started_ts"])
    return d


def ls_tail(lines=80):
    """Хвост ЛОКАЛЬНОГО лога прогона (читается без SSH — виден всегда)."""
    try:
        if not os.path.exists(LS_OUT):
            return ""
        with open(LS_OUT, "r", encoding="utf-8", errors="replace") as f:
            data = f.read()
        parts = data.splitlines()
        return "\n".join(parts[-lines:])
    except Exception as e:
        return "--- лог недоступен: %r ---" % e


def ls_start(mode, target, workload, threads, records):
    if mode not in ("load", "run"):
        return {"ok": False, "error": "режим: load|run"}
    if target not in LS_TARGETS:
        return {"ok": False, "error": "цель: direct|proxy"}
    if workload not in LS_WORKLOADS:
        return {"ok": False, "error": "workload не в белом списке"}
    try:
        threads = max(1, min(128, int(threads)))
        records = max(1, int(records))
    except Exception:
        return {"ok": False, "error": "threads/records — числа"}
    with ls_ctl:
        if LS["state"] in ("starting", "running"):
            return {"ok": False, "error": "нагрузка уже выполняется"}
        LS.update({"state": "starting", "mode": mode, "target": target,
                   "workload": workload, "threads": threads, "records": records,
                   "started": time.strftime("%H:%M:%S"),
                   "started_ts": time.time(), "ended": None,
                   "summary": "", "error": ""})
    log("LS start: %s %s %s threads=%d records=%d"
        % (mode, target, workload, threads, records))
    threading.Thread(target=_ls_worker,
                     args=(mode, target, workload, threads, records),
                     daemon=True).start()
    return {"ok": True}


def _ls_worker(mode, target, workload, threads, records):
    """YCSB на .51 в foreground; stdout+stderr -> локальный LS_OUT (построчно).

    Схема как у tests/dr: одно SSH-соединение, вывод виден в реальном времени
    и переживает обрыв туннеля (файл локальный). Таймаут 20 минут.
    """
    uri = "mongodb://%s:%s@%s/ycsb?authSource=admin&w=1" % (
        CREDS["mongo_user"], CREDS["mongo_pass"], LS_TARGETS[target])
    # Дословно из YCSB_SETUP.md; -P абсолютным, чтобы не зависеть от cwd.
    cmd = "%s/bin/ycsb %s mongodb -s -P %s/workloads/%s -threads %d " \
          "-p %s -p mongodb.database=ycsb -p table=usertable " \
          "-p recordcount=%d" % (LS_HOME, mode, LS_HOME, workload,
                                 threads, shlex.quote("mongodb.url=" + uri),
                                 records)
    if mode == "run":
        cmd += " -p operationcount=%d" % records

    cli = None
    try:
        cli = ls_connect()
        si, so, se = cli.exec_command("cd %s && %s" % (LS_HOME, cmd),
                                      timeout=1200)
        chan = so.channel
        chan.settimeout(1.0)
        with open(LS_OUT, "w", encoding="utf-8", errors="replace") as fo:
            fo.write("$ %s\n\n" % cmd)
            fo.flush()
            with ls_ctl:
                LS["state"] = "running"
            deadline = time.time() + 1200     # 20 минут — жёсткий потолок
            buf = bytearray()
            while True:
                if chan.recv_ready():
                    chunk = chan.recv(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    fo.write(chunk.decode("utf-8", "replace"))
                    fo.flush()
                elif chan.recv_stderr_ready():
                    chunk = chan.stderr.recv(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    fo.write(chunk.decode("utf-8", "replace"))
                    fo.flush()
                elif chan.exit_status_ready():
                    # дочитать остаток
                    while chan.recv_ready():
                        c2 = chan.recv(65536)
                        if not c2:
                            break
                        fo.write(c2.decode("utf-8", "replace"))
                    while chan.recv_stderr_ready():
                        c2 = chan.stderr.recv(65536)
                        if not c2:
                            break
                        fo.write(c2.decode("utf-8", "replace"))
                    break
                else:
                    time.sleep(0.4)
                if time.time() > deadline:
                    with ls_ctl:
                        LS.update({"state": "error",
                                   "ended": time.strftime("%H:%M:%S"),
                                   "error": "таймаут 20 минут — прогон прерван"})
                    log("LS worker: timeout 20min")
                    try:
                        chan.send(b"\x03")     # Ctrl-C удалённой стороне
                    except Exception:
                        pass
                    return
            rc = chan.recv_exit_status()
        text = buf.decode("utf-8", "replace")
        summary = _ls_summary(text)
        with ls_ctl:
            LS.update({"state": "done", "ended": time.strftime("%H:%M:%S"),
                       "summary": summary,
                       "error": "" if rc == 0 else ("YCSB rc=%s" % rc)})
        log("LS done: rc=%s %s" % (rc, summary))
    except Exception as ex:
        with ls_ctl:
            LS.update({"state": "error", "ended": time.strftime("%H:%M:%S"),
                       "error": repr(ex)})
        log("LS worker FAIL: %r" % ex)
    finally:
        if cli is not None:
            try:
                cli.close()
            except Exception:
                pass


def _ls_summary(text):
    """[[OVERALL], RunTime(ms), X] и Throughput из финального хвоста."""
    out = []
    for key in ("RunTime(ms)", "Throughput(ops/sec)"):
        m = re.search(r"\[OVERALL\], %s, ([\d.eE+-]+)"
                      % re.escape(key), text)
        if m:
            out.append("%s=%s" % (key.split("(")[0], m.group(1)))
    return ", ".join(out)


def ls_stop():
    with ls_ctl:
        if LS["state"] not in ("starting", "running"):
            return {"ok": False, "error": "нагрузка не запущена"}
        LS["state"] = "stopping"
    log("LS stop requested")
    threading.Thread(target=_ls_stop_worker, daemon=True).start()
    return {"ok": True}


def _ls_stop_worker():
    try:
        # pkill по маске процесса; [l]/[r] — чтобы не убить собственную оболочку
        rc, o, e = ls_run(
            "pkill -f 'bin/ycsb [l]oad|bin/ycsb [r]un' 2>/dev/null; sleep 1; "
            "echo LEFT=$(pgrep -cf 'bin/ycsb [l]oad|bin/ycsb [r]un' || true)",
            timeout=30)
        left = o.strip()
        # воркер сам перейдёт в done/error по recv_exit_status — ждём до 15 с
        for _ in range(15):
            time.sleep(1)
            with ls_ctl:
                if LS["state"] not in ("stopping", "running"):
                    break
        with ls_ctl:
            if LS["state"] in ("stopping", "running"):
                LS.update({"state": "done", "ended": time.strftime("%H:%M:%S"),
                           "summary": "остановлено вручную", "error": ""})
        log("LS stopped (%s)" % left.replace("\n", " "))
    except Exception as ex:
        with ls_ctl:
            LS.update({"state": "error", "ended": time.strftime("%H:%M:%S"),
                       "error": repr(ex)})
        log("LS stop FAIL: %r" % ex)


ACTIONS = ("restart", "start", "stop", "reset-failed")
# terminal state that counts as success for each action
EXPECTED = {"restart": "active", "start": "active", "stop": "inactive",
            # systemctl reset-failed: failed -> inactive (флаг отказа снят)
            "reset-failed": "inactive"}


def do_action(label, unit, action):
    if not action_lock.acquire(blocking=False):
        return {"ok": False, "error": "another action in progress"}
    try:
        n = BY_LABEL.get(label)
        stand = None
        if n is None:
            # хост стенда (вкладка «Нагрузка») — свой туннель, свои юниты
            stand = next((h for h in LS_HOSTS if h["label"] == label), None)
            if stand is None or stand.get("off") \
                    or unit not in (stand.get("units") or []):
                return {"ok": False, "error": "unknown target"}
            with ls_ctl:
                if LS["state"] in ("starting", "running", "stopping"):
                    return {"ok": False,
                            "error": "идёт прогон YCSB — действия на стенде "
                                     "заблокированы до его конца"}
        elif unit not in n["units"]:
            return {"ok": False, "error": "unknown target"}
        if action not in ACTIONS:
            return {"ok": False, "error": "unknown action"}
        if stand is None:
            if not ensure_tunnel():
                return {"ok": False, "error": "tunnel down"}
        elif not ensure_ls_tunnel():
            return {"ok": False, "error": "стенд-туннель (2351-2355) не поднялся"}
        try:
            if stand is None:
                cli = ssh_connect(n["ip"] if DIRECT else n["lport"], timeout=10)
            else:
                cli = ls_connect(stand["lport"], timeout=10)
        except Exception as e:
            return {"ok": False, "error": "connect: %r" % e}
        try:
            pre = active_state(cli, unit)
            t0 = time.time()
            si, so, se = cli.exec_command(
                "sudo -S -p '' systemctl %s %s" % (action, unit), timeout=60)
            si.write(SSH_PASS + "\n")
            si.flush()
            out = so.read().decode("utf-8", "replace")
            err = se.read().decode("utf-8", "replace")
            rc = si.channel.recv_exit_status()
            want = EXPECTED[action]
            post = "?"
            for _ in range(30):
                post = active_state(cli, unit)
                if post == want:
                    break
                time.sleep(1)
            took = round(time.time() - t0, 1)
            r, st, _e = run_cmd(
                cli, "systemctl status --no-pager -l -n 8 %s" % unit, timeout=15)
            ok = (rc == 0 and post == want)
            log("ACTION %s %s/%s%s -> ok=%s rc=%d pre=%s post=%s %.1fs"
                % (action, label, unit, " [stand]" if stand else "",
                   ok, rc, pre, post, took))
            if stand:
                # карточка должна сразу показать новое состояние
                _ls_cards_cache.update(ts=0.0, data=None)
            return {"ok": ok, "action": action, "pre": pre, "post": post,
                    "rc": rc, "took_s": took, "stderr": err.strip(),
                    "stdout": out.strip(), "status": st.strip()}
        finally:
            cli.close()
    finally:
        action_lock.release()


def tests_snapshot():
    d = dict(TESTS)
    if d.get("state") == "running" and d.get("started_ts"):
        d["elapsed_s"] = int(time.time() - d["started_ts"])
    return d


def parse_tests_log():
    with open(RUNNER_LOG, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    summary = re.findall(r"(?m)^__SUMMARY_\w+=.*$", text)[:4]
    tail = ""
    for m in re.finditer(r"(?m)^.*\b\d+ (?:failed|passed).+ in \d+\.\d+s.*$", text):
        tail = m.group(0).strip()
    pytest_rc = None
    m = re.search(r"(?m)^__SUMMARY_PYTEST_RC=(\S+)", text)
    if m:
        v = m.group(1)
        pytest_rc = int(v) if v.isdigit() else v
    # FAILED/ERROR берём только из short summary pytest - вывод самих тестов
    # может содержать эти слова и попадать в счётчик ошибочно:
    pos = text.rfind("short test summary info")
    seg = text[pos:] if pos >= 0 else ""
    failed = []
    for m in re.finditer(r"(?m)^(?:FAILED|ERROR) (.+)$", seg):
        tid, sep, err = m.group(1).strip().partition(" - ")
        failed.append({"test": tid.strip(),
                       "err": (err.strip()[:400] if sep else "")})
    return {"summary": summary, "tail": tail, "pytest_rc": pytest_rc,
            "failed": failed}


def start_tests():
    with tests_ctl:
        if not os.path.exists(RUNNER):
            return {"ok": False, "error": "run_tests.py не найден: %s" % RUNNER}
        if TESTS["state"] == "running":
            return {"ok": False, "error": "already running"}
        if DR["state"] == "running":
            return {"ok": False, "error": "идёт dr_easy (сценарий кластера)"}
        if E2E["state"] == "running":
            return {"ok": False, "error": "идёт E2E ТК-СКЗ-001"}
        if RK["state"] == "running":
            return {"ok": False, "error": "идёт ТК-РКВ-007"}
        if UNLOCK["state"] == "running":
            return {"ok": False, "error": "идёт разблокировка БД"}
        TESTS.update({"state": "running", "started": time.strftime("%H:%M:%S"),
                      "started_ts": time.time(), "ended": None, "rc": None,
                      "pytest_rc": None, "summary": [], "tail": "",
                      "failed": [], "error": ""})
    log("TESTS start requested")
    threading.Thread(target=tests_worker, daemon=True).start()
    return {"ok": True}


def tests_worker():
    tp = None
    try:
        if not DIRECT:
            # stale 2222 = our artifact (same rule as the /tests command):
            # only an ssh.exe listener is touched, a foreign one is left alone
            ps = ("$c=Get-NetTCPConnection -LocalPort 2222 -State Listen "
                  "-ErrorAction SilentlyContinue; if($c){$c.OwningProcess|"
                  "Select-Object -Unique|%"
                  "{if((Get-Process -Id $_ -ErrorAction SilentlyContinue)"
                  ".ProcessName -eq 'ssh'){Stop-Process -Id $_ -Force}}}")
            subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, timeout=15)
            time.sleep(0.5)
            tp = subprocess.Popen(
                ["ssh", "-N", "-o", "ExitOnForwardFailure=yes",
                 "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                 "-L", "127.0.0.1:%d:%s:22" % (TEST_LPORT, TEST_DEV02), "lab"],
                creationflags=CREATE_NO_WINDOW)
            time.sleep(4)
            if tp.poll() is not None:
                raise RuntimeError("test tunnel died at start (rc=%s)"
                                   % tp.returncode)
            log("TESTS tunnel up pid=%d" % tp.pid)
        else:
            log("TESTS: режим --direct, туннель не нужен")
        mtime0 = os.path.getmtime(RUNNER_LOG) if os.path.exists(RUNNER_LOG) else 0
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        if DIRECT:
            env["SVCBOARD_DIRECT"] = "1"
        with open(RUNNER_OUT, "w", encoding="utf-8", errors="replace") as fo:
            rc = subprocess.call([PYTHON, RUNNER], cwd=SSH_LAB,
                                 stdout=fo, stderr=subprocess.STDOUT, env=env)
        TESTS["rc"] = rc
        if os.path.exists(RUNNER_LOG) and os.path.getmtime(RUNNER_LOG) > mtime0:
            parsed = parse_tests_log()
            if parsed.get("summary"):
                TESTS.update(parsed)
            else:
                TESTS["error"] = "no summary in log (see tests-runner.out)"
        else:
            TESTS["error"] = "log not updated (runner died early? see tests-runner.out)"
    except Exception as e:
        TESTS["error"] = repr(e)
        log("TESTS worker FAIL: %r" % e)
    finally:
        if tp is not None and tp.poll() is None:
            try:
                tp.kill()
            except Exception:
                pass
        TESTS["ended"] = time.strftime("%H:%M:%S")
        TESTS["state"] = "done"
        log("TESTS done: rc=%s pytest_rc=%s error=%s"
            % (TESTS.get("rc"), TESTS.get("pytest_rc"),
               TESTS.get("error") or "-"))
        tests_hist_add({"epoch": TESTS.get("started_ts") or time.time(),
                        "started": TESTS.get("started"),
                        "ended": TESTS.get("ended"),
                        "rc": TESTS.get("rc"),
                        "pytest_rc": TESTS.get("pytest_rc"),
                        "summary": TESTS.get("summary") or [],
                        "tail": TESTS.get("tail") or "",
                        "failed": TESTS.get("failed") or [],
                        "error": TESTS.get("error") or ""})


# История прогонов автотестов (вкладка «Тесты»): tests_worker дописывает
# запись после каждого прогона; файл рядом с историей статусов.
TESTS_HIST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "tests-history.json")
TESTS_HIST_CAP = 50
TESTS_HIST = []                  # новые сверху
tests_hist_lock = threading.Lock()


def load_tests_hist():
    try:
        with open(TESTS_HIST_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            TESTS_HIST[:] = data[:TESTS_HIST_CAP]
            log("tests history loaded: %d runs" % len(TESTS_HIST))
    except Exception:
        pass


def tests_hist_add(rec):
    """Новый прогон — в начало списка и на диск (перезапуск сохраняет)."""
    try:
        with tests_hist_lock:
            TESTS_HIST.insert(0, rec)
            del TESTS_HIST[TESTS_HIST_CAP:]
            with open(TESTS_HIST_PATH, "w", encoding="utf-8") as f:
                json.dump(TESTS_HIST, f, ensure_ascii=False, indent=1)
    except Exception as e:
        log("tests history save FAIL: %r" % e)


def tests_hist_fail_count():
    """Сколько тестов упало в последнем прогоне (0 = зелёное/нет данных)."""
    if not TESTS_HIST:
        return 0
    last = TESTS_HIST[0]
    if last.get("error") or last.get("pytest_rc") in (0, None):
        return 0
    return len(last.get("failed") or []) or 1


load_tests_hist()


def dr_snapshot():
    d = dict(DR)
    if d.get("state") == "running" and d.get("started_ts"):
        d["elapsed_s"] = int(time.time() - d["started_ts"])
    return d


def dr_out_tail(lines=200):
    """Дословный вывод последнего запуска dr_easy (последние N строк)."""
    try:
        with open(DR_OUT, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def start_dr(mode, backup):
    """Запуск сценария. Никогда не выполняется сам - только по POST с
    подтверждением из UI (клик = явное согласие на разрушение данных)."""
    if not os.path.exists(DR_EASY):
        return {"ok": False, "error": "dr_easy.py не найден: %s" % DR_EASY}
    if mode not in DR_MODE_PORTS:
        return {"ok": False, "error": "mode должен быть fresh или restore"}
    backup = (backup or "").strip()
    if mode == "restore":
        if not backup:
            return {"ok": False, "error": "для restore нужно имя бэкапа"}
        if not DR_NAME_RE.match(backup):
            return {"ok": False, "error": "недопустимое имя бэкапа"}
    else:
        backup = None
    with dr_ctl:
        if DR["state"] == "running":
            return {"ok": False, "error": "dr_easy уже выполняется"}
        if E2E["state"] == "running":
            return {"ok": False, "error": "идёт E2E ТК-СКЗ-001"}
        if RK["state"] == "running":
            return {"ok": False, "error": "идёт ТК-РКВ-007"}
        if UNLOCK["state"] == "running":
            return {"ok": False, "error": "идёт разблокировка БД"}
        if TESTS["state"] == "running":
            return {"ok": False, "error": "идут автотесты — дождитесь их конца"}
        DR.update({"state": "running", "mode": mode, "backup": backup,
                   "started": time.strftime("%H:%M:%S"),
                   "started_ts": time.time(), "ended": None, "rc": None,
                   "error": "", "tunnels": ""})
    log("DR start requested: %s%s"
        % (mode, (" " + backup) if backup else ""))
    threading.Thread(target=dr_worker, args=(mode, backup),
                     daemon=True).start()
    return {"ok": True}


def dr_worker(mode, backup):
    tp = None
    try:
        if DIRECT:
            DR["tunnels"] = "direct"
            log("DR: режим --direct, туннели не нужны")
        else:
            need = DR_MODE_PORTS[mode]
            have = [p for p in need if port_listening(p)]
            miss = [p for p in need if p not in have]
            DR["tunnels"] = "reused" if not miss else "own"
            if have:
                log("DR: туннельные порты уже подняты, использую: %s" % have)
            if miss:
                args = ["ssh", "-N", "-o", "ExitOnForwardFailure=yes",
                        "-o", "ServerAliveInterval=15",
                        "-o", "ServerAliveCountMax=3"]
                for p in miss:
                    args += ["-L", "127.0.0.1:%d:%s:22" % (p, DR_PORTS[p])]
                args += [TUNNEL_HOST]
                tp = subprocess.Popen(args, creationflags=CREATE_NO_WINDOW)
                for _ in range(12):
                    time.sleep(1)
                    if tp.poll() is not None:
                        raise RuntimeError(
                            "др-туннель умер на старте (rc=%s) — порт занят "
                            "старым процессом?" % tp.returncode)
                    if all(port_listening(p) for p in miss):
                        break
                if not all(port_listening(p) for p in miss):
                    raise RuntimeError("др-туннели не поднялись: %s" % miss)
                log("DR tunnel up pid=%d ports=%s" % (tp.pid, miss))
        cmd = [PYTHON, DR_EASY, mode] + ([backup] if backup else [])
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        if DIRECT:
            env["SVCBOARD_DIRECT"] = "1"
        with open(DR_OUT, "w", encoding="utf-8", errors="replace") as fo:
            fo.write("$ %s\n\n" % " ".join(cmd))
            fo.flush()
            r = subprocess.run(cmd, cwd=SSH_LAB, stdout=fo,
                               stderr=subprocess.STDOUT, env=env,
                               timeout=2100)
        DR["rc"] = r.returncode
    except subprocess.TimeoutExpired:
        DR["error"] = "таймаут 35 минут — процесс прерван"
        log("DR worker: timeout 35min")
    except Exception as e:
        DR["error"] = repr(e)
        log("DR worker FAIL: %r" % e)
    finally:
        if tp is not None and tp.poll() is None:
            try:
                tp.kill()
            except Exception:
                pass
        DR["ended"] = time.strftime("%H:%M:%S")
        DR["state"] = "done"
        log("DR done: mode=%s rc=%s error=%s"
            % (DR.get("mode"), DR.get("rc"), DR.get("error") or "-"))


def e2e_snapshot():
    d = dict(E2E)
    if d.get("state") == "running" and d.get("started_ts"):
        d["elapsed_s"] = int(time.time() - d["started_ts"])
    return d


def parse_e2e_out():
    """__SUMMARY_* и __Mn_* маркеры из e2e-test.out (формат run_tests.py)."""
    try:
        with open(E2E_OUT, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception:
        return {}
    summary = re.findall(r"(?m)^__SUMMARY_\w+=.*$", text)[:6]
    marks = re.findall(r"(?m)^__M\d+_\w+=.*$", text)
    result = None
    m = re.search(r"(?m)^__SUMMARY_RESULT=(\S+)", text)
    if m:
        result = m.group(1)
    return {"summary": summary, "marks": marks, "result": result}


def start_e2e():
    with e2e_ctl:
        if not os.path.exists(E2E_TEST):
            return {"ok": False, "error": "e2e_test.py не найден: %s" % E2E_TEST}
        if E2E["state"] == "running":
            return {"ok": False, "error": "e2e_test уже выполняется"}
        if TESTS["state"] == "running":
            return {"ok": False, "error": "идут автотесты dev-02"}
        if DR["state"] == "running":
            return {"ok": False, "error": "идёт dr_easy (сценарий кластера)"}
        if RK["state"] == "running":
            return {"ok": False, "error": "идёт ТК-РКВ-007"}
        if UNLOCK["state"] == "running":
            return {"ok": False, "error": "идёт разблокировка БД"}
        E2E.update({"state": "running", "started": time.strftime("%H:%M:%S"),
                    "started_ts": time.time(), "ended": None, "rc": None,
                    "result": None, "summary": [], "error": ""})
    log("E2E start requested")
    threading.Thread(target=e2e_worker, daemon=True).start()
    return {"ok": True}


def e2e_worker():
    tp = None
    try:
        if DIRECT:
            log("E2E: режим --direct, туннели не нужны")
        else:
            need = list(DR_PORTS.keys())[:4]      # 2242-2245: ноды 22/23/24/57
            have = [p for p in need if port_listening(p)]
            miss = [p for p in need if p not in have]
            if miss:
                args = ["ssh", "-N", "-o", "ExitOnForwardFailure=yes",
                        "-o", "ServerAliveInterval=15",
                        "-o", "ServerAliveCountMax=3"]
                for p in miss:
                    args += ["-L", "127.0.0.1:%d:%s:22" % (p, DR_PORTS[p])]
                args += [TUNNEL_HOST]
                tp = subprocess.Popen(args, creationflags=CREATE_NO_WINDOW)
                for _ in range(12):
                    time.sleep(1)
                    if tp.poll() is not None:
                        raise RuntimeError("e2e-туннель умер на старте (rc=%s)"
                                           % tp.returncode)
                    if all(port_listening(p) for p in miss):
                        break
                if not all(port_listening(p) for p in miss):
                    raise RuntimeError("e2e-туннели не поднялись: %s" % miss)
                log("E2E tunnel up pid=%d ports=%s" % (tp.pid, miss))
            else:
                log("E2E: туннельные порты уже подняты: %s" % have)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        if DIRECT:
            env["SVCBOARD_DIRECT"] = "1"
        cmd = [PYTHON, E2E_TEST]
        with open(E2E_OUT, "w", encoding="utf-8", errors="replace") as fo:
            fo.write("$ %s\n\n" % " ".join(cmd))
            fo.flush()
            r = subprocess.run(cmd, cwd=SSH_LAB, stdout=fo,
                               stderr=subprocess.STDOUT, env=env,
                               timeout=E2E_TIMEOUT)
        E2E["rc"] = r.returncode
        parsed = parse_e2e_out()
        if parsed:
            E2E.update(parsed)
    except subprocess.TimeoutExpired:
        E2E["error"] = "таймаут %d мин — процесс прерван" % (E2E_TIMEOUT // 60)
        log("E2E worker: timeout %ds" % E2E_TIMEOUT)
    except Exception as e:
        E2E["error"] = repr(e)
        log("E2E worker FAIL: %r" % e)
    finally:
        if tp is not None and tp.poll() is None:
            try:
                tp.kill()
            except Exception:
                pass
        E2E["ended"] = time.strftime("%H:%M:%S")
        E2E["state"] = "done"
        log("E2E done: rc=%s result=%s error=%s"
            % (E2E.get("rc"), E2E.get("result"), E2E.get("error") or "-"))


def rk_snapshot():
    d = dict(RK)
    if d.get("state") == "running" and d.get("started_ts"):
        d["elapsed_s"] = int(time.time() - d["started_ts"])
    return d


def parse_rk_out():
    """__SUMMARY_* маркеры из dr-rkv007.out (формат dr_rkv007.py)."""
    try:
        with open(RK_OUT, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception:
        return {}
    summary = re.findall(r"(?m)^__SUMMARY_\w+=.*$", text)[:8]
    marks = re.findall(r"(?m)^__M\d+_\w+=.*$", text)
    result = None
    m = re.search(r"(?m)^__SUMMARY_RESULT=(\S+)", text)
    if m:
        result = m.group(1)
    return {"summary": summary, "marks": marks, "result": result}


def start_rk(mode, backup):
    """ТК-РКВ-007: fresh = новый кластер, restore = + восстановление
    из инкрементального бэкапа (пустое имя = последний incremental)."""
    with rk_ctl:
        if not os.path.exists(RK_TEST):
            return {"ok": False, "error": "dr_rkv007.py не найден: %s" % RK_TEST}
        if mode not in ("fresh", "restore"):
            return {"ok": False, "error": "mode должен быть fresh или restore"}
        if RK["state"] == "running":
            return {"ok": False, "error": "ТК-РКВ-007 уже выполняется"}
        if UNLOCK["state"] == "running":
            return {"ok": False, "error": "идёт разблокировка БД"}
        if TESTS["state"] == "running":
            return {"ok": False, "error": "идут автотесты dev-02"}
        if DR["state"] == "running":
            return {"ok": False, "error": "идёт dr_easy (сценарий кластера)"}
        if E2E["state"] == "running":
            return {"ok": False, "error": "идёт E2E ТК-СКЗ-001"}
        backup = (backup or "").strip()
        RK.update({"state": "running", "mode": mode, "backup": backup,
                   "started": time.strftime("%H:%M:%S"),
                   "started_ts": time.time(), "ended": None, "rc": None,
                   "result": None, "summary": [], "error": ""})
    log("ТК-РКВ-007 start requested: %s %s" % (mode, backup or "(auto)"))
    threading.Thread(target=rk_worker, daemon=True).start()
    return {"ok": True}


def rk_worker():
    tp = None
    try:
        if DIRECT:
            log("ТК-РКВ-007: режим --direct, туннели не нужны")
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        if DIRECT:
            env["SVCBOARD_DIRECT"] = "1"
        cmd = [PYTHON, RK_TEST, RK["mode"]]
        if RK.get("backup"):
            cmd.append(RK["backup"])
        with open(RK_OUT, "w", encoding="utf-8", errors="replace") as fo:
            fo.write("$ %s\n\n" % " ".join(cmd))
            fo.flush()
            r = subprocess.run(cmd, cwd=SSH_LAB, stdout=fo,
                               stderr=subprocess.STDOUT, env=env,
                               timeout=RK_TIMEOUT)
        RK["rc"] = r.returncode
        parsed = parse_rk_out()
        if parsed:
            RK.update(parsed)
    except subprocess.TimeoutExpired:
        RK["error"] = "таймаут %d мин — процесс прерван" % (RK_TIMEOUT // 60)
        log("ТК-РКВ-007: timeout %ds" % RK_TIMEOUT)
    except Exception as e:
        RK["error"] = repr(e)
        log("ТК-РКВ-007 worker FAIL: %r" % e)
    finally:
        RK["ended"] = time.strftime("%H:%M:%S")
        RK["state"] = "done"
        log("ТК-РКВ-007 done: rc=%s result=%s error=%s"
            % (RK.get("rc"), RK.get("result"), RK.get("error") or "-"))


def run_unlock(dry):
    """Снятие блокировок БД (unlock_dbs.py). Синхронно: скрипт быстрый
    (~3 с), результат возвращается сразу в ответе POST."""
    with unlock_ctl:
        if not os.path.exists(UNLOCK_TEST):
            return {"ok": False, "error": "unlock_dbs.py не найден: %s"
                    % UNLOCK_TEST}
        if UNLOCK["state"] == "running":
            return {"ok": False, "error": "разблокировка уже выполняется"}
        if TESTS["state"] == "running":
            return {"ok": False, "error": "идут автотесты dev-02"}
        if DR["state"] == "running":
            return {"ok": False, "error": "идёт dr_easy (сценарий кластера)"}
        if E2E["state"] == "running":
            return {"ok": False, "error": "идёт E2E ТК-СКЗ-001"}
        if RK["state"] == "running":
            return {"ok": False, "error": "идёт ТК-РКВ-007"}
        UNLOCK["state"] = "running"
    try:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        cmd = [PYTHON, UNLOCK_TEST]
        if dry:
            cmd.append("--dry-run")
        r = subprocess.run(cmd, cwd=SSH_LAB, capture_output=True,
                           encoding="utf-8", errors="replace", env=env,
                           timeout=UNLOCK_TIMEOUT)
        out = (r.stdout or "") + (r.stderr or "")
        log("Разблокировка БД: dry=%s rc=%s" % (dry, r.returncode))
        return {"ok": True, "rc": r.returncode, "dry": dry, "output": out}
    except subprocess.TimeoutExpired:
        log("Разблокировка БД: timeout %ds" % UNLOCK_TIMEOUT)
        return {"ok": False, "error": "таймаут %d с" % UNLOCK_TIMEOUT}
    except Exception as e:
        log("Разблокировка БД FAIL: %r" % e)
        return {"ok": False, "error": repr(e)}
    finally:
        UNLOCK["state"] = "idle"


def run_sec(event):
    """Проверка события безопасности (sec_events.py <key>). Синхронно:
    триггер + чтение audit.log прокси + тихая уборка (~15-30 с)."""
    with sec_ctl:
        if not os.path.exists(SEC_EVENTS):
            return {"ok": False, "error": "sec_events.py не найден: %s"
                    % SEC_EVENTS}
        if not event:
            return {"ok": False, "error": "не указано событие"}
        if TESTS["state"] == "running":
            return {"ok": False, "error": "идут автотесты dev-02"}
        if DR["state"] == "running":
            return {"ok": False, "error": "идёт dr_easy (сценарий кластера)"}
        if E2E["state"] == "running":
            return {"ok": False, "error": "идёт E2E ТК-СКЗ-001"}
        if RK["state"] == "running":
            return {"ok": False, "error": "идёт ТК-РКВ-007"}
        try:
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            r = subprocess.run([PYTHON, SEC_EVENTS, event],
                               capture_output=True, encoding="utf-8",
                               errors="replace", env=env, timeout=SEC_TIMEOUT)
            out = (r.stdout or "").strip()
            try:
                res = json.loads(out)
            except ValueError:
                return {"ok": False, "error":
                        "не-JSON вывод sec_events.py rc=%s: %s"
                        % (r.returncode, (out + (r.stderr or ""))[-500:])}
            log("События безопасности: %s ok=%s" % (event, res.get("ok")))
            return res
        except subprocess.TimeoutExpired:
            log("События безопасности: %s timeout %ds" % (event, SEC_TIMEOUT))
            return {"ok": False, "error": "таймаут %d с" % SEC_TIMEOUT}
        except Exception as e:
            log("События безопасности FAIL: %r" % e)
            return {"ok": False, "error": repr(e)}


def sec_list():
    """Каталог событий из sec_events.py --list (кэшируется)."""
    if "events" in SEC_CACHE:
        return SEC_CACHE["events"]
    try:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        r = subprocess.run([PYTHON, SEC_EVENTS, "--list"], capture_output=True,
                           encoding="utf-8", errors="replace", env=env,
                           timeout=60)
        SEC_CACHE["events"] = json.loads(r.stdout or "[]")
    except Exception as e:
        log("seclist FAIL: %r" % e)
        SEC_CACHE["events"] = []
    return SEC_CACHE["events"]


HISTORY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "history.json")
hist_lock = threading.Lock()
HISTORY = {"baseline": {}, "current": {}, "events": []}
hist_by_key = {}
last_probe_ts = [0.0]


def _rebuild_index():
    hist_by_key.clear()
    for e in HISTORY["events"]:
        hist_by_key.setdefault(e["key"], []).append(e)


def load_history():
    try:
        with open(HISTORY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        HISTORY["baseline"] = data.get("baseline", {})
        HISTORY["current"] = data.get("current", {})
        HISTORY["events"] = data.get("events", [])
        _rebuild_index()
        log("history loaded: %d events" % len(HISTORY["events"]))
    except Exception:
        pass


load_history()


def record_states(results):
    """Log state transitions only (first sight = baseline, no event)."""
    now = time.time()
    dirty = False
    with hist_lock:
        for n in results:
            if not n.get("ok"):
                continue          # node unreachable != its services failed
            for unit, st in (n.get("units") or {}).items():
                key = "%s/%s" % (n["label"], unit)
                cur = HISTORY["current"].get(key)
                if cur is None:
                    HISTORY["baseline"][key] = {"state": st, "ts": now}
                    HISTORY["current"][key] = {"state": st, "ts": now}
                    dirty = True
                    continue
                if st == cur["state"]:
                    continue
                ev = {"ts": now, "key": key, "from": cur["state"], "to": st}
                HISTORY["events"].append(ev)
                hist_by_key.setdefault(key, []).append(ev)
                HISTORY["current"][key] = {"state": st, "ts": now}
                dirty = True
                log("HIST %s: %s -> %s" % (key, ev["from"], st))
                if len(HISTORY["events"]) > 50000:
                    HISTORY["events"] = HISTORY["events"][1000:]
                    _rebuild_index()
        if dirty:
            try:
                tmp = HISTORY_PATH + ".tmp"
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    json.dump(HISTORY, f, ensure_ascii=False)
                os.replace(tmp, HISTORY_PATH)
            except Exception as e:
                log("history save FAIL: %r" % e)


def compute_uptime(now):
    """Uptime %% per service over the whole observation window."""
    with hist_lock:
        out = {}
        for key, base in HISTORY["baseline"].items():
            total = max(0.001, now - base["ts"])
            acc = 0.0
            state = base["state"]
            t = base["ts"]
            for e in hist_by_key.get(key, ()):
                if state == "active":
                    acc += e["ts"] - t
                state = e["to"]
                t = e["ts"]
            if state == "active":
                acc += now - t
            out[key] = round(100.0 * acc / total, 2)
        started = min((b["ts"] for b in HISTORY["baseline"].values()),
                      default=None)
    return out, started


def history_payload():
    now = time.time()
    uptime, started = compute_uptime(now)
    with hist_lock:
        events = list(reversed(HISTORY["events"][-15:]))
    return {"uptime": uptime, "started": started, "events": events}


def recorder_loop():
    """Probe even with the browser closed: history must not depend on UI."""
    while True:
        try:
            if time.time() - last_probe_ts[0] >= 50:
                get_status()
        except Exception as e:
            log("recorder FAIL: %r" % e)
        time.sleep(60)


def lan_ip():
    """Local LAN address of this PC (route lookup towards the laptop, no packet)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.168.1.114", 22))
            ip = s.getsockname()[0]
        finally:
            s.close()
        return ip if ip and not ip.startswith("127.") else ""
    except Exception:
        return ""


LAN_IP = lan_ip()
LAN_HINT = ("для телефона: http://%s:%d" % (LAN_IP, HTTP_PORT)) if LAN_IP else ""


def _authorized(handler):
    # this PC (loopback) = no password; LAN and internet must auth
    if handler.client_address[0] in ("127.0.0.1", "::1"):
        return True
    a = handler.headers.get("Authorization", "")
    if a.startswith("Basic "):
        try:
            up = base64.b64decode(a[6:].strip()).decode("utf-8", "replace")
            u, _, p = up.partition(":")
        except Exception:
            u = p = ""
        if u == WEB_USER and p == WEB_PASS:
            return True
    # cookie после входа формой (Chrome/Edge/Brave basic-диалог не показывают)
    for part in handler.headers.get("Cookie", "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == "svcboard" and v == LOGIN_TOKEN:
            return True
    return False


def _login_html(err=""):
    """Страница входа в теле 401. WWW-Authenticate НЕ шлём: с ним Chrome
    поднимает собственное окно пароля (зачастую невидимое) и вкладка висит
    белым — форма до экрана не доходит. curl это не мешает (он сам шлёт
    Basic-заголовок), браузеры просто рисуют форму из тела ответа."""
    h = ("<!doctype html>\n"
         '<html lang="ru"><head><meta charset="utf-8">'
         '<meta name="viewport" content="width=device-width, initial-scale=1">'
         "<title>svcboard — вход</title>\n"
         "<style>"
         ":root{--bg:#0f1420;--card:#171d2c;--line:#242c42;--tx:#e6e9f0;--dim:#8b93a7}"
         "body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
         "background:var(--bg);color:var(--tx);font:14px/1.45 system-ui,-apple-system,'Segoe UI',sans-serif}"
         ".box{background:var(--card);border:1px solid var(--line);border-radius:10px;"
         "padding:26px 28px;width:290px}"
         "h1{font-size:15px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;"
         "color:var(--dim);margin:0 0 16px}"
         "input{width:100%;margin:0 0 10px;padding:8px 10px;background:#101522;"
         "border:1px solid var(--line);border-radius:6px;color:var(--tx);"
         "font:13px ui-monospace,Consolas,monospace}"
         "input:focus{outline:none;border-color:#3b4a75}"
         "button{width:100%;padding:9px;background:#2b3554;border:1px solid #3b4a75;"
         "border-radius:6px;color:var(--tx);font-weight:600;cursor:pointer}"
         "button:hover{background:#33406a}"
         ".err{color:#ff9ea3;font-size:12px;margin:0 0 10px}"
         ".hint{color:#5c6580;font-size:11px;margin-top:12px}"
         "</style></head><body><div class='box'><h1>svcboard</h1>"
         '<form method="post" action="/login">')
    if err:
        h += '<p class="err">' + err + "</p>"
    h += ('<input name="u" placeholder="логин" autocomplete="username" required autofocus>'
          '<input type="password" name="p" placeholder="пароль" '
          'autocomplete="current-password" required>'
          '<button type="submit">Войти</button></form>'
          '<p class="hint">basic-auth остаётся: curl и телефоны работают как раньше</p>'
          "</div></body></html>\n")
    return h


def _deny(handler, err=""):
    # WWW-Authenticate НЕ шлём: с ним Chrome поднимает СВОЁ нативное окно
    # пароля (оно у части пользователей невидимо и держит вкладку блокированной,
    # белый экран) и тело ответа с формой до экрана вообще не доходит
    body = _login_html(err).encode("utf-8")
    handler.send_response(401)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


PAGE = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Сервисы — статус</title>
<style>
:root{--bg:#0f1420;--card:#171d2c;--line:#242c42;--tx:#e6e9f0;--dim:#8b93a7}
*{box-sizing:border-box}
body{margin:0;padding:24px;background:var(--bg);color:var(--tx);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
.top{display:flex;justify-content:space-between;align-items:center;gap:14px;flex-wrap:wrap;margin-bottom:16px}
h1{font-size:16px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;color:var(--dim);margin:0}
.tbox{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.tbox-bottom{margin-top:16px}
.tbox-top{margin-top:0}
button.tbtn{background:#1c3a2a;border-color:#2e6b4a;color:#8ff0b8;font-weight:600;padding:7px 14px}
button.tbtn:hover{background:#234a36}
button.tbtn:disabled{opacity:.55;cursor:default}
#tstate{font-size:12.5px;color:var(--dim)}
#tstate.ok{color:#7ee2a8}
#tstate.warn{color:#f5a623}
#tstate.bad{color:#ff9ea3}
#tsum{display:none;margin:0 0 16px;padding:10px 14px;background:var(--card);border:1px solid var(--line);border-radius:10px;font-size:12px;color:#9fb0d0;white-space:pre-wrap;overflow-x:auto;font-family:ui-monospace,Consolas,monospace}
#drout,#e2eout,#rkout,#unlockout{display:none;margin:0 0 16px;padding:10px 14px;background:var(--card);border:1px solid var(--line);border-radius:10px;font-size:12px;color:#9fb0d0;white-space:pre-wrap;overflow-x:auto;max-height:420px;overflow-y:auto;font-family:ui-monospace,Consolas,monospace}
.drlabel{color:var(--dim);font-size:12.5px}
#drbak{background:#1a2136;color:var(--tx);border:1px solid #35405e;border-radius:8px;padding:5px 10px;font-size:12.5px;width:210px;font-family:ui-monospace,Consolas,monospace}
#drbak:disabled{opacity:.5}
button.dbtn{background:#3a2a10;border-color:#7a5a1a;color:#ffd45e;font-weight:600}
button.dbtn:hover{background:#4a3512}
button.dbtn:disabled{opacity:.5;cursor:default}
#drstate{font-size:12.5px;color:var(--dim)}
.hist{margin-top:18px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.hhead{display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap;font-size:13px;font-weight:600;letter-spacing:.06em;color:#9fb0d0;margin-bottom:12px}
.hstart{font-weight:400;font-size:11.5px;color:#5c6580}
.hcols{display:grid;grid-template-columns:minmax(240px,1fr) minmax(280px,1.5fr);gap:20px}
@media (max-width:760px){.hcols{grid-template-columns:1fr}}
.htitle{font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:#5c6580;margin-bottom:8px}
.up{display:flex;flex-wrap:wrap;gap:6px}
.chip{background:#1e2740;border:1px solid #2b3554;border-radius:6px;padding:3px 8px;font-size:11.5px;font-family:ui-monospace,Consolas,monospace;color:#8b93a7}
.chip b{font-weight:600}
.v-ok{color:#7ee2a8}
.v-warn{color:#f5a623}
.v-bad{color:#ff9ea3}
.ev{display:flex;gap:8px;flex-wrap:wrap;font-family:ui-monospace,Consolas,monospace;font-size:11.5px;padding:4px 0;border-top:1px solid #1e2740;color:#8b93a7}
.ev:first-of-type{border-top:0}
.ev .t{color:#5c6580}
.ev .who{color:#9fb0d0}
.to-active{color:#7ee2a8}
.to-bad{color:#ff9ea3}
.empty{color:#5c6580;font-size:12px}
#lan{margin-left:auto}
@media (max-width:600px){
  body{padding:12px}
  .grid{grid-template-columns:1fr}
  .svc{gap:6px}
  button{padding:9px 14px}
  button.mini{padding:8px 10px;font-size:12px}
  button.tbtn{padding:10px 16px}
  footer{flex-wrap:wrap;gap:8px}
  #lan{margin-left:0}
  #tsum{font-size:11px}
  .chip{font-size:11px}
}
#banner{display:none;margin-bottom:16px;padding:10px 14px;border-radius:10px;font-size:13px;white-space:pre-wrap}
#banner.ok{display:block;background:#123d24;border:1px solid #1e6b3f;color:#7ee2a8}
#banner.bad{display:block;background:#3d1519;border:1px solid #7a2a30;color:#ff9ea3}
#banner.info{display:block;background:#15263d;border:1px solid #2a4a7a;color:#9cc3ff}
.tl{display:flex;align-items:center;gap:16px;flex-wrap:wrap}
#tabs{display:flex;gap:6px}
button.tab{background:transparent;border:1px solid transparent;color:var(--dim);padding:5px 14px;font-size:12.5px;font-weight:600;letter-spacing:.05em;border-radius:8px}
button.tab:hover{background:#232b40}
button.tab.on{background:#1e2740;border-color:#35405e;color:var(--tx)}
#tabfail{display:none;margin-left:7px;background:#3d1519;border:1px solid #7a2a30;color:#ff9ea3;border-radius:6px;padding:0 6px;font-size:10.5px;font-weight:700}
.runs{display:flex;flex-direction:column;gap:8px}
.rhead{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap;cursor:pointer;font-family:ui-monospace,Consolas,monospace;font-size:12px}
.rhead:hover{opacity:.85}
.rwhen{color:#5c6580}
.rstate{color:#8b93a7}
.rstate.ok{color:#7ee2a8}
.rstate.warn{color:#f5a623}
.rstate.bad{color:#ff9ea3}
.rfail{background:#3d1519;border:1px solid #7a2a30;color:#ff9ea3;border-radius:6px;padding:0 6px;font-size:10.5px;font-weight:700}
.rtog{color:#5c6580;margin-left:auto}
.rdet{margin-top:6px;padding:8px 10px;background:#161d31;border:1px solid var(--line);border-radius:8px;font-family:ui-monospace,Consolas,monospace;font-size:11.5px;color:#9fb0d0;word-break:break-all}
.rsumm{color:#8b93a7;margin-bottom:6px}
.fail{padding:5px 0;border-top:1px solid #1e2740}
.fail:first-of-type{border-top:0}
.fid{color:#ff9ea3}
.ferr{color:#c76b70;font-size:11px;white-space:pre-wrap;max-height:140px;overflow-y:auto}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:14px}
#lgrid{grid-template-columns:repeat(4,minmax(0,1fr))} /* все карточки в одном ряду (05.11) */
@media (max-width:600px){#lgrid{grid-template-columns:1fr}} /* телефон: один хост в строке */
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.node{font-weight:600;font-size:13px;letter-spacing:.06em;color:#9fb0d0;margin-bottom:6px}
.svc{display:flex;align-items:center;gap:10px;padding:9px 0;border-top:1px solid var(--line)}
.svc:first-of-type{border-top:0}
.dot{width:11px;height:11px;border-radius:50%;background:#3a3f4c;flex:none}
.dot.ok{background:#2ecc40;box-shadow:0 0 7px rgba(46,204,64,.55)}
.dot.warn{background:#f5a623;box-shadow:0 0 7px rgba(245,166,35,.55)}
.dot.bad{background:#ff4d4f;box-shadow:0 0 7px rgba(255,77,79,.55)}
.svc .nm{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-family:ui-monospace,Consolas,monospace;font-size:13px}
.svc .st{color:var(--dim);font-size:12px;text-align:right;white-space:nowrap}
button{background:#232b40;color:var(--tx);border:1px solid #35405e;border-radius:8px;padding:5px 12px;font-size:12.5px;cursor:pointer}
button:hover{background:#2c3650}
.btns{display:flex;gap:4px}
button.mini{padding:3px 7px;font-size:11px;border-radius:6px;font-weight:600;letter-spacing:.04em}
button.danger{border-color:#5e2a30;color:#ff9ea3}
button.danger:hover{background:#3a2026}
.err{color:#ff9ea3;font-size:12.5px;padding:6px 0;white-space:pre-wrap;word-break:break-all}
.pbadge{background:#3a2e10;border:1px solid #8a6d1f;color:#ffd45e;border-radius:6px;padding:1px 7px;font-size:11px;font-weight:700;margin-left:8px;vertical-align:middle}
.sbadge{background:#1e2740;border:1px solid #2b3554;color:#8b93a7;border-radius:6px;padding:1px 7px;font-size:11px;margin-left:8px;vertical-align:middle}
.rbadge{background:#3a2a10;border:1px solid #7a5a1a;color:#f5a623;border-radius:6px;padding:1px 7px;font-size:11px;margin-left:8px;vertical-align:middle}
.primsum{margin-left:auto;font-size:12.5px;color:var(--dim)}
/* --- вкладка «Нагрузка» --- */
.lsec{margin-top:10px;padding-top:8px;border-top:1px dashed var(--line);display:flex;flex-direction:column}
.lrow{display:flex;align-items:flex-start;gap:8px;font-size:12.5px}
.lrow+.lrow{border-top:1px solid var(--line);margin-top:6px;padding-top:6px}
.llab{color:var(--dim);width:74px;flex:none;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lnum{font-family:ui-monospace,Consolas,monospace;font-size:13px;color:var(--tx);letter-spacing:.02em}
.lcores{color:#5c6580;font-size:11px;margin-left:auto}
.lwide{flex:1;min-width:0}
.lbar{height:7px;border-radius:4px;background:#101522;border:1px solid var(--line);overflow:hidden}
.lfill{height:100%;border-radius:4px;background:#2ecc40;transition:width .4s}
.lfill.warn{background:#f5a623}
.lfill.bad{background:#ff4d4f}
.lval{font-size:11.5px;color:var(--dim);margin-top:2px;text-align:right;font-family:ui-monospace,Consolas,monospace}
.lval.lmiss{color:#5c6580}
.lhead{margin-top:10px;font-size:11px;letter-spacing:.08em;color:#5c6580;text-transform:uppercase}
.lsub{font-size:11.5px;color:#5c6580;margin:-2px 0 4px;font-family:ui-monospace,Consolas,monospace}
.lnote{margin-top:10px;color:#5c6580;font-size:12px}
/* --- стенд нагрузки (YCSB) --- */
/* .lsbox наследует flex от .tbox — оттуда статус сжимался и рвался построчно.
   display:block + nowrap: подпись и статус живут в одной строке. */
.lsbox{margin-top:16px;padding:12px 14px;background:var(--card);border:1px solid var(--line);border-radius:12px;display:block;white-space:nowrap;overflow-x:auto}
.lsbox .drlabel{display:inline;margin-right:12px}
#lsStatus{display:inline;white-space:nowrap}
.lsctl{margin-top:10px;gap:10px}
.lsstat{font-size:12.5px;color:var(--dim)}
.lsstat b{color:#9fb0d0;font-weight:600}
/* display:inline гасит глобальный .up{display:flex} (аптайм-Доски) —
   иначе каждый span в статусе становится блоком и рвёт строку. */
.lsstat .up,.lsstat .down{display:inline}
.lsstat .up{color:#7ee2a8}
.lsstat .down{color:#ff9ea3}
.lsctl select{background:#1a2136;color:var(--tx);border:1px solid #35405e;border-radius:8px;padding:6px 9px;font-size:12.5px}
.lsctl select:disabled{opacity:.5}
.lsnum{color:var(--dim);font-size:12.5px;display:flex;align-items:center;gap:6px}
.lsnum input{width:74px;background:#1a2136;color:var(--tx);border:1px solid #35405e;border-radius:8px;padding:5px 8px;font-size:12.5px;font-family:ui-monospace,Consolas,monospace}
.lsnum input:disabled{opacity:.5}
#lsState{font-size:12.5px;color:var(--dim)}
#lsState.ok{color:#7ee2a8}
#lsState.warn{color:#f5a623}
#lsState.bad{color:#ff9ea3}
#lsout{display:none;margin:10px 0 0;padding:10px 14px;background:var(--card);border:1px solid var(--line);border-radius:10px;font-size:12px;color:#9fb0d0;white-space:pre-wrap;overflow-x:auto;max-height:340px;overflow-y:auto;font-family:ui-monospace,Consolas,monospace}
footer{margin-top:16px;color:#5c6580;font-size:12px;display:flex;gap:14px;align-items:center}
.desktop-only{display:none}
.mobile-only{display:none}
.service-status{display:inline}
.load-details.is-collapsed{display:none}
.load-more{display:inline-flex;align-items:center}
@media (min-width:601px){
  :root{--bg:#0a1520;--card:#112130;--line:#30485c;--dim:#adc0d2}
  body{max-width:1800px;margin:auto}
  .desktop-only{display:block}
  .top{padding-bottom:12px;border-bottom:1px solid var(--line)}
  .top h1{font-size:25px;letter-spacing:0;text-transform:none;color:var(--tx)}
  .top .primsum{display:none}
  button.tab.on,.board-filter[aria-pressed=true]{border-color:#22d3ee;color:#baf6ff;background:#123441}
  .board-summary{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;margin-bottom:18px}
  .summary-tile{background:var(--card);border:1px solid var(--line);border-left:3px solid #22d3ee;
    border-radius:10px;padding:12px 16px;color:var(--dim)}
  .summary-tile strong{display:block;color:var(--tx);font-size:24px}
  .summary-tile.alert{border-left-color:#ff777d}
  .summary-tile.alert strong{color:#ff9ea3}
  .board-tools{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:12px}
  .board-tools h2,.pane-heading{margin:0 0 8px;font-size:22px}
  #grid{grid-template-columns:repeat(2,minmax(0,1fr))}
  #grid .board-filtered{display:none}
  #lgrid{grid-template-columns:repeat(3,minmax(0,1fr));margin-top:16px}
  .card{min-width:0}
  .node{font-size:17px;letter-spacing:0;color:var(--tx)}
  .mobile-run:not([hidden]){display:flex;align-items:center;justify-content:space-between;gap:12px;
    color:#ffd45e;background:#3a2a10;border:1px solid #7a5a1a;border-radius:8px;padding:8px 14px;margin-bottom:16px}
  .test-layout{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
  .test-layout section,.load-controls{min-width:0;padding:14px;background:var(--card);
    border:1px solid var(--line);border-radius:12px}
  .test-layout h2{margin:0 0 12px;font-size:18px}
  .test-layout .drlabel{flex-basis:100%}
  .load-controls .lsbox{margin:0;padding:0;border:0}
}
@media (601px <= width <= 1050px){#lgrid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:780px){.test-layout{grid-template-columns:1fr}}
.node-problem{border-color:#a27125}
@media (max-width:600px){
  .top,.tl{gap:8px}
  .tl,#tabs{width:100%}
  #tabs button{flex:1;padding:9px 5px;min-height:44px}
  #tabfail{margin-left:4px;padding:0 4px}
  .top .primsum{display:none}
  .mobile-only:not([hidden]){display:block}
  .mobile-summary{color:var(--dim);margin-bottom:10px;overflow-wrap:anywhere}
  .mobile-summary.stale{color:#ffd45e}
  .mobile-run:not([hidden]){display:flex;align-items:center;gap:8px;justify-content:space-between;
    background:#3a2a10;color:#ffd45e;border:1px solid #7a5a1a;border-radius:10px;padding:6px 10px;margin-bottom:12px}
  .mobile-run button,.load-more,.svc .mini{min-height:44px}
  .svc .nm{min-width:0;overflow-wrap:anywhere}
  .mobile-active{color:#7ee2a8}
  .node-problem{border-color:#7a5a1a}
  .load-details.is-collapsed{display:none}
  .load-more{margin-top:8px}
  #pane-tests > .tbox{padding:10px;background:var(--card);border:1px solid var(--line);border-radius:10px}
  #pane-tests .drlabel{flex-basis:100%}
  #pane-tests input{max-width:100%;font-size:16px}
  .lsbox,#lsStatus{white-space:normal}
}
@media (max-width:420px){
  .svc{display:grid;grid-template-columns:auto minmax(0,1fr) auto}
  .svc .btns{grid-column:2/-1;justify-content:flex-end}
}
/* ---- вкладка «События безопасности» ---- */
.sec-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:12px;padding:4px 0}
.sec{border:1px solid var(--line,#8883);border-radius:8px;padding:12px}
.sec-h{display:flex;align-items:baseline;justify-content:space-between;gap:8px}
.sec-h b{font-size:14px}
.sec-id{font:11px/1.4 monospace;opacity:.6;white-space:nowrap}
.sec-cat{font-size:12px;opacity:.65;margin:2px 0 8px}
.sec-note{font-size:12px;color:#c60;margin:4px 0}
.sec-out{display:none;margin-top:8px;padding:8px;border-radius:6px;
  background:rgba(127,127,127,.12);font:12px/1.45 ui-monospace,Consolas,monospace;
  white-space:pre-wrap;word-break:break-word;max-height:360px;overflow:auto}
.sbtn{cursor:pointer}
.sbtn[disabled]{cursor:default;opacity:.5}
.sbtn-clear{opacity:.7}
.sbtn-clear:hover{opacity:1}
.copybtn{border:1px solid var(--line,#8883);background:none;color:inherit;
  border-radius:6px;cursor:pointer;padding:3px 7px;opacity:.55;margin-top:6px;
  display:inline-flex;align-items:center}
.copybtn:hover{opacity:1}
</style>
</head>
<body>
<div class="top">
<div class="tl">
<h1>Svcboard</h1>
<nav id="tabs">
<button class="tab on" id="tab-board" onclick="setTab('board')">Доска</button>
<button class="tab" id="tab-tests" onclick="setTab('tests')">Тесты<span id="tabfail"></span></button>
<button class="tab" id="tab-load" onclick="setTab('load')">Нагрузка</button>
<button class="tab" id="tab-sec" onclick="setTab('sec')">События безопасности</button>
</nav>
</div>
<span id="status-freshness" class="desktop-only">Загрузка статуса…</span>
</div>
<div id="mobile-summary" class="mobile-only mobile-summary">Загрузка статуса…</div>
<div id="mobile-run" class="mobile-only mobile-run" hidden>
  <span id="mobile-run-text"></span><button id="mobile-run-log" type="button">Лог</button>
</div>
<div id="banner"></div>
<div id="pane-board">
<div class="desktop-only">
  <div class="board-summary">
    <div class="summary-tile">Mongo Primary<strong id="summary-primary">—</strong></div>
    <div class="summary-tile">Сбои сервисов<strong id="summary-failed">—</strong></div>
    <div class="summary-tile">Нет связи<strong id="summary-offline">—</strong></div>
  </div>
  <div class="board-tools"><h2>Узлы</h2><div>
    <button class="board-filter" type="button" aria-pressed="true" onclick="filterBoard(false)">Все узлы</button>
    <button class="board-filter" type="button" aria-pressed="false" onclick="filterBoard(true)">С проблемами</button>
  </div></div>
</div>
<div class="grid" id="grid"></div>
<div class="hist">
  <div class="hhead"><span>История статусов</span><span class="hstart" id="hstart"></span></div>
  <div class="hcols">
    <div><div class="htitle">Аптайм с начала наблюдения</div><div class="up" id="up"></div></div>
    <div><div class="htitle">Последние изменения</div><div id="hlist"></div></div>
  </div>
</div>
</div>
<div id="pane-tests" style="display:none">
<div class="test-layout"><section><h2 class="desktop-only">Автотесты</h2>
<div class="tbox tbox-top" id="testsbox"><button id="tbtn" class="tbtn" onclick="startTests()">▶ Автотесты dev-02 (~8 мин)</button><span id="tstate"></span></div>
<pre id="tsum"></pre>
<div class="hist">
  <div class="hhead"><span>Результаты прогонов</span><span class="hstart" id="runsn"></span></div>
  <div class="runs" id="runs"><span class="empty">загрузка…</span></div>
</div>
</section><section><h2 class="desktop-only">Сценарии восстановления</h2>
<div class="tbox tbox-bottom" id="drbox"><span class="drlabel">DR-сценарий (dr_easy):</span><button id="drb0" class="dbtn" onclick="startDr('fresh')">⚠ fresh — новый кластер</button><button id="drb1" class="dbtn" onclick="startDr('restore')">♻ restore — с восстановлением</button><input id="drbak" value="2026-10-03T22:19:33Z" spellcheck="false" title="Имя бэкапа (для restore)"><span id="drstate"></span></div>
<pre id="drout"></pre>
<div class="tbox tbox-bottom" id="e2ebox"><span class="drlabel">ТК-СКЗ-001 (сквозной):</span><button id="e2ebtn" class="dbtn" onclick="startE2e()">▶ E2E бэкап→инцидент→восстановление</button><span id="e2estate"></span></div>
<pre id="e2eout"></pre>
<div class="tbox tbox-bottom" id="rkbox"><span class="drlabel">ТК-РКВ-007 (удаление/восстановление):</span><button id="rkb0" class="dbtn" onclick="startRk('fresh')">⚠ fresh — новый кластер</button><button id="rkb1" class="dbtn" onclick="startRk('restore')">♻ restore — инкрементальный бэкап</button><input id="rkbak" value="" spellcheck="false" title="Имя бэкапа (пусто = последний incremental)"><span id="rkstate"></span></div>
<pre id="rkout"></pre>
<h2 class="desktop-only">Обслуживание БД</h2>
<div class="tbox tbox-bottom" id="unlockbox"><span class="drlabel">Разблокировка БД:</span><button id="unlockb0" class="dbtn" onclick="unlockRun(true)">🔍 показать блоки</button><button id="unlockb1" class="dbtn" onclick="unlockRun(false)">🔓 снять блоки</button><span id="unlockstate"></span></div>
<pre id="unlockout"></pre>
</section></div></div>
<div id="pane-load" style="display:none">
<h2 class="desktop-only pane-heading">Нагрузочные стенды</h2>
<div class="load-controls">
<div class="tbox tbox-top lsbox" id="lsbox">
  <span class="drlabel">Нагрузочный стенд (YCSB → .51):</span>
  <span id="lsStatus" class="lsstat">проверка…</span>
</div>
<div class="tbox lsctl">
  <select id="lsMode" title="режим">
    <option value="load">load (загрузка данных)</option>
    <option value="run">run (транзакции)</option>
  </select>
  <select id="lsTarget" title="куда шлём нагрузку">
    <option value="direct">direct → 10.228.147.61:27017</option>
    <option value="proxy">proxy → 10.228.147.62:27018</option>
  </select>
  <select id="lsWl" title="workload (из workloads/)">
    <option>workloada</option><option>workloadb</option>
    <option>workloadc</option><option>workloadd</option>
    <option>workloade</option><option>workloadf</option>
    <option>tsworkloada</option>
  </select>
  <label class="lsnum">threads<input id="lsThr" type="number" min="1" max="128" value="4"></label>
  <label class="lsnum">records<input id="lsRec" type="number" min="1" value="10000"></label>
  <button id="lsStart" class="tbtn" onclick="lsStart()">▶ Запустить</button>
  <button id="lsStop" class="dbtn" onclick="lsStop()" disabled>■ Стоп</button>
  <span id="lsState"></span>
</div>
<pre id="lsout"></pre>
</div>
<div class="grid" id="lgrid"></div>
<div class="lnote" id="lnote">откройте вкладку — метрики опросятся автоматически</div>
</div>
<div id="pane-sec" style="display:none">
<h2 class="desktop-only pane-heading">События безопасности</h2>
<div class="lnote">Каждая секция — строго одно событие: команда выполняется через прокси (na-57),
ответ берётся из audit.log прокси, созданные артефакты подчищаются автоматически.</div>
<div class="sec-grid" id="sec-grid"></div>
</div>
<footer><span id="ts">загрузка…</span><button onclick="load()">Обновить</button><span id="lan">__LAN__</span></footer>
<script>
const NODES = __NODES_JSON__;
let RUNS = [], prevTestsState = null;
function dotClass(s){
  if(s==='active')return 'ok';
  if(s==='activating'||s==='reloading')return 'warn';
  if(s==='?'||s==='unknown')return '';
  return 'bad';
}
function banner(msg,kind){const b=document.getElementById('banner');b.textContent=msg||'';b.className=msg?(kind||''):'';}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
let problemsOnly=false;
function filterBoard(enabled){
  problemsOnly=enabled;
  document.querySelectorAll('.board-filter').forEach((button,index)=>{
    button.setAttribute('aria-pressed',String(index===Number(enabled)));
  });
  applyBoardFilter();
}
function applyBoardFilter(){
  document.querySelectorAll('#grid .card').forEach(card=>{
    card.classList.toggle('board-filtered',problemsOnly&&!card.classList.contains('node-problem'));
  });
}
const expandedLoadHosts=new Set();
const serviceLabels={active:'Работает',failed:'Ошибка',inactive:'Остановлен',
  activating:'Запускается',deactivating:'Останавливается',reloading:'Перезагружается',unknown:'Нет данных','?':'Нет данных'};
function serviceStatus(st){
  return '<span class="st service-status '+(st==='active'?'mobile-active':'')+'">'+esc(serviceLabels[st]||st)+'</span>';
}
function nodeProblems(node,units){
  return node.ok?units.filter(unit=>dotClass((node.units||{})[unit]||'?')==='bad').length:0;
}
function updateMobileRun(data){
  const labels=[['tests','Автотесты dev-02','testsbox'],['dr','DR-сценарий','drbox'],
    ['e2e','ТК-СКЗ-001','e2ebox'],['rk','ТК-РКВ-007','rkbox']];
  const active=labels.find(([key])=>data[key]?.state==='running');
  const row=document.getElementById('mobile-run');
  row.hidden=!active;
  if(!active)return;
  const [key,label,target]=active;
  const job=data[key];
  const elapsed=job.started_ts?Math.max(0,Math.floor(Date.now()/1000-job.started_ts)):null;
  const duration=elapsed===null?'':' · '+Math.floor(elapsed/60)+':'+String(elapsed%60).padStart(2,'0');
  document.getElementById('mobile-run-text').textContent='Стенд тестирования занят · '+label+duration;
  document.getElementById('mobile-run-log').onclick=()=>{
    setTab('tests');
    document.getElementById(target).scrollIntoView({block:'start'});
  };
}
function render(data){
  const g=document.getElementById('grid');g.innerHTML='';
  const nodes=NODES.map(sn=>{
    const n=data.nodes.find(x=>x.label===sn.label)||{ok:false,error:'нет данных'};
    return {sn,n,problems:nodeProblems(n,sn.units)};
  });
  nodes.sort((a,b)=>Number(!b.n.ok||b.problems>0)-Number(!a.n.ok||a.problems>0));
  nodes.forEach(({sn,n,problems})=>{
    const c=document.createElement('div');
    c.className='card'+((!n.ok||problems)?' node-problem':'');
    let h='<div class="node">'+esc(sn.label);
    if(n.role==='PRIMARY')h+='<span class="pbadge" title="реплика-сет: текущий primary">[P]</span>';
    else if(n.role==='SECONDARY')h+='<span class="sbadge" title="реплика-сет: secondary">[S]</span>';
    else if(n.role)h+='<span class="rbadge" title="реплика-сет: состояние">'+esc(n.role)+'</span>';
    h+='</div>';
    if(!n.ok){
      h+='<div class="err"><strong class="mobile-only">Нет связи</strong>'+esc(n.error||'нет данных')+'</div>';
    }else{
      sn.units.forEach(u=>{
        const st=(n.units&&n.units[u])||'?';
        h+='<div class="svc"><span class="dot '+dotClass(st)+'" title="'+esc(st)+'"></span>'
          +'<span class="nm" title="'+esc(u)+'">'+esc(u)+'</span>'+serviceStatus(st)
          +'<span class="btns">'
          +'<button class="mini" title="Рестарт" onclick="act(\'restart\',\''+esc(sn.label)+'\',\''+esc(u)+'\')">RS</button>'
          +'<button class="mini" title="Старт" onclick="act(\'start\',\''+esc(sn.label)+'\',\''+esc(u)+'\')">GO</button>'
          +'<button class="mini danger" title="Стоп" onclick="act(\'stop\',\''+esc(sn.label)+'\',\''+esc(u)+'\')">SP</button>'
          +(u==='sbm-agent'&&st==='failed'
            ?'<button class="mini danger" title="failed-reset (systemctl reset-failed): сбросить состояние failed" onclick="act(\'reset-failed\',\''+esc(sn.label)+'\',\''+esc(u)+'\')">FR</button>'
            :'')
          +'</span></div>';
      });
    }
    c.innerHTML=h;g.appendChild(c);
  });
  const prim=NODES.find(sn=>{const x=data.nodes.find(y=>y.label===sn.label);return x&&x.role==='PRIMARY';});
  applyBoardFilter();
  const summary=document.getElementById('mobile-summary');
  if(data.ts){
    const failures=nodes.reduce((sum,node)=>sum+node.problems,0);
    const offline=nodes.filter(({n})=>!n.ok).length;
    document.getElementById('summary-primary').textContent=prim?prim.label:'Не определён';
    for(const [id,count] of [['summary-failed',failures],['summary-offline',offline]]){
      const counter=document.getElementById(id);
      counter.textContent=count;
      counter.parentElement.classList.toggle('alert',count>0);
    }
    document.getElementById('status-freshness').textContent='Опрос в '+data.ts;
    summary.textContent=(prim?'Primary '+prim.label:'Primary неизвестен')
      +' · Сбоев: '+failures+' · Нет связи: '+offline+' · '+data.ts;
    summary.classList.remove('stale');
  }
  updateMobileRun(data);
  renderTests(data.tests);
  renderDr(data.dr);
  renderE2e(data.e2e);
  renderRk(data.rk);
  const av=data.avail||{tests:true,dr:true,e2e:true,rk:true};
  const tbs=document.getElementById('testsbox'),tsm=document.getElementById('tsum');
  if(tbs)tbs.style.display=av.tests?'':'none';
  if(tsm&&!av.tests)tsm.style.display='none';
  const dbs=document.getElementById('drbox'),dou=document.getElementById('drout');
  if(dbs)dbs.style.display=av.dr?'':'none';
  if(dou&&!av.dr)dou.style.display='none';
  const ebs=document.getElementById('e2ebox'),eou=document.getElementById('e2eout');
  if(ebs)ebs.style.display=av.e2e?'':'none';
  if(eou&&!av.e2e)eou.style.display='none';
  const rbs=document.getElementById('rkbox'),rou=document.getElementById('rkout');
  if(rbs)rbs.style.display=av.rk?'':'none';
  if(rou&&!av.rk)rou.style.display='none';
  const ubs=document.getElementById('unlockbox'),uou=document.getElementById('unlockout');
  if(ubs)ubs.style.display=av.unlock?'':'none';
  if(uou&&!av.unlock)uou.style.display='none';
  renderHistory(data.history);
  const hb=document.getElementById('tabfail');
  if(hb){
    const n=data.hist_fail|0;
    hb.style.display=n>0?'inline':'none';
    hb.textContent=String(n);
    hb.title=n>0?('последний прогон: упало '+n+' тест(ов) — вкладка «Тесты»')
                    :'последний прогон без падений';
  }
  if(data.tests&&data.tests.state!==prevTestsState){
    if(prevTestsState==='running'&&data.tests.state==='done')fetchRuns();
    prevTestsState=data.tests.state;
  }
}
let statusLoading=false;
async function load(){
  if(statusLoading)return;
  statusLoading=true;
  try{
    const r=await fetch('/api/status',{cache:'no-store'});
    if(!r.ok)throw new Error('HTTP '+r.status);
    const d=await r.json();
    render(d);
    document.getElementById('ts').textContent=(d.ts||'')+' · туннель: '+d.tunnel;
  }catch(e){
    document.getElementById('ts').textContent='нет связи с приложением';
    const summary=document.getElementById('mobile-summary');
    if(!summary.classList.contains('stale'))summary.textContent='Данные не обновились · '+summary.textContent;
    summary.classList.add('stale');
    document.getElementById('status-freshness').textContent='Данные не обновились';
    banner('Не удалось получить статус: '+e,'bad');
  }finally{statusLoading=false;}
}
const ACTS={
  restart:{v:'Перезапустить',consent:'на остановку и повторный запуск',name:'Рестарт'},
  start:{v:'Запустить',consent:'на запуск',name:'Старт'},
  stop:{v:'Остановить',consent:'на остановку',name:'Стоп'},
  'reset-failed':{v:'Сбросить состояние ошибки у',consent:'на сброс состояния ошибки',name:'Сброс ошибки'}
};
async function act(action,node,unit,stand){
  const m=ACTS[action];
  if(!confirm(m.v+' '+unit+' на '+node+'?\n\nКлик = явное согласие '+m.consent+' боевого сервиса.'))return;
  banner(m.name+': '+unit+' на '+node+'…','info');
  try{
    const r=await fetch('/api/svc',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({node:node,unit:unit,action:action})});
    const d=await r.json();
    if(d.ok)banner('✓ принято: '+unit+' на '+node+' ['+action+'] — pre='+d.pre+' → post='+d.post+', '+d.took_s+' с','ok');
    else banner('✗ НЕ принято: '+(d.error||('rc='+d.rc+' post='+d.post))+(d.stderr?'\n'+d.stderr:''),'bad');
  }catch(e){banner('✗ Ошибка запроса: '+e,'bad');}
  if(stand)fetchLs();   // карточка стенда: свой опрос (и сброс её кэша)
  else load();
}
function fmtTs(ts,forceDate){
  const d=new Date(ts*1000),p=n=>String(n).padStart(2,'0');
  const sameDay=d.toDateString()===new Date().toDateString();
  const date=(forceDate||!sameDay)?(p(d.getDate())+'.'+p(d.getMonth()+1)+' '):'';
  return date+p(d.getHours())+':'+p(d.getMinutes())+':'+p(d.getSeconds());
}
function renderHistory(h){
  const up=document.getElementById('up'),list=document.getElementById('hlist'),st=document.getElementById('hstart');
  if(!h)return;
  st.textContent=h.started?('наблюдение с '+fmtTs(h.started,true)):'наблюдение ещё не начато';
  const keys=Object.keys(h.uptime||{}).sort();
  up.innerHTML=keys.length?keys.map(k=>{
    const v=h.uptime[k];
    const cls=(v>=99.5?'v-ok':(v>=95?'v-warn':'v-bad'));
    return '<span class="chip">'+esc(k)+' <b class="'+cls+'">'+(v===100?'100':v.toFixed(2))+'%</b></span>';
  }).join(''):'<span class="empty">данных пока нет</span>';
  const evs=h.events||[];
  list.innerHTML=evs.length?evs.map(e=>{
    const i=e.key.indexOf('/'),node=e.key.slice(0,i),unit=e.key.slice(i+1);
    const c=x=>(x==='active')?'to-active':'to-bad';
    return '<div class="ev"><span class="t">'+fmtTs(e.ts)+'</span><span class="who">'+esc(node)+' '+esc(unit)+'</span>'
      +'<span class="'+c(e.from)+'">'+esc(e.from)+'</span><span class="t">→</span><span class="'+c(e.to)+'">'+esc(e.to)+'</span></div>';
  }).join(''):'<span class="empty">изменений пока не было — всё стабильно</span>';
}
function setTab(t){
  document.getElementById('pane-board').style.display=(t==='board')?'':'none';
  document.getElementById('pane-tests').style.display=(t==='tests')?'':'none';
  document.getElementById('pane-load').style.display=(t==='load')?'':'none';
  document.getElementById('pane-sec').style.display=(t==='sec')?'':'none';
  document.getElementById('tab-board').className='tab'+(t==='board'?' on':'');
  document.getElementById('tab-tests').className='tab'+(t==='tests'?' on':'');
  document.getElementById('tab-load').className='tab'+(t==='load'?' on':'');
  document.getElementById('tab-sec').className='tab'+(t==='sec'?' on':'');
  if(t==='tests')fetchRuns();
  if(t==='load'){renderLoad();fetchLs();} else stopLoadPolling();
  if(t==='sec')renderSec();

}

// ===================== Вкладка «Нагрузка» =====================
// Карточки = РЕАЛЬНЫЕ хосты стенда (na-61/62/51), не флот na-22..57:
// статусы юнитов + метрики (load/CPU/RAM) приходят одним опросом /api/ls
// (см. LS_HOSTS в бэкенде; источник — load-stands\REPORT-inventory.md).
// Только чтение: кнопок действий на этих карточках НЕТ (бриф load-stands).
// Роль реплики [P]/[S] приходит в карточке с сервера.
let LS = null, lsTick = null;
const LS_IDLE_MS = 15000;   // пока ничего не запущено
const LS_RUN_MS = 5000;     // идёт YCSB — следим за логом чаще

async function fetchLs(){
  try{
    const r = await fetch('/api/ls',{cache:'no-store'});
    LS = await r.json();
    renderLs();
    renderLoad();
  }catch(e){
    const s=document.getElementById('lsStatus');
    if(s)s.textContent='нет связи со стендом: '+e;
  }
  scheduleLsTick();
}
/** Частота опроса: быстрее, пока идёт прогон. */
function scheduleLsTick(){
  if(lsTick){clearInterval(lsTick);lsTick=null;}
  const r = LS && LS.run;
  const running = r && (r.state==='running'||r.state==='starting'||r.state==='stopping');
  lsTick = setInterval(fetchLs, running?LS_RUN_MS:LS_IDLE_MS);
}
function stopLoadPolling(){ if(lsTick){clearInterval(lsTick);lsTick=null;} }

// ===================== Стенд: кнопки запуска (YCSB) =====================
// POST /api/ls {action:'load'|'run'|'stop',...}.
// Запуск = явное согласие: confirm() перед каждым POST (как у кнопок Доски).

function lsUp(v){ return v==='up'||v==='yes' ? '<span class="up">'+esc(v)+'</span>'
                                             : '<span class="down">'+esc(v||'?')+'</span>'; }

function renderLs(){
  const s=document.getElementById('lsStatus');
  if(!s||!LS)return;
  const st=LS.status||{};
  if(!st.ok){
    s.innerHTML='статус недоступен: '+esc(st.error||'нет туннеля/связи');
  }else{
    const t=st.targets||{};
    s.innerHTML='цели: direct '+lsUp(t.direct)+' · proxy '+lsUp(t.proxy)
      +' · UI('+lsUp(st.ui)+')'
      +' · ycsb '+lsUp(st.ycsb)
      +(st.procs&&st.procs.length?' · <b>идёт: '+st.procs.length+' проц.</b>':'');
  }
  const run=LS.run||{}, state=run.state||'idle';
  const btnS=document.getElementById('lsStart'), btnP=document.getElementById('lsStop');
  const busy=(state==='running'||state==='starting'||state==='stopping');
  const locks=['lsMode','lsTarget','lsWl','lsThr','lsRec'].map(id=>document.getElementById(id)).filter(Boolean);
  locks.forEach(el=>el.disabled=busy);
  if(btnS)btnS.disabled=busy;
  if(btnP)btnP.disabled=!busy;

  const el=document.getElementById('lsState');
  if(el){
    if(state==='idle'){el.textContent='не запущено';el.className='';}
    else if(state==='starting'){el.textContent='запуск…';el.className='warn';}
    else if(state==='running'){
      const e=(run.elapsed_s!=null)?(' · '+run.elapsed_s+' с'):'';
      el.textContent=(run.mode||'')+' → '+(run.target||'')+' ('+(run.workload||'')
        +', '+run.threads+' thr, '+run.records+')'+e;el.className='warn';}
    else if(state==='stopping'){el.textContent='останавливаю…';el.className='warn';}
    else if(state==='done'){el.textContent='готово'+(run.summary?(' · '+run.summary):'')
      +(run.error?(' · '+run.error):'');el.className=run.error?'bad':'ok';}
    else if(state==='error'){el.textContent='ошибка: '+(run.error||'?');el.className='bad';}
  }
  // вывод YCSB
  const out=document.getElementById('lsout');
  if(out){
    const txt=LS.out||'';
    if(txt.trim()){out.style.display='';out.textContent=txt;}
    else if(state!=='idle'){out.style.display='';out.textContent='(вывода пока нет)';}
    else out.style.display='none';
  }
}

async function lsStart(){
  const mode=document.getElementById('lsMode').value;
  const target=document.getElementById('lsTarget').value;
  const wl=document.getElementById('lsWl').value;
  const thr=document.getElementById('lsThr').value;
  const rec=document.getElementById('lsRec').value;
  const where=(target==='direct')?'напрямую в 10.228.147.61:27017'
                                 :'через proxy 10.228.147.62:27018';
  if(!confirm('Запустить YCSB «'+mode+'» ('+wl+', '+thr+' threads, '
      +rec+' records)\n'+where+'?\n\nКлик = явное согласие на НАГРУЗКУ '
      +'на тестовом стенде: данные будут записаны в базу ycsb.'))return;
  banner('Запуск YCSB '+mode+' → '+target+'…','info');
  try{
    const r=await fetch('/api/ls',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action:mode,target:target,workload:wl,
                           threads:thr,records:rec})});
    const d=await r.json();
    if(!d.ok)banner('✗ Не запущено: '+(d.error||'?'),'bad');
  }catch(e){banner('✗ Ошибка запроса: '+e,'bad');}
  fetchLs();
}

async function lsStop(){
  if(!confirm('Остановить текущую YCSB-нагрузку?\n\nКлик = явное согласие '
      +'на прерывание прогона на тестовом стенде.'))return;
  banner('Останавливаю YCSB…','info');
  try{
    const r=await fetch('/api/ls',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action:'stop'})});
    const d=await r.json();
    if(!d.ok)banner('✗ '+ (d.error||'?'),'bad');
  }catch(e){banner('✗ Ошибка запроса: '+e,'bad');}
  fetchLs();
}

/** Цвет по проценту: <70 зелёный, <90 жёлтый, иначе красный. */
function heat(p){
  if(p===null||p===undefined||isNaN(p))return '';
  return p<70?'ok':(p<90?'warn':'bad');
}
function bar(p,txt){
  const w=(p===null||p===undefined||isNaN(p))?0:Math.max(0,Math.min(100,p));
  return '<div class="lbar"><div class="lfill '+heat(p)+'" style="width:'+w.toFixed(1)+'%"></div></div>'
       + '<div class="lval '+(txt?'':'lmiss')+'">'+(txt||'нет данных')+'</div>';
}
function gb(mb){ return (mb>=1024)?(mb/1024).toFixed(1)+' ГБ':(mb+' МБ'); }
function bgb(b){ return b<1073741824 ? (b/1048576).toFixed(1)+' МБ'
                                      : (b/1073741824).toFixed(1)+' ГБ'; }

function renderLoad(){
  const g = document.getElementById('lgrid'), note = document.getElementById('lnote');
  if(!g)return;
  const M = LS && LS.metrics;
  if(!M || !M.cards){
    g.innerHTML='';
    if(note){note.textContent='данных пока нет — опрос при первом открытии вкладки';note.style.display='';}
    return;
  }
  g.innerHTML='';
  M.cards.forEach(cd=>{
    const c=document.createElement('div');c.className='card';
    const L=cd.load||null;
    // шапка: строка1 — label + бейдж + IP (не режется), строка2 — роль хоста
    // целиком («хлебные крошки» доведены на отдельную строку, 05.11)
    let h='<div class="node" style="white-space:nowrap;overflow:hidden;'
        +'text-overflow:ellipsis" title="'
        +esc(cd.label+(cd.role?(' ['+cd.role+']'):'')+' · '+cd.ip)+'">'+esc(cd.label);
    if(cd.role==='PRIMARY')h+='<span class="pbadge" title="реплика-сет: текущий primary">[P]</span>';
    else if(cd.role==='SECONDARY')h+='<span class="sbadge" title="реплика-сет: secondary">[S]</span>';
    else if(cd.role)h+='<span class="rbadge" title="реплика-сет: состояние">'+esc(cd.role)+'</span>';
    h+='<span class="lsub"> · '+esc(cd.ip)+'</span>';
    h+='</div>';
    if(cd.hint)h+='<div class="lsub" style="margin:-4px 0 6px;overflow-wrap:anywhere"'
       +' title="'+esc(cd.hint)+'">'+esc(cd.hint)+'</div>';
    if(cd.error){
      h+='<div class="err">'+esc(cd.error)+'</div>';
    }
    // --- метрики ресурсов ---
    if(L){
      h+='<div class="lsec">'
        +'<div class="lrow"><span class="llab">Load 1/5/15</span>'
        +'<span class="lnum">'+L.l1.toFixed(2)+' / '+L.l5.toFixed(2)+' / '+L.l15.toFixed(2)+'</span>'
        +'<span class="lcores">'+L.cores+' core'+(L.cores===1?'':'s')+'</span></div>'
        +'<div class="lrow"><span class="llab">CPU</span><span class="lwide">'
        + bar(L.cpu, L.cpu===null||L.cpu===undefined?'':(L.cpu.toFixed(1)+'%'))+'</span></div>'
        +'<div class="lrow"><span class="llab">RAM</span><span class="lwide">'
        + bar(L.mem_pct, gb(L.mem_used)+' / '+gb(L.mem_total)+' ('+L.mem_pct.toFixed(0)+'%)')
        +'</span></div>'
        +'</div>';
    }else if(!cd.error){
      h+='<div class="lsec"><div class="err">метрики: недоступны</div></div>';
    }
    // --- extra (na-51/61/62): диски, I/O, кэш WiredTiger монги ---
    if(cd.extra && (cd.extra.disk||[]).length){
      h+='<div class="lsec">';
      cd.extra.disk.forEach(m=>{
        h+='<div class="lrow"><span class="llab" title="занято на '+esc(m.mount)+'">'
          +esc(m.mount)+'</span><span class="lwide">'
          + bar(m.pct, m.used_gb.toFixed(1)+' / '+m.size_gb.toFixed(1)+' ГБ ('+m.pct+'%)')
          +'</span></div>';
      });
      h+='</div>';
    }
    const units = Object.keys(cd.units||{});
    if(units.length||cd.extra?.wt||cd.extra?.io){
      const expanded=expandedLoadHosts.has(cd.label);
      h+='<button type="button" class="load-more" aria-expanded="'+expanded+'">'
        +(expanded?'Скрыть подробности':'Подробнее')+'</button>'
        +'<div class="load-details'+(expanded?'':' is-collapsed')+'">';
      if(cd.extra?.wt||cd.extra?.io)h+='<div class="lsec">';
      if(cd.extra?.wt){
        h+='<div class="lrow"><span class="llab">кэш монги</span><span class="lwide">'
          + bar(cd.extra.wt.pct,
                bgb(cd.extra.wt.used)+' / '+bgb(cd.extra.wt.max)
                +' ('+cd.extra.wt.pct.toFixed(1)+'%)')
          +'</span></div>';
      }
      if(cd.extra?.io){
        const io=cd.extra.io;
        h+='<div class="lrow"><span class="llab">диск I/O</span><span class="lwide">'
          + bar(io.util,
                'r '+io.rs.toFixed(1)+' / w '+io.ws.toFixed(1)+' ops/s · '
                +(io.rmb+io.wmb).toFixed(1)+' МБ/с · util '+io.util.toFixed(1)+'%')
          +'</span></div>';
      }
      if(cd.extra?.wt||cd.extra?.io)h+='</div>';
    }
    if(units.length){
      h+='<div class="lhead">Сервисы</div>';
      units.forEach(u=>{
        const st=cd.units[u]||'?';
        h+='<div class="svc"><span class="dot '+dotClass(st)+'" title="'+esc(st)+'"></span>'
          +'<span class="nm" title="'+esc(u)+'">'+esc(u)+'</span>'
          +serviceStatus(st)
          +'<span class="btns">'
          +'<button class="mini" title="Рестарт" onclick="act(\'restart\',\''+esc(cd.label)+'\',\''+esc(u)+'\',1)">RS</button>'
          +'<button class="mini" title="Старт" onclick="act(\'start\',\''+esc(cd.label)+'\',\''+esc(u)+'\',1)">GO</button>'
          +'<button class="mini danger" title="Стоп" onclick="act(\'stop\',\''+esc(cd.label)+'\',\''+esc(u)+'\',1)">SP</button>'
          +'</span></div>';
      });
    }
    if(units.length||cd.extra?.wt||cd.extra?.io)h+='</div>';
    c.innerHTML=h;
    const toggle=c.querySelector('.load-more');
    if(toggle)toggle.onclick=()=>{
      if(expandedLoadHosts.has(cd.label))expandedLoadHosts.delete(cd.label);
      else expandedLoadHosts.add(cd.label);
      const expanded=expandedLoadHosts.has(cd.label);
      toggle.setAttribute('aria-expanded',expanded);
      toggle.textContent=expanded?'Скрыть подробности':'Подробнее';
      c.querySelector('.load-details').classList.toggle('is-collapsed',!expanded);
    };
    g.appendChild(c);
  });
  if(note){
    note.textContent='опрошено '+(M.ts||'')+' · хосты стенда (load-stands), только чтение'
      +' · обновление каждые '+(LS_IDLE_MS/1000)+' с';
    note.style.display='';
  }
}

async function fetchRuns(){
  try{
    const r=await fetch('/api/tests_hist',{cache:'no-store'});
    const d=await r.json();
    RUNS=d.runs||[];
    renderRuns();
  }catch(e){}
}
function runState(r){
  if(r.error)return{cls:'bad',txt:'ошибка: '+r.error};
  const t=(r.tail?' · '+r.tail:'');
  if(r.pytest_rc===0)return{cls:'ok',txt:'pytest_rc=0'+t};
  if(r.pytest_rc!==null&&r.pytest_rc!==undefined)
    return{cls:(r.pytest_rc===1?'warn':'bad'),txt:'pytest_rc='+r.pytest_rc+t};
  return{cls:'warn',txt:'rc='+r.rc+' (pytest не дошёл)'};
}
function renderRuns(){
  const box=document.getElementById('runs'),n=document.getElementById('runsn');
  if(!box)return;
  if(n)n.textContent=RUNS.length?(RUNS.length+' прогон(ов), новый сверху')
                                :'прогонов пока нет';
  if(!RUNS.length){box.innerHTML='<span class="empty">результатов пока нет — запусти автотесты</span>';return;}
  box.innerHTML=RUNS.map((r,i)=>{
    const s=runState(r);
    const when=r.epoch?fmtTs(r.epoch,true):((r.date||'')+' '+(r.started||''));
    const fails=r.failed||[];
    const summ=(r.summary||[]).map(l=>esc(l)).join('<br>');
    let det='';
    if(summ)det+='<div class="rsumm">'+summ+'</div>';
    if(fails.length){
      det+=fails.map(f=>'<div class="fail"><div class="fid">'+esc(f.test)+'</div>'
        +(f.err?'<div class="ferr">'+esc(f.err)+'</div>':'')+'</div>').join('');
    }else if(!r.error){
      det+='<div class="empty">упавших тестов нет</div>';
    }
    if(r.error)det+='<div class="fid">'+esc(r.error)+'</div>';
    return '<div class="run">'
      +'<div class="rhead" onclick="toggleRun('+i+')" title="показать/скрыть детали">'
      +'<span class="rwhen">'+esc(when)+'</span>'
      +'<span class="rstate '+s.cls+'">'+esc(s.txt)+'</span>'
      +(fails.length?'<span class="rfail">'+fails.length+' failed</span>':'')
      +'<span class="rtog" id="rtog'+i+'">▾</span></div>'
      +'<div class="rdet" id="rdet'+i+'" style="display:none">'+det+'</div>'
      +'</div>';
  }).join('');
}
function toggleRun(i){
  const d=document.getElementById('rdet'+i),t=document.getElementById('rtog'+i);
  if(!d)return;
  const open=d.style.display!=='none';
  d.style.display=open?'none':'block';
  t.textContent=open?'▾':'▴';
}
let tTick=null;
function renderTests(t){
  const b=document.getElementById('tbtn'),s=document.getElementById('tstate'),sum=document.getElementById('tsum');
  if(tTick){clearInterval(tTick);tTick=null;}
  if(!t)return;
  if(t.state==='running'){
    b.disabled=true;b.textContent='Идёт прогон…';
    const upd=()=>{const e=t.started_ts?Math.max(0,Math.floor(Date.now()/1000-t.started_ts)):0;
      s.className='';s.textContent='старт '+t.started+' · '+e+' с';};
    upd();tTick=setInterval(upd,1000);
    sum.style.display='none';
    return;
  }
  b.disabled=false;b.textContent='▶ Автотесты dev-02 (~8 мин)';
  if(t.state==='done'){
    if(t.error){s.className='bad';s.textContent='ошибка: '+t.error;}
    else{s.className=(t.pytest_rc==0?'ok':(t.pytest_rc==1?'warn':'bad'));
      s.textContent='pytest_rc='+t.pytest_rc+(t.tail?' · '+t.tail:'');}
    const lines=(t.summary||[]).concat(t.tail?[t.tail]:[]);
    if(lines.length){sum.textContent=lines.join('\n');sum.style.display='block';}
    else{sum.style.display='none';}
  }else{s.className='';s.textContent='';sum.style.display='none';}
}
async function startTests(){
  if(!confirm('Запустить полный прогон автотестов на dev-02?\n\n~8 минут (git pull + pytest).\nПока идёт — не запускай /tests и /status.'))return;
  try{
    const r=await fetch('/api/tests',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    const d=await r.json();
    if(!d.ok)banner('✗ Тесты не запущены: '+d.error,'bad');
    else banner('Автотесты запущены (dev-02) — состояние сверху, дословный блок появится по готовности.','info');
  }catch(e){banner('✗ Ошибка запроса: '+e,'bad');}
  load();
}
let drTick=null,drOutTick=null;
async function refreshDrOut(){
  try{
    const r=await fetch('/api/drout',{cache:'no-store'});
    if(!r.ok)return;
    const t=await r.text();
    const o=document.getElementById('drout');
    o.textContent=t;o.style.display=t?'block':'none';
  }catch(e){}
}
function renderDr(d){
  const b0=document.getElementById('drb0'),b1=document.getElementById('drb1'),
        bak=document.getElementById('drbak'),s=document.getElementById('drstate');
  if(drTick){clearInterval(drTick);drTick=null;}
  if(drOutTick){clearInterval(drOutTick);drOutTick=null;}
  if(!d)return;
  if(d.state==='running'){
    b0.disabled=true;b1.disabled=true;bak.disabled=true;
    const upd=()=>{const e=d.started_ts?Math.max(0,Math.floor(Date.now()/1000-d.started_ts)):0;
      s.className='';s.textContent='dr_easy '+d.mode+' · старт '+d.started+' · '+e+' с';};
    upd();drTick=setInterval(upd,1000);
    refreshDrOut();drOutTick=setInterval(refreshDrOut,3000);
    return;
  }
  b0.disabled=false;b1.disabled=false;bak.disabled=false;
  if(d.state==='done'){
    s.className=(d.rc===0?'ok':'bad');
    s.textContent=d.mode+' · rc='+d.rc+(d.error?' · '+d.error:'');
    refreshDrOut();
  }else{s.className='';s.textContent='';}
}
async function startDr(mode){
  const bak=(document.getElementById('drbak').value||'').trim();
  if(mode==='fresh'){
    if(!confirm('Запустить dr_easy.py fresh?\n\n⚠ УДАЛИТ /var/lib/mongodb на na-22/23/24\nи соберёт ПУСТОЙ кластер (данных не будет).\n\nКлик = явное согласие на разрушение данных.'))return;
  }else{
    if(!bak){banner('✗ Укажите имя бэкапа для restore','bad');return;}
    if(!confirm('Запустить dr_easy.py restore '+bak+'?\n\n⚠ УДАЛИТ /var/lib/mongodb на na-22/23/24,\nпересоберёт кластер и восстановит данные\nиз бэкапа:\n  '+bak+'\n\nКлик = явное согласие на разрушение данных.'))return;
  }
  try{
    const r=await fetch('/api/dr',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({mode:mode,backup:bak})});
    const d=await r.json();
    if(!d.ok)banner('✗ Сценарий не запущен: '+d.error,'bad');
    else banner('DR-сценарий запущен ('+mode+') — дословный вывод ниже, таймер рядом с кнопками.','info');
  }catch(e){banner('✗ Ошибка запроса: '+e,'bad');}
  load();
}
let e2eTick=null,e2eOutTick=null;
async function refreshE2eOut(){
  try{
    const r=await fetch('/api/e2eout',{cache:'no-store'});
    if(!r.ok)return;
    const t=await r.text();
    const o=document.getElementById('e2eout');
    o.textContent=t;o.style.display=t?'block':'none';
  }catch(e){}
}
function renderE2e(d){
  const b=document.getElementById('e2ebtn'),s=document.getElementById('e2estate');
  if(e2eTick){clearInterval(e2eTick);e2eTick=null;}
  if(e2eOutTick){clearInterval(e2eOutTick);e2eOutTick=null;}
  if(!b||!d)return;
  if(d.state==='running'){
    b.disabled=true;
    const upd=()=>{const e=d.started_ts?Math.max(0,Math.floor(Date.now()/1000-d.started_ts)):0;
      s.className='';s.textContent='ТК-СКЗ-001 · старт '+d.started+' · '+e+' с';};
    upd();e2eTick=setInterval(upd,1000);
    refreshE2eOut();e2eOutTick=setInterval(refreshE2eOut,3000);
    return;
  }
  b.disabled=false;
  if(d.state==='done'){
    const pass=d.result==='PASS';
    s.className=(d.error?'bad':(pass?'ok':'bad'));
    s.textContent=(d.error?('ошибка: '+d.error):(d.result+' · '+(d.summary||[]).filter(x=>x.indexOf('PASSED')>0||x.indexOf('DURATION')>0).map(x=>x.replace('__SUMMARY_','')).join(' · ')))
      +(d.ended?' · завершён '+d.ended:'');
    refreshE2eOut();
  }else{s.className='';s.textContent='';}
}
async function startE2e(){
  if(!confirm('Запустить E2E ТК-СКЗ-001?\n\nБэкап → инцидент (mv .wt-файла) →\nблокировка БД → восстановление из копии.\n~2-10 минут, затрагивает тестовую БД e2e_check.\n\nКлик = согласие на запуск.'))return;
  try{
    const r=await fetch('/api/e2e',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    const d=await r.json();
    if(!d.ok)banner('✗ E2E не запущен: '+d.error,'bad');
    else banner('E2E ТК-СКЗ-001 запущен — вывод ниже, таймер рядом с кнопкой.','info');
  }catch(e){banner('✗ Ошибка запроса: '+e,'bad');}
  load();
}
let rkTick=null,rkOutTick=null;
async function refreshRkOut(){
  try{
    const r=await fetch('/api/rkout',{cache:'no-store'});
    if(!r.ok)return;
    const t=await r.text();
    const o=document.getElementById('rkout');
    o.textContent=t;o.style.display=t?'block':'none';
  }catch(e){}
}
function renderRk(d){
  const b0=document.getElementById('rkb0'),b1=document.getElementById('rkb1'),s=document.getElementById('rkstate');
  if(rkTick){clearInterval(rkTick);rkTick=null;}
  if(rkOutTick){clearInterval(rkOutTick);rkOutTick=null;}
  if(!b0||!d)return;
  if(d.state==='running'){
    b0.disabled=true;b1.disabled=true;
    const upd=()=>{const e=d.started_ts?Math.max(0,Math.floor(Date.now()/1000-d.started_ts)):0;
      s.className='';s.textContent='ТК-РКВ-007 '+d.mode+' · старт '+d.started+' · '+e+' с';};
    upd();rkTick=setInterval(upd,1000);
    refreshRkOut();rkOutTick=setInterval(refreshRkOut,3000);
    return;
  }
  b0.disabled=false;b1.disabled=false;
  if(d.state==='done'){
    const pass=d.result==='PASS';
    s.className=(d.error?'bad':(pass?'ok':'bad'));
    s.textContent=(d.error?('ошибка: '+d.error):(d.result+' · '+(d.summary||[]).filter(x=>x.indexOf('RESULT')<0&&x.indexOf('DURATION')<0).map(x=>x.replace('__SUMMARY_','')).join(' · ')))
      +(d.ended?' · завершён '+d.ended:'');
    refreshRkOut();
  }else{s.className='';s.textContent='';}
}
async function startRk(mode){
  const bak=(document.getElementById('rkbak').value||'').trim();
  const what=mode==='fresh'
    ? 'УДАЛИТЬ все файлы данных MongoDB на na-22/23/24\nи собрать новый пустой кластер.\n\nБэкапы и хранилище НЕ трогаются.'
    : 'УДАЛИТЬ все файлы данных MongoDB на na-22/23/24,\nсобрать новый кластер и восстановить инкрементальный бэкап'
      +(bak?': '+bak:' (последний в хранилище)')+'.';
  if(!confirm('ТК-РКВ-007 ('+mode+')\n\n'+what+'\n\nКлик = согласие на удаление данных.'))return;
  try{
    const r=await fetch('/api/rk',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({mode:mode,backup:bak})});
    const d=await r.json();
    if(!d.ok)banner('✗ ТК-РКВ-007 не запущен: '+d.error,'bad');
    else banner('ТК-РКВ-007 ('+mode+') запущен — вывод ниже.','info');
  }catch(e){banner('✗ Ошибка запроса: '+e,'bad');}
  load();
}
async function unlockRun(dry){
  if(!dry && !confirm('Снять ВСЕ блокировки БД на rs0?\n\nvisordb_control.maintenance / userLockout, admin.sbmLock.\nБлоки от integrity-проверки возвращаются при следующем скане,\nесли нарушения не устранены.\n\nКлик = согласие.'))return;
  const o=document.getElementById('unlockout'),s=document.getElementById('unlockstate');
  o.textContent='выполняется...';o.style.display='block';
  s.className='';s.textContent=dry?'просмотр...':'снятие...';
  try{
    const r=await fetch('/api/unlock',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({dry:dry})});
    const d=await r.json();
    if(!d.ok){banner('✗ '+(d.error||''),'bad');s.textContent='';o.style.display='none';}
    else{
      o.textContent=d.output;
      s.className=d.rc?'bad':'ok';
      if(d.rc!==0){
        s.textContent='Ошибка, rc='+d.rc;
        banner(dry?'Не удалось проверить блокировки.':'Не удалось снять блокировки.','bad');
      }else{
        s.textContent=dry?'Проверка завершена':'Блоки сняты';
        banner(dry?'Результат проверки ниже.':'Блоки сняты.',dry?'info':'ok');
      }
    }
  }catch(e){banner('✗ Ошибка запроса: '+e,'bad');s.textContent='';o.style.display='none';}
  load();
}
// ===================== Вкладка «События безопасности» =====================
// Секции строго по одному событию: кнопка запускает sec_events.py <key>,
// показываются выполненная команда, ответ команды и запись аудита из
// audit.log прокси; артефакты подчищаются самим скриптом (тихо).
const COPY_SVG='<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true">'+
  '<rect x="5.5" y="5.5" width="8" height="8" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.4"/>'+
  '<rect x="2.5" y="2.5" width="8" height="8" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.4"/></svg>';
let SECLIST=null;
async function renderSec(){
  const g=document.getElementById('sec-grid');
  if(!SECLIST){
    g.textContent='загрузка каталога событий…';
    try{
      const r=await fetch('/api/seclist');
      SECLIST=(await r.json()).events||[];
    }catch(e){g.textContent='✗ каталог событий не загрузился: '+e;return;}
  }
  if(g.dataset.built)return;
  g.innerHTML=SECLIST.map(e=>(
    '<div class="sec" id="sec-'+e.key+'">'+
    '<div class="sec-h"><b>'+esc(e.name)+'</b><span class="sec-id">id '+e.id+'</span></div>'+
    '<div class="sec-cat">'+esc(e.cat||'')+(e.imp?' · '+esc(e.imp):'')+'</div>'+
    (e.note?'<div class="sec-note">⚠ '+esc(e.note)+'</div>':'')+
    (e.trigger
      ?'<button class="sbtn" id="secbtn-'+e.key+'" onclick="runSec(\''+e.key+'\')">▶ Запустить</button> '+
       '<button class="sbtn sbtn-clear" onclick="clearSec(\''+e.key+'\')">✕ Очистить</button>'
      :'<button class="sbtn" disabled>без автоматического триггера</button>')+
    '<div class="sec-out" id="seco-'+e.key+'"></div>'+
    '<button class="copybtn" id="seccopy-'+e.key+'" title="Копировать вывод" '+
    'onclick="copySec(\''+e.key+'\')" style="display:none">'+COPY_SVG+'</button></div>')).join('');
  g.dataset.built='1';
}
function clearSec(k){
  const o=document.getElementById('seco-'+k);
  if(o){o.textContent='';o.style.display='none';}
  const c=document.getElementById('seccopy-'+k);
  if(c)c.style.display='none';
}
async function copySec(k){
  const o=document.getElementById('seco-'+k);
  if(!o||!o.textContent)return;
  const t=o.textContent;
  try{
    if(navigator.clipboard&&navigator.clipboard.writeText)await navigator.clipboard.writeText(t);
    else{const ta=document.createElement('textarea');ta.value=t;
      document.body.appendChild(ta);ta.select();document.execCommand('copy');ta.remove();}
    banner('Вывод скопирован.','ok');
  }catch(e){banner('✗ Копирование не удалось: '+e,'bad');}
}
async function runSec(k){
  const o=document.getElementById('seco-'+k),b=document.getElementById('secbtn-'+k);
  o.style.display='block';o.textContent='выполняется…';
  if(b){b.disabled=true;b.textContent='выполняется…';}
  try{
    const r=await fetch('/api/sec',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({event:k})});
    const d=await r.json();
    let t='Команда:\n'+(d.cmd||'')+'\n';
    if(d.out!==undefined)t+='\nОтвет команды:\n'+d.out+'\n';
    if(d.audit&&d.audit.length){
      const srcLbl=d.src==='journal'?'Ответ (журнал beholder, ноды)':'Ответ аудита (audit.log прокси)';
      t+='\n'+srcLbl+', записей: '+d.audit.length+':\n';
      d.audit.forEach(a=>{t+=JSON.stringify(a,null,2)+'\n';});
    }else if(d.cmd){
      t+='\nОтвет ('+(d.src==='journal'?'журнал beholder':'audit.log прокси')+'): событие не найдено\n';
    }
    if(d.cleanup!==undefined)t+='\nУборка (тихая): '+(d.cleanup.trim()?d.cleanup:'выполнено, артефакты убраны')+'\n';
    if(d.error)t+='\n✗ '+d.error;
    o.textContent=t;
    const cp=document.getElementById('seccopy-'+k);
    if(cp)cp.style.display='';
    if(d.ok)banner('Событие «'+(d.name||k)+'» проверено.','ok');
    else if(d.cmd)banner('Событие «'+(d.name||k)+'»: '+(d.error||''),'bad');
    else banner('✗ '+(d.error||''),'bad');
  }catch(e){
    o.textContent='✗ Ошибка запроса: '+e;
    const cp=document.getElementById('seccopy-'+k);
    if(cp)cp.style.display='';
  }
  if(b){b.disabled=false;b.textContent='▶ Запустить';}
}
render({nodes:NODES.map(n=>({label:n.label,ok:true,
  units:Object.fromEntries(n.units.map(u=>[u,'?']))}))});
load();
fetchRuns();
setInterval(load,12000);
</script>
</body>
</html>
"""

HTML = PAGE.replace("__NODES_JSON__", json.dumps(
    [{"label": n["label"], "units": n["units"]} for n in NODES],
    ensure_ascii=False)).replace("__LAN__", LAN_HINT)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, ctype, body):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass

    def _login(self):
        """POST /login: проверка формы -> Set-Cookie -> redirect на главную."""
        try:
            ln = int(self.headers.get("Content-Length") or 0)
            f = parse_qs(self.rfile.read(ln or 0).decode("utf-8", "replace"))
            u = (f.get("u") or [""])[0]
            p = (f.get("p") or [""])[0]
        except Exception:
            u, p = "", ""
        if u == WEB_USER and p == WEB_PASS:
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie",
                             "svcboard=" + LOGIN_TOKEN
                             + "; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            _deny(self, "Неверный логин или пароль")

    def do_GET(self):
        if not _authorized(self):
            _deny(self)
            return
        if self.path in ("/", "/index.html"):
            self._send(200, "text/html", HTML)
        elif self.path == "/api/status":
            try:
                payload = get_status()
                payload["tests"] = tests_snapshot()
                payload["dr"] = dr_snapshot()
                payload["e2e"] = e2e_snapshot()
                payload["rk"] = rk_snapshot()
                payload["avail"] = {"tests": os.path.exists(RUNNER),
                                    "dr": os.path.exists(DR_EASY),
                                    "e2e": os.path.exists(E2E_TEST),
                                    "rk": os.path.exists(RK_TEST),
                                    "unlock": os.path.exists(UNLOCK_TEST)}
                payload["history"] = history_payload()
                payload["hist_n"] = len(TESTS_HIST)
                payload["hist_fail"] = tests_hist_fail_count()
                self._send(200, "application/json",
                           json.dumps(payload, ensure_ascii=False))
            except Exception as e:
                self._send(500, "application/json",
                           json.dumps({"error": repr(e)}, ensure_ascii=False))
        elif self.path == "/api/drout":
            self._send(200, "text/plain", dr_out_tail())
        elif self.path == "/api/e2eout":
            try:
                with open(E2E_OUT, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()
                self._send(200, "text/plain", "".join(lines[-60:]))
            except Exception:
                self._send(200, "text/plain", "")
        elif self.path == "/api/rkout":
            try:
                with open(RK_OUT, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()
                self._send(200, "text/plain", "".join(lines[-60:]))
            except Exception:
                self._send(200, "text/plain", "")
        elif self.path == "/api/ls":
            try:
                payload = {"status": ls_status(), "run": ls_snapshot(),
                           "out": ls_tail(), "metrics": ls_cards()}
                self._send(200, "application/json",
                           json.dumps(payload, ensure_ascii=False))
            except Exception as e:
                self._send(500, "application/json",
                           json.dumps({"error": repr(e)}, ensure_ascii=False))
        elif self.path == "/api/tests_hist":
            with tests_hist_lock:
                blob = json.dumps({"runs": TESTS_HIST}, ensure_ascii=False)
            self._send(200, "application/json", blob)
        elif self.path == "/api/seclist":
            self._send(200, "application/json",
                       json.dumps({"events": sec_list()}, ensure_ascii=False))
        else:
            self._send(404, "text/plain", "not found")

    def do_POST(self):
        if self.path == "/login":
            self._login()
            return
        if not _authorized(self):
            _deny(self)
            return
        if self.path not in ("/api/svc", "/api/tests", "/api/dr", "/api/ls",
                             "/api/e2e", "/api/rk", "/api/unlock", "/api/sec"):
            self._send(404, "text/plain", "not found")
            return
        try:
            ln = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(ln) or b"{}")
            if self.path == "/api/svc":
                res = do_action(req.get("node", ""), req.get("unit", ""),
                                req.get("action", ""))
            elif self.path == "/api/dr":
                res = start_dr(req.get("mode", ""), req.get("backup", ""))
            elif self.path == "/api/e2e":
                res = start_e2e()
            elif self.path == "/api/rk":
                res = start_rk(req.get("mode", ""), req.get("backup", ""))
            elif self.path == "/api/unlock":
                res = run_unlock(bool(req.get("dry")))
            elif self.path == "/api/sec":
                res = run_sec(req.get("event", ""))
            elif self.path == "/api/ls":
                act = req.get("action", "")
                if act == "stop":
                    res = ls_stop()
                else:
                    res = ls_start(act, req.get("target", ""),
                                   req.get("workload", "workloada"),
                                   req.get("threads", 4),
                                   req.get("records", 10000))
            else:
                res = start_tests()
            self._send(200, "application/json",
                       json.dumps(res, ensure_ascii=False))
        except Exception as e:
            self._send(500, "application/json",
                       json.dumps({"ok": False, "error": repr(e)},
                                  ensure_ascii=False))


def main():
    open_browser = "--no-open" not in sys.argv
    try:
        server = ThreadingHTTPServer((BIND, HTTP_PORT), Handler)
    except OSError as e:
        log("cannot bind %s:%d - %r" % (BIND, HTTP_PORT, e))
        sys.exit(1)
    log("svcboard: http://127.0.0.1:%d (LAN: %s)" % (HTTP_PORT, LAN_IP or "n/a"))
    threading.Thread(target=recorder_loop, daemon=True).start()
    log("history recorder started (60s poll)")
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(
            "http://127.0.0.1:%d" % HTTP_PORT)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("stopping...")
    finally:
        with tunnel_lock:
            if tunnel_proc is not None and tunnel_proc.poll() is None:
                try:
                    tunnel_proc.kill()
                except Exception:
                    pass
        server.server_close()


if __name__ == "__main__":
    main()
