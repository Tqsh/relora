from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from relora.app import create_app
from relora.config import Settings
from relora.telegram import (
    DeleteCallback,
    GatewayStatus,
    MessageCallback,
    TelegramDialog,
    TelegramMessage,
    TelegramPage,
    TelegramPeerInfo,
)


class FakeTelegramGateway:
    def __init__(self, *, page_size: int | None = None) -> None:
        self.authorized = True
        self.page_size = page_size
        self.on_message: MessageCallback | None = None
        self.on_delete: DeleteCallback | None = None
        self.hydrate_calls: list[dict[str, Any]] = []
        self.search_calls: list[dict[str, Any]] = []
        self.peer_info_calls: list[int] = []
        self.catch_up_calls = 0
        self.contacts_calls = 0
        self.read_ack_calls = 0
        now = datetime.now(timezone.utc)
        self.dialogs = [
            TelegramDialog(
                peer_id=100,
                kind="private",
                title="Alice",
                pinned=True,
                last_message_at=now,
                top_message_id=12,
            ),
            TelegramDialog(
                peer_id=-200,
                kind="channel",
                title="Updates",
                pinned=True,
                last_message_at=now,
                top_message_id=12,
            ),
        ]
        self.messages: dict[int, list[TelegramMessage]] = {
            100: [
                TelegramMessage(
                    peer_id=100,
                    message_id=index,
                    sender_id=1,
                    sender_name="Alice",
                    text=f"project alpha update {index}",
                    sent_at=now - timedelta(minutes=12 - index),
                    outgoing=index == 12,
                )
                for index in range(1, 13)
            ],
            -200: [
                TelegramMessage(
                    peer_id=-200,
                    message_id=index,
                    sender_id=2,
                    sender_name="Team",
                    text=f"发布 通知 {index}",
                    sent_at=now - timedelta(minutes=12 - index),
                )
                for index in range(1, 13)
            ],
        }

    async def start(self, on_message=None, on_delete=None) -> None:  # type: ignore[no-untyped-def]
        self.on_message, self.on_delete = on_message, on_delete

    async def stop(self) -> None:
        return None

    async def status(self) -> GatewayStatus:
        return GatewayStatus(True, True, self.authorized, user_id=42, username="tester")

    async def send_code(self, phone: str) -> GatewayStatus:
        self.authorized = False
        return await self.status()

    async def verify_code(self, code: str) -> GatewayStatus:
        self.authorized = True
        return await self.status()

    async def verify_password(self, password: str) -> GatewayStatus:
        self.authorized = True
        return await self.status()

    async def log_out(self) -> None:
        self.authorized = False

    async def catch_up(self) -> None:
        self.catch_up_calls += 1

    async def list_dialogs(self, limit: int = 100) -> list[TelegramDialog]:
        return self.dialogs[:limit]

    async def list_contacts(self) -> list[dict[str, Any]]:
        self.contacts_calls += 1
        return []

    async def get_peer_info(self, peer_id: int) -> TelegramPeerInfo:
        self.peer_info_calls.append(peer_id)
        dialog = next((item for item in self.dialogs if item.peer_id == peer_id), None)
        if dialog is None:
            raise LookupError("dialog not found")
        return TelegramPeerInfo(
            peer_id=peer_id,
            kind=dialog.kind,
            title=dialog.title,
            username=dialog.username,
            about=("Release announcements" if peer_id == -200 else "Direct conversation"),
            participants_count=120 if peer_id == -200 else None,
            created_at=datetime.now(timezone.utc) - timedelta(days=365),
            broadcast=peer_id == -200,
            verified=peer_id == -200,
            bot=dialog.bot,
            linked_peer_id=100 if peer_id == -200 else None,
            linked_title="Alice" if peer_id == -200 else None,
        )

    async def hydrate(
        self,
        peer_id: int,
        *,
        limit: int = 50,
        before_message_id: int | None = None,
        around_message_id: int | None = None,
    ) -> TelegramPage:
        self.hydrate_calls.append(
            {
                "peer_id": peer_id,
                "limit": limit,
                "before_message_id": before_message_id,
                "around_message_id": around_message_id,
            }
        )
        all_items = sorted(self.messages.get(peer_id, []), key=lambda item: item.message_id, reverse=True)
        if around_message_id is not None:
            all_items = [
                item for item in all_items if abs(item.message_id - around_message_id) <= limit // 2
            ]
        elif before_message_id is not None:
            all_items = [item for item in all_items if item.message_id < before_message_id]
        actual_limit = min(limit, self.page_size or limit)
        items = all_items[:actual_limit]
        has_more = len(all_items) > actual_limit
        return TelegramPage(
            messages=items,
            has_more=has_more,
            reaches_latest=before_message_id is None and around_message_id is None,
            reaches_oldest=not has_more,
            next_cursor=min((item.message_id for item in items), default=None),
        )

    async def remote_search(
        self,
        query: str,
        *,
        peer_id: int | None = None,
        limit: int = 200,
        start: datetime | None = None,
        end: datetime | None = None,
        sender_id: int | None = None,
        attachment_type: str | None = None,
    ) -> list[TelegramMessage]:
        self.search_calls.append(
            {
                "query": query,
                "peer_id": peer_id,
                "limit": limit,
                "start": start,
                "end": end,
                "sender_id": sender_id,
                "attachment_type": attachment_type,
            }
        )
        chats = [peer_id] if peer_id is not None else list(self.messages)
        found = [
            item
            for chat in chats
            for item in self.messages.get(chat, [])
            if query.casefold() in (item.text or "").casefold()
            and (start is None or item.sent_at >= start)
            and (end is None or item.sent_at <= end)
            and (sender_id is None or item.sender_id == sender_id)
        ]
        if attachment_type == "image":
            found = [item for item in found if item.media_kind in {"photo", "image", "sticker"}]
        elif attachment_type == "file":
            found = [
                item for item in found
                if item.media_kind and item.media_kind not in {"photo", "image", "sticker"}
            ]
        elif attachment_type == "link":
            found = [item for item in found if "http://" in (item.text or "") or "https://" in (item.text or "")]
        return found[:limit]

    async def download_attachment(self, peer_id: int, message_id: int, destination: Path) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(f"attachment:{peer_id}:{message_id}".encode())
        return destination

    async def emit(self, message: TelegramMessage, source: str = "live_update") -> None:
        assert self.on_message
        await self.on_message(message, source)


@pytest.fixture
def gateway() -> FakeTelegramGateway:
    return FakeTelegramGateway()


@pytest.fixture
async def app(tmp_path: Path, gateway: FakeTelegramGateway):
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'relora.db').as_posix()}",
        data_dir=tmp_path,
        max_scan_messages=5,
        llm_batch_messages=2,
    )
    application = create_app(settings, gateway=gateway)
    async with LifespanManager(application):
        yield application


@pytest.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testclient"
    ) as client:
        yield client


@pytest.fixture
async def authed_client(client: AsyncClient) -> tuple[AsyncClient, str]:
    setup = await client.post("/api/v1/setup/admin", json={"password": "correct horse battery"})
    assert setup.status_code == 201, setup.text
    csrf = setup.json()["csrf_token"]
    client.headers["X-CSRF-Token"] = csrf
    return client, csrf
