import asyncio
import errno
import logging
import re
import socket
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter
from typing import Self
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr, TypeAdapter

from dropgrid.integrations.vk.client import VKClient, parse_response
from dropgrid.integrations.vk.errors import (
    VKError,
    VKInputError,
    VKProtocolError,
    VKTransportError,
    VKUploadResponseError,
    VKUploadTransportError,
    api_error,
)
from dropgrid.integrations.vk.models import (
    SavedPhoto,
    VKAttachment,
    WallUploadResult,
    WallUploadServer,
)

logger = logging.getLogger(__name__)


@contextmanager
def upload_stage(stage: str) -> Iterator[dict[str, int | None]]:
    """Fixed diagnostics only: never includes payload, exception message or capability URL."""
    started = perf_counter()
    metadata: dict[str, int | None] = {"http_status": None}
    failure: BaseException | None = None
    try:
        yield metadata
    except BaseException as error:
        failure = error
        raise
    finally:
        logger.info(
            "vk_photo_stage stage=%s success=%s http_status=%s "
            "transport_class=%s vk_code=%s duration_ms=%d error_class=%s response_kind=%s",
            stage,
            failure is None,
            metadata["http_status"],
            failure.exception_type
            if isinstance(failure, VKUploadTransportError)
            else "VKTransportError"
            if isinstance(failure, VKTransportError)
            else None,
            failure.code if isinstance(failure, VKError) else None,
            int((perf_counter() - started) * 1000),
            "VKProtocolError"
            if isinstance(failure, VKProtocolError)
            else "VKError"
            if isinstance(failure, VKError)
            else "interrupted"
            if failure is not None
            else None,
            failure.response_kind if isinstance(failure, VKUploadResponseError) else None,
        )


_UPLOAD_SUFFIXES = ("vk.com", "vk.ru", "vkuserphoto.ru", "userapi.com", "vk-cdn.net")


def upload_transport_error(error: httpx.HTTPError, url: str) -> VKUploadTransportError:
    categories = (
        (httpx.ConnectTimeout, "connect_timeout"),
        (httpx.ReadTimeout, "read_timeout"),
        (httpx.WriteTimeout, "write_timeout"),
        (httpx.PoolTimeout, "pool_timeout"),
        (httpx.ConnectError, "connect_error"),
        (httpx.ReadError, "read_error"),
        (httpx.WriteError, "write_error"),
        (httpx.RemoteProtocolError, "protocol_error"),
        (httpx.LocalProtocolError, "protocol_error"),
    )
    category, exception_type = "other_http_error", "HTTPError"
    for kind, value in categories:
        if isinstance(error, kind):
            category, exception_type = value, kind.__name__
            break
    # Inspect exception types/errno only; upstream messages can contain capability URLs.
    cause_category = "unavailable"
    cause: BaseException | None = error
    for _ in range(10):
        if cause is None:
            break
        if isinstance(cause, socket.gaierror):
            cause_category = "dns"
            break
        if isinstance(cause, ssl.SSLCertVerificationError):
            cause_category = "tls_certificate"
            break
        if isinstance(cause, ssl.SSLError) and not isinstance(
            cause, (ssl.SSLWantReadError, ssl.SSLWantWriteError)
        ):
            cause_category = "tls"
            break
        if isinstance(cause, OSError) and cause.errno in {errno.ENETUNREACH, errno.EHOSTUNREACH}:
            cause_category = "network_unreachable"
            break
        if isinstance(cause, OSError) and cause.errno == errno.ECONNREFUSED:
            cause_category = "connection_refused"
            break
        cause = cause.__cause__ or cause.__context__
    host = urlsplit(url).hostname or ""
    safe_host = host if re.fullmatch(r"[a-z0-9.-]{1,253}", host) else "unavailable"
    return VKUploadTransportError(category, exception_type, safe_host, cause_category)


def validate_upload_url(value: str) -> str:
    valid = False
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        valid = (
            parsed.scheme == "https"
            and not parsed.username
            and not parsed.password
            and parsed.port in {None, 443}
            and not parsed.fragment
            and any(host == suffix or host.endswith("." + suffix) for suffix in _UPLOAD_SUFFIXES)
        )
    except ValueError:
        pass
    if not valid:
        raise VKProtocolError("photo.upload", "Untrusted VK upload server URL")
    return value


