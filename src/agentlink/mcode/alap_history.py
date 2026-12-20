"""Single-process MiniMax catalog and per-conversation ALAP polling."""
import json
import secrets
import sqlite3
import logging
from pathlib import Path
from contextlib import closing
from .alap_core import (AdapterError, AlapClient, Store, history_home, manifest_for,
                       resolve_origin, state_home)


def visible(config):
    path = Path(config.get("history_db") or Path.home()/".minimax/v2/sqlite/runtime-state.sqlite")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
        rows = db.execute("""SELECT session_id,title,workspace_dir,updated_at_ms
            FROM local_runtime_sessions WHERE visibility='visible' AND archived=0
            AND session_kind='conversation' ORDER BY updated_at_ms DESC,session_id""")
        return [dict(native_session_id=n, title=" ".join((t or "").split())[:160] or "未命名对话",
                     workspace=" ".join((w or "").splitlines())[:1024], updated_at_ms=int(ms or 0))
                for n,t,w,ms in rows if n and len(n)<=160]


def sync(client, instance, items):
    page = []
    size = offset = 0
    for item in items:
        length = len(json.dumps(item, ensure_ascii=False).encode()) + 2
        if len(page) >= 100 or size + length > 60000:
            client.post("/adapters/v1/catalog", dict(instance, sessions=page, offset=offset, more=True))
            offset += len(page)
            page, size = [], 0
        size += length
        page.append(item)
    return client.post("/adapters/v1/catalog", dict(instance, sessions=page, offset=offset))["selected"]


def attach(config, cls, item, key):
    native = item["native_session_id"]
    store = Store(history_home(native))
    if not store.credential("token"):
        client = AlapClient(resolve_origin(config))
        registered = client.register_session("MiniMax " + native[-12:])
        store.set_credential("session_id", registered["session_id"])
        store.set_credential("token", registered["token"])
    worker = cls(dict(config, native_session_id=native, title=item["title"],
                      workspace=item["workspace"], discoverable=True, _discovery_key=key), store)
    worker.connect()
    store.set_state("active", "1")
    return worker


def close(worker):
    worker.store.set_state("active", "")
    try:
        worker.send_event("session.offline")
    except (AdapterError, OSError):
        pass


def supervise(config, cls, stop):
    home = state_home()
    home.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(home/"supervisor.db", timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            logging.warning("MiniMax 已有独立适配器占用")
            return 1
        return run(config, cls, stop)


def run(config, cls, stop):
    main = Store()
    key = main.credential("catalog_key") or secrets.token_hex(32)
    main.set_credential("catalog_key",key)
    config = dict(config, instance_id=config["instance_id"]+"-history")
    instance = dict(adapter_id=manifest_for(config)["id"], instance_id=config["instance_id"])
    workers = {}
    last = None
    try:
        while not stop.is_set():
            try:
                client = AlapClient(resolve_origin(config),token=key,timeout=5)
                items = visible(config)
                selected = set(sync(client,instance,items))
                counts = len(items),len(selected)
                if counts != last:
                    logging.debug("MiniMax 历史会话 %d，已选择 %d", *counts)
                    last = counts
                for native in set(workers)-selected:
                    close(workers.pop(native))
                for item in items:
                    n = item["native_session_id"]
                    if n not in selected:
                        continue
                    try:
                        if n not in workers:
                            workers[n] = attach(config,cls,item,key)
                        worker = workers[n]
                        busy = worker.has_pending_local_task()
                        target = "busy" if busy else "idle"
                        worker.send_event("heartbeat" if worker.state == target else
                                          ("session.busy" if busy else "session.ready"))
                        if not busy:
                            worker.poll_pending()
                    except (AdapterError,OSError,sqlite3.Error) as exc:
                        if n in workers:
                            workers.pop(n).store.set_state("active","")
                        logging.warning("MiniMax 会话连接待重试 %s", getattr(exc,"code",type(exc).__name__))
            except (AdapterError,OSError,sqlite3.Error,ValueError) as exc:
                logging.warning("MiniMax 目录同步待重试 %s",getattr(exc,"code",type(exc).__name__))
            stop.wait(2)
    except KeyboardInterrupt:
        return 0
    finally:
        for worker in workers.values():
            worker.store.set_state("active", "")
