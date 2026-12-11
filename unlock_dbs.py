#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""unlock_dbs.py — поиск и снятие блокировок на тестовом кластере rs0.

Ищет блоки в:
  1. visordb_control.maintenance (locked=true)   — блоки БД/СУБД от integrity-проверки
  2. visordb_control.userLockout (isLocked=true) — блокировки пользователей
  3. admin.sbmLock                               — блок sbm (по умолчанию только
                                                   показать; удалить — флагом --sbm)

usage: python3 unlock_dbs.py [--dry-run] [--sbm]

Учётные данные берутся из creds.json (рядом со скриптом, либо ../svcboard/creds.json,
либо путь из переменной SVCBOARD_CREDS) — см. creds.example.json.
"""
import base64
import json
import os
import sys

import paramiko

NODES = ["10.228.147.22", "10.228.147.23", "10.228.147.24"]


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


CREDS = load_creds()
USER, PASS = CREDS["ssh_user"], CREDS["ssh_pass"]
MU, MP = CREDS["mongo_user"], CREDS["mongo_pass"]
NODE = NODES[1]  # mongosh с rs0-URI сам найдёт primary
URI = ("mongodb://%s:%s@%s:27017,%s:27017,%s:27017/?authSource=admin&replicaSet=rs0"
       % (MU, MP, NODES[0], NODES[1], NODES[2]))

DRY = "--dry-run" in sys.argv
SBM = "--sbm" in sys.argv

JS = """
var dry = %(dry)s;
var vd = db.getSiblingDB('visordb_control');
var adm = db.getSiblingDB('admin');

print('== 1. visordb_control.maintenance (locked=true):');
var maint = vd.maintenance.find({locked: true}, {_id: 1, reason: 1, lockedAt: 1});
var mN = 0;
maint.forEach(function (d) {
    print('  ' + d._id + ' | ' + (d.reason || '') + ' | ' + (d.lockedAt || ''));
    mN++;
});
print('  найдено: ' + mN);
if (!dry && mN > 0) {
    var r = vd.maintenance.updateMany(
        {locked: true},
        {$set: {locked: false, reason: '', updatedAt: new Date()}});
    print('  снято: ' + r.modifiedCount);
}

print('== 2. visordb_control.userLockout (isLocked=true):');
var uN = 0;
vd.userLockout.find({isLocked: true}, {_id: 1, attempts: 1}).forEach(function (d) {
    print('  ' + d._id + ' attempts=' + d.attempts);
    uN++;
});
print('  найдено: ' + uN);
if (!dry && uN > 0) {
    var r2 = vd.userLockout.updateMany(
        {isLocked: true},
        {$set: {isLocked: false, attempts: 0, updatedAt: new Date()}});
    print('  снято: ' + r2.modifiedCount);
}

print('== 3. admin.sbmLock:');
var sN = 0;
adm.sbmLock.find().forEach(function (d) { print('  ' + JSON.stringify(d)); sN++; });
print('  найдено: ' + sN);
if (sN > 0) {
    if (dry) {
        print('  dry-run: не трогаю');
    } else if (%(sbm)s) {
        var r3 = adm.sbmLock.deleteMany({});
        print('  удалено: ' + r3.deletedCount + ' (--sbm)');
    } else {
        print('  ОСТАВЛЕНО: удалить вручную или запустить с --sbm (убедитесь, '
              + 'что sbm-операция не выполняется!)');
    }
}

print('== ИТОГ:');
print('  maintenance locked осталось: ' + vd.maintenance.countDocuments({locked: true}));
print('  userLockout locked осталось: ' + vd.userLockout.countDocuments({isLocked: true}));
print('  sbmLock осталось: ' + adm.sbmLock.countDocuments({}));
""" % {"dry": "true" if DRY else "false", "sbm": "true" if SBM else "false"}


def main():
    b64 = base64.b64encode(JS.encode("utf-8")).decode("ascii")
    cmd = ("echo %s | base64 -d > /tmp/_unlock.js && mongosh '%s' --quiet "
           "--file /tmp/_unlock.js; rc=$?; rm -f /tmp/_unlock.js; exit $rc"
           % (b64, URI))
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    cli.connect(NODE, username=USER, password=PASS, look_for_keys=False,
                allow_agent=False, timeout=10, banner_timeout=15, auth_timeout=15)
    si, so, se = cli.exec_command(cmd, timeout=120)
    out = so.read().decode("utf-8", "replace")
    err = se.read().decode("utf-8", "replace")
    cli.close()
    print(out, end="")
    if err.strip():
        print(err, file=sys.stderr)
    return 0 if "maintenance locked осталось: 0" in out else 1


if __name__ == "__main__":
    sys.exit(main())
