"""Validation tests for typed operator configuration."""

from __future__ import annotations

import logging
import math
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from mcp_telegram.config import (
    ActivityHotSweepConfig,
    AutomaticGroupHistoryConfig,
    ConfigError,
    DraftRecoveryConfig,
    EntitiesConfig,
    EntityProfileConfig,
    FactHydrationConfig,
    FloodWaitConfig,
    FolderProjectionConfig,
    FreshnessConfig,
    HttpServerConfig,
    InboxConfig,
    MessageRetentionConfig,
    ReadReceiptsConfig,
    RecentHistoryConfig,
    RuntimeObservationConfig,
    SchedulingConfig,
    StateConfig,
    TelegramRpcConfig,
    TelegramRpcSchedulerConfig,
    TelemetryConfig,
    load_config,
    resolve_http_server_config,
    resolve_logging_config,
    resolve_scheduling_config,
)
from mcp_telegram.telegram_rpc_scheduler import RPC_SOURCE_SERVICE_CLASS


def _write_config(tmp_path: Path, contents: str) -> Path:
    path = tmp_path / "config.toml"
    if "[telegram_rpc]" in contents:
        contents = contents.replace("[telegram_rpc]\n", "[telegram_rpc]\ntransport_contract_version = 1\n", 1)
    elif "[telegram_rpc.scheduler]" in contents:
        contents = contents.replace(
            "[telegram_rpc.scheduler]",
            "[telegram_rpc]\ntransport_contract_version = 1\n\n[telegram_rpc.scheduler]",
            1,
        )
    else:
        contents += "\n[telegram_rpc]\ntransport_contract_version = 1\n"
    path.write_text(contents, encoding="utf-8")
    return path


def test_load_config_uses_frozen_typed_defaults(tmp_path: Path) -> None:
    config = load_config(_write_config(tmp_path, '[state]\ndir = "/var/lib/mcp-telegram"\n'))

    assert config.state == StateConfig(dir=Path("/var/lib/mcp-telegram"))
    assert config.freshness == FreshnessConfig()
    assert config.telemetry == TelemetryConfig()
    assert config.flood_wait == FloodWaitConfig()
    assert config.flood_wait.auto_resume_enabled is True
    assert config.telegram_rpc == TelegramRpcConfig()
    assert config.entity_profile == EntityProfileConfig()
    assert config.entity_profile.full_user_pair_enabled is True
    assert config.scheduling == SchedulingConfig()
    assert config.scheduling.activity_rpc_timeout_seconds == 120.0
    assert config.scheduling.fact_hydration == FactHydrationConfig()
    assert config.scheduling.fact_hydration.interval_seconds == 300.0
    assert config.scheduling.fact_hydration.max_requests_per_cycle == 4
    assert config.scheduling.fact_hydration.pause_between_requests_seconds == 5.0
    assert config.scheduling.automatic_group_history == AutomaticGroupHistoryConfig()
    assert config.scheduling.recent_history == RecentHistoryConfig(min_messages=100, days=7)
    assert config.http == HttpServerConfig()
    assert config.logging.daemon_api_slow_request_seconds == 1.0
    with pytest.raises(FrozenInstanceError):
        config.freshness.read_receipts.read_at_ttl_seconds = 1  # type: ignore[misc]


def test_deploy_config_template_loads_with_current_schema() -> None:
    template = Path(__file__).resolve().parents[1] / "deploy" / "config.toml"

    config = load_config(template)

    assert config.state.dir == Path("/srv/mcp-telegram/database")
    assert config.scheduling.self_profile_refresh_seconds == 86_400.0
    assert config.telemetry.runtime_observations.row_cap == RuntimeObservationConfig().row_cap


def test_auto_resume_can_be_disabled_without_disabling_protection(tmp_path: Path) -> None:
    config = load_config(
        _write_config(tmp_path, '[state]\ndir = "/state"\n[flood_wait]\nauto_resume_enabled = false\n')
    )
    assert config.flood_wait.auto_resume_enabled is False
    assert config.flood_wait.kill_switch_enabled is True


