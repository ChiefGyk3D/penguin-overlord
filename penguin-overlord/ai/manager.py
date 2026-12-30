# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""AIManager — the single entry point for every AI feature.

Routes each feature to its configured Ollama host/model, applies the
bounded queue and output guardrails, retries transient failures, and
optionally falls back to Gemini for features that allow it (moderation
never does).

Usage:
    manager = await get_ai_manager()
    text = await manager.generate('roasting', prompt, system_prompt=...)

Everything degrades to None: callers must treat None as "use the non-AI
path", so a dead Ollama box is invisible to Discord users.
"""

import asyncio
import logging
import time

from ai import config as ai_config
from ai.guardrails import Guardrails
from ai.keypool import KeyPool
from ai.providers import GeminiProvider, OllamaProvider
from ai.queue import BoundedRequestQueue
from utils import metrics

logger = logging.getLogger(__name__)


_INHERIT = object()   # "use the feature's own value" (None means "send nothing")

# Strict allowlist of non-member public-web extraction features permitted to
# call AIManager.generate_remote(). Moderation, member chat, and member-submitted
# events are never allowed here.
REMOTE_EXTRACT_FEATURES = frozenset({
    'remote_extract',
    'events_extract',
    'events_discovery',
    'events_verify',
})


class AIManager:
    def __init__(self, ai_settings=None, *, db=None, keypool: KeyPool = None):
        """*ai_settings* is a `utils.config.AiConfig`. The cogs pass
        `self.bot.config.ai`; None means a lenient read of the environment,
        for tests and tooling that have no Config."""
        self.ai_settings = ai_settings
        runtime = ai_config.get_runtime_config(ai_settings)
        self._runtime = runtime
        self._ollama_providers = {}  # host -> OllamaProvider
        self._keypool = keypool if keypool is not None else KeyPool.from_config(ai_settings, db=db)
        self._gemini = GeminiProvider(model=runtime.gemini_model, keypool=self._keypool)
        self._queue = BoundedRequestQueue(
            max_concurrent=runtime.max_concurrent,
            max_pending=runtime.max_pending,
            min_delay=runtime.min_delay,
        )
        self._guardrails = Guardrails()
        self._provider_lock = asyncio.Lock()

    def attach_database(self, db) -> None:
        """Attach the shared ModerationDatabase for keypool quota persistence."""
        self._keypool.attach_database(db)

    @property
    def keypool(self) -> KeyPool:
        return self._keypool

    # -- provider plumbing --------------------------------------------------

    async def _provider_for(self, host: str) -> OllamaProvider:
        async with self._provider_lock:
            provider = self._ollama_providers.get(host)
            if provider is None:
                provider = OllamaProvider(host, self._runtime.reconnect_interval)
                self._ollama_providers[host] = provider
            return provider

    @property
    def queue(self) -> BoundedRequestQueue:
        return self._queue

    @property
    def guardrails(self) -> Guardrails:
        return self._guardrails

    def status(self) -> dict:
        return {
            'enabled': ai_config.ai_enabled(self.ai_settings),
            'gemini_available': self._gemini.available,
            'gemini_pool_size': len(self._keypool),
            'queue_pending': self._queue.pending,
            'queue_rejected': self._queue.rejected_count,
            'ollama_hosts': {
                host: provider.connected
                for host, provider in self._ollama_providers.items()
            },
        }

    # -- generation ---------------------------------------------------------

    async def generate(self, feature: str, prompt: str, system_prompt: str = None,
                       temperature: float = None, max_tokens: int = None,
                       timeout: float = None, raw: bool = False,
                       model: str = None, host: str = None,
                       num_ctx=_INHERIT, keep_alive=_INHERIT):
        """Generate text for *feature*. Returns cleaned text or None.

        raw=True skips output cleanup/dedup (used by structured analyzers
        that parse the response themselves) — the deny-list still applies
        to anything a caller might post. model= overrides the feature's
        configured model for this one call (second-opinion passes); host=
        num_ctx= and keep_alive= do the same for the endpoint and Ollama
        options, so a second-stage model can run on a different Ollama
        instance than the feature's primary one. Passing None for num_ctx or
        keep_alive sends nothing (the server default); omitting them keeps
        the feature's value.
        """
        cfg = ai_config.get_feature_config(feature, self.ai_settings)
        if not cfg.enabled:
            return None
        if model:
            cfg.model = model
        if host:
            cfg.host = host
        if num_ctx is not _INHERIT:
            cfg.num_ctx = num_ctx
        if keep_alive is not _INHERIT:
            cfg.keep_alive = keep_alive

        temperature = cfg.temperature if temperature is None else temperature
        max_tokens = cfg.max_tokens if max_tokens is None else max_tokens
        timeout = cfg.timeout if timeout is None else timeout

        started = time.monotonic()
        rejected_before = self._queue.rejected_count
        result = await self._queue.submit(
            self._generate_with_fallback, cfg, prompt, system_prompt,
            temperature, max_tokens, timeout,
        )
        metrics.AI_LATENCY.labels(feature=feature).observe(time.monotonic() - started)
        if self._queue.rejected_count > rejected_before:
            metrics.AI_QUEUE_DROPPED.inc()
        if result is None:
            metrics.AI_REQUESTS.labels(feature=feature, outcome='unavailable').inc()
            return None

        if raw:
            metrics.AI_REQUESTS.labels(feature=feature, outcome='ok').inc()
            return result

        ok, cleaned, issues = self._guardrails.check_output(result)
        if not ok:
            logger.info(f"AI output rejected for {feature}: {issues}")
            metrics.AI_REQUESTS.labels(feature=feature, outcome='blocked').inc()
            return None
        metrics.AI_REQUESTS.labels(feature=feature, outcome='ok').inc()
        return cleaned

    async def generate_remote(
        self,
        prompt: str,
        system_prompt: str = None,
        *,
        model: str = None,
        temperature: float = 0.1,
        max_tokens: int = 1024,
        timeout: float = 30.0,
        feature: str = 'remote_extract',
    ):
        """Call the remote provider directly for scheduled public-web extraction.

        Strictly for public scraped content; fail-closed against any feature
        outside REMOTE_EXTRACT_FEATURES (moderation, member chat, and
        member-submitted events are never allowed). Returns raw extracted text
        or None when no usable key is available.
        """
        normalized_feature = feature.strip().lower() if isinstance(feature, str) else ''
        if normalized_feature in ai_config.LOCAL_ONLY_FEATURES:
            raise ValueError(
                f"Feature '{normalized_feature}' is local-only and cannot use generate_remote()"
            )
        if normalized_feature not in REMOTE_EXTRACT_FEATURES:
            raise ValueError(
                f"Feature '{normalized_feature}' is not permitted for generate_remote()"
            )
        if isinstance(prompt, str) and prompt.strip().lower() in ai_config.LOCAL_ONLY_FEATURES:
            raise ValueError(
                'Refusing generate_remote(): first positional argument looks like a '
                'local-only feature name rather than a public extraction prompt'
            )
        if not self._gemini.available:
            return None

        started = time.monotonic()
        result = await self._gemini.generate(
            model=model,
            prompt=prompt,
            system_prompt=system_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
        )
        metrics.AI_LATENCY.labels(feature=normalized_feature).observe(time.monotonic() - started)
        if result is None:
            metrics.AI_REQUESTS.labels(feature=normalized_feature, outcome='unavailable').inc()
            return None
        metrics.AI_REQUESTS.labels(feature=normalized_feature, outcome='ok').inc()
        return result

    async def _generate_with_fallback(self, cfg, prompt, system_prompt,
                                      temperature, max_tokens, timeout):
        provider = await self._provider_for(cfg.host)

        for attempt in range(self._runtime.max_retries + 1):
            result = await provider.generate(
                model=cfg.model, prompt=prompt, system_prompt=system_prompt,
                temperature=temperature, max_tokens=max_tokens, timeout=timeout,
                num_ctx=cfg.num_ctx, keep_alive=cfg.keep_alive,
            )
            if result:
                return result
            if not provider.connected:
                break  # host is down; retrying won't help within this call
            if attempt < self._runtime.max_retries:
                await asyncio.sleep(self._runtime.retry_delay_base * (attempt + 1))

        if cfg.gemini_fallback and self._gemini.available:
            logger.warning(
                f"Falling back to Gemini for feature '{cfg.feature}' "
                f"(Ollama at {cfg.host} unavailable) — content leaves the local network"
            )
            return await self._gemini.generate(
                prompt=prompt, system_prompt=system_prompt,
                temperature=temperature, max_tokens=max_tokens, timeout=timeout,
            )
        return None


_manager = None
_manager_lock = asyncio.Lock()


async def get_ai_manager(ai_settings=None, *, db=None) -> AIManager:
    """Process-wide AIManager singleton (lock-guarded).

    The first caller's *ai_settings* build it and every later caller shares
    it, which is what the bot wants: one queue and one connection pool for
    all features, configured from the one Config loaded at startup. When
    remote pool keys are configured and no explicit *db* was supplied, the
    shared ModerationDatabase is attached automatically so daily quota usage
    persists across restarts.
    """
    global _manager
    async with _manager_lock:
        if _manager is None:
            _manager = AIManager(ai_settings, db=db)
        elif db is not None:
            _manager.attach_database(db)
        if _manager.keypool.has_keys and not _manager.keypool.has_database:
            from utils.database import get_database
            _manager.attach_database(await get_database())
    return _manager


def reset_ai_manager():
    """Testing hook."""
    global _manager
    _manager = None
