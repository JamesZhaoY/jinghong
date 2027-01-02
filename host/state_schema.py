"""SQLite schema and one-time migrations for the host state database."""

from __future__ import annotations

import json
import sqlite3

from .source_params import inspect_source_parameters


def init_host_state_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS ai_providers (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            protocol TEXT NOT NULL,
            base_url TEXT NOT NULL,
            model TEXT NOT NULL,
            models_json TEXT NOT NULL DEFAULT '[]',
            model_configs_json TEXT NOT NULL DEFAULT '{}',
            key_meta_json TEXT NOT NULL DEFAULT '{}',
            extra_headers_json TEXT NOT NULL DEFAULT '{}',
            proxy_url TEXT NOT NULL DEFAULT '',
            temperature REAL NOT NULL DEFAULT 0.2,
            max_tokens INTEGER NOT NULL DEFAULT 8192,
            is_vision INTEGER NOT NULL DEFAULT 0,
            vision_model TEXT NOT NULL DEFAULT '',
            is_utility INTEGER NOT NULL DEFAULT 0,
            utility_model TEXT NOT NULL DEFAULT '',
            is_judge INTEGER NOT NULL DEFAULT 0,
            judge_model TEXT NOT NULL DEFAULT '',
            is_default INTEGER NOT NULL DEFAULT 0,
            reasoning_effort TEXT NOT NULL DEFAULT '',
            reasoning_efforts_json TEXT NOT NULL DEFAULT '[]',
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS proxy_entries (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            protocol TEXT NOT NULL DEFAULT 'socks5h',
            label TEXT NOT NULL,
            masked_value TEXT NOT NULL,
            region_default TEXT NOT NULL DEFAULT 'any',
            status TEXT NOT NULL DEFAULT 'unchecked',
            quota_remaining_gb REAL DEFAULT NULL,
            plan_name TEXT NOT NULL DEFAULT '',
            last_exit_ip TEXT NOT NULL DEFAULT '',
            last_country TEXT NOT NULL DEFAULT '',
            last_latency_ms REAL DEFAULT NULL,
            last_error TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            checked_at REAL DEFAULT NULL,
            last_used_at REAL NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS mail_accounts (
            email TEXT PRIMARY KEY,
            source TEXT NOT NULL DEFAULT 'hotmail',
            kind TEXT NOT NULL DEFAULT 'microsoft',
            master_email TEXT NOT NULL DEFAULT '',
            label TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'ready',
            last_error TEXT NOT NULL DEFAULT '',
            has_token INTEGER NOT NULL DEFAULT 1,
            synced_at REAL NOT NULL,
            last_checked_at REAL DEFAULT NULL
        );

        CREATE TABLE IF NOT EXISTS mail_leases (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            target_scope TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'leased',
            leased_at REAL NOT NULL,
            last_subject TEXT NOT NULL DEFAULT '',
            last_code TEXT NOT NULL DEFAULT '',
            last_link TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_mail_leases_email_scope ON mail_leases(email, target_scope);
        CREATE INDEX IF NOT EXISTS idx_mail_leases_active_email_scope
            ON mail_leases(email, target_scope)
            WHERE status != 'released';

        CREATE TABLE IF NOT EXISTS mail_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS mail_tags (
            id TEXT PRIMARY KEY,
            name_norm TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            color TEXT NOT NULL DEFAULT 'slate',
            sort_order INTEGER NOT NULL DEFAULT 0,
            is_system INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS mail_account_tags (
            email TEXT NOT NULL,
            tag_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (email, tag_id),
            FOREIGN KEY (tag_id) REFERENCES mail_tags(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_mail_account_tags_tag ON mail_account_tags(tag_id, email);

        CREATE TABLE IF NOT EXISTS mail_site_usages (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            site_key TEXT NOT NULL,
            purpose TEXT NOT NULL DEFAULT 'register',
            status TEXT NOT NULL DEFAULT 'reserved'
                CHECK (status IN ('reserved', 'registered', 'unknown', 'failed')),
            run_id TEXT DEFAULT NULL,
            browser_id TEXT DEFAULT NULL,
            lease_id TEXT DEFAULT NULL,
            note TEXT NOT NULL DEFAULT '',
            evidence TEXT NOT NULL DEFAULT '',
            registered_at REAL DEFAULT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_mail_site_usages_email ON mail_site_usages(email, updated_at DESC);
        CREATE INDEX IF NOT EXISTS idx_mail_site_usages_site ON mail_site_usages(site_key, purpose, status);
        CREATE INDEX IF NOT EXISTS idx_mail_site_usages_updated ON mail_site_usages(updated_at DESC, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_mail_site_usages_run ON mail_site_usages(run_id, site_key, purpose);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_mail_site_usages_active_unique
            ON mail_site_usages(email, site_key, purpose)
            WHERE status IN ('reserved', 'registered', 'unknown');

        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            category TEXT NOT NULL,
            action TEXT NOT NULL,
            detail_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS watchdog_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            run_id TEXT NOT NULL DEFAULT '',
            direction TEXT NOT NULL,
            data_type TEXT NOT NULL DEFAULT '',
            rule_id TEXT NOT NULL DEFAULT '',
            action TEXT NOT NULL,
            target TEXT NOT NULL DEFAULT '',
            digest_sha256 TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT 'protect',
            outcome TEXT NOT NULL DEFAULT '',
            detail_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_watchdog_events_ts ON watchdog_events(ts DESC);
        CREATE INDEX IF NOT EXISTS idx_watchdog_events_dir ON watchdog_events(direction, action);

        CREATE TABLE IF NOT EXISTS run_folders (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS auth_sessions (
            sid_hash TEXT PRIMARY KEY,
            created_at REAL NOT NULL,
            last_seen_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            ua TEXT NOT NULL DEFAULT '',
            ip TEXT NOT NULL DEFAULT '',
            revoked INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_auth_sessions_expiry ON auth_sessions(expires_at);

        CREATE TABLE IF NOT EXISTS agent_runs (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            provider_id TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            is_pinned INTEGER NOT NULL DEFAULT 0,
            is_archived INTEGER NOT NULL DEFAULT 0,
            folder_id TEXT NOT NULL DEFAULT '',
            messages_json TEXT NOT NULL DEFAULT '[]',
            events_json TEXT NOT NULL DEFAULT '[]',
            usage_json TEXT NOT NULL DEFAULT '{}',
            checkpoint_json TEXT NOT NULL DEFAULT '{}',
            plan_json TEXT NOT NULL DEFAULT '{}',
            compaction_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS run_analysis (
            run_id TEXT PRIMARY KEY,
            mode TEXT NOT NULL,
            selected_json TEXT NOT NULL DEFAULT '[]'
        );

        CREATE TABLE IF NOT EXISTS vault_entries (
            id TEXT PRIMARY KEY,
            site TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'account',
            label TEXT NOT NULL DEFAULT '',
            account TEXT NOT NULL DEFAULT '',
            secret_enc TEXT NOT NULL DEFAULT '',
            meta_json TEXT NOT NULL DEFAULT '{}',
            note TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            source TEXT NOT NULL DEFAULT 'manual',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            last_used_at REAL NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_vault_entries_site ON vault_entries(site, updated_at DESC);

        CREATE TABLE IF NOT EXISTS research_documents (
            id TEXT PRIMARY KEY,
            site TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '',
            body_md TEXT NOT NULL DEFAULT '',
            tags_json TEXT NOT NULL DEFAULT '[]',
            version INTEGER NOT NULL DEFAULT 1,
            confidence TEXT NOT NULL DEFAULT 'medium',
            source_run_id TEXT NOT NULL DEFAULT '',
            evidence_json TEXT NOT NULL DEFAULT '[]',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_research_documents_site ON research_documents(site, updated_at DESC);

        CREATE TABLE IF NOT EXISTS source_scripts (
            id TEXT PRIMARY KEY,
            site TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            filename TEXT NOT NULL DEFAULT 'script.py',
            language TEXT NOT NULL DEFAULT 'python',
            description TEXT NOT NULL DEFAULT '',
            code TEXT NOT NULL DEFAULT '',
            tags_json TEXT NOT NULL DEFAULT '[]',
            default_use_proxy INTEGER NOT NULL DEFAULT 1,
            default_proxy_region TEXT NOT NULL DEFAULT 'any',
            default_use_mail INTEGER NOT NULL DEFAULT 1,
            default_mail_provider TEXT NOT NULL DEFAULT 'any',
            default_mail_domain TEXT NOT NULL DEFAULT '',
            code_lines INTEGER NOT NULL DEFAULT 0,
            code_bytes INTEGER NOT NULL DEFAULT 0,
            params_count INTEGER NOT NULL DEFAULT 0,
            runtime_hints_json TEXT NOT NULL DEFAULT '{}',
            version INTEGER NOT NULL DEFAULT 1,
            source_run_id TEXT NOT NULL DEFAULT '',
            schedule_enabled INTEGER NOT NULL DEFAULT 0,
            schedule_interval_min INTEGER NOT NULL DEFAULT 0,
            schedule_params_json TEXT NOT NULL DEFAULT '{}',
            last_scheduled_at REAL NOT NULL DEFAULT 0,
            next_run_at REAL NOT NULL DEFAULT 0,
            last_run_at REAL NOT NULL DEFAULT 0,
            last_run_status TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_source_scripts_site ON source_scripts(site, updated_at DESC);

        CREATE TABLE IF NOT EXISTS source_revisions (
            id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            title TEXT NOT NULL,
            filename TEXT NOT NULL DEFAULT 'script.py',
            language TEXT NOT NULL DEFAULT 'python',
            description TEXT NOT NULL DEFAULT '',
            code TEXT NOT NULL DEFAULT '',
            tags_json TEXT NOT NULL DEFAULT '[]',
            reason TEXT NOT NULL DEFAULT 'edit',
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_source_revisions_src ON source_revisions(source_id, version DESC, created_at DESC);

        CREATE TABLE IF NOT EXISTS source_executions (
            id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            source_title TEXT NOT NULL DEFAULT '',
            filename TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'running',
            trigger_kind TEXT NOT NULL DEFAULT 'manual',
            params_json TEXT NOT NULL DEFAULT '{}',
            extra_args_json TEXT NOT NULL DEFAULT '[]',
            use_proxy INTEGER NOT NULL DEFAULT 1,
            proxy_region TEXT NOT NULL DEFAULT 'any',
            proxy_exit_ip TEXT NOT NULL DEFAULT '',
            proxy_country TEXT NOT NULL DEFAULT '',
            use_mail INTEGER NOT NULL DEFAULT 1,
            mail_provider TEXT NOT NULL DEFAULT 'any',
            mail_domain TEXT NOT NULL DEFAULT '',
            outputs_json TEXT NOT NULL DEFAULT '[]',
            saved_credentials_count INTEGER NOT NULL DEFAULT 0,
            exit_code INTEGER DEFAULT NULL,
            log_text TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            started_at REAL NOT NULL,
            ended_at REAL NOT NULL DEFAULT 0,
            duration_ms REAL NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_source_executions_source ON source_executions(source_id, started_at DESC);

        CREATE TABLE IF NOT EXISTS browser_profiles (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            site TEXT NOT NULL DEFAULT '',
            proxy_region TEXT NOT NULL DEFAULT 'any',
            locale TEXT NOT NULL DEFAULT 'en-US',
            timezone TEXT NOT NULL DEFAULT 'UTC',
            notes TEXT NOT NULL DEFAULT '',
            cookie_count INTEGER NOT NULL DEFAULT 0,
            origin_count INTEGER NOT NULL DEFAULT 0,
            storage_state_enc TEXT NOT NULL DEFAULT '',
            fingerprint_json TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_browser_profiles_site ON browser_profiles(site, updated_at DESC);

        CREATE TABLE IF NOT EXISTS site_resource_stats (
            kind TEXT NOT NULL,
            resource_key TEXT NOT NULL,
            site TEXT NOT NULL,
            ok_count INTEGER NOT NULL DEFAULT 0,
            fail_count INTEGER NOT NULL DEFAULT 0,
            consecutive_fails INTEGER NOT NULL DEFAULT 0,
            cooldown_until REAL NOT NULL DEFAULT 0,
            last_status TEXT NOT NULL DEFAULT '',
            last_reason TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL,
            PRIMARY KEY (kind, resource_key, site)
        );
        CREATE INDEX IF NOT EXISTS idx_site_resource_stats_site ON site_resource_stats(site, kind, updated_at DESC);

        CREATE TABLE IF NOT EXISTS approval_proposals (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            site TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            agent_label TEXT NOT NULL DEFAULT 'Agent',
            run_id TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}',
            secret_enc TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            target_id TEXT NOT NULL DEFAULT '',
            review_note TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            reviewed_at REAL DEFAULT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_approval_proposals_status ON approval_proposals(status, created_at DESC);
        """
    )
    # Idempotent schema migrations for existing SQLite databases
    px_cols = {r["name"] for r in conn.execute("PRAGMA table_info(proxy_entries)").fetchall()}
    if "protocol" not in px_cols:
        conn.execute("ALTER TABLE proxy_entries ADD COLUMN protocol TEXT NOT NULL DEFAULT 'socks5h'")
    if "last_used_at" not in px_cols:
        conn.execute("ALTER TABLE proxy_entries ADD COLUMN last_used_at REAL NOT NULL DEFAULT 0")

    mail_cols = {r["name"] for r in conn.execute("PRAGMA table_info(mail_accounts)").fetchall()}
    if "kind" not in mail_cols:
        conn.execute("ALTER TABLE mail_accounts ADD COLUMN kind TEXT NOT NULL DEFAULT 'microsoft'")
    if "master_email" not in mail_cols:
        conn.execute("ALTER TABLE mail_accounts ADD COLUMN master_email TEXT NOT NULL DEFAULT ''")
    if "label" not in mail_cols:
        conn.execute("ALTER TABLE mail_accounts ADD COLUMN label TEXT NOT NULL DEFAULT ''")
    if "status" not in mail_cols:
        conn.execute("ALTER TABLE mail_accounts ADD COLUMN status TEXT NOT NULL DEFAULT 'ready'")
    if "last_error" not in mail_cols:
        conn.execute("ALTER TABLE mail_accounts ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")

    src_cols = {r["name"] for r in conn.execute("PRAGMA table_info(source_scripts)").fetchall()}
    if "code_lines" not in src_cols:
        conn.execute("ALTER TABLE source_scripts ADD COLUMN code_lines INTEGER NOT NULL DEFAULT 0")
    bp_cols = {r["name"] for r in conn.execute("PRAGMA table_info(browser_profiles)").fetchall()}
    if "fingerprint_json" not in bp_cols:
        conn.execute("ALTER TABLE browser_profiles ADD COLUMN fingerprint_json TEXT NOT NULL DEFAULT '{}'")
    if "code_bytes" not in src_cols:
        conn.execute("ALTER TABLE source_scripts ADD COLUMN code_bytes INTEGER NOT NULL DEFAULT 0")
    if "params_count" not in src_cols:
        conn.execute("ALTER TABLE source_scripts ADD COLUMN params_count INTEGER NOT NULL DEFAULT 0")
    if "runtime_hints_json" not in src_cols:
        conn.execute("ALTER TABLE source_scripts ADD COLUMN runtime_hints_json TEXT NOT NULL DEFAULT '{}'")
    if "schedule_enabled" not in src_cols:
        conn.execute("ALTER TABLE source_scripts ADD COLUMN schedule_enabled INTEGER NOT NULL DEFAULT 0")
    if "schedule_interval_min" not in src_cols:
        conn.execute("ALTER TABLE source_scripts ADD COLUMN schedule_interval_min INTEGER NOT NULL DEFAULT 0")
    if "schedule_params_json" not in src_cols:
        conn.execute("ALTER TABLE source_scripts ADD COLUMN schedule_params_json TEXT NOT NULL DEFAULT '{}'")
    if "last_scheduled_at" not in src_cols:
        conn.execute("ALTER TABLE source_scripts ADD COLUMN last_scheduled_at REAL NOT NULL DEFAULT 0")
    if "next_run_at" not in src_cols:
        conn.execute("ALTER TABLE source_scripts ADD COLUMN next_run_at REAL NOT NULL DEFAULT 0")

    exec_cols = {r["name"] for r in conn.execute("PRAGMA table_info(source_executions)").fetchall()}
    if "outputs_json" not in exec_cols:
        conn.execute("ALTER TABLE source_executions ADD COLUMN outputs_json TEXT NOT NULL DEFAULT '[]'")
    if "saved_credentials_count" not in exec_cols:
        conn.execute("ALTER TABLE source_executions ADD COLUMN saved_credentials_count INTEGER NOT NULL DEFAULT 0")
    if "trigger_kind" not in exec_cols:
        conn.execute("ALTER TABLE source_executions ADD COLUMN trigger_kind TEXT NOT NULL DEFAULT 'manual'")
    backfill_rows = conn.execute(
        "SELECT id, language, code FROM source_scripts WHERE code_bytes = 0 AND LENGTH(code) > 0"
    ).fetchall()
    for bf in backfill_rows:
        bf_code = str(bf["code"] or "")
        bf_lang = str(bf["language"] or "python")
        bf_schema = inspect_source_parameters(bf_code, language=bf_lang)
        conn.execute(
            """
            UPDATE source_scripts
            SET code_lines = ?, code_bytes = ?, params_count = ?, runtime_hints_json = ?
            WHERE id = ?
            """,
            (
                len(bf_code.splitlines()),
                len(bf_code.encode("utf-8")),
                len(bf_schema.get("params") or []),
                json.dumps(bf_schema.get("runtime_hints") or {}, ensure_ascii=False),
                str(bf["id"]),
            ),
        )
    if "last_checked_at" not in mail_cols:
        conn.execute("ALTER TABLE mail_accounts ADD COLUMN last_checked_at REAL DEFAULT NULL")

    run_cols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_runs)").fetchall()}
    if "is_pinned" not in run_cols:
        conn.execute("ALTER TABLE agent_runs ADD COLUMN is_pinned INTEGER NOT NULL DEFAULT 0")
    if "is_archived" not in run_cols:
        conn.execute("ALTER TABLE agent_runs ADD COLUMN is_archived INTEGER NOT NULL DEFAULT 0")
    if "folder_id" not in run_cols:
        conn.execute("ALTER TABLE agent_runs ADD COLUMN folder_id TEXT NOT NULL DEFAULT ''")
    if "usage_json" not in run_cols:
        conn.execute("ALTER TABLE agent_runs ADD COLUMN usage_json TEXT NOT NULL DEFAULT '{}'")
    if "checkpoint_json" not in run_cols:
        conn.execute("ALTER TABLE agent_runs ADD COLUMN checkpoint_json TEXT NOT NULL DEFAULT '{}'")
    if "plan_json" not in run_cols:
        conn.execute("ALTER TABLE agent_runs ADD COLUMN plan_json TEXT NOT NULL DEFAULT '{}'")
    if "compaction_json" not in run_cols:
        conn.execute("ALTER TABLE agent_runs ADD COLUMN compaction_json TEXT NOT NULL DEFAULT '{}'")

    prov_cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_providers)").fetchall()}
    if "is_vision" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN is_vision INTEGER NOT NULL DEFAULT 0")
    if "is_utility" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN is_utility INTEGER NOT NULL DEFAULT 0")
    if "is_judge" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN is_judge INTEGER NOT NULL DEFAULT 0")
    if "context_window" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN context_window INTEGER NOT NULL DEFAULT 0")
    if "input_price_per_1m" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN input_price_per_1m REAL NOT NULL DEFAULT 0")
    if "output_price_per_1m" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN output_price_per_1m REAL NOT NULL DEFAULT 0")
    if "reasoning_effort" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN reasoning_effort TEXT NOT NULL DEFAULT ''")
    if "reasoning_efforts_json" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN reasoning_efforts_json TEXT NOT NULL DEFAULT '[]'")
    if "models_json" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN models_json TEXT NOT NULL DEFAULT '[]'")
    if "model_configs_json" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN model_configs_json TEXT NOT NULL DEFAULT '{}'")
    if "key_meta_json" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN key_meta_json TEXT NOT NULL DEFAULT '{}'")
    if "vision_model" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN vision_model TEXT NOT NULL DEFAULT ''")
    if "utility_model" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN utility_model TEXT NOT NULL DEFAULT ''")
    if "judge_model" not in prov_cols:
        conn.execute("ALTER TABLE ai_providers ADD COLUMN judge_model TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_ts ON audit_logs(ts DESC, id DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_cat_ts ON audit_logs(category, ts DESC, id DESC)")

    # Legacy vault_entries used title/identifier/notes. CREATE TABLE IF NOT EXISTS never
    # rewrites an existing table, so older databases must be widened in place before any
    # query touches the new column names (otherwise: "no such column: label").
    vault_cols = {r["name"] for r in conn.execute("PRAGMA table_info(vault_entries)").fetchall()}
    vault_additions = {
        "label": "TEXT NOT NULL DEFAULT ''",
        "account": "TEXT NOT NULL DEFAULT ''",
        "secret_enc": "TEXT NOT NULL DEFAULT ''",
        "meta_json": "TEXT NOT NULL DEFAULT '{}'",
        "note": "TEXT NOT NULL DEFAULT ''",
        "status": "TEXT NOT NULL DEFAULT 'active'",
        "source": "TEXT NOT NULL DEFAULT 'manual'",
        "created_at": "REAL NOT NULL DEFAULT 0",
        "updated_at": "REAL NOT NULL DEFAULT 0",
        "last_used_at": "REAL NOT NULL DEFAULT 0",
    }
    for column, ddl in vault_additions.items():
        if column not in vault_cols:
            conn.execute(f"ALTER TABLE vault_entries ADD COLUMN {column} {ddl}")
    if "title" in vault_cols:
        conn.execute(
            "UPDATE vault_entries SET label = title WHERE label = '' AND title IS NOT NULL AND title <> ''"
        )
    if "identifier" in vault_cols:
        conn.execute(
            "UPDATE vault_entries SET account = identifier WHERE account = '' AND identifier IS NOT NULL AND identifier <> ''"
        )
    if "notes" in vault_cols:
        conn.execute(
            "UPDATE vault_entries SET note = notes WHERE note = '' AND notes IS NOT NULL AND notes <> ''"
        )
    # The legacy table declares title/identifier/notes as NOT NULL, so any INSERT that
    # only fills the new columns fails with "NOT NULL constraint failed: vault_entries.title".
    # Defaults cannot be added to existing columns in SQLite; rebuild the table once.
    legacy_cols = {"title", "identifier", "notes"} & vault_cols
    if legacy_cols:
        conn.execute(
            """
            CREATE TABLE vault_entries_new (
                id TEXT PRIMARY KEY,
                site TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'account',
                label TEXT NOT NULL DEFAULT '',
                account TEXT NOT NULL DEFAULT '',
                secret_enc TEXT NOT NULL DEFAULT '',
                meta_json TEXT NOT NULL DEFAULT '{}',
                note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                source TEXT NOT NULL DEFAULT 'manual',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                last_used_at REAL NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            INSERT INTO vault_entries_new (
                id, site, kind, label, account, secret_enc, meta_json, note, status, source,
                created_at, updated_at, last_used_at
            )
            SELECT id, coalesce(site, ''), coalesce(kind, 'account'), coalesce(label, ''),
                   coalesce(account, ''), coalesce(secret_enc, ''), coalesce(meta_json, '{}'),
                   coalesce(note, ''),
                   coalesce(status, 'active'), coalesce(source, 'manual'),
                   coalesce(created_at, 0), coalesce(updated_at, 0), coalesce(last_used_at, 0)
            FROM vault_entries
            """
        )
        conn.execute("DROP TABLE vault_entries")
        conn.execute("ALTER TABLE vault_entries_new RENAME TO vault_entries")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vault_entries_site ON vault_entries(site, updated_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vault_entries_updated ON vault_entries(updated_at DESC)")
    desired_runs_list_sql = (
        "CREATE INDEX idx_agent_runs_list ON agent_runs(is_archived, is_pinned DESC, updated_at DESC)"
    )
    existing_runs_list = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_agent_runs_list'"
    ).fetchone()
    existing_runs_list_sql = (
        " ".join(str(existing_runs_list[0] or "").split()) if existing_runs_list else ""
    )
    if existing_runs_list_sql and existing_runs_list_sql.lower() != desired_runs_list_sql.lower():
        conn.execute("DROP INDEX IF EXISTS idx_agent_runs_list")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_runs_list ON agent_runs(is_archived, is_pinned DESC, updated_at DESC)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_runs_folder ON agent_runs(folder_id, is_archived)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_runs_status ON agent_runs(is_archived, status, updated_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_runs_updated ON agent_runs(updated_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_runs_created ON agent_runs(created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mail_accounts_source_synced ON mail_accounts(source, synced_at DESC, email ASC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mail_accounts_synced ON mail_accounts(synced_at DESC, email ASC)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mail_accounts_source_status_token_synced "
        "ON mail_accounts(source, status COLLATE NOCASE, has_token, synced_at DESC, email ASC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mail_accounts_status_token_synced "
        "ON mail_accounts(status COLLATE NOCASE, has_token, synced_at DESC, email ASC)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mail_accounts_kind ON mail_accounts(kind)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mail_leases_status_leased ON mail_leases(status, leased_at DESC)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mail_leases_active_email_scope "
        "ON mail_leases(email, target_scope) WHERE status != 'released'"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mail_site_usages_updated "
        "ON mail_site_usages(updated_at DESC, created_at DESC)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_watchdog_events_run_ts ON watchdog_events(run_id, ts DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_approval_proposals_status_upd ON approval_proposals(status, updated_at DESC, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_approval_proposals_target ON approval_proposals(target_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_approval_proposals_run_kind_status ON approval_proposals(run_id, kind, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_research_documents_updated ON research_documents(updated_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_research_documents_site_norm ON research_documents(LOWER(TRIM(site)), updated_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_browser_profiles_site_lower ON browser_profiles(LOWER(site), updated_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_site_resource_stats_kind_site_lower ON site_resource_stats(kind, LOWER(site))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_source_scripts_updated ON source_scripts(updated_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_proxy_entries_status_used ON proxy_entries(status, last_used_at ASC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_proxy_entries_created ON proxy_entries(created_at DESC)")

    # Feature-module idempotent schema extensions (Browser Profiles, Source Batch/Cron, LLM Analytics)
    from .browser_profiles_service import ensure_browser_profiles_extra_schema
    from .llm_routing import ensure_llm_analytics_schema
    from .source_batch_jobs import ensure_source_batch_schema

    ensure_browser_profiles_extra_schema(conn)
    ensure_source_batch_schema(conn)
    ensure_llm_analytics_schema(conn)