@pytest.mark.parametrize("value", ["1", '"true"', "[]"])
def test_auto_resume_requires_boolean(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError, match="auto_resume_enabled"):
        load_config(_write_config(tmp_path, f'[state]\ndir = "/state"\n[flood_wait]\nauto_resume_enabled = {value}\n'))


@pytest.mark.parametrize("version", [None, "true", "2", "1.0", "'1'"])
def test_load_config_requires_exact_transport_contract_version(tmp_path: Path, version: str | None) -> None:
    path = tmp_path / "config.toml"
    marker = "" if version is None else f"transport_contract_version = {version}\n"
    path.write_text(f'[state]\ndir = "/state"\n\n[telegram_rpc]\n{marker}', encoding="utf-8")

    with pytest.raises(ConfigError, match="transport_contract_version"):
        load_config(path)


def test_runtime_observation_row_cap_covers_rpc_summary_retention_budget() -> None:
    telemetry = TelemetryConfig()
    summary_policy = telemetry.runtime_observations
    windows_per_source = math.ceil(telemetry.retention_ttl_seconds / summary_policy.rpc_summary_interval_seconds)
    sources = len(RPC_SOURCE_SERVICE_CLASS)
    retained_summary_rows = sources * windows_per_source

    assert retained_summary_rows + sources <= summary_policy.row_cap


def test_fact_hydration_config_accepts_positive_capacity_values() -> None:
    assert FactHydrationConfig(max_requests_per_cycle=1, max_jobs_per_cycle=1).max_requests_per_cycle == 1


def test_legacy_profile_timeout_logs_only_when_explicit(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="mcp_telegram.config")
    load_config(_write_config(tmp_path, '[state]\ndir = "/state"\n'))
    assert not caplog.records
    caplog.clear()
    load_config(_write_config(tmp_path, '[state]\ndir = "/state"\n[entity_profile]\nrefresh_timeout_seconds = 25\n'))
    assert len(caplog.records) == 1
    assert (
        "deprecated" in caplog.records[0].message and "does not limit durable acquisition" in caplog.records[0].message
    )


def test_load_config_reads_entity_profile_budgets_and_ipc_validation(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        """[state]
dir = "/state"

[entity_profile]
full_user_pair_enabled = true
foreground_resolve_seconds = 2
foreground_refresh_wait_seconds = 12
rpc_timeout_seconds = 6
refresh_timeout_seconds = 20
""",
    )
    assert load_config(path).entity_profile == EntityProfileConfig(
        full_user_pair_enabled=True,
        foreground_resolve_seconds=2.0,
        foreground_refresh_wait_seconds=12.0,
        rpc_timeout_seconds=6.0,
        refresh_timeout_seconds=20.0,
    )

    invalid = _write_config(
        tmp_path,
        """[state]
dir = "/state"

[entity_profile]
    refresh_timeout_seconds = 26
""",
    )
    with pytest.raises(ConfigError, match="cannot exceed 25 seconds"):
        load_config(invalid)
    with pytest.raises(ValueError, match="below daemon IPC timeout"):
        EntityProfileConfig(refresh_timeout_seconds=30)

    rollback = _write_config(
        tmp_path,
        """[state]
dir = "/state"

[entity_profile]
full_user_pair_enabled = false
""",
    )
    assert load_config(rollback).entity_profile.full_user_pair_enabled is False


def test_fact_hydration_config_rejects_non_positive_values() -> None:
    with pytest.raises(ValueError, match="must be positive"):
        FactHydrationConfig(max_jobs_per_cycle=0)


def test_load_config_accepts_positive_fact_hydration_capacity(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        '[state]\ndir = "/state"\n\n[scheduling.fact_hydration]\nmax_requests_per_cycle = 1\n',
    )

    assert load_config(path).scheduling.fact_hydration.max_requests_per_cycle == 1


