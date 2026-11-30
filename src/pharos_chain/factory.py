from __future__ import annotations

import httpx

from pharos_common.settings import Settings

from .abi import load_abi
from .manifest import Manifest
from .reader import ChainReader
from .rpc import CircuitBreaker, RpcClient


def build_reader(settings: Settings, component: str, transport: httpx.AsyncBaseTransport | None = None) -> ChainReader:
    bundle = load_abi(settings.abi_path, settings.abi_sha256)
    manifest = Manifest(bundle)
    rate, concurrency = settings.rpc_share(component)
    rpc = RpcClient(
        settings.rpc_urls[0],
        rate_per_s=rate,
        max_concurrency=concurrency,
        timeout_s=settings.rpc_timeout_s,
        max_retries=settings.rpc_max_retries,
        breaker=CircuitBreaker(settings.breaker_failure_threshold, settings.breaker_reset_s),
        transport=transport,
    )
    return ChainReader(
        rpc,
        manifest,
        staking_proxy=settings.staking_proxy,
        multicall3=settings.multicall3,
        max_calls=settings.multicall_max_calls,
        lag=settings.confirmation_lag_blocks,
    )
