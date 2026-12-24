#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sec_events.py — проверка событий безопасности, по одному событию за запуск.

Для события выполняется команда-триггер через vishell на na-57 (прокси),
затем из /var/log/visordb-proxy/audit.log (na-57) читается запись аудита с
соответствующим atype, затем «тихая уборка» созданных артефактов.

usage: python3 sec_events.py --list       — каталог событий (JSON)
       python3 sec_events.py <key>        — выполнить проверку события
Результат — JSON в stdout:
  {ok, key, id, name, cmd, out, audit: [...], cleanup, error}

Учётные данные берутся из creds.json (рядом со скриптом, либо ../svcboard/creds.json,
либо путь из переменной SVCBOARD_CREDS) — см. creds.example.json.
"""
import base64
import json
import os
import sys
import time

import paramiko

PROXY = "10.228.147.57"
PROXY_PORT = 27018
AUDIT_LOG = "/var/log/visordb-proxy/audit.log"

# тестовые артефакты (все в одной БД — уборка сводится к dropDatabase)
DB = "sec_events_test"
COLL = "probe"
USER = "sec_ev_user"
UPASS = "SecEvPass1!"
ROLE = "sec_ev_role"
ROLE2 = "sec_ev_role2"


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
SSH_USER, SSH_PASS = CREDS["ssh_user"], CREDS["ssh_pass"]
MU, MP = CREDS["mongo_user"], CREDS["mongo_pass"]
# audit.log читается только из-под root (каталог /var/log/visordb-proxy);
# пароль sudo совпадает с ssh
SUDO = "echo '%s' | sudo -S -p '' " % SSH_PASS


def ssh(cmd, timeout=90, host=None):
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(host or PROXY, username=SSH_USER, password=SSH_PASS,
              look_for_keys=False, allow_agent=False, timeout=10)
    _, so, se = c.exec_command(cmd, timeout=timeout)
    out = so.read().decode("utf-8", "replace")
    err = se.read().decode("utf-8", "replace")
    c.close()
    return out + err


def run_js(js, db=""):
    """Выполнить JS через vishell на na-57 (прокси) — команды идут через прокси,
    поэтому события аудита пишутся в audit.log прокси."""
    b64 = base64.b64encode(js.encode("utf-8")).decode()
    # authSource обязателен: с путём /db источником аутентификации стала бы сама БД
    path = ("/%s?authSource=admin" % db) if db else ""
    uri = "visordb://%s:%s@%s:%d%s" % (MU, MP, PROXY, PROXY_PORT, path)
    cmd = ("echo %s | base64 -d > /tmp/sec_ev.js; "
           "timeout 60 vishell '%s' --quiet --eval \"$(cat /tmp/sec_ev.js)\" 2>&1; "
           "rm -f /tmp/sec_ev.js" % (b64, uri))
    return ssh(cmd).strip()


def audit_size():
    out = ssh(SUDO + " sh -c 'wc -c < %s'" % AUDIT_LOG)
    for tok in out.split():
        if tok.isdigit():
            return int(tok)
    raise RuntimeError("размер audit.log не получен: %s" % out.strip())


def audit_new(atype, size0):
    """Новые записи audit.log (после size0) с указанным atype.

    Логгер пишет буферизованно — записи могут появиться с задержкой,
    поэтому опрашиваем до ~25 с."""
    for attempt in range(9):
        out = ssh(SUDO + " sh -c 'tail -c +%d %s'" % (size0 + 1, AUDIT_LOG))
        found = []
        for line in out.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("atype") == atype:
                found.append(d)
        if found:
            return found
        if attempt < 8:
            time.sleep(3)
    return []


# ── события beholder: источник — журналы нод (journalctl -u beholder) ─────────
NODES = ["10.228.147.22", "10.228.147.23", "10.228.147.24"]


def node_now():
    """Локальное время ноды для journalctl --since."""
    return ssh("date '+%Y-%m-%d %H:%M:%S'", host=NODES[0]).strip()


def run_sh_steps(steps):
    """Выполнить shell-шаги на нодах: [(host|None, cmd), ...], None = все ноды."""
    out = []
    for host, cmd in steps:
        hosts = [host] if host else NODES
        for h in hosts:
            r = ssh(SUDO + " sh -c '" + cmd + "'", host=h)
            if r.strip():
                out.append("%s: %s" % (h[-2:], r.strip()[:120]))
    return "\n".join(out)


def journal_new(atype, t0):
    """Новые события beholder в журналах нод (с since) с указанным atype."""
    found = []
    for attempt in range(3):
        for n in NODES:
            out = ssh(SUDO + " journalctl -u beholder --since '%s' --no-pager "
                      "2>/dev/null" % t0, host=n)
            for line in out.splitlines():
                idx = line.find('{"tag"')
                if idx < 0:
                    continue
                try:
                    d = json.loads(line[idx:])
                except ValueError:
                    continue
                if d.get("atype") == atype:
                    d["_node"] = n
                    found.append(d)
        if found:
            return found
        if attempt < 2:
            time.sleep(3)
    return []


# ── строители JS ──────────────────────────────────────────────────────────────
# В VisorDB пользователи и роли живут в центральном хранилище и ПЕРЕЖИВАЮТ
# dropDatabase — полная уборка артефактов = dropUser + dropRole ×2 + dropDatabase.
# Выражения без printjson — уборка молчит, если всё снято (safe() печатает
# только реальные ошибки).
SDB = "db.getSiblingDB('%s')" % DB
DROP_DB = ("%s.dropUser('%s');\n"
           "%s.dropRole('%s');\n"
           "%s.dropRole('%s');\n"
           "%s.dropDatabase();\n"
           "print('');"
           % (SDB, USER, SDB, ROLE, SDB, ROLE2, SDB))
CREATE_USER = ("printjson(%s.createUser({user: '%s', pwd: '%s', "
               "roles: [{role: 'readWrite', db: '%s'}]}));"
               % (SDB, USER, UPASS, DB))
CREATE_ROLE = ("printjson(%s.createRole({role: '%s', privileges: "
               "[{resource: {db: '%s', collection: '%s'}, actions: ['find']}], "
               "roles: []}));" % (SDB, ROLE, DB, COLL))
CREATE_ROLE2 = ("printjson(%s.createRole({role: '%s', privileges: "
                "[{resource: {db: '%s', collection: '%s'}, actions: ['find']}], "
                "roles: []}));" % (SDB, ROLE2, DB, COLL))
CREATE_COLL = "printjson(%s.createCollection('%s'));" % (SDB, COLL)
SEED_COLL = ("printjson(%s.%s.insertMany([{_id: 'doc1', n: 1}, "
             "{_id: 'doc2', n: 2}]));" % (SDB, COLL))
# vishell не имеет db.collection.save — сохранение js-функции через insertOne
SAVE_FN = ("%s.getCollection('system.js').insertOne({_id: 'sec_ev_fn', "
           "value: function () { return 1; }});" % SDB)
# DLS включает только владелец коллекции (OWNER) — см. dac_manager_commands.cpp
GRANT_OWNER = ("printjson(db.adminCommand({grantPermission: 1, username: "
               "'admin', database: '%s', collection: '%s', "
               "permission_level: 'OWNER'}));" % (DB, COLL))
REVOKE_OWNER = ("printjson(db.adminCommand({revokePermission: 1, username: "
                "'admin', database: '%s', collection: '%s', "
                "permission_level: 'OWNER'}));" % (DB, COLL))
ACTIVATE_DAC = ("printjson(db.adminCommand({activateDAC: 1, dacDB: ['%s']}));"
                % DB)
DEACTIVATE_DAC = ("printjson(db.adminCommand({deactivateDAC: 1, "
                  "dacDB: ['%s']}));" % DB)

# ── события beholder (журналы нод): файловые триггеры ─────────────────────────
# Под контроль берутся только watch-файлы beholder; /etc/mongos.conf безопасен —
# mongos на нодах не запущен.
WFILE = "/etc/mongos.conf"
WFILE_BAK = "/tmp/sec_ev_mongos.conf.bak"
COMMIT_WFILE = ("printjson(db.adminCommand({beholder: 1, cmd: 'commit', "
                "paths: ['%s'], reason: 'события безопасности: тест файла', "
                "confirmDeletion: false}));" % WFILE)
RECOMMIT_WFILE = ("printjson(db.adminCommand({beholder: 1, cmd: 'commit', "
                  "paths: ['%s'], reason: 'возврат эталона', "
                  "confirmDeletion: false}));" % WFILE)
CHECK_ADMIN = ("try { print('check ok=' + db.adminCommand({checkDBIntegrity: "
               "'admin'}).ok); } catch (e) { print('check: ' + e); }")
# vishell запрещает прямой доступ к visordb_control — снятие блоков maintenance
# идёт mongosh-ом с ноды по rs0-URI (пишет в primary, как unlock_dbs.py)
MAINT_CLEAR_SH = [(NODES[1],
                   "mongosh \"mongodb://%s:%s@na-22.nota.tech:27017,"
                   "na-23.nota.tech:27017,na-24.nota.tech:27017/"
                   "?authSource=admin&replicaSet=rs0\" --quiet --eval "
                   "\"db.getSiblingDB(\\\"visordb_control\\\")"
                   ".maintenance.updateMany({locked: true}, {\\$set: "
                   "{locked: false, reason: \\\"\\\", updatedAt: new Date()}})\""
                   % (MU, MP))]
UNLOCK_QUIET = ("try { printjson(db.adminCommand({unlockDBMS: 1})); } "
                "catch (e) { print('! ' + e); }")

# права в ДУД (формы из session_dac.cpp; уровень — строго в верхнем регистре,
# см. dac_types.hpp; scope — коллекция, без document_id)
GRANT_PERM = ("printjson(db.adminCommand({grantPermission: 1, username: '%s', "
              "database: '%s', collection: '%s', "
              "permission_level: 'READ'}));" % (USER, DB, COLL))
REVOKE_PERM = ("printjson(db.adminCommand({revokePermission: 1, username: '%s', "
               "database: '%s', collection: '%s', "
               "permission_level: 'READ'}));" % (USER, DB, COLL))

# блоки СУБД/БД: уборка снимает блок и напрямую чистит maintenance
MAINT_CLEAR = ("db.getSiblingDB('visordb_control').maintenance.updateMany("
               "{locked: true}, {$set: {locked: false, reason: '', "
               "updatedAt: new Date()}});")


def E(key, eid, name, cat, imp, cmd, prep="", main="", clean="", note="",
      uri_db="", src="audit", prep_sh=None, main_sh=None, clean_sh=None):
    """src: 'audit' — ответ из audit.log прокси; 'journal' — из журналов
    beholder на нодах. *_sh — shell-шаги на нодах [(host|None, cmd), ...]."""
    return {"key": key, "id": eid, "name": name, "cat": cat, "imp": imp,
            "cmd": cmd, "prep": prep, "main": main, "clean": clean,
            "note": note, "uri_db": uri_db, "src": src,
            "prep_sh": prep_sh or [], "main_sh": main_sh or [],
            "clean_sh": clean_sh or []}


_EVENT_LIST = [
    E("createUser", "001", "Создание нового пользователя",
      "Управление учетными записями пользователей", "Критический",
      'db.getSiblingDB("sec_events_test").createUser({user: "sec_ev_user", '
      'pwd: "****", roles: [{role: "readWrite", db: "sec_events_test"}]})',
      main="printjson(%s.createUser({user: '%s', pwd: '%s', roles: "
           "[{role: 'readWrite', db: '%s'}]}));" % (SDB, USER, UPASS, DB),
      clean=DROP_DB),

    E("updateUser", "002", "Обновление данных пользователя",
      "Управление учетными записями пользователей", "Критический",
      'db.getSiblingDB("sec_events_test").updateUser("sec_ev_user", '
      '{roles: [{role: "read", db: "sec_events_test"}]})',
      prep=CREATE_USER,
      main="printjson(%s.updateUser('%s', {roles: [{role: 'read', db: '%s'}]}));"
           % (SDB, USER, DB),
      clean=DROP_DB),

    E("authenticate", "007", "Событие аутентификации",
      "Идентификация и аутентификация", "Критический",
      'db.getSiblingDB("admin").auth("<user>", "<password>")   // новое '
      'подключение к прокси',
      main="var rc = db.getSiblingDB('admin').auth('%s', '%s');\n"
           "print('auth rc=' + rc);" % (MU, MP)),

    E("shutdown", "008", "Остановка сервера СУБД",
      "Запуск/остановка компонентов", "Высокий",
      "db.adminCommand({shutdown: 1})",
      note="не автоматизировано: требует остановки mongod "
           "(выполняется вручную в окно обслуживания)"),

    E("startup", "009", "Запуск сервера СУБД",
      "Запуск/остановка компонентов", "Высокий",
      "systemctl start mongod   // или restart",
      note="не автоматизировано: требует запуска/перезапуска mongod "
           "(выполняется вручную)"),

    E("setParameter", "010", "Установка параметра",
      "Изменение настроек", "Высокий",
      "db.adminCommand({setParameter: 1, logLevel: 2})",
      main="printjson(db.adminCommand({setParameter: 1, logLevel: 2}));",
      clean="printjson(db.adminCommand({setParameter: 1, logLevel: 0}));",
      note="logLevel возвращается в 0"),

    E("setClusterParameter", "011", "Установка параметра кластера",
      "Изменение настроек", "Высокий",
      "db.adminCommand({setClusterParameter: {chunkSize: 64}})",
      prep="var p = db.adminCommand({getClusterParameter: 1});\n"
           "var v = 65;\n"
           "if (p.clusterParameters) p.clusterParameters.forEach(function (x) "
           "{ if (x.chunkSize !== undefined) v = x.chunkSize; });\n"
           "%s.state.insertOne({_id: 'chunkSizePrev', v: v});\n"
           "print('prev chunkSize=' + v);" % SDB,
      main="printjson(db.adminCommand({setClusterParameter: "
           "{chunkSize: 64}}));",
      clean="var d = %s.state.findOne({_id: 'chunkSizePrev'});\n"
            "printjson(db.adminCommand({setClusterParameter: "
            "{chunkSize: (d ? d.v : 65)}}));\n" % SDB + DROP_DB,
      note="предыдущее значение параметра запоминается и восстанавливается; "
           "на этой сборке (rs0 без шардинга) кластерные параметры не "
           "зарегистрированы — событие фиксируется с результатом «неуспешный»"),

    E("replSetReconfig", "013", "Настройка набора реплик",
      "Изменение настроек", "Высокий",
      "db.adminCommand({replSetReconfig: cfg})   // cfg.version + 1, "
      "состав не меняется",
      main="var c = db.adminCommand({replSetGetConfig: 1}).config;\n"
           "c.version = c.version + 1;\n"
           "printjson(db.adminCommand({replSetReconfig: c}));",
      note="конфигурация не меняется — увеличивается только version"),

    E("createDatabase", "014", "Создание БД", "Контроль объектов", "Высокий",
      'db.getSiblingDB("sec_events_test").createCollection("probe")   // БД '
      'создаётся неявно',
      main=CREATE_COLL,
      clean=DROP_DB),

    E("dropDatabase", "015", "Удаление БД", "Контроль объектов", "Высокий",
      'db.getSiblingDB("sec_events_test").dropDatabase()',
      prep=CREATE_COLL + SEED_COLL,
      main="printjson(%s.dropDatabase());" % SDB),

    E("createCollection", "016", "Создание коллекции", "Контроль объектов",
      "Высокий",
      'db.getSiblingDB("sec_events_test").createCollection("probe")',
      main=CREATE_COLL,
      clean=DROP_DB),

    E("dropCollection", "017", "Удаление коллекции", "Контроль объектов",
      "Высокий",
      'db.getSiblingDB("sec_events_test").probe.drop()',
      prep=CREATE_COLL,
      main="printjson(%s.%s.drop());" % (SDB, COLL),
      clean=DROP_DB),

    E("createRole", "018", "Создание роли", "Управление доступом", "Критический",
      'db.getSiblingDB("sec_events_test").createRole({role: "sec_ev_role", '
      'privileges: [{resource: {db: "sec_events_test", collection: "probe"}, '
      'actions: ["find"]}], roles: []})',
      main=CREATE_ROLE,
      clean=DROP_DB),

    E("dropRole", "019", "Удаление роли", "Управление доступом", "Критический",
      'db.getSiblingDB("sec_events_test").dropRole("sec_ev_role")',
      prep=CREATE_ROLE,
      main="printjson(%s.dropRole('%s'));" % (SDB, ROLE),
      clean=DROP_DB),

    E("updateRole", "020", "Обновление роли", "Управление доступом",
      "Критический",
      'db.getSiblingDB("sec_events_test").updateRole("sec_ev_role", '
      '{privileges: [{resource: {db: "sec_events_test", collection: "probe"}, '
      'actions: ["find", "insert"]}]})',
      prep=CREATE_ROLE,
      main="printjson(%s.updateRole('%s', {privileges: [{resource: "
           "{db: '%s', collection: '%s'}, actions: ['find', 'insert']}]}));"
           % (SDB, ROLE, DB, COLL),
      clean=DROP_DB),

    E("grantRolesToUser", "021", "Назначение роли", "Управление доступом",
      "Критический",
      'db.getSiblingDB("sec_events_test").grantRolesToUser("sec_ev_user", '
      '[{role: "sec_ev_role", db: "sec_events_test"}])',
      prep=CREATE_USER + CREATE_ROLE,
      main="printjson(%s.grantRolesToUser('%s', [{role: '%s', db: '%s'}]));"
           % (SDB, USER, ROLE, DB),
      clean=DROP_DB),

    E("revokeRolesFromUser", "022", "Отзыв роли", "Управление доступом",
      "Критический",
      'db.getSiblingDB("sec_events_test").revokeRolesFromUser("sec_ev_user", '
      '[{role: "sec_ev_role", db: "sec_events_test"}])',
      prep=CREATE_USER + CREATE_ROLE
           + "printjson(%s.grantRolesToUser('%s', [{role: '%s', db: '%s'}]));"
             % (SDB, USER, ROLE, DB),
      main="printjson(%s.revokeRolesFromUser('%s', [{role: '%s', db: '%s'}]));"
           % (SDB, USER, ROLE, DB),
      clean=DROP_DB),

    E("grantPrivilegesToRole", "023", "Выдача привилегий роли",
      "Управление доступом", "Критический",
      'db.getSiblingDB("sec_events_test").grantPrivilegesToRole("sec_ev_role", '
      '[{resource: {db: "sec_events_test", collection: "probe"}, '
      'actions: ["update"]}])',
      prep=CREATE_ROLE,
      main="printjson(%s.grantPrivilegesToRole('%s', [{resource: "
           "{db: '%s', collection: '%s'}, actions: ['update']}]));"
           % (SDB, ROLE, DB, COLL),
      clean=DROP_DB),

    E("revokePrivilegesFromRole", "024", "Отзыв привилегий у роли",
      "Управление доступом", "Критический",
      'db.getSiblingDB("sec_events_test").revokePrivilegesFromRole('
      '"sec_ev_role", [{resource: {db: "sec_events_test", collection: "probe"}, '
      'actions: ["find"]}])',
      prep=CREATE_ROLE,
      main="printjson(%s.revokePrivilegesFromRole('%s', [{resource: "
           "{db: '%s', collection: '%s'}, actions: ['find']}]));"
           % (SDB, ROLE, DB, COLL),
      clean=DROP_DB),

    E("createView", "033", "Создание представления", "Контроль объектов",
      "Средний",
      'db.getSiblingDB("sec_events_test").createView("sec_view", "src", '
      '[{$match: {}}])',
      prep="printjson(%s.src.insertOne({_id: 1}));" % SDB,
      main="printjson(%s.createView('sec_view', 'src', [{$match: {}}]));" % SDB,
      clean=DROP_DB),

    E("grantRolesToRole", "048", "Назначение ролей роли",
      "Управление доступом", "Критический",
      'db.getSiblingDB("sec_events_test").grantRolesToRole("sec_ev_role", '
      '[{role: "sec_ev_role2", db: "sec_events_test"}])',
      prep=CREATE_ROLE + CREATE_ROLE2,
      main="printjson(%s.grantRolesToRole('%s', [{role: '%s', db: '%s'}]));"
           % (SDB, ROLE, ROLE2, DB),
      clean=DROP_DB),

    E("revokeRolesFromRole", "049", "Отзыв ролей у роли",
      "Управление доступом", "Критический",
      'db.getSiblingDB("sec_events_test").revokeRolesFromRole("sec_ev_role", '
      '[{role: "sec_ev_role2", db: "sec_events_test"}])',
      prep=CREATE_ROLE + CREATE_ROLE2
           + "printjson(%s.grantRolesToRole('%s', [{role: '%s', db: '%s'}]));"
             % (SDB, ROLE, ROLE2, DB),
      main="printjson(%s.revokeRolesFromRole('%s', [{role: '%s', db: '%s'}]));"
           % (SDB, ROLE, ROLE2, DB),
      clean=DROP_DB),

    E("dropUser", "050", "Удаление пользователя",
      "Управление учетными записями пользователей", "Критический",
      'db.getSiblingDB("sec_events_test").dropUser("sec_ev_user")',
      prep=CREATE_USER,
      main="printjson(%s.dropUser('%s'));" % (SDB, USER),
      clean=DROP_DB),

    E("saveSystemFunction", "054", "Создание хранимой js-функции",
      "Контроль объектов", "Высокий",
      'db.getSiblingDB("sec_events_test").getCollection("system.js").'
      'insertOne({_id: "sec_ev_fn", value: function () { return 1; }})',
      main=SAVE_FN + "\nprint('saved');",
      clean=DROP_DB),

    E("updateSystemFunction", "055", "Изменение хранимой js-функции",
      "Контроль объектов", "Высокий",
      'db.getSiblingDB("sec_events_test").system.js.update({_id: "sec_ev_fn"}, '
      '{$set: {value: function () { return 2; }}})',
      prep=SAVE_FN,
      main="%s.system.js.update({_id: 'sec_ev_fn'}, {$set: {value: "
           "function () { return 2; }}});\nprint('updated');" % SDB,
      clean=DROP_DB),

    E("connectDatabase", "059", "Подключение БД", "Контроль объектов",
      "Критический",
      'db.getSiblingDB("sec_events_test").probe.insertOne({_id: 1})   // '
      'первое обращение к новой БД',
      main="printjson(%s.%s.insertOne({_id: 1}));" % (SDB, COLL),
      clean=DROP_DB,
      note="в аудите — «первое обращение к новой БД» (new_database), "
           "а не факт TCP-подключения"),

    E("blockUser", "063", "Блокировка пользователя",
      "Управление учетными записями пользователей", "Критический",
      'db.adminCommand({lockUser: "sec_ev_user"})',
      prep=CREATE_USER,
      main="printjson(db.adminCommand({lockUser: '%s'}));" % USER,
      clean="printjson(db.adminCommand({unlockUser: '%s'}));\n"
            % USER + DROP_DB),

    E("unblockUser", "064", "Разблокировка пользователя",
      "Управление учетными записями пользователей", "Критический",
      'db.adminCommand({unlockUser: "sec_ev_user"})',
      prep=CREATE_USER
           + "printjson(db.adminCommand({lockUser: '%s'}));" % USER,
      main="printjson(db.adminCommand({unlockUser: '%s'}));" % USER,
      clean=DROP_DB),

    E("enableDLS", "065",
      "Включение/отключение проверки доступа на уровне документов",
      "Изменение настроек", "Высокий",
      'db.adminCommand({enableDLS: 1, database: "sec_events_test", '
      'collection: "probe", dls: true})',
      prep=CREATE_COLL + "\n" + GRANT_OWNER,
      main="printjson(db.adminCommand({enableDLS: 1, database: '%s', "
           "collection: '%s', dls: true}));" % (DB, COLL),
      clean="printjson(db.adminCommand({enableDLS: 1, database: '%s', "
            "collection: '%s', dls: false}));\n" % (DB, COLL)
            + REVOKE_OWNER + "\n" + DROP_DB,
      note="DLS включает владелец коллекции (OWNER) — подготовка выдаёт "
           "admin право OWNER на probe"),

    E("activateDAC", "066",
      "Включение Дискреционного управления доступом",
      "Изменение настроек", "Высокий",
      'db.adminCommand({activateDAC: 1, dacDB: ["sec_events_test"]})',
      prep=CREATE_COLL,
      main=ACTIVATE_DAC,
      clean=DEACTIVATE_DAC + "\n" + DROP_DB,
      note="dacDB указывает только существующие БД; уборка деактивирует "
           "DAC для sec_events_test"),

    E("deactivateDAC", "067",
      "Отключение Дискреционного управления доступом",
      "Изменение настроек", "Высокий",
      'db.adminCommand({deactivateDAC: 1, dacDB: ["sec_events_test"]})',
      prep=CREATE_COLL + "\n" + ACTIVATE_DAC,
      main=DEACTIVATE_DAC,
      clean=DROP_DB,
      note="требует предварительно активированного DAC; после проверки DAC "
           "для sec_events_test остаётся выключенным"),

    E("lockDBMS", "068", "Блокировка СУБД", "Контроль целостности СУБД",
      "Критический",
      "db.adminCommand({lockDBMS: 1})",
      main="printjson(db.adminCommand({lockDBMS: 1}));",
      clean="printjson(db.adminCommand({unlockDBMS: 1}));\n" + MAINT_CLEAR,
      note="СУБД блокируется на время проверки, уборка снимает блок"),

    E("unlockDBMS", "069", "Разблокировка СУБД", "Контроль целостности СУБД",
      "Критический",
      "db.adminCommand({unlockDBMS: 1})",
      prep="printjson(db.adminCommand({lockDBMS: 1}));",
      main="printjson(db.adminCommand({unlockDBMS: 1}));",
      clean=MAINT_CLEAR),

    E("lockDatabase", "070", "Блокировка БД", "Контроль целостности БД",
      "Критический",
      'db.adminCommand({lockDatabase: "sec_events_test"})',
      prep=CREATE_COLL,
      main="printjson(db.adminCommand({lockDatabase: '%s'}));" % DB,
      clean="printjson(db.adminCommand({unlockDatabase: '%s'}));\n"
            % DB + MAINT_CLEAR + DROP_DB),

    E("unlockDatabase", "071", "Разблокировка БД", "Контроль целостности БД",
      "Критический",
      'db.adminCommand({unlockDatabase: "sec_events_test"})',
      prep=CREATE_COLL
           + "printjson(db.adminCommand({lockDatabase: '%s'}));" % DB,
      main="printjson(db.adminCommand({unlockDatabase: '%s'}));" % DB,
      clean=MAINT_CLEAR + DROP_DB),

    E("grantPermission", "072",
      "Назначение права доступа в рамках Дискреционного управления доступом",
      "Управление доступом", "Критический",
      'db.adminCommand({grantPermission: 1, username: "sec_ev_user", '
      'database: "sec_events_test", collection: "probe", '
      'permission_level: "READ"})',
      prep=CREATE_USER + CREATE_COLL,
      main=GRANT_PERM,
      clean=REVOKE_PERM + "\n" + DROP_DB),

    E("revokePermission", "073",
      "Отзыв права доступа в рамках Дискреционного управления доступом",
      "Управление доступом", "Критический",
      'db.adminCommand({revokePermission: 1, username: "sec_ev_user", '
      'database: "sec_events_test", collection: "probe", '
      'permission_level: "READ"})',
      prep=CREATE_USER + CREATE_COLL + "\n" + GRANT_PERM,
      main=REVOKE_PERM,
      clean=DROP_DB),

    E("convertToCapped", "074",
      "Преобразование коллекции в фиксированную коллекцию",
      "Контроль объектов", "Высокий",
      'db.getSiblingDB("sec_events_test").runCommand({convertToCapped: '
      '"probe", size: 65536})',
      prep=CREATE_COLL + SEED_COLL,
      main="printjson(%s.runCommand({convertToCapped: '%s', size: 65536}));"
           % (SDB, COLL),
      clean=DROP_DB),

    E("cloneCollectionAsCapped", "075",
      "Копирование коллекции в новую фиксированную коллекцию",
      "Контроль объектов", "Высокий",
      'db.getSiblingDB("sec_events_test").runCommand({cloneCollectionAsCapped: '
      '"probe", toCollection: "probe_capped", size: 65536})',
      prep=CREATE_COLL + SEED_COLL,
      main="printjson(%s.runCommand({cloneCollectionAsCapped: '%s', "
           "toCollection: 'probe_capped', size: 65536}));" % (SDB, COLL),
      clean=DROP_DB),

    # ── события beholder: ответ — журналы нод (journalctl -u beholder) ────────
    E("integrityCheckStart", "1002",
      "Запущен процесс выполнения контроля целостности",
      "Контроль целостности", "Критический",
      'db.checkDBIntegrity("admin")',
      main=CHECK_ADMIN, src="journal",
      note="идёт парой с integrityCheckStop; эмитится также cron-сканом "
           "каждые 5 минут"),

    E("integrityCheckStop", "1003",
      "Остановлен процесс выполнения контроля целостности",
      "Контроль целостности", "Критический",
      'db.checkDBIntegrity("admin")',
      main=CHECK_ADMIN, src="journal",
      note="эмитится в конце любой проверки и cron-скана"),

    E("integrityApproved", "1004",
      "Целостность объектов подтверждена",
      "Контроль целостности", "Критический",
      'db.checkDBIntegrity("admin")',
      main=CHECK_ADMIN, src="journal",
      note="по одному событию на каждый подтверждённый объект"),

    E("integrityBroken", "1005",
      "Целостность объектов нарушена",
      "Контроль целостности", "Критический",
      'rm /etc/mongos.conf   // на всех нодах (файл под контролем)\n'
      'db.checkDBIntegrity("admin")',
      prep_sh=[(None, "cp %s %s" % (WFILE, WFILE_BAK))],
      prep=COMMIT_WFILE,
      main_sh=[(None, "rm -f %s" % WFILE)],
      main=CHECK_ADMIN, src="journal",
      clean_sh=[(None, "rm -f %s; cp %s %s" % (WFILE, WFILE_BAK, WFILE))]
              + MAINT_CLEAR_SH,
      clean=RECOMMIT_WFILE + "\n" + UNLOCK_QUIET,
      note="⚠ ЕДИНСТВЕННОЕ событие, включающее блокировку; уборка "
           "восстанавливает файл, возвращает эталон и снимает блок"),

    E("integrityCheckError", "1006",
      "Ошибка при выполнении контроля целостности для объектов",
      "Контроль целостности", "Критический",
      'rm /etc/mongos.conf && ln -s /nonexistent /etc/mongos.conf   // '
      'на всех нодах\n'
      'db.checkDBIntegrity("admin")',
      prep_sh=[(None, "cp %s %s" % (WFILE, WFILE_BAK))],
      prep=COMMIT_WFILE,
      main_sh=[(None, "rm -f %s; ln -s /nonexistent %s" % (WFILE, WFILE))],
      main=CHECK_ADMIN, src="journal",
      clean_sh=[(None, "rm -f %s; cp %s %s" % (WFILE, WFILE_BAK, WFILE))]
              + MAINT_CLEAR_SH,
      clean=RECOMMIT_WFILE + "\n" + UNLOCK_QUIET,
      note="контролируемый файл недоступен (битая ссылка) — «Cannot verify»"),

    E("integrityCheckCollectionDeleted", "1009",
      "Коллекция удалена", "Контроль целостности БД", "Критический",
      'db.getSiblingDB("freshdb").system.js.drop()\n'
      'db.checkDBIntegrity("freshdb")',
      prep="%s.getCollection('system.js').insertOne({_id: 'sec_ev_fn', "
           "value: 1});\n"
           "printjson(db.adminCommand({beholder: 1, cmd: 'commit', paths: "
           "['freshdb/system.js'], reason: 'события безопасности: тест "
           "коллекции', confirmDeletion: false}));"
           % "db.getSiblingDB('freshdb')",
      main="print('dropped=' + db.getSiblingDB('freshdb')"
           ".getCollection('system.js').drop());\n"
           "try { db.getSiblingDB('admin').checkDBIntegrity('freshdb'); "
           "print('check ok'); } catch (e) { print('check: ' + e); }",
      src="journal",
      clean_sh=list(MAINT_CLEAR_SH),
      clean="printjson(db.adminCommand({beholder: 1, cmd: 'commit', paths: "
            "['freshdb/system.js'], reason: 'уборка', "
            "confirmDeletion: true}));\n"
            "db.getSiblingDB('freshdb').dropDatabase();\n" + UNLOCK_QUIET,
      note="⚠ автоблокировка БД (Collection integrity violation); уборка — "
           "подтверждение удаления эталона и снятие блока"),

    E("changeNodeRole", "1016",
      "Смена роли ноды в кластере", "Контроль кластера СУБД", "Критический",
      'db.adminCommand({replSetStepDown: 10})   // на первичной ноде rs0',
      main_sh=[(None,
                "mongosh -u %s -p %s --authenticationDatabase admin --quiet "
                "--eval \"try { printjson(db.adminCommand({replSetStepDown: "
                "10, force: false})); } catch (e) { print(\\\"not primary: \\\" "
                "+ e); }\"" % (MU, MP))],
      src="journal",
      note="PRIMARY переезжает на другую ноду (~10 с); событие пишут обе "
           "затронутые ноды"),
]

EVENTS = {e["key"]: e for e in _EVENT_LIST}


def safe(js, hide_benign=False):
    """Обернуть каждое выражение в try/catch: ошибка одного шага не должна
    прерывать остальные (иначе уборка оставит артефакты на стенде).
    hide_benign — не печатать ожидаемые «not found / already exists»
    (для тихой уборки); реальные ошибки остаются видимыми."""
    if hide_benign:
        catch = ("catch (e) { var m = '' + e; if (m.indexOf('not found') < 0"
                 " && m.indexOf('Could not find') < 0"
                 " && m.indexOf('already exists') < 0) print('! ' + m); }")
    else:
        catch = "catch (e) { print('! ' + e); }"
    out, cur = [], []
    for line in js.splitlines():
        if not line.strip():
            continue
        cur.append(line)
        if line.rstrip().endswith(";"):
            out.append("try { %s } %s" % (" ".join(cur), catch))
            cur = []
    if cur:
        out.append("try { %s } %s" % (" ".join(cur), catch))
    return "\n".join(out)


def run_event(key):
    """Полный цикл проверки: подготовка → триггер → чтение ответа → уборка.

    src='audit' — ответ из audit.log прокси; src='journal' — из журналов
    beholder на нодах (journalctl -u beholder)."""
    ev = EVENTS[key]
    res = {"ok": True, "key": key, "id": ev["id"], "name": ev["name"],
           "cmd": ev["cmd"], "src": ev.get("src", "audit")}
    journal = ev.get("src") == "journal"
    try:
        run_js(safe(DROP_DB, True))     # тихая уборка остатков прошлых запусков
        if ev.get("prep_sh"):
            run_sh_steps(ev["prep_sh"])
        if ev.get("prep"):
            run_js(safe(ev["prep"]))    # тихая подготовка, в вывод не идёт
        if not (ev.get("main") or ev.get("main_sh")):
            res["ok"] = False
            res["error"] = ev.get("note") or "нет автоматического триггера"
            return res
        t0 = node_now() if journal else None
        size0 = None if journal else audit_size()
        if ev.get("main_sh"):
            res["out"] = run_sh_steps(ev["main_sh"])
        if ev.get("main"):
            out = run_js(safe(ev["main"]), db=ev.get("uri_db", ""))
            res["out"] = ((res.get("out") or "")
                          + ("\n" if res.get("out") else "") + out).strip()
        if journal:
            res["audit"] = journal_new(key, t0)
            src_name = "журнал beholder (ноды)"
        else:
            res["audit"] = audit_new(key, size0)
            src_name = "audit.log прокси"
        if not res["audit"]:
            res["ok"] = False
            res["error"] = "событие не зафиксировано (%s)" % src_name
        if ev.get("clean_sh"):
            res["cleanup"] = run_sh_steps(ev["clean_sh"])
        if ev.get("clean"):
            out = run_js(safe(ev["clean"], True))
            res["cleanup"] = ((res.get("cleanup") or "")
                              + ("\n" if res.get("cleanup") else "")
                              + out).strip()
    except Exception as e:
        res["ok"] = False
        res["error"] = repr(e)
    return res


def main():
    if "--list" in sys.argv:
        print(json.dumps(
            [{"key": e["key"], "id": e["id"], "name": e["name"],
              "cat": e["cat"], "imp": e["imp"], "note": e.get("note", ""),
              "src": e.get("src", "audit"),
              "trigger": bool(e.get("main") or e.get("main_sh"))}
             for e in sorted(_EVENT_LIST, key=lambda x: x["id"])],
            ensure_ascii=False))
        return
    key = sys.argv[1] if len(sys.argv) > 1 else ""
    if key not in EVENTS:
        print(json.dumps({"ok": False, "key": key,
                          "error": "неизвестное событие: %s" % key},
                         ensure_ascii=False))
        sys.exit(1)
    print(json.dumps(run_event(key), ensure_ascii=False))


if __name__ == "__main__":
    main()
