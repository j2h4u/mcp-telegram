from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import timedelta
from types import MappingProxyType

import pytest

from mcp_telegram.media_hydration import MediaFactHydrationHandler, RichCompositionHydrationHandler
from mcp_telegram.telegram_rpc_consumers import (
    DURABLE_DEMAND_ORDER,
    TELEGRAM_DEMAND_CONTRACTS,
    TELEGRAM_RPC_CONSUMERS,
    AcquisitionRole,
    AcquisitionTrigger,
    DemandBound,
    DemandKind,
    DemandPolicyOwner,
    ExecutionMode,
    FanoutScope,
    RpcEffect,
    RpcServiceClass,
    TelegramFactDomain,
    TelegramRpcSource,
    demand_contract,
    demand_freshness_seconds,
    rpc_effect,
    telegram_rpc_consumer,
    validate_demand_contracts,
)
from mcp_telegram.telegram_rpc_scheduler import RPC_SOURCE_SERVICE_CLASS
from mcp_telegram.transcription_hydration import TranscriptionHydrationHandler

EXPECTED_DURABLE_DEMAND_ORDER = (
    DemandKind.MESSAGE_MEDIA_ACQUISITION,
    DemandKind.SELF_PROFILE_MAINTENANCE,
    DemandKind.ENTITY_PROFILE_REFRESH,
    DemandKind.DELTA_GAP_FILL,
    DemandKind.DM_DELETION_RECONCILIATION,
    DemandKind.DELTA_ACCESS_PROBE,
    DemandKind.HOT_ACTIVITY_PAGE,
    DemandKind.LIVE_HYDRATION_BATCH,
    DemandKind.FULL_SYNC_DM_ENROLLMENT,
    DemandKind.FULL_SYNC_PAGE,
    DemandKind.DIALOG_BOOTSTRAP,
    DemandKind.DIALOG_LIGHT_RECONCILIATION,
    DemandKind.FOLDER_PEER_METADATA,
    DemandKind.ARCHIVE_BACKFILL,
    DemandKind.ARCHIVE_INCREMENTAL,
    DemandKind.COLD_PEER_PAGE,
    DemandKind.CONVERSATION_CONTEXT_PAGE,
    DemandKind.BACKFILL_HYDRATION_BATCH,
    DemandKind.FOLDER_SNAPSHOT,
    DemandKind.CONTACT_CATALOGUE,
    DemandKind.TOPIC_SNAPSHOT,
    DemandKind.MESSAGE_FACT_REFRESH,
    DemandKind.READ_RECEIPT_BATCH,
    DemandKind.SCHEDULED_REPAIR,
    DemandKind.SCHEDULED_DISCOVERY,
    DemandKind.DRAFT_SNAPSHOT,
    DemandKind.LINKED_CHAT_REFRESH,
)


def test_consumer_registry_is_exhaustive_and_semantically_complete() -> None:
    assert set(TELEGRAM_RPC_CONSUMERS) == set(TelegramRpcSource)
    for source, spec in TELEGRAM_RPC_CONSUMERS.items():
        assert spec.label.strip()
        assert spec.purpose.strip()
        assert spec.acquisition.domains
        assert isinstance(spec.acquisition.role, AcquisitionRole)
        assert isinstance(spec.acquisition.trigger, AcquisitionTrigger)
        assert isinstance(spec.acquisition.fanout, FanoutScope)
        assert isinstance(spec.demand.owner, DemandPolicyOwner)
        assert isinstance(spec.demand.bound, DemandBound)
        assert all(repaired in TELEGRAM_RPC_CONSUMERS for repaired in spec.acquisition.repairs)
        assert source not in spec.acquisition.repairs