def test_load_config_reads_automatic_group_history_policy(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        """[state]
dir = "/state"

[scheduling.automatic_group_history]
max_members = 12
recent_days = 90
max_messages = 2500
probe_retry_seconds = 30
""",
    )

    assert load_config(path).scheduling.automatic_group_history == AutomaticGroupHistoryConfig(
        max_members=12, recent_days=90, max_messages=2500, probe_retry_seconds=30
    )


@pytest.mark.parametrize("key", ["max_members", "recent_days", "max_messages", "probe_retry_seconds"])
def test_load_config_rejects_non_positive_automatic_group_history_values(tmp_path: Path, key: str) -> None:
    path = _write_config(
        tmp_path,
        f'[state]\ndir = "/state"\n\n[scheduling.automatic_group_history]\n{key} = 0\n',
    )

    with pytest.raises(ConfigError, match=f"automatic_group_history.{key}"):
        load_config(path)


def test_load_config_rejects_unknown_automatic_group_history_key(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        '[state]\ndir = "/state"\n\n[scheduling.automatic_group_history]\nunknown = 1\n',
    )

    with pytest.raises(ConfigError, match="scheduling.automatic_group_history"):
        load_config(path)


def test_load_config_reads_scheduler_and_worker_fairness_bounds(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        """[state]
dir = "/state"

[telegram_rpc.scheduler]
interactive_weight = 7
live_sync_weight = 4
background_weight = 2
interactive_queue_capacity = 11
live_sync_queue_capacity = 12
background_queue_capacity = 13
interactive_deadline_seconds = 14
live_sync_deadline_seconds = 15
background_deadline_seconds = 16
admission_retry_seconds = 2
update_loop_retry_seconds = 2

[scheduling.fact_hydration]
backfill_debt_limit = 3
""",
    )

    config = load_config(path)
    assert config.telegram_rpc.scheduler == TelegramRpcSchedulerConfig(
        interactive_weight=7,
        live_sync_weight=4,
        background_weight=2,
        interactive_queue_capacity=11,
        live_sync_queue_capacity=12,
        background_queue_capacity=13,
        interactive_deadline_seconds=14.0,
        live_sync_deadline_seconds=15.0,
        background_deadline_seconds=16.0,
        admission_retry_seconds=2,
        update_loop_retry_seconds=2.0,
    )
    assert config.scheduling.fact_hydration.backfill_debt_limit == 3
    assert resolve_scheduling_config(config.scheduling, {}).fact_hydration.backfill_debt_limit == 3


def test_telegram_rpc_scheduler_rejects_unbounded_weight() -> None:
    with pytest.raises(ValueError, match="weights must be <= 100"):
        TelegramRpcSchedulerConfig(interactive_weight=101)


def test_runtime_observation_config_rejects_blocking_writer_timeout() -> None:
    with pytest.raises(ValueError, match="writer_busy_timeout_ms must be <= 50"):
        RuntimeObservationConfig(writer_busy_timeout_ms=51)


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_load_config_rejects_non_finite_positive_float(tmp_path: Path, value: str) -> None:
    path = _write_config(
        tmp_path,
        f'[state]\ndir = "/state"\n\n[scheduling]\nread_position_reconciliation_seconds = {value}\n',
    )

    with pytest.raises(ConfigError, match="read_position_reconciliation_seconds"):
        load_config(path)


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_resolve_scheduling_rejects_non_finite_positive_float(value: str) -> None:
    with pytest.raises(ConfigError, match="READ_POSITION_RECONCILIATION_SECONDS"):
        resolve_scheduling_config(SchedulingConfig(), {"READ_POSITION_RECONCILIATION_SECONDS": value})


