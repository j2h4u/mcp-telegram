"""Daemon-owned lifetime and identity for the profile service."""

import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import cast

from .auth_scope import TelegramAuthScope
from .daemon_entity_info import DaemonEntityInfoService, EntityInfoDeps, _EntityInfoClient
from .demand_wiring import DemandOfferSink
from .entity_profile.ports import (
    ChannelProfilePort,
    ChannelReferenceProvider,
    ChatAvatarHistoryPort,
    GroupProfilePort,
    ProfilePairObservationHook,
    UserAvatarHistoryPort,
    UserProfilePort,
)
from .entity_profile.refresh import RefreshLimits
from .folders.read_model import dialog_placement
from .sqlite_writer import SQLiteWriter


@dataclass
class ProfileIdentity:
    self_id: int | None = None
    self_profile: dict[str, object] | None = None
    auth_scope: TelegramAuthScope | None = None

    def verified_account(self) -> int | None:
        scope = self.auth_scope
        return scope.account_id if scope is not None and self.self_id == scope.account_id else None


class ProfileServiceOwner:
    def __init__(  # noqa: PLR0913, PLR0917
        self,
        conn: sqlite3.Connection,
        writer: SQLiteWriter,
        client: _EntityInfoClient,
        identity: ProfileIdentity,
        rid: Callable[[], str],
        get_peer_id: Callable[[object], int],
        detail_ttl_seconds: int,
        refresh_limits: RefreshLimits,
        enable_full_user_pair: bool,
        group_profile_port: GroupProfilePort,
        user_profile_port: UserProfilePort,
        channel_profile_port: ChannelProfilePort,
        user_avatar_history_port: UserAvatarHistoryPort,
        chat_avatar_history_port: ChatAvatarHistoryPort,
    ) -> None:
        self.identity = identity
        self._service: DaemonEntityInfoService | None = None
        self._sink: DemandOfferSink | None = None
        self._observer: ProfilePairObservationHook | None = None
        self._deps = EntityInfoDeps(
            conn=conn,
            writer=writer,
            client=client,
            dm_peer_ids=lambda: {
                row[0]
                for row in cast(
                    list[tuple[int]],
                    conn.execute(
                        "SELECT dialog_id FROM synced_dialogs WHERE dialog_id > 0 AND status != 'access_lost'"
                    ).fetchall(),
                )
            },
            self_id=None,
            self_profile=None,
            get_peer_id=get_peer_id,
            rid=rid,
            logger=logging.getLogger("mcp_telegram.daemon_api"),
            now_provider=time.time,
            detail_ttl_seconds=detail_ttl_seconds,
            group_profile_port=group_profile_port,
            user_profile_port=user_profile_port,
            channel_profile_port=channel_profile_port,
            channel_reference_provider=cast(ChannelReferenceProvider, channel_profile_port),
            user_avatar_history_port=user_avatar_history_port,
            chat_avatar_history_port=chat_avatar_history_port,
            get_dialog_placement=lambda entity_id: dialog_placement(
                conn, entity_id, account_id=identity.verified_account()
            ),
            refresh_limits=refresh_limits,
            enable_full_user_pair=enable_full_user_pair,
            full_user_auth_scope=lambda: identity.auth_scope,
        )

    def get(self) -> DaemonEntityInfoService:
        if self._service is None:
            self._service = DaemonEntityInfoService(
                replace(
                    self._deps,
                    self_id=self.identity.self_id,
                    self_profile=self.identity.self_profile,
                    profile_observer=self._observer,
                )
            )
            if self._sink is not None:
                self._service.bind_demand_sink(self._sink)
        return self._service

    def bind_demand_sink(self, sink: DemandOfferSink) -> None:
        self._sink = sink
        if self._service is not None:
            self._service.bind_demand_sink(sink)

    def bind_profile_observer(self, observer: ProfilePairObservationHook) -> None:
        self._observer = observer
        if self._service is not None:
            self._service.bind_profile_observer(observer)

    async def shutdown(self) -> None:
        if self._service is not None:
            await self._service.shutdown()