def test_demand_registry_has_exact_operation_and_source_coverage() -> None:
    assert set(TELEGRAM_DEMAND_CONTRACTS) == set(DemandKind)
    expected_by_source = {
        TelegramRpcSource.MCP_INTERACTIVE: {DemandKind.MCP_REMOTE_ACQUISITION},
        TelegramRpcSource.HISTORY_REQUEST: {DemandKind.HISTORY_REQUEST},
        TelegramRpcSource.CHAT_EXPORT: {DemandKind.CHAT_EXPORT_OPERATION},
        TelegramRpcSource.DIALOG_RESOLUTION: {DemandKind.ENTITY_LOOKUP},
        TelegramRpcSource.TOPIC_RESOLUTION: {DemandKind.TOPIC_LOOKUP},
        TelegramRpcSource.ENTITY_INFO_FOREGROUND: {DemandKind.FOREGROUND_ENTITY_FACTS},
        TelegramRpcSource.ENTITY_INFO_REFRESH: {DemandKind.ENTITY_PROFILE_REFRESH},
        TelegramRpcSource.ACCOUNT_TRACE: {DemandKind.ACCOUNT_TRACE_PAGE},
        TelegramRpcSource.TELETHON_UPDATE_DIFFERENCE: {DemandKind.TELETHON_UPDATE_DIFFERENCE},
        TelegramRpcSource.TELETHON_RECONNECT_PROBE: {DemandKind.TELETHON_RECONNECT_PROBE},
        TelegramRpcSource.TELETHON_CONNECTION_BOOTSTRAP: {DemandKind.TELETHON_CONNECTION_BOOTSTRAP},
        TelegramRpcSource.OPERATOR_AUTH: {DemandKind.OPERATOR_AUTH},
        TelegramRpcSource.OPERATOR_LOGOUT: {DemandKind.OPERATOR_LOGOUT},
        TelegramRpcSource.RECONNECT_DIFFERENCE: {DemandKind.RECONNECT_DIFFERENCE},
        TelegramRpcSource.REALTIME_EVENT: {DemandKind.REALTIME_EVENT_ACQUISITION},
        TelegramRpcSource.DELTA_SYNC: {
            DemandKind.DELTA_GAP_FILL,
            DemandKind.DM_DELETION_RECONCILIATION,
            DemandKind.DELTA_ACCESS_PROBE,
        },
        TelegramRpcSource.ACTIVITY_HOT_SWEEP: {DemandKind.HOT_ACTIVITY_PAGE},
        TelegramRpcSource.FACT_HYDRATION_LIVE: {DemandKind.LIVE_HYDRATION_BATCH},
        TelegramRpcSource.FULL_SYNC: {DemandKind.FULL_SYNC_DM_ENROLLMENT, DemandKind.FULL_SYNC_PAGE},
        TelegramRpcSource.DIALOG_SYNC: {
            DemandKind.DIALOG_BOOTSTRAP,
            DemandKind.DIALOG_LIGHT_RECONCILIATION,
            DemandKind.FOLDER_PEER_METADATA,
        },
        TelegramRpcSource.ACTIVITY_ARCHIVE: {DemandKind.ARCHIVE_BACKFILL, DemandKind.ARCHIVE_INCREMENTAL},
        TelegramRpcSource.ACTIVITY_COLD_BACKFILL: {DemandKind.COLD_PEER_PAGE},
        TelegramRpcSource.CONVERSATION_CONTEXT: {DemandKind.CONVERSATION_CONTEXT_PAGE},
        TelegramRpcSource.FACT_HYDRATION_BACKFILL: {DemandKind.BACKFILL_HYDRATION_BATCH},
        TelegramRpcSource.FOLDER_RECONCILIATION: {DemandKind.FOLDER_SNAPSHOT},
        TelegramRpcSource.TOPIC_RECONCILIATION: {DemandKind.TOPIC_SNAPSHOT},
        TelegramRpcSource.MESSAGE_FACT_REFRESH: {DemandKind.MESSAGE_FACT_REFRESH},
        TelegramRpcSource.READ_RECEIPT_PROBE: {DemandKind.READ_RECEIPT_BATCH},
        TelegramRpcSource.SCHEDULED_MESSAGES: {
            DemandKind.SCHEDULED_REPAIR,
            DemandKind.SCHEDULED_DISCOVERY,
        },
        TelegramRpcSource.MESSAGE_MEDIA_ACQUISITION: {DemandKind.MESSAGE_MEDIA_ACQUISITION},
        TelegramRpcSource.DRAFT_SNAPSHOT: {DemandKind.DRAFT_SNAPSHOT},
        TelegramRpcSource.DRAFT_MUTATION: {DemandKind.DRAFT_MUTATION},
        TelegramRpcSource.SCHEDULED_MUTATION: {DemandKind.SCHEDULED_MUTATION},
        TelegramRpcSource.FOLDER_COMMAND: {DemandKind.FOLDER_COMMAND},
        TelegramRpcSource.NOTE_COMMAND: {DemandKind.NOTE_COMMAND},
        TelegramRpcSource.CONTACT_CATALOGUE: {DemandKind.CONTACT_CATALOGUE},
        TelegramRpcSource.CONTACT_COMMAND: {DemandKind.CONTACT_COMMAND},
        TelegramRpcSource.MAINTENANCE: {DemandKind.SELF_PROFILE_MAINTENANCE},
        TelegramRpcSource.LINKED_CHAT_REFRESH: {DemandKind.LINKED_CHAT_REFRESH},
    }
    actual_by_source = {
        source: {kind for kind, contract in TELEGRAM_DEMAND_CONTRACTS.items() if contract.source is source}
        for source in TelegramRpcSource
    }
    assert actual_by_source == expected_by_source