def test_load_config_reads_nested_policy_overrides(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        """[state]
dir = "/var/lib/mcp-telegram"

[freshness.read_receipts]
read_at_ttl_seconds = 41

[freshness.inbox]
deleted_message_visibility_seconds = 42

[freshness.entities]
detail_ttl_seconds = 42
user_directory_ttl_seconds = 43
group_directory_ttl_seconds = 44
resolver_enrichment_ttl_seconds = 45

[scheduling.folder_projection]
refresh_interval_seconds = 900
jitter_ratio = 0.1
retry_delays_seconds = [60, 120, 240, 480]
retry_cap_seconds = 900
warning_failure_threshold = 3
stale_after_seconds = 46

[scheduling.draft_recovery]
retry_delays_seconds = [2, 4, 8]

[response]
draft_response_budget_bytes = 262143

[telemetry]
retention_ttl_seconds = 47

[telemetry.runtime_observations]
prune_every_writes = 48
writer_busy_timeout_ms = 49
queue_capacity = 50
writer_startup_wait_seconds = 1.5
shutdown_drain_grace_seconds = 2.5
row_cap = 250001
rpc_summary_interval_seconds = 301

[flood_wait]
kill_switch_enabled = true
kill_switch_window_seconds = 600
kill_switch_max_events = 5
kill_switch_max_wait_seconds = 900

[telegram_rpc]
max_calls_per_period = 12
period_seconds = 30

[scheduling]
read_position_reconciliation_seconds = 46.5
read_position_reconciliation_max_dialogs_per_pass = 12
read_position_reconciliation_failure_cooldown_seconds = 47
read_position_reconciliation_batch_size = 16
read_position_reconciliation_batch_pause_seconds = 1.75
reconciliation_hourly_seconds = 49
access_probe_enabled = false
access_probe_cooldown_seconds = 604801
message_fact_refresh_reaction_max_messages_per_cycle = 6
message_fact_refresh_read_at_max_messages_per_cycle = 7
message_fact_refresh_pause_seconds = 4
activity_rpc_timeout_seconds = 53

[scheduling.activity_hot_sweep]
loop_interval_seconds = 51
max_peers_per_pass = 17
base_due_seconds = 1800
max_due_seconds = 604800
jitter_max_seconds = 12
initial_spread_seconds = 86400

[scheduling.fact_hydration]
interval_seconds = 48
max_requests_per_cycle = 4
max_jobs_per_cycle = 301
batch_size = 99
pause_between_requests_seconds = 5.5
retry_delay_seconds = 21601
circuit_retry_seconds = 1801
max_attempts = 4

[http]
host = "localhost"
port = 3200

[logging]
level = "warning"
daemon_api_slow_request_seconds = 2.5
""",
    )

    config = load_config(path)
    assert config.freshness.read_receipts == ReadReceiptsConfig(read_at_ttl_seconds=41)
    assert config.freshness.inbox == InboxConfig(deleted_message_visibility_seconds=42)
    assert config.freshness.entities == EntitiesConfig(42, 43, 44, 45)
    assert config.scheduling.folder_projection == FolderProjectionConfig(stale_after_seconds=46)
    assert config.telemetry == TelemetryConfig(
        retention_ttl_seconds=47,
        runtime_observations=RuntimeObservationConfig(
            prune_every_writes=48,
            writer_busy_timeout_ms=49,
            queue_capacity=50,
            writer_startup_wait_seconds=1.5,
            shutdown_drain_grace_seconds=2.5,
            row_cap=250001,
            rpc_summary_interval_seconds=301.0,
        ),
    )
    assert config.flood_wait == FloodWaitConfig(
        kill_switch_enabled=True,
        kill_switch_window_seconds=600,
        kill_switch_max_events=5,
        kill_switch_max_wait_seconds=900,
        fallback_wait_seconds=60,
        cooldown_buffer_seconds=1.0,
    )
    assert config.telegram_rpc == TelegramRpcConfig(max_calls_per_period=12, period_seconds=30.0)
    assert config.scheduling == SchedulingConfig(
        read_position_reconciliation_seconds=46.5,
        read_position_reconciliation_max_dialogs_per_pass=12,
        read_position_reconciliation_failure_cooldown_seconds=47.0,
        read_position_reconciliation_batch_size=16,
        read_position_reconciliation_batch_pause_seconds=1.75,
        reconciliation_hourly_seconds=49.0,
        access_probe_enabled=False,
        access_probe_cooldown_seconds=604801,
        message_fact_refresh_reaction_max_messages_per_cycle=6,
        message_fact_refresh_read_at_max_messages_per_cycle=7,
        message_fact_refresh_pause_seconds=4.0,
        activity_hot_sweep=ActivityHotSweepConfig(
            loop_interval_seconds=51.0,
            max_peers_per_pass=17,
            base_due_seconds=1800.0,
            max_due_seconds=604800.0,
            jitter_max_seconds=12.0,
            initial_spread_seconds=86400.0,
        ),
        activity_rpc_timeout_seconds=53.0,
        fact_hydration=FactHydrationConfig(
            interval_seconds=48.0,
            max_requests_per_cycle=4,
            max_jobs_per_cycle=301,
            batch_size=99,
            pause_between_requests_seconds=5.5,
            retry_delay_seconds=21601,
            circuit_retry_seconds=1801,
            max_attempts=4,
        ),
        draft_recovery=DraftRecoveryConfig(retry_delays_seconds=(2, 4, 8)),
        folder_projection=FolderProjectionConfig(stale_after_seconds=46),
    )
    assert config.http == HttpServerConfig(host="localhost", port=3200)
    assert config.logging.level == "WARNING"
    assert config.logging.daemon_api_slow_request_seconds == 2.5
    assert config.response.draft_response_budget_bytes == 262143


