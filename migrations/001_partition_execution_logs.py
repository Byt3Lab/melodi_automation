from __future__ import annotations

from core.db.partitioning import ensure_partitioned_table_pg, is_postgresql_session
from modules.melodi_automation.config import AutomationTables


def build_execution_logs_pg_ddl() -> str:
    executions_table = AutomationTables.EXECUTIONS
    return f"""
CREATE TABLE IF NOT EXISTS {{schema}}.{{table}} (
    id SERIAL NOT NULL,
    execution_id INTEGER NOT NULL REFERENCES {{schema}}.{executions_table}(id) ON DELETE CASCADE,
    workflow_id VARCHAR(36) NOT NULL,
    node_id VARCHAR(100) NOT NULL,
    node_type VARCHAR(50) NOT NULL,
    node_name VARCHAR(150) NOT NULL,
    status VARCHAR(50) NOT NULL DEFAULT 'pending',
    input_data JSON NOT NULL DEFAULT '{{}}'::json,
    output_data JSON NOT NULL DEFAULT '{{}}'::json,
    error TEXT,
    started_at TIMESTAMP NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMP,
    PRIMARY KEY (id, started_at)
) PARTITION BY RANGE (started_at)
"""


EXECUTION_LOGS_PG_INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_{table}_execution_id ON {schema}.{table} (execution_id)",
    "CREATE INDEX IF NOT EXISTS ix_{table}_workflow_id ON {schema}.{table} (workflow_id)",
    "CREATE INDEX IF NOT EXISTS ix_{table}_started_at ON {schema}.{table} (started_at)",
]


async def migrate(options: dict) -> bool:
    migration = options.get("migration")
    session = getattr(migration, "current_session", None)
    if not is_postgresql_session(session):
        return True
    await ensure_partitioned_table_pg(
        session,
        AutomationTables.EXECUTION_LOGS,
        build_execution_logs_pg_ddl(),
        serial_column="id",
        index_sqls=EXECUTION_LOGS_PG_INDEXES,
    )
    return True
