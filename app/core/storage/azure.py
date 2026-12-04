"""Async Azure Blob Storage adapter shared by the API and explicit seed commands."""

import asyncio
import logging
from hashlib import sha256
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlsplit

from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.storage.blob import ContentSettings
from azure.storage.blob.aio import BlobServiceClient, ContainerClient
from fastapi import Depends, HTTPException, Request

from app.core.config import Settings

# Azure's INFO HTTP policy logs URL queries even when logging_enable=False.
# Give both SDK logging policies a disabled, dedicated logger instead.
_http_logger = logging.getLogger("kinetix.storage.http")
_http_logger.disabled = True


class BlobStorage:
    def __init__(self, settings: Settings):
        connection_string = settings.azure_storage_connection_string
        if not connection_string:
            raise ValueError("Configure Azure storage before using blob operations")
        self.settings = settings
        try:
            self.client = BlobServiceClient.from_connection_string(
                connection_string.get_secret_value(),
                # Shared with pinned Azurite 3.37; newer SDK defaults can outpace the emulator.
                api_version="2026-06-06",
                retry_total=0,
                connection_timeout=settings.database_timeout_seconds,
                read_timeout=settings.azure_storage_timeout_seconds,
                logging_enable=False,
                logger=_http_logger,
            )
            endpoint = urlsplit(self.client.url)
        except ValueError, TypeError, KeyError:
            raise ValueError("AZURE_STORAGE_CONNECTION_STRING is invalid") from None
        if (
            endpoint.scheme not in ("http", "https")
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.password is not None
        ):
            raise ValueError("Azure storage requires an HTTP(S) blob endpoint without user info")
        if settings.app_env == "production" and endpoint.scheme != "https":
            raise ValueError("Production Azure storage requires an HTTPS blob endpoint")
        self.account_url = endpoint._replace(query="", fragment="").geturl().rstrip("/")
        self.container = self.client.get_container_client(settings.azure_storage_container)

    async def _private_container(self, name: str) -> ContainerClient:
        container = self.client.get_container_client(name)
        try:
            await container.create_container(public_access=None)
        except ResourceExistsError:
            pass
        properties = await container.get_container_properties()
        if properties.public_access:
            raise ValueError(f"Container {name} must be private")
        return container

    async def _upload_private_image(self, container_name: str, name: str, data: bytes) -> None:
        content_type = "image/webp" if name.lower().endswith(".webp") else "image/jpeg"
        async with asyncio.timeout(self.settings.azure_storage_timeout_seconds):
            container = await self._private_container(container_name)
            await container.upload_blob(
                name,
                data,
                overwrite=False,
                content_settings=ContentSettings(
                    content_type=content_type, cache_control="private, no-store"
                ),
            )

    async def _read_private(self, container_name: str, name: str) -> bytes:
        max_stored_bytes = max(5 * 1024 * 1024, self.settings.max_image_upload_bytes)
        async with asyncio.timeout(self.settings.azure_storage_timeout_seconds):
            container = await self._private_container(container_name)
            blob = container.get_blob_client(name)
            properties = await blob.get_blob_properties()
            if properties.size > max_stored_bytes:
                raise ValueError("Stored private image exceeds limit")
            download = await blob.download_blob()
            return await download.readall()

    async def _delete_private(self, container_name: str, name: str) -> None:
        async with asyncio.timeout(self.settings.azure_storage_timeout_seconds):
            container = self.client.get_container_client(container_name)
            try:
                await container.delete_blob(name)
            except ResourceNotFoundError:
                pass

    async def upload_profile_picture(self, name: str, data: bytes) -> None:
        await self._upload_private_image(self.settings.azure_storage_profile_container, name, data)

    async def read_profile_picture(self, name: str) -> bytes:
        return await self._read_private(self.settings.azure_storage_profile_container, name)

    async def delete_profile_picture(self, name: str) -> None:
        await self._delete_private(self.settings.azure_storage_profile_container, name)

    async def upload_post_media(self, name: str, data: bytes) -> None:
        await self._upload_private_image(self.settings.azure_storage_post_container, name, data)

    async def read_post_media(self, name: str) -> bytes:
        return await self._read_private(self.settings.azure_storage_post_container, name)

    async def delete_post_media(self, name: str) -> None:
        await self._delete_private(self.settings.azure_storage_post_container, name)

    def post_media_blob_url(self, name: str) -> str:
        """Private bucket location stored for reference; clients read through the API."""
        return (
            f"{self.account_url}/"
            f"{self.settings.azure_storage_post_container}/{quote(name, safe='/')}"
        )

    async def close(self) -> None:
        await self.client.close()

    async def check(self) -> None:
        # Check the configured account without requiring the seed container to exist yet.
        async with asyncio.timeout(self.settings.database_timeout_seconds):
            await self.client.get_account_information()

    async def ensure_container(self) -> None:
        async with asyncio.timeout(self.settings.azure_storage_timeout_seconds):
            public_access = "blob" if self.settings.azure_storage_local_public_read else None
            try:
                await self.container.create_container(public_access=public_access)
            except ResourceExistsError:
                properties = await self.container.get_container_properties()
                if public_access and properties.public_access != public_access:
                    raise ValueError(
                        "Existing container is private; configure local blob read access explicitly"
                    ) from None

    def media_url(self, name: str) -> str:
        assert self.settings.azure_storage_media_base_url is not None
        return (
            f"{self.settings.azure_storage_media_base_url.rstrip('/')}/"
            f"{self.settings.azure_storage_container}/{quote(name, safe='/')}"
        )

    async def upload(self, path: Path, name: str, digest: str, content_type: str) -> str:
        # Local disk reads and hashing must not block the event loop. Only one asset is
        # held in memory at a time; changed inputs invalidate the preflight manifest.
        def read() -> bytes:
            data = path.read_bytes()
            if sha256(data).hexdigest() != digest:
                raise ValueError("Asset changed after validation; rerun the seed command")
            return data

        data = await asyncio.to_thread(read)
        async with asyncio.timeout(self.settings.azure_storage_timeout_seconds):
            try:
                await self.container.upload_blob(
                    name,
                    data,
                    overwrite=False,
                    content_settings=ContentSettings(content_type=content_type),
                    metadata={"sha256": digest},
                )
            except ResourceExistsError:
                properties = await self.container.get_blob_client(name).get_blob_properties()
                matches_existing_blob = properties.size == len(data)
                digest_matches = properties.metadata.get("sha256") == digest
                type_matches = properties.content_settings.content_type == content_type
                matches_existing_blob = matches_existing_blob and digest_matches
                matches_existing_blob = matches_existing_blob and type_matches
                if not matches_existing_blob:
                    raise ValueError(
                        "Existing seed blob differs from its content identity"
                    ) from None
        return self.media_url(name)


def get_blob_storage(request: Request) -> BlobStorage:
    storage = request.app.state.blob_storage
    if storage is None:
        raise HTTPException(status_code=503, detail="Blob storage is not configured")
    return storage


AzureStorage = Annotated[BlobStorage, Depends(get_blob_storage)]