def test_load_config_reads_self_profile_refresh_interval(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        '[state]\ndir = "/state"\n\n[scheduling]\nself_profile_refresh_seconds = 43200\n',
    )

    assert load_config(path).scheduling.self_profile_refresh_seconds == 43_200.0


def test_runtime_environment_overrides_are_parsed_by_config_model() -> None:
    scheduling = resolve_scheduling_config(
        SchedulingConfig(),
        {
            "READ_POSITION_RECONCILIATION_SECONDS": "45.5",
            "READ_POSITION_RECONCILIATION_MAX_DIALOGS_PER_PASS": "11",
            "READ_POSITION_RECONCILIATION_FAILURE_COOLDOWN_SECONDS": "46",
            "READ_POSITION_RECONCILIATION_BATCH_SIZE": "16",
            "READ_POSITION_RECONCILIATION_BATCH_PAUSE_SECONDS": "1.75",
            "SCHEDULED_FLOOD_SLEEP_THRESHOLD_SECONDS": "0",
            "RECON_HOURLY_SECONDS": "48",
            "MESSAGE_FACT_REFRESH_REACTION_MAX_MESSAGES_PER_CYCLE": "6",
            "REACTION_DETAIL_CYCLE_SECONDS": "601",
            "MESSAGE_FACT_REFRESH_READ_AT_MAX_MESSAGES_PER_CYCLE": "7",
            "MESSAGE_FACT_REFRESH_PAUSE_SECONDS": "7",
            "ACTIVITY_HOT_SWEEP_LOOP_INTERVAL_SECONDS": "49",
            "ACTIVITY_HOT_SWEEP_MAX_PEERS_PER_PASS": "18",
            "ACTIVITY_HOT_SWEEP_BASE_DUE_SECONDS": "1800",
            "ACTIVITY_HOT_SWEEP_MAX_DUE_SECONDS": "604800",
            "ACTIVITY_HOT_SWEEP_JITTER_MAX_SECONDS": "0",
            "ACTIVITY_HOT_SWEEP_INITIAL_SPREAD_SECONDS": "86400",
            "ACTIVITY_RPC_TIMEOUT_SECONDS": "54",
            "ACTIVITY_COLD_BACKFILL_SECONDS": "50",
            "ACTIVITY_COLD_BACKFILL_BATCH_PAUSE": "51",
            "ACTIVITY_COLD_ENROLL_SECONDS": "52",
            "ACTIVITY_COLD_ACCESS_RETRY_SECONDS": "53",
            "ACCESS_PROBE_ENABLED": "false",
            "ACCESS_PROBE_COOLDOWN_SECONDS": "604802",
            "FACT_HYDRATION_INTERVAL_SECONDS": "47",
            "FACT_HYDRATION_MAX_REQUESTS_PER_CYCLE": "4",
            "FACT_HYDRATION_MAX_JOBS_PER_CYCLE": "301",
            "FACT_HYDRATION_BATCH_SIZE": "99",
            "FACT_HYDRATION_PAUSE_BETWEEN_REQUESTS_SECONDS": "5.5",
            "FACT_HYDRATION_RETRY_DELAY_SECONDS": "21601",
            "FACT_HYDRATION_CIRCUIT_RETRY_SECONDS": "1801",
            "FACT_HYDRATION_MAX_ATTEMPTS": "4",
        },
    )
    http = resolve_http_server_config(
        environ={
            "MCP_TELEGRAM_HTTP_HOST": "0.0.0.0",
            "MCP_TELEGRAM_HTTP_PORT": "3200",
            "MCP_TELEGRAM_HTTP_ALLOW_UNSAFE": "yes",
            "MCP_TELEGRAM_HTTP_ALLOWED_HOSTS": "mcp-telegram:3200, localhost:*",
            "MCP_TELEGRAM_HTTP_ALLOWED_ORIGINS": "http://gateway.local",
        }
    )

    assert scheduling == SchedulingConfig(
        read_position_reconciliation_seconds=45.5,
        read_position_reconciliation_max_dialogs_per_pass=11,
        read_position_reconciliation_failure_cooldown_seconds=46.0,
        read_position_reconciliation_batch_size=16,
        read_position_reconciliation_batch_pause_seconds=1.75,
        reconciliation_hourly_seconds=48.0,
        access_probe_enabled=False,
        access_probe_cooldown_seconds=604802,
        message_fact_refresh_reaction_max_messages_per_cycle=6,
        reaction_detail_cycle_seconds=601,
        message_fact_refresh_read_at_max_messages_per_cycle=7,
        message_fact_refresh_pause_seconds=7.0,
        activity_hot_sweep=ActivityHotSweepConfig(
            loop_interval_seconds=49.0,
            max_peers_per_pass=18,
            base_due_seconds=1800.0,
            max_due_seconds=604800.0,
            jitter_max_seconds=0.0,
            initial_spread_seconds=86400.0,
        ),
        activity_rpc_timeout_seconds=54.0,
        activity_cold_backfill_seconds=50.0,
        activity_cold_backfill_batch_pause_seconds=51.0,
        activity_cold_enroll_seconds=52.0,
        activity_cold_access_retry_seconds=53.0,
        fact_hydration=FactHydrationConfig(
            interval_seconds=47.0,
            max_requests_per_cycle=4,
            max_jobs_per_cycle=301,
            batch_size=99,
            pause_between_requests_seconds=5.5,
            retry_delay_seconds=21601,
            circuit_retry_seconds=1801,
            max_attempts=4,
        ),
    )

    logging = resolve_logging_config({"LOG_LEVEL": "debug", "DAEMON_API_SLOW_REQUEST_SECONDS": "1.5"})
    assert logging.level == "DEBUG"
    assert logging.daemon_api_slow_request_seconds == 1.5
    assert http == HttpServerConfig(
        host="0.0.0.0",
        port=3200,
        allow_unsafe=True,
        allowed_hosts=("mcp-telegram:3200", "localhost:*"),
        allowed_origins=("http://gateway.local",),
    )


