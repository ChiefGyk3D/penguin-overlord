# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""LLM providers.

OllamaProvider is fully async (ollama.AsyncClient) -- no blocking connect
or generate calls ever touch the event loop, and every network operation
carries a timeout. GeminiProvider uses direct aiohttp REST transport with
KeyPool rotation and header-based auth (x-goog-api-key), used only for
features that explicitly allow remote calls (never moderation or member events).
"""

import asyncio
import json
import logging
import re
import time

import aiohttp

from ai.keypool import KeyPool
from utils.http import client_session

logger = logging.getLogger(__name__)

try:
    import ollama
    OLLAMA_AVAILABLE = True
except ImportError:
    OLLAMA_AVAILABLE = False

# Direct aiohttp transport requires no optional third-party SDK.
GEMINI_AVAILABLE = True

DEFAULT_GEMINI_BASE_URL = 'https://generativelanguage.googleapis.com/v1beta'
MAX_GEMINI_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_GEMINI_ERROR_BYTES = 8 * 1024
_READ_CHUNK_BYTES = 65536
_MODEL_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_AUTH_ERROR_STATUSES = frozenset({'UNAUTHENTICATED', 'PERMISSION_DENIED'})
_AUTH_ERROR_REASONS = frozenset({
    'API_KEY_INVALID',
    'API_KEY_EXPIRED',
    'API_KEY_NOT_FOUND',
    'API_KEY_SERVICE_BLOCKED',
    'API_KEY_HTTP_REFERRER_BLOCKED',
    'API_KEY_ANDROID_APP_BLOCKED',
    'API_KEY_IOS_APP_BLOCKED',
    'API_KEY_IP_ADDRESS_BLOCKED',
})


class OllamaProvider:
    """One async Ollama client per host, with rate-limited reconnects."""

    CONNECT_TIMEOUT = 5.0

    def __init__(self, host: str, reconnect_interval: float = 60.0):
        self.host = host
        self.reconnect_interval = reconnect_interval
        self.connected = False
        self._client = None
        self._last_connect_attempt = 0.0
        self._connect_lock = asyncio.Lock()

    @property
    def available(self) -> bool:
        return OLLAMA_AVAILABLE

    async def ensure_connected(self) -> bool:
        """Verify the host is reachable, at most once per reconnect_interval.

        Fully async with a hard timeout — the old implementation ran a
        synchronous, timeout-less client.list() on the event loop and froze
        the whole bot when the host blackholed packets.
        """
        if not OLLAMA_AVAILABLE:
            return False
        if self.connected:
            return True

        async with self._connect_lock:
            if self.connected:
                return True
            now = time.monotonic()
            if now - self._last_connect_attempt < self.reconnect_interval:
                return False
            self._last_connect_attempt = now

            try:
                self._client = ollama.AsyncClient(host=self.host)
                await asyncio.wait_for(self._client.list(), timeout=self.CONNECT_TIMEOUT)
                self.connected = True
                logger.info(f"✓ Ollama connected: {self.host}")
                return True
            except Exception as e:
                logger.warning(f"Ollama unreachable at {self.host}: {type(e).__name__}")
                self.connected = False
                return False

    async def generate(self, model: str, prompt: str, system_prompt: str = None,
                       temperature: float = 0.7, max_tokens: int = 256,
                       timeout: float = 30.0, num_ctx: int = None,
                       keep_alive: str = None):
        """Generate a completion. Returns the text or None.

        num_ctx / keep_alive are sent only when set. A num_ctx that differs
        from the one a model was loaded with makes Ollama reload it, so each
        endpoint should be pinned to one value per model.
        """
        if not await self.ensure_connected():
            return None

        messages = []
        if system_prompt:
            messages.append({'role': 'system', 'content': system_prompt})
        messages.append({'role': 'user', 'content': prompt})

        options = {
            'temperature': temperature,
            'num_predict': max_tokens,
        }
        extra = {}
        if num_ctx:
            options['num_ctx'] = num_ctx
        if keep_alive is not None:
            # Ollama takes a duration string ("30m") or a number of seconds
            # (-1 = never unload); a bare integer in config is the latter.
            text = str(keep_alive).strip()
            extra['keep_alive'] = int(text) if re.fullmatch(r'-?\d+', text) else text

        try:
            response = await asyncio.wait_for(
                self._client.chat(
                    model=model,
                    messages=messages,
                    # Thinking models (gemma4, qwen3, ...) otherwise burn the
                    # whole num_predict budget on reasoning and return empty
                    # content. Every feature here wants a direct answer;
                    # non-thinking models ignore the flag (verified on
                    # Ollama 0.33). The thinking-field fallback below stays
                    # for servers that don't honor it.
                    think=False,
                    options=options,
                    **extra,
                ),
                timeout=timeout,
            )
            message = response.get('message', {}) if isinstance(response, dict) else response.message
            content = message.get('content') if isinstance(message, dict) else message.content
            # Qwen3-style thinking models can put text in a separate field
            if not content:
                thinking = message.get('thinking') if isinstance(message, dict) else getattr(message, 'thinking', None)
                content = thinking or ''
            return content.strip() or None
        except asyncio.TimeoutError:
            logger.warning(f"Ollama generate timed out after {timeout}s ({self.host}, {model})")
            return None
        except Exception as e:
            logger.error(f"Ollama generate failed ({self.host}, {model}): {type(e).__name__}: {e}")
            # Connection-level failures trigger a reconnect on the next call
            self.connected = False
            return None


def _sanitize_gemini_model(model: str) -> str:
    """Validate model name so it cannot inject path segments or query params."""
    if not isinstance(model, str):
        raise ValueError(f'Invalid Gemini model name: {model!r}')
    text = model.strip()
    if text.startswith('models/'):
        text = text[len('models/'):]
    if not text or '..' in text or not _MODEL_NAME_RE.fullmatch(text):
        raise ValueError(f'Invalid Gemini model name: {model!r}')
    return text


async def _read_bytes_bounded(resp, max_bytes: int) -> bytes | None:
    """Read streamed response bytes until EOF or cap; None when over cap."""
    content = getattr(resp, 'content', None)
    if content is not None and hasattr(content, 'read'):
        buf = bytearray()
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = await content.read(min(_READ_CHUNK_BYTES, remaining))
            if not chunk:
                break
            buf.extend(chunk)
            remaining -= len(chunk)
        if len(buf) > max_bytes:
            return None
        return bytes(buf)
    return None


async def _read_json_bounded(resp, max_bytes: int = MAX_GEMINI_RESPONSE_BYTES):
    """Read and decode a JSON response with a strict byte cap."""
    content = getattr(resp, 'content', None)
    if content is not None and hasattr(content, 'read'):
        raw = await _read_bytes_bounded(resp, max_bytes)
        if raw is None:
            logger.warning('Remote API response exceeded %d bytes; dropping', max_bytes)
            return None
        return json.loads(raw.decode('utf-8'))
    return await resp.json()


def _is_http_400_auth_error(error_data) -> bool:
    """Return True when an HTTP 400 JSON payload reports a key/auth failure."""
    if not isinstance(error_data, dict):
        return False
    err = error_data.get('error')
    if not isinstance(err, dict):
        return False
    status = str(err.get('status') or '').upper()
    if status in _AUTH_ERROR_STATUSES:
        return True
    details = err.get('details')
    if isinstance(details, list):
        for detail in details:
            if not isinstance(detail, dict):
                continue
            reason = str(detail.get('reason') or '').upper()
            if reason in _AUTH_ERROR_REASONS or reason.startswith('API_KEY_'):
                return True
    message = str(err.get('message') or '').lower()
    return 'api key' in message


def _extract_gemini_text(data) -> str | None:
    """Extract concatenated text parts from a generateContent JSON payload."""
    if not isinstance(data, dict):
        return None
    candidates = data.get('candidates')
    if not isinstance(candidates, list) or not candidates:
        return None
    first = candidates[0]
    if not isinstance(first, dict):
        return None
    content = first.get('content')
    if not isinstance(content, dict):
        return None
    parts = content.get('parts')
    if not isinstance(parts, list):
        return None

    visible: list[str] = []
    fallback: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        text = part.get('text')
        if not isinstance(text, str) or not text:
            continue
        if part.get('thought'):
            fallback.append(text)
        else:
            visible.append(text)
    combined = ''.join(visible or fallback).strip()
    return combined or None


class GeminiProvider:
    """Direct aiohttp REST transport for Gemini generateContent with KeyPool."""

    def __init__(
        self,
        api_key: str = None,
        model: str = 'gemini-2.0-flash',
        *,
        keypool: KeyPool = None,
        session_factory=None,
        base_url: str = DEFAULT_GEMINI_BASE_URL,
    ):
        self.model = model
        self._base_url = base_url.rstrip('/')
        self._session_factory = session_factory or client_session
        if keypool is not None:
            self._keypool = keypool
        elif api_key:
            self._keypool = KeyPool([api_key])
        else:
            self._keypool = KeyPool([])

    @property
    def available(self) -> bool:
        return self._keypool.has_keys

    @property
    def keypool(self) -> KeyPool:
        return self._keypool

    async def generate(
        self,
        model: str = None,
        prompt: str = '',
        system_prompt: str = None,
        temperature: float = 0.7,
        max_tokens: int = 256,
        timeout: float = 30.0,
    ):
        if not self.available:
            return None

        try:
            safe_model = _sanitize_gemini_model(model or self.model)
        except ValueError as e:
            logger.error('%s', e)
            return None

        url = f'{self._base_url}/models/{safe_model}:generateContent'
        payload: dict = {
            'contents': [
                {
                    'role': 'user',
                    'parts': [{'text': prompt}],
                },
            ],
            'generationConfig': {
                'temperature': temperature,
                'maxOutputTokens': max_tokens,
            },
        }
        if system_prompt:
            payload['systemInstruction'] = {
                'parts': [{'text': system_prompt}],
            }

        max_attempts = len(self._keypool)
        tried: set[str] = set()
        deadline = time.monotonic() + max(0.0, float(timeout))

        for _ in range(max_attempts):
            remaining_timeout = deadline - time.monotonic()
            if remaining_timeout <= 0:
                logger.warning(
                    'Remote API generate exceeded overall timeout of %.1fs across key rotation',
                    timeout,
                )
                return None

            try:
                lease = await self._keypool.acquire(
                    exclude=tried,
                    timeout=remaining_timeout,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    'Remote API generate timed out waiting for pool lock/DB (%.1fs)',
                    timeout,
                )
                return None
            if lease is None:
                logger.warning('Remote API pool has no usable keys remaining')
                return None
            tried.add(lease.key_id)

            remaining_timeout = deadline - time.monotonic()
            if remaining_timeout <= 0:
                await self._keypool.release(lease)
                logger.warning(
                    'Remote API generate exceeded overall timeout of %.1fs before send',
                    timeout,
                )
                return None

            client_timeout = aiohttp.ClientTimeout(total=remaining_timeout)
            headers = {
                'x-goog-api-key': lease.reveal(),
                'Content-Type': 'application/json',
                'Accept': 'application/json',
            }

            async def _attempt_request(req_timeout=client_timeout, req_headers=headers):
                async with self._session_factory(timeout=req_timeout) as session:
                    async with session.post(
                        url,
                        json=payload,
                        headers=req_headers,
                        allow_redirects=False,
                    ) as resp:
                        status = resp.status
                        retry_after = resp.headers.get('Retry-After') if resp.headers else None
                        if status == 200:
                            data = await _read_json_bounded(resp)
                            return status, retry_after, data
                        if status == 400:
                            try:
                                err_data = await _read_json_bounded(
                                    resp, max_bytes=MAX_GEMINI_ERROR_BYTES
                                )
                            except (ValueError, UnicodeDecodeError):
                                err_data = None
                            return status, retry_after, err_data
                        return status, retry_after, None

            try:
                status, retry_after, data = await asyncio.wait_for(
                    _attempt_request(),
                    timeout=remaining_timeout,
                )
            except (ValueError, UnicodeDecodeError):
                await self._keypool.record_transient_error(lease.key_id, lease=lease)
                logger.warning(
                    'Remote response returned invalid JSON (key_id=%s)',
                    lease.key_id,
                )
                return None
            except asyncio.TimeoutError:
                await self._keypool.record_transient_error(lease.key_id, lease=lease)
                logger.warning(
                    'Remote API generate timed out after %.1fs (key_id=%s)',
                    timeout,
                    lease.key_id,
                )
                return None
            except (aiohttp.ClientError, OSError) as e:
                await self._keypool.record_transient_error(lease.key_id, lease=lease)
                logger.warning(
                    'Remote API network error (%s, key_id=%s)',
                    type(e).__name__,
                    lease.key_id,
                )
                return None
            except Exception as e:
                await self._keypool.record_transient_error(lease.key_id, lease=lease)
                logger.error(
                    'Remote API generate failed (%s, key_id=%s)',
                    type(e).__name__,
                    lease.key_id,
                )
                return None

            if status == 200:
                if data is None:
                    await self._keypool.record_transient_error(lease.key_id, lease=lease)
                    return None
                await self._keypool.record_success(lease.key_id, lease=lease)
                return _extract_gemini_text(data)

            if status == 429:
                await self._keypool.record_rate_limit(
                    lease.key_id,
                    retry_after=retry_after,
                    lease=lease,
                )
                continue

            if status in (401, 403) or (status == 400 and _is_http_400_auth_error(data)):
                await self._keypool.record_auth_error(lease.key_id, lease=lease)
                continue

            await self._keypool.record_transient_error(lease.key_id, lease=lease)
            logger.warning(
                'Remote API request failed with HTTP %d (key_id=%s)',
                status,
                lease.key_id,
            )
            return None

        return None