def test_linked_chat_refresh_has_its_own_bounded_durable_contract() -> None:
    consumer = TELEGRAM_RPC_CONSUMERS[TelegramRpcSource.LINKED_CHAT_REFRESH]
    contract = demand_contract(DemandKind.LINKED_CHAT_REFRESH)

    assert consumer.admission.service_class.value == "background"
    assert consumer.acquisition.domains == frozenset({TelegramFactDomain.DIALOGS})
    assert consumer.acquisition.role is AcquisitionRole.RECONCILIATION
    assert consumer.acquisition.trigger is AcquisitionTrigger.DURABLE_BACKLOG
    assert consumer.acquisition.fanout is FanoutScope.DIALOG
    assert consumer.demand.owner is DemandPolicyOwner.PRODUCER
    assert consumer.demand.bound is DemandBound.PRODUCER_BOUNDED
    assert consumer.acquisition.repairs == (TelegramRpcSource.REALTIME_EVENT,)
    assert contract.execution_mode is ExecutionMode.DURABLE
    assert contract.max_rpc_attempts_per_slice == 1


def test_telethon_reconnect_probe_is_a_truthful_protocol_consumer() -> None:
    consumer = TELEGRAM_RPC_CONSUMERS[TelegramRpcSource.TELETHON_RECONNECT_PROBE]
    assert consumer.admission.service_class is RpcServiceClass.LIVE_SYNC
    assert consumer.acquisition.domains == frozenset({TelegramFactDomain.ACCOUNT})
    assert consumer.acquisition.fanout is FanoutScope.ACCOUNT
    assert consumer.acquisition.trigger is AcquisitionTrigger.TELETHON_INTERNAL
    assert consumer.demand.owner is DemandPolicyOwner.TELETHON
    assert consumer.demand.bound is DemandBound.TELETHON
    assert demand_contract(DemandKind.TELETHON_RECONNECT_PROBE).execution_mode is ExecutionMode.PROTOCOL