@pytest.mark.parametrize(
    "name",
    [
        "REACTION_DETAIL_MAX_PAGES_PER_CYCLE",
        "REACTION_DETAIL_CYCLE_SECONDS",
        "REACTION_DETAIL_UNAVAILABLE_RETRY_SECONDS",
    ],
)
def test_runtime_environment_rejects_zero_for_positive_reaction_detail_policy(name: str) -> None:
    with pytest.raises(ConfigError, match="must be an integer > 0"):
        resolve_scheduling_config(SchedulingConfig(), {name: "0"})


def test_runtime_environment_rejects_subsecond_read_position_failure_cooldown() -> None:
    with pytest.raises(ConfigError, match="READ_POSITION_RECONCILIATION_FAILURE_COOLDOWN_SECONDS"):
        resolve_scheduling_config(SchedulingConfig(), {"READ_POSITION_RECONCILIATION_FAILURE_COOLDOWN_SECONDS": "0.5"})


def test_activity_hot_sweep_defaults_keep_due_bounds() -> None:
    config = ActivityHotSweepConfig()
    assert config.max_due_seconds >= config.base_due_seconds


def test_load_config_rejects_activity_hot_sweep_inverted_due_bounds(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path,
        '[state]\ndir = "/state"\n\n[scheduling.activity_hot_sweep]\nbase_due_seconds = 10\nmax_due_seconds = 9\n',
    )
    with pytest.raises(ConfigError, match="max_due_seconds"):
        load_config(path)


