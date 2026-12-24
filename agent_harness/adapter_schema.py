"""ALAP storage is available even on standard-library-only installations."""
TABLE = """
    CREATE TABLE IF NOT EXISTS managed_adapters (id TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS adapter_instances (
        adapter_id TEXT, instance_id TEXT, digest TEXT NOT NULL, PRIMARY KEY(adapter_id,instance_id)
    );
    CREATE TABLE IF NOT EXISTS adapter_choices (
        adapter_id TEXT, instance_id TEXT, native_id TEXT, PRIMARY KEY(adapter_id,instance_id,native_id)
    );
    CREATE TABLE IF NOT EXISTS adapter_manifests (
        id TEXT PRIMARY KEY, manifest TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS adapter_connections (
        session_id TEXT PRIMARY KEY REFERENCES agent_sessions(id),
        adapter_id TEXT NOT NULL, instance_id TEXT NOT NULL, native_id TEXT NOT NULL,
        generation INTEGER NOT NULL, connection_id TEXT NOT NULL, protocol TEXT NOT NULL,
        manifest TEXT NOT NULL, state TEXT NOT NULL, seq INTEGER NOT NULL, last_event TEXT,
        UNIQUE(adapter_id, instance_id, native_id)
    );
"""