def test_telethon_connection_bootstrap_is_a_truthful_protocol_consumer() -> None:
    consumer = TELEGRAM_RPC_CONSUMERS[TelegramRpcSource.TELETHON_CONNECTION_BOOTSTRAP]
    assert consumer.admission.service_class is RpcServiceClass.LIVE_SYNC
    assert consumer.acquisition.domains == frozenset({TelegramFactDomain.ACCOUNT})
    assert consumer.acquisition.fanout is FanoutScope.ACCOUNT
    assert consumer.acquisition.trigger is AcquisitionTrigger.CONNECTION_TRANSITION
    assert consumer.demand.owner is DemandPolicyOwner.TELETHON
    assert consumer.demand.bound is DemandBound.TELETHON
    assert demand_contract(DemandKind.TELETHON_CONNECTION_BOOTSTRAP).execution_mode is ExecutionMode.PROTOCOL


def test_scheduler_classification_is_derived_from_consumer_registry() -> None:
    assert set(RPC_SOURCE_SERVICE_CLASS) == set(TELEGRAM_RPC_CONSUMERS)
    assert {
        source: spec.admission.service_class for source, spec in TELEGRAM_RPC_CONSUMERS.items()
    } == RPC_SOURCE_SERVICE_CLASS


def test_startup_identity_contract_covers_both_possible_network_sends() -> None:
    contract = demand_contract(DemandKind.SELF_PROFILE_MAINTENANCE)

    assert contract.max_rpc_attempts_per_slice == 2


def test_consumer_registry_and_records_are_immutable() -> None:
    source = TelegramRpcSource.SCHEDULED_MESSAGES
    with pytest.raises(TypeError):
        TELEGRAM_RPC_CONSUMERS[source] = TELEGRAM_RPC_CONSUMERS[source]  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        TELEGRAM_RPC_CONSUMERS[source].label = "changed"  # type: ignore[misc]

    kind = DemandKind.SCHEDULED_REPAIR
    with pytest.raises(TypeError):
        TELEGRAM_DEMAND_CONTRACTS[kind] = TELEGRAM_DEMAND_CONTRACTS[kind]  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        TELEGRAM_DEMAND_CONTRACTS[kind].source_outstanding_limit = 99  # type: ignore[misc]


def test_demand_contract_modes_and_policy_are_internally_consistent() -> None:
    bounded_lifecycle = {
        DemandKind.TELETHON_CONNECTION_BOOTSTRAP: 16,
        DemandKind.OPERATOR_AUTH: 32,
        DemandKind.OPERATOR_LOGOUT: 1,
        DemandKind.DRAFT_MUTATION: 3,
        DemandKind.SCHEDULED_MUTATION: 1,
        DemandKind.FOLDER_COMMAND: 3,
        DemandKind.NOTE_COMMAND: 4,
        DemandKind.CONTACT_COMMAND: 3,
    }
    for contract in TELEGRAM_DEMAND_CONTRACTS.values():
        consumer = TELEGRAM_RPC_CONSUMERS[contract.source]
        assert contract.service_class is consumer.admission.service_class
        assert contract.admission_timeout_seconds > 0
        assert contract.source_outstanding_limit > 0
        if contract.execution_mode is ExecutionMode.DURABLE:
            assert contract.max_rpc_attempts_per_slice is not None
            assert contract.max_rpc_attempts_per_slice > 0
        else:
            assert contract.max_rpc_attempts_per_slice == bounded_lifecycle.get(contract.kind)
            assert contract.freshness_target is None

    assert demand_contract(DemandKind.SCHEDULED_REPAIR).freshness_target is None
    assert demand_contract(DemandKind.SCHEDULED_DISCOVERY).freshness_target is None
    assert demand_contract(DemandKind.ARCHIVE_INCREMENTAL).freshness_target == timedelta(hours=1)
    assert demand_freshness_seconds(DemandKind.ARCHIVE_INCREMENTAL) == 3_600
    assert demand_contract(DemandKind.FULL_SYNC_DM_ENROLLMENT).max_rpc_attempts_per_slice == 32
    assert demand_contract(DemandKind.HOT_ACTIVITY_PAGE).max_rpc_attempts_per_slice == 2
    assert demand_contract(DemandKind.COLD_PEER_PAGE).max_rpc_attempts_per_slice == 2
    assert demand_contract(DemandKind.FOLDER_SNAPSHOT).max_rpc_attempts_per_slice == 2
    assert demand_contract(DemandKind.LIVE_HYDRATION_BATCH).max_rpc_attempts_per_slice == 2
    assert demand_contract(DemandKind.BACKFILL_HYDRATION_BATCH).max_rpc_attempts_per_slice == 3
    assert demand_contract(DemandKind.TOPIC_SNAPSHOT).execution_mode is ExecutionMode.DURABLE
    assert demand_contract(DemandKind.TOPIC_SNAPSHOT).max_rpc_attempts_per_slice == 4
    assert demand_contract(DemandKind.RECONNECT_DIFFERENCE).execution_mode is ExecutionMode.INLINE