def test_resolve_scheduling_rejects_activity_hot_sweep_inverted_due_bounds() -> None:
    with pytest.raises(ConfigError, match="max_due_seconds"):
        resolve_scheduling_config(
            SchedulingConfig(),
            {
                "ACTIVITY_HOT_SWEEP_BASE_DUE_SECONDS": "10",
                "ACTIVITY_HOT_SWEEP_MAX_DUE_SECONDS": "9",
            },
        )


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        ('[state]\ndir = "/state"\n\n[freshness.read_receipts]\nread_at_ttl_seconds = 0\n', "read_at_ttl_seconds"),
        ('[state]\ndir = "/state"\n\n[freshness.entities]\ndetail_ttl_seconds = "300"\n', "detail_ttl_seconds"),
        (
            '[state]\ndir = "/state"\n\n[scheduling.folder_projection]\nstale_after_seconds = 0\n',
            "stale_after_seconds",
        ),
        (
            '[state]\ndir = "/state"\n\n[scheduling.folder_projection]\nrefresh_interval_seconds = 0.5\n',
            "refresh_interval_seconds",
        ),
        (
            '[state]\ndir = "/state"\n\n[scheduling]\nread_position_reconciliation_failure_cooldown_seconds = 0.5\n',
            "read_position_reconciliation_failure_cooldown_seconds",
        ),
        (
            '[state]\ndir = "/state"\n\n[scheduling]\nread_position_reconciliation_batch_pause_seconds = -1\n',
            "read_position_reconciliation_batch_pause_seconds",
        ),
        (
            '[state]\ndir = "/state"\n\n[scheduling]\ndelta_catch_up_interval_seconds = 1\n',
            "delta_catch_up_interval_seconds",
        ),
        (
            '[state]\ndir = "/state"\n\n[scheduling]\ndelta_catch_up_max_probes_per_cycle = 1\n',
            "delta_catch_up_max_probes_per_cycle",
        ),
        (
            '[state]\ndir = "/state"\n\n[scheduling]\ndelta_catch_up_probe_pause_seconds = 1\n',
            "delta_catch_up_probe_pause_seconds",
        ),
        (
            '[state]\ndir = "/state"\n\n[scheduling]\naccess_probe_pause_seconds = 1\n',
            "access_probe_pause_seconds",
        ),
        (
            '[state]\ndir = "/state"\n\n[telegram_rpc]\nmax_calls_per_period = -1\n',
            "max_calls_per_period",
        ),
        (
            '[state]\ndir = "/state"\n\n[flood_wait]\nkill_switch_minimum_cooldown_seconds = 1800\n',
            "kill_switch_minimum_cooldown_seconds",
        ),
        (
            '[state]\ndir = "/state"\n\n[scheduling]\nscheduled_flood_sleep_threshold_seconds = 0\n',
            "scheduled_flood_sleep_threshold_seconds",
        ),
        (
            '[state]\ndir = "/state"\n\n[logging]\ndaemon_api_slow_request_seconds = 0\n',
            "daemon_api_slow_request_seconds",
        ),
        ('[state]\ndir = "/state"\n\n[freshness]\nunknown = 1\n', "freshness"),
        ('[state]\ndir = "/state"\n\nfreshness = "invalid"\n', "[freshness]"),
        ('[state]\ndir = "/state"\n\n[reactions]\nfreshness_ttl_seconds = 42\n', "root"),
        ('[state]\ndir = "/state"\n\n[freshness.reactions]\nttl_seconds = 42\n', "freshness"),
    ],
)
def test_load_config_rejects_invalid_policy(tmp_path: Path, contents: str, expected: str) -> None:
    with pytest.raises(ConfigError, match=expected):
        load_config(_write_config(tmp_path, contents))