def load_image(image: bytes | Path, mime_type: str | None, max_bytes: int) -> tuple[bytes, str]:
    data: bytes
    error: VKInputError | None = None
    if isinstance(image, Path):
        if mime_type is None:
            mime_type = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}.get(
                image.suffix.lower()
            )
        try:
            with image.open("rb") as file:
                data = file.read(max_bytes + 1)
        except OSError:
            error = VKInputError("photo.upload", "Cannot read local image")
            data = b""
    else:
        data = image
    if error is not None:
        raise error
    if not data or len(data) > max_bytes:
        raise VKInputError("photo.upload", "Image is empty or exceeds configured size limit")
    detected = (
        "image/png"
        if data.startswith(b"\x89PNG\r\n\x1a\n")
        else "image/jpeg"
        if data.startswith(b"\xff\xd8\xff")
        else None
    )
    if detected is None or mime_type not in {None, detected}:
        raise VKInputError(
            "photo.upload", "Only matching JPEG/PNG image signatures and MIME are accepted"
        )
    return data, detected


class WallPhotoUploader:
    """Isolated upload session: no API token, cookies or auth sent to upload servers."""

    def __init__(
        self,
        client: VKClient,
        *,
        upload_http: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if upload_http is not None and transport is not None:
            raise ValueError("Provide upload client or transport, not both")
        self.client = client
        self._owns_http = upload_http is None
        self.upload_timeout = httpx.Timeout(
            client.settings.vk_timeout_seconds, read=client.settings.vk_upload_timeout_seconds
        )
        self.http = (
            upload_http
            if upload_http is not None
            else httpx.AsyncClient(
                transport=transport,
                timeout=self.upload_timeout,
                follow_redirects=False,
                trust_env=False,
            )
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        if self._owns_http:
            await self.http.aclose()

    async def upload(
        self,
        image: bytes | Path,
        *,
        community_id: int,
        account_id: UUID,
        access_token: str | SecretStr,
        mime_type: str | None = None,
    ) -> VKAttachment:
        self.client.require_write("photo.upload")
        if type(community_id) is not int or not 0 < community_id <= 2**63 - 1:
            raise VKInputError("photo.upload", "Expected a positive community ID")
        if self.http.params or self.http.auth is not None or "authorization" in self.http.headers:
            raise VKInputError(
                "photo.upload", "Upload client must not define authorization or query parameters"
            )
        data, mime = await asyncio.to_thread(
            load_image, image, mime_type, self.client.settings.vk_max_photo_bytes
        )
        with upload_stage("get_upload_server") as server_metadata:
            response = await self.client.call(
                "photos.getWallUploadServer",
                access_token=access_token,
                account_id=account_id,
                params={"group_id": community_id},
            )
            server_metadata["http_status"] = 200
            server = parse_response(
                TypeAdapter(WallUploadServer), response["response"], "photos.getWallUploadServer"
            )
            url = validate_upload_url(server.upload_url)
        await self.client.limiter.acquire(account_id)
        with upload_stage("multipart") as stage_metadata:
            failure: VKTransportError | None = None
            uploaded: object = None
            invalid_json = False
            try:
                result = await self.http.post(
                    url,
                    files={
                        "photo": ("upload.png" if mime == "image/png" else "upload.jpg", data, mime)
                    },
                    timeout=self.upload_timeout,
                    follow_redirects=False,
                )
            except httpx.HTTPError as error:
                failure = upload_transport_error(error, url)
            else:
                stage_metadata["http_status"] = result.status_code
                if result.status_code != 200:
                    failure = VKTransportError("photo.upload", "Photo upload HTTP request rejected")
                else:
                    try:
                        uploaded = result.json()
                    except ValueError:
                        invalid_json = True
            if failure is not None:
                raise failure
            if invalid_json:
                raise VKUploadResponseError("invalid_json")
            if isinstance(uploaded, dict):
                declared_error = uploaded.get("error")
                declared_code = (
                    declared_error.get("error_code")
                    if isinstance(declared_error, dict)
                    else uploaded.get("error_code")
                )
                if type(declared_code) is int and 0 < declared_code < 1_000_000:
                    raise api_error("photo.upload", declared_code)
            upload = None
            try:
                upload = parse_response(TypeAdapter(WallUploadResult), uploaded, "photo.upload")
            except VKProtocolError:
                pass
            if upload is None:
                raise VKUploadResponseError("invalid_fields")
            if re.fullmatch(r"\[\s*\]|null", upload.photo.strip()):
                raise VKUploadResponseError("empty_photo")
        with upload_stage("save_wall_photo") as saved_metadata:
            saved = await self.client.call(
                "photos.saveWallPhoto",
                access_token=access_token,
                account_id=account_id,
                params={
                    "group_id": community_id,
                    "server": upload.server,
                    "photo": upload.photo,
                    "hash": upload.hash,
                },
            )
            saved_metadata["http_status"] = 200
            photos = parse_response(
                TypeAdapter(list[SavedPhoto]), saved["response"], "photos.saveWallPhoto"
            )
            if len(photos) != 1:
                raise VKProtocolError("photos.saveWallPhoto", "Expected exactly one saved photo")
            return photos[0].attachment()
