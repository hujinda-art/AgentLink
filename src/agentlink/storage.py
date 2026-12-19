"""Version zero includes databases created by 0.1.x without a schema marker."""
import logging
import sqlite3
import time
from contextlib import closing

VERSION = 1


def inspect_database(path):
    if not path.exists():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        revision = db.execute("PRAGMA user_version").fetchone()[0]
        if revision not in (0, VERSION):
            raise ValueError(f"不支持数据库版本 {revision}，当前仅支持 0 至 {VERSION}")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and not {"agent_sessions", "agent_tasks", "conversations"} <= tables:
            raise ValueError("当前文件不是可识别的 AgentLink 数据库")
        if not tables and not revision:
            return None
        return revision


def prepare(path):
    revision = inspect_database(path)
    if revision == 0:
        backup = path.with_name(f"{path.name}.v0-{time.time_ns()}.bak")
        with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup)) as target:
            source.backup(target)
        logging.info("Before upgrading schema saved %s", backup.name)
    return revision


def finish(store, revision):
    # Store and SessionExchange create/upgrade their tables first. Mark only a completed upgrade.
    if revision != VERSION:
        with store.connect() as db:
            db.execute(f"PRAGMA user_version={VERSION}")
        logging.info("Schema upgraded to v%d", VERSION)