def test_load_config_reports_malformed_toml_with_path(tmp_path: Path) -> None:
    path = _write_config(tmp_path, '[state\ndir = "/state"\n')

    with pytest.raises(ConfigError, match=f"Could not read config {path}"):
        load_config(path)


def test_load_config_rejects_removed_entity_refresh_concurrency(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[state]\ndir = "/state"\n\n[telegram_rpc]\ntransport_contract_version = 1\n'
        "\n[entity_profile]\nmax_concurrent_refreshes = 1\n"
    )
    with pytest.raises(ConfigError, match="max_concurrent_refreshes"):
        load_config(path)


def test_load_config_reads_recent_history(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path, '[state]\ndir = "/state"\n[scheduling.recent_history]\nmin_messages = 23\ndays = 4\n'
    )
    assert load_config(path).scheduling.recent_history == RecentHistoryConfig(min_messages=23, days=4)


@pytest.mark.parametrize("key", ["min_messages", "days"])
@pytest.mark.parametrize("value", ["0", "-1", "true", "1.5", '"2"'])
def test_load_config_rejects_invalid_recent_history(tmp_path: Path, key: str, value: str) -> None:
    path = _write_config(tmp_path, f'[state]\ndir = "/state"\n[scheduling.recent_history]\n{key} = {value}\n')
    with pytest.raises(ConfigError, match=f"scheduling.recent_history.{key}"):
        load_config(path)


def test_load_config_rejects_unknown_recent_history_setting(tmp_path: Path) -> None:
    path = _write_config(tmp_path, '[state]\ndir = "/state"\n[scheduling.recent_history]\nunknown = 1\n')
    with pytest.raises(ConfigError, match="scheduling.recent_history"):
        load_config(path)


def test_load_config_reads_message_retention(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path, '[state]\ndir = "/state"\n[scheduling.message_retention]\nnon_member_days = 3\ncontext_messages = 2\n'
    )
    assert load_config(path).scheduling.message_retention == MessageRetentionConfig(
        non_member_days=3, context_messages=2
    )


@pytest.mark.parametrize("key", ["non_member_days", "context_messages", "unknown"])
def test_load_config_rejects_invalid_message_retention(tmp_path: Path, key: str) -> None:
    path = _write_config(tmp_path, f'[state]\ndir = "/state"\n[scheduling.message_retention]\n{key} = 0\n')
    with pytest.raises(ConfigError, match="scheduling.message_retention"):
        load_config(path)
