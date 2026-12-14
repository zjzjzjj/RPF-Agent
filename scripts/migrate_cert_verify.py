#!/usr/bin/env python
"""一次性幂等迁移：建表 certificate_verifications（证书核验查验线，2026-12-14）。

生产模式启动不隐式建表（execute 验证哲学，见 db/session.initialize_application_database），
新表必须显式迁移——2026-12-14 首次部署时 500「no such table」实证。

变更内容：
- 新表 certificate_verifications（两段式字段：抽取段/核验段，无外键，
  UNIQUE(bidder_id, cert_normalized, cert_number)）；不动任何已有表/数据。

幂等：表已存在则 [skip]。执行前自动备份原库到 <db>.bak-certverify-<ts>。

用法：
    py -3 scripts/migrate_cert_verify.py
    BID_EVAL_DB_PATH=/path/to.db py -3 scripts/migrate_cert_verify.py
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _db_path() -> Path:
    import os

    env = os.environ.get("BID_EVAL_DB_PATH")
    if env:
        return Path(env)
    return PROJECT_ROOT / "data" / "bid_eval.db"


def main() -> int:
    db = _db_path()
    if not db.exists():
        print(f"数据库不存在：{db}", file=sys.stderr)
        return 1

    backup = db.with_name(f"{db.name}.bak-certverify-{datetime.now():%Y%m%d%H%M%S}")
    shutil.copy2(db, backup)
    print(f"已备份原库 → {backup}")

    conn = sqlite3.connect(db)
    try:
        existing = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='certificate_verifications'"
        ).fetchone()
        if existing:
            print("[skip] certificate_verifications 已存在")
            return 0

        conn.execute("""
            CREATE TABLE certificate_verifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id VARCHAR(64) NOT NULL,
                bidder_id INTEGER NOT NULL,
                cert_name VARCHAR(255) NOT NULL,
                cert_normalized VARCHAR(128) NOT NULL DEFAULT '',
                family VARCHAR(16) NOT NULL DEFAULT 'other',
                cert_number VARCHAR(64) NOT NULL DEFAULT '',
                valid_until VARCHAR(32),
                source_pages_json JSON,
                stale BOOLEAN NOT NULL DEFAULT 0,
                provider VARCHAR(64),
                status VARCHAR(24) NOT NULL DEFAULT 'pending',
                mismatch_kind VARCHAR(32),
                platform_status VARCHAR(64),
                holder_name VARCHAR(255),
                platform_valid_until VARCHAR(32),
                provider_result_json JSON,
                screenshot_path VARCHAR(512),
                note TEXT,
                operator VARCHAR(128),
                queried_at DATETIME,
                created_at DATETIME,
                updated_at DATETIME,
                CONSTRAINT uq_cert_verify_key UNIQUE (bidder_id, cert_normalized, cert_number),
                CONSTRAINT cert_status_valid CHECK (
                    status IN ('pending','verified_valid','verified_invalid','unknown','not_supported')),
                CONSTRAINT cert_mismatch_valid CHECK (
                    mismatch_kind IS NULL OR mismatch_kind IN
                    ('number_not_found','status_abnormal','holder_mismatch','expired'))
            )
        """)
        conn.execute("CREATE INDEX ix_certificate_verifications_project_id "
                     "ON certificate_verifications (project_id)")
        conn.execute("CREATE INDEX ix_certificate_verifications_bidder_id "
                     "ON certificate_verifications (bidder_id)")
        conn.commit()
        print("[ok] 已建表 certificate_verifications + 2 索引")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
