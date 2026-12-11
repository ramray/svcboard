# -*- coding: utf-8 -*-
"""Runbook runner: tests on 10.228.147.28 through the laptop tunnel (127.0.0.1:2222).

Sequence (per runbook):
  cd visordb-proxy/tests/integration/
  sudo su          (password from creds.json, if asked)
  git -c http.sslVerify=false pull
  exit             (only if we really got root)
  uv run pytest --uri mongodb://<user>:<pass>@na-57.nota.tech:27018

Markers: __M1_CD, __M2_UID, __M3_GIT_RC, __M4_PYTEST_RC.
"""
import json
import os
import re
import socket
import sys
import time
import traceback

import paramiko


def load_creds():
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.environ.get("SVCBOARD_CREDS"),
                 os.path.join(here, "creds.json"),
                 os.path.join(here, "..", "svcboard", "creds.json")):
        if path and os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    sys.exit("creds.json не найден — скопируйте creds.example.json и заполните "
             "(или задайте SVCBOARD_CREDS)")

# SVCBOARD_DIRECT=1 (запуск на ноутбуке): без локального туннеля 2222 -
# ходим на dev-02 напрямую; лог всегда рядом со скриптом (свой ssh-lab).
if os.environ.get("SVCBOARD_DIRECT") == "1":
    HOST, PORT = "10.228.147.28", 22
else:
    HOST, PORT = "127.0.0.1", 2222
CREDS = load_creds()
USER, PASS = CREDS["ssh_user"], CREDS["ssh_pass"]
MU, MP = CREDS["mongo_user"], CREDS["mongo_pass"]
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "runbook-log.txt")
GIT_TIMEOUT = 600        # s
PYTEST_TIMEOUT = 2700    # s

summary = {"CD_RC": "?", "UID": "?", "GIT_RC": "?NOT_REACHED", "PYTEST_RC": "?NOT_REACHED"}
raw = bytearray()
chan = [None]


def clean(t):
    t = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", t)
    t = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", t)
    t = re.sub(r"\x1b[@-Z\\-_]", "", t)
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    return t


def seg_since(pos=0):
    return clean(raw[pos:].decode("utf-8", "replace"))


def wait_for(pattern, timeout, label, since=0):
    deadline = time.time() + timeout
    rx = re.compile(pattern, re.M)
    while True:
        m = rx.search(seg_since(since))
        if m:
            return m
        if time.time() > deadline:
            raise TimeoutError("wait_for %ds EXPIRED: %s" % (timeout, label))
        try:
            chunk = chan[0].recv(65536)
        except socket.timeout:
            continue
        if not chunk:
            raise RuntimeError("channel CLOSED while waiting %s; tail:\n%s" % (label, seg_since(since)[-1500:]))
        raw.extend(chunk)


def send(line):
    chan[0].sendall((line + "\n").encode("utf-8"))
    time.sleep(0.3)


def main():
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    cli.connect(HOST, PORT, username=USER, password=PASS,
                look_for_keys=False, allow_agent=False,
                timeout=30, banner_timeout=30, auth_timeout=30)
    sys.stdout.write("__CONNECTED__ %s:%d user=%s\n" % (HOST, PORT, USER))
    sys.stdout.flush()
    chan[0] = cli.invoke_shell(term="xterm-200", width=220, height=60)
    chan[0].settimeout(1.0)

    wait_for(r"(?m)[#$%>] ?$", 25, "initial prompt")

    # 1) cd
    send("cd visordb-proxy/tests/integration/; echo __M1_CD=$?; pwd")
    summary["CD_RC"] = wait_for(r"__M1_CD=(-?\d+)", 90, "cd marker").group(1)

    # 2) sudo su (interactive, password if asked)
    since = len(raw)
    send("sudo su")
    pw_sent = 0
    deadline = time.time() + 25
    while time.time() < deadline:
        s = seg_since(since)
        n_pw = len(re.findall(r"(password for|^\s*password:)", s, re.I | re.M))
        if n_pw > pw_sent and pw_sent < 3:
            send(PASS)
            pw_sent += 1
            continue
        if re.search(r"(?m)# ?$", s):
            break
        if re.search(r"(?i)sudoers", s):
            break
        try:
            chunk = chan[0].recv(65536)
        except socket.timeout:
            continue
        if not chunk:
            break
        raw.extend(chunk)

    send("echo __M2_UID=$(id -u)/$(id -un)")
    summary["UID"] = wait_for(r"__M2_UID=(\d+)/(\S+)", 30, "uid marker").group(0).split("=", 1)[1]

    # 3) git pull
    send("git -c http.sslVerify=false pull; echo __M3_GIT_RC=$?")
    try:
        summary["GIT_RC"] = wait_for(r"__M3_GIT_RC=(-?\d+)", GIT_TIMEOUT, "git marker").group(1)
    except Exception as e:
        summary["GIT_RC"] = "__WAIT_FAIL"
        sys.stdout.write("__GIT_WAIT_FAIL: %s\n" % str(e)[:400])
        try:
            chan[0].send(b"\x03")  # Ctrl-C
        except Exception:
            pass
        time.sleep(2)

    # 4) exit root shell (only if we are root)
    if summary["UID"].startswith("0/"):
        since = len(raw)
        send("exit")
        try:
            wait_for(r"(?m)\$ $", 15, "back-to-user-prompt", since=since)
        except Exception as e:
            sys.stdout.write("__EXIT_WAIT_FAIL: %s\n" % str(e)[:300])

    # 5) pytest
    send("uv run pytest --uri 'mongodb://%s:%s@na-57.nota.tech:27018' "
         "--mongo-uri 'mongodb://%s:%s@na-22.nota.tech:27017/?authSource=admin&replicaSet=rs0'; "
         "echo __M4_PYTEST_RC=$?" % (MU, MP, MU, MP))
    try:
        summary["PYTEST_RC"] = wait_for(r"__M4_PYTEST_RC=(-?\d+)", PYTEST_TIMEOUT, "pytest marker").group(1)
    except Exception as e:
        summary["PYTEST_RC"] = "__WAIT_FAIL"
        sys.stdout.write("__PYTEST_WAIT_FAIL: %s\n" % str(e)[:400])
        try:
            chan[0].send(b"\x03")
        except Exception:
            pass
        time.sleep(2)

    try:
        chan[0].send("exit\n")
        time.sleep(0.5)
    except Exception:
        pass
    cli.close()


def dump():
    text = seg_since(0)
    out = []
    out.append("=== SUMMARY ===")
    for k in ("CD_RC", "UID", "GIT_RC", "PYTEST_RC"):
        out.append("__SUMMARY_%s=%s" % (k, summary[k]))
    out.append("=== VERBATIM LOG (ANSI escapes and CR stripped; text otherwise untouched) ===")
    out.append(text)
    out.append("=== END ===")
    full = "\n".join(out) + "\n"
    sys.stdout.write(full)
    sys.stdout.flush()
    try:
        with open(LOG_PATH, "w", encoding="utf-8", newline="\n") as f:
            f.write(full)
    except Exception as e:
        sys.stdout.write("__LOG_WRITE_FAIL: %s\n" % e)


if __name__ == "__main__":
    code = 0
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        code = 2
    finally:
        dump()
    sys.exit(code)