def test_draft_mutation_is_explicit_interactive_inline_and_bounded() -> None:
    consumer = telegram_rpc_consumer(TelegramRpcSource.DRAFT_MUTATION)
    contract = demand_contract(DemandKind.DRAFT_MUTATION)
    assert consumer.acquisition.role is AcquisitionRole.MUTATION
    assert consumer.acquisition.domains == frozenset({TelegramFactDomain.DRAFTS})
    assert consumer.acquisition.trigger is AcquisitionTrigger.REQUEST
    assert consumer.demand.owner is DemandPolicyOwner.CALLER
    assert contract.service_class is RpcServiceClass.INTERACTIVE
    assert contract.execution_mode is ExecutionMode.INLINE
    assert contract.max_rpc_attempts_per_slice == 3
    assert DemandKind.DRAFT_MUTATION not in DURABLE_DEMAND_ORDER


def test_scheduled_mutation_is_explicit_interactive_inline_and_single_send() -> None:
    consumer = telegram_rpc_consumer(TelegramRpcSource.SCHEDULED_MUTATION)
    contract = demand_contract(DemandKind.SCHEDULED_MUTATION)
    assert consumer.acquisition.role is AcquisitionRole.MUTATION
    assert consumer.acquisition.domains == frozenset({TelegramFactDomain.SCHEDULED_MESSAGES})
    assert consumer.acquisition.trigger is AcquisitionTrigger.REQUEST
    assert consumer.acquisition.fanout is FanoutScope.DIALOG
    assert consumer.demand.owner is DemandPolicyOwner.CALLER
    assert contract.service_class is RpcServiceClass.INTERACTIVE
    assert contract.execution_mode is ExecutionMode.INLINE
    assert contract.max_rpc_attempts_per_slice == 1
    assert DemandKind.SCHEDULED_MUTATION not in DURABLE_DEMAND_ORDER


def test_durable_demand_order_is_a_literal_complete_contract() -> None:
    assert DURABLE_DEMAND_ORDER == EXPECTED_DURABLE_DEMAND_ORDER
    assert len(DURABLE_DEMAND_ORDER) == 27
    assert {
        kind for kind, contract in TELEGRAM_DEMAND_CONTRACTS.items() if contract.execution_mode is ExecutionMode.DURABLE
    } == set(EXPECTED_DURABLE_DEMAND_ORDER)
    assert demand_contract(DemandKind.MESSAGE_MEDIA_ACQUISITION).service_class is RpcServiceClass.LIVE_SYNC
    assert demand_contract(DemandKind.MESSAGE_MEDIA_ACQUISITION).admission_timeout_seconds >= 60.0


def test_hydration_slice_bounds_cover_every_registered_handler_cost() -> None:
    max_handler_cost = max(
        MediaFactHydrationHandler.request_cost,
        TranscriptionHydrationHandler.request_cost,
    )
    assert max_handler_cost == 2
    live_bound = demand_contract(DemandKind.LIVE_HYDRATION_BATCH).max_rpc_attempts_per_slice
    backfill_bound = demand_contract(DemandKind.BACKFILL_HYDRATION_BATCH).max_rpc_attempts_per_slice
    assert live_bound is not None and live_bound >= max_handler_cost
    assert backfill_bound is not None and backfill_bound >= RichCompositionHydrationHandler.request_cost


def test_demand_registry_validation_rejects_missing_kind_and_contract_key_mismatch() -> None:
    missing = dict(TELEGRAM_DEMAND_CONTRACTS)
    missing.pop(DemandKind.SCHEDULED_REPAIR)
    with pytest.raises(RuntimeError, match="cover every demand kind"):
        validate_demand_contracts(MappingProxyType(missing))

    mismatched = dict(TELEGRAM_DEMAND_CONTRACTS)
    mismatched[DemandKind.SCHEDULED_REPAIR] = replace(
        mismatched[DemandKind.SCHEDULED_REPAIR], kind=DemandKind.SCHEDULED_DISCOVERY
    )
    with pytest.raises(RuntimeError, match="key does not match"):
        validate_demand_contracts(MappingProxyType(mismatched))

    durable_mode_drift = dict(TELEGRAM_DEMAND_CONTRACTS)
    durable_mode_drift[DemandKind.SCHEDULED_REPAIR] = replace(
        durable_mode_drift[DemandKind.SCHEDULED_REPAIR],
        execution_mode=ExecutionMode.INLINE,
        freshness_target=None,
        max_rpc_attempts_per_slice=None,
    )
    with pytest.raises(RuntimeError, match="explicit durable demand order"):
        validate_demand_contracts(MappingProxyType(durable_mode_drift))


def test_scheduled_consumer_declares_realtime_and_difference_overlap() -> None:
    acquisition = TELEGRAM_RPC_CONSUMERS[TelegramRpcSource.SCHEDULED_MESSAGES].acquisition
    assert acquisition.domains == frozenset({TelegramFactDomain.SCHEDULED_MESSAGES})
    assert acquisition.role is AcquisitionRole.RECONCILIATION
    assert acquisition.repairs == (
        TelegramRpcSource.REALTIME_EVENT,
        TelegramRpcSource.TELETHON_UPDATE_DIFFERENCE,
    )
    assert TELEGRAM_RPC_CONSUMERS[TelegramRpcSource.SCHEDULED_MESSAGES].demand.bound is DemandBound.PRODUCER_BOUNDED


def test_every_durable_producer_is_bounded_or_resumable() -> None:
    for kind in EXPECTED_DURABLE_DEMAND_ORDER:
        source = demand_contract(kind).source
        demand = TELEGRAM_RPC_CONSUMERS[source].demand
        assert demand.owner is DemandPolicyOwner.PRODUCER
        assert demand.bound in {DemandBound.PRODUCER_BOUNDED, DemandBound.PRODUCER_RESUMABLE}

    assert TELEGRAM_RPC_CONSUMERS[TelegramRpcSource.DIALOG_SYNC].demand.bound is DemandBound.PRODUCER_RESUMABLE


def test_lookup_rejects_non_enum_source() -> None:
    with pytest.raises(TypeError, match="source must be a TelegramRpcSource"):
        telegram_rpc_consumer("scheduled_messages")  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="kind must be a DemandKind"):
        demand_contract("scheduled_repair")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "method",
    [
        "telethon.tl.functions.messages.UpdateDialogFilterRequest:1ad4a04a",
        "telethon.tl.functions.contacts.UpdateContactNoteRequest:139f63fb",
    ],
)
def test_native_management_methods_are_mutations(method: str) -> None:
    assert rpc_effect(method) is RpcEffect.MUTATION


def test_app_config_has_only_read_effect() -> None:
    assert rpc_effect("telethon.tl.functions.help.GetAppConfigRequest:61e3f854") is RpcEffect.NONMUTATING_READ
