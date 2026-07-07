"""Top-level load-test orchestrator.

Responsibilities:
  * load wallets, proxies and the router ABI,
  * verify connectivity and the explicitly configured chain id,
  * assemble one independent virtual user per wallet (RPC + proxy assigned
    round-robin), each with its own nonce manager (wallets are deduplicated at
    load, so exactly one user drives each address), sharing the metrics
    collector and stop signal,
  * ramp users up, run until a stop condition, then drain and report.
"""

from __future__ import annotations

import asyncio
import json
import signal
from pathlib import Path
from typing import Any, Optional

from web3 import AsyncWeb3, Web3

from .config import Config
from .dex_client import AsyncDexRouterClient
from .gas import FeeBudget, GasOracle
from .logging_setup import get_logger
from .metrics import MetricsCollector, Report
from .models import Proxy, UserRuntime, Wallet
from .nonce import NonceManager, make_pending_fetcher
from .pending_state import PendingStateError, PendingTxStore
from .proxies import ProxyPool, load_proxies
from .rpc import disconnect_web3, make_async_web3, redact_url, verify_connection
from .user_simulator import SwapBudget, VirtualUser
from .wallets import load_wallets

log = get_logger("orchestrator")


class LoadTestOrchestrator:
    def __init__(self, cfg: Config, *, install_signal_handlers: bool = True) -> None:
        self._cfg = cfg
        self._metrics = MetricsCollector()
        self._stop = asyncio.Event()
        self._clients: list[AsyncDexRouterClient] = []
        self._web3s: list[AsyncWeb3[Any]] = []
        self._control_w3: Optional[AsyncWeb3[Any]] = None
        self._pending_store = PendingTxStore(cfg.files.pending_state_path)
        self._fee_budget = FeeBudget(Web3.to_wei(cfg.gas.max_run_fee_native, "ether"))
        limit = cfg.load.max_total_swaps
        self._budget: Optional[SwapBudget] = SwapBudget(limit) if limit > 0 else None
        # The top-level CLI wants SIGINT/SIGTERM to drain the run; a host process
        # that already manages signals (e.g. the Telegram bot's aiogram polling
        # loop) must opt out, or add_signal_handler would clobber the host's
        # handlers for the life of the process.
        self._install_signals = install_signal_handlers
        self._running = False
        self._user_count = 0

    # ---- entry point --------------------------------------------------------

    async def run(self) -> Report:
        cfg = self._cfg
        wallets = load_wallets(cfg.files.wallets_path)
        proxies = load_proxies(cfg.files.proxies_path)
        router_abi = _load_abi(cfg.files.abi_path)
        # Initialize the durable journal before any Web3 connection or nonce
        # allocation. A corrupt/unwritable store must fail the run closed.
        await self._pending_store.initialize()
        self._pending_store.acquire_run_lease()
        try:
            await self._validate_pending_scope(wallets)
            self._running = True
            await self._verify_endpoints()
            users = await self._build_users(wallets, proxies, router_abi)
            self._user_count = len(users)
            if self._install_signals:
                self._install_signal_handlers()
            return await self._drive(users)
        finally:
            self._running = False
            try:
                await self._shutdown()
            finally:
                self._pending_store.release_run_lease()

    # ---- live introspection (read-only; used by the monitoring bot) ---------

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def metrics(self) -> MetricsCollector:
        return self._metrics

    def request_stop(self) -> None:
        """Signal a graceful stop: users finish their current round trip and exit."""
        if not self._stop.is_set():
            self._stop.set()

    def live_status(self) -> dict[str, Any]:
        """A cheap snapshot of the in-flight run for status reporting."""
        r = self._metrics.snapshot()
        return {
            "running": self._running,
            "users": self._user_count,
            "elapsed_s": r.elapsed_s,
            "attempts": r.attempts,
            "confirmed": r.confirmed,
            "reverted": r.reverted,
            "submit_failed": r.submit_failed,
            "confirm_tps": r.confirm_tps,
        }

    # ---- setup --------------------------------------------------------------

    async def _validate_pending_scope(self, wallets: list[Wallet]) -> None:
        """Fail closed if the journal contains work this run cannot reconcile."""
        active_count = min(self._cfg.load.concurrent_users, len(wallets))
        active_addresses = {wallet.address.lower() for wallet in wallets[:active_count]}
        entries = await self._pending_store.list_all()
        foreign = [
            entry
            for entry in entries
            if entry.chain_id != self._cfg.network.chain_id
            or entry.address.lower() not in active_addresses
        ]
        if not foreign:
            return
        sample = foreign[0]
        raise PendingStateError(
            "pending journal contains a transaction outside the active run scope; "
            "restore the matching chain/wallet configuration and reconcile it first: "
            f"chain={sample.chain_id} address={sample.address} nonce={sample.nonce} "
            f"hash={sample.tx_hash}"
        )

    async def _verify_endpoints(self) -> None:
        """Check every endpoint and require the explicitly configured chain id."""
        cfg = self._cfg
        for url in dict.fromkeys(cfg.network.rpc_urls):  # de-dup, keep order
            w3 = await make_async_web3(
                url,
                timeout_s=cfg.network.request_timeout_s,
                poa=cfg.network.poa,
            )
            try:
                chain_id = await verify_connection(w3, cfg.network.chain_id)
                log.info("verified endpoint %s (chain_id=%d)", redact_url(url), chain_id)
            finally:
                await disconnect_web3(w3)

    async def _build_users(
        self,
        wallets: list[Wallet],
        proxies: list[Proxy],
        router_abi: list[dict[str, Any]],
    ) -> list[VirtualUser]:
        cfg = self._cfg

        n_users = min(cfg.load.concurrent_users, len(wallets))
        if n_users < cfg.load.concurrent_users:
            log.warning("capping users to %d (wallet count)", n_users)
        if n_users == 0:
            raise RuntimeError("no users to run (no wallets?)")

        # Resolve wrapped-native once so per-user clients can verify the same value.
        wrapped_native = cfg.dex.wrapped_native_address
        if not wrapped_native:
            self._control_w3 = await make_async_web3(
                cfg.network.rpc_urls[0],
                timeout_s=cfg.network.request_timeout_s,
                poa=cfg.network.poa,
            )
            wrapped_native = await self._resolve_wrapped_native(router_abi)

        pool = ProxyPool(proxies)
        rpc_urls = cfg.network.rpc_urls

        users: list[VirtualUser] = []
        wallet_locks: dict[str, asyncio.Lock] = {}
        # One fee oracle per distinct endpoint: users on the same URL share its
        # TTL cache (polling through the first user's connection) instead of
        # multiplying the background fee-poll traffic by the user count.
        gas_oracles: dict[str, GasOracle] = {}
        pending_checks: list[tuple[AsyncWeb3[Any], AsyncDexRouterClient, Wallet]] = []
        for i in range(n_users):
            wallet = wallets[i % len(wallets)]
            rpc_url = rpc_urls[i % len(rpc_urls)]
            proxy = pool.next()

            w3 = await make_async_web3(
                rpc_url,
                proxy=proxy,
                timeout_s=cfg.network.request_timeout_s,
                poa=cfg.network.poa,
            )
            self._web3s.append(w3)
            # Submit and reconcile a wallet through the same RPC backend. A
            # separate control endpoint can have a stale pending-mempool view.
            nonce_manager = NonceManager(make_pending_fetcher(w3))

            client = AsyncDexRouterClient(
                w3,
                router_address=cfg.dex.router_address,
                router_abi=router_abi,
                chain_id=cfg.network.chain_id,
                stablecoin_address=cfg.dex.stablecoin_address,
                cfg=cfg.dex,
                gas_cfg=cfg.gas,
                wrapped_native_address=wrapped_native,
                estimate_gas=cfg.gas.estimate_gas,
                dry_run=cfg.safety.dry_run,
                receipt_poll_latency_s=cfg.load.receipt_poll_latency_s,
                pending_store=self._pending_store,
                fee_budget=self._fee_budget,
            )
            self._clients.append(client)
            pending_checks.append((w3, client, wallet))

            runtime = UserRuntime(
                wallet=wallet,
                rpc_url=rpc_url,
                proxy=proxy,
                seed=cfg.behavior.base_seed + i,
            )
            users.append(
                VirtualUser(
                    runtime,
                    client=client,
                    gas_oracle=gas_oracles.setdefault(rpc_url, GasOracle(w3, cfg.gas)),
                    nonce_manager=nonce_manager,
                    metrics=self._metrics,
                    behavior=cfg.behavior,
                    load=cfg.load,
                    gas_limit=cfg.gas.gas_limit,
                    stop_event=self._stop,
                    swap_budget=self._budget,
                    wallet_lock=wallet_locks.setdefault(wallet.address, asyncio.Lock()),
                    gas_fee_ceiling_wei=int(cfg.gas.max_fee_ceiling_gwei * 1e9),
                    dry_run=cfg.safety.dry_run,
                )
            )

        # Chain-id + contract validation for every per-user connection, run
        # concurrently instead of one round-trip sequence per user. Let every
        # check finish before propagating a failure so _shutdown never closes
        # sessions under still-running validations.
        results = await asyncio.gather(
            *(
                self._verify_initialize_and_reconcile(w3, client, wallet)
                for w3, client, wallet in pending_checks
            ),
            return_exceptions=True,
        )
        for outcome in results:
            if isinstance(outcome, BaseException):
                raise outcome

        log.info(
            "assembled %d user(s) across %d endpoint(s) and %d prox(ies)%s",
            len(users),
            len(dict.fromkeys(rpc_urls)),
            len(pool),
            " [DRY-RUN]" if cfg.safety.dry_run else "",
        )
        return users

    async def _verify_initialize_and_reconcile(
        self,
        w3: AsyncWeb3[Any],
        client: AsyncDexRouterClient,
        wallet: Wallet,
    ) -> None:
        # A per-user connection may traverse a proxy, so the chain-id invariant
        # must be checked on it too, not only on the direct connections probed
        # by _verify_endpoints.
        await verify_connection(w3, self._cfg.network.chain_id)
        await client.initialize()
        await client.reconcile_pending(
            wallet.address,
            receipt_timeout_s=2.0 * self._cfg.load.receipt_timeout_s,
        )

    async def _resolve_wrapped_native(self, router_abi: list[dict[str, Any]]) -> str:
        if self._control_w3 is None:
            raise RuntimeError("control RPC client is not initialized")
        probe = AsyncDexRouterClient(
            self._control_w3,
            router_address=self._cfg.dex.router_address,
            router_abi=router_abi,
            chain_id=self._cfg.network.chain_id,
            stablecoin_address=self._cfg.dex.stablecoin_address,
            cfg=self._cfg.dex,
            gas_cfg=self._cfg.gas,
            estimate_gas=self._cfg.gas.estimate_gas,
        )
        await probe.initialize()
        return probe.path[0]

    # ---- run loop -----------------------------------------------------------

    async def _drive(self, users: list[VirtualUser]) -> Report:
        cfg = self._cfg
        self._metrics.start()
        log.info(
            "starting load test: duration=%ss max_swaps=%s ramp_up=%ss",
            cfg.load.duration_s or "-",
            cfg.load.max_total_swaps or "-",
            cfg.load.ramp_up_s,
        )

        start_delays = _linear_start_delays(len(users), cfg.load.ramp_up_s)
        user_tasks = [
            asyncio.create_task(u.run(start_delay_s=delay), name=f"user-{i}")
            for i, (u, delay) in enumerate(zip(users, start_delays))
        ]

        def stop_on_user_failure(task: asyncio.Task[Any]) -> None:
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                log.error("virtual user %s failed critically: %s", task.get_name(), exc)
                self._stop.set()

        for task in user_tasks:
            task.add_done_callback(stop_on_user_failure)

        progress_task = asyncio.create_task(self._progress_loop(), name="progress")
        deadline_task: Optional[asyncio.Task[Any]] = None
        if cfg.load.duration_s > 0:
            deadline_task = asyncio.create_task(
                self._deadline(cfg.load.duration_s), name="deadline"
            )

        results: list[object] = []
        try:
            # return_exceptions keeps every user task alive long enough to execute
            # its final recovery. The done callback stops peers immediately after
            # the first critical failure, but RPC sessions remain open until all
            # finally blocks have drained.
            results = await asyncio.gather(*user_tasks, return_exceptions=True)
        finally:
            self._stop.set()
            progress_task.cancel()
            if deadline_task is not None:
                deadline_task.cancel()
            await asyncio.gather(progress_task, return_exceptions=True)
            if deadline_task is not None:
                await asyncio.gather(deadline_task, return_exceptions=True)
            self._metrics.stop()

        failures = [result for result in results if isinstance(result, Exception)]
        if failures:
            raise ExceptionGroup("one or more virtual users failed critically", failures)

        report = self._metrics.snapshot()
        log.info("%s", self._metrics.format_report())
        return report

    async def _deadline(self, seconds: float) -> None:
        try:
            await asyncio.sleep(seconds)
            log.info("duration limit reached (%ss); signalling stop", seconds)
            self._stop.set()
        except asyncio.CancelledError:
            pass

    async def _progress_loop(self) -> None:
        interval = self._cfg.logging.progress_interval_s
        if interval <= 0:
            return
        try:
            while not self._stop.is_set():
                await asyncio.sleep(interval)
                log.info("%s", self._metrics.format_progress())
        except asyncio.CancelledError:
            pass

    # ---- lifecycle ----------------------------------------------------------

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._on_signal, sig)
            except (NotImplementedError, RuntimeError):  # e.g. Windows
                log.debug("signal handler for %s not installed", sig)

    def _on_signal(self, sig: int) -> None:
        if not self._stop.is_set():
            log.warning("received signal %s; draining and stopping...", sig)
            self._stop.set()

    async def _shutdown(self) -> None:
        for w3 in self._web3s:
            await disconnect_web3(w3)
        if self._control_w3 is not None:
            await disconnect_web3(self._control_w3)


# ----------------------------------------------------------------------------- helpers


def _linear_start_delays(user_count: int, ramp_up_s: float) -> list[float]:
    """Evenly spread user starts over the configured ramp-up window.

    The first user starts immediately. The final user starts at ``ramp_up_s``.
    A zero ramp-up starts everyone at once, which keeps short tests honest.
    """
    if user_count <= 0:
        return []
    if user_count == 1 or ramp_up_s <= 0:
        return [0.0 for _ in range(user_count)]
    step = ramp_up_s / float(user_count - 1)
    return [step * i for i in range(user_count)]


def _load_abi(path: str) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"router ABI not found: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "abi" in data:  # Hardhat/Foundry artifact
        data = data["abi"]
    if not isinstance(data, list):
        raise ValueError(f"ABI in {p} must be a JSON array")
    function_names = {
        item.get("name")
        for item in data
        if isinstance(item, dict) and item.get("type") == "function"
    }
    required = {
        "WETH",
        "factory",
        "getAmountsOut",
        "swapExactETHForTokens",
        "swapExactETHForTokensSupportingFeeOnTransferTokens",
        "swapExactTokensForETH",
        "swapExactTokensForETHSupportingFeeOnTransferTokens",
        "approve",
        "allowance",
        "balanceOf",
    }
    missing = sorted(required - function_names)
    if missing:
        raise ValueError(f"ABI in {p} is missing functions: {', '.join(missing)}")
    return data


__all__ = ["LoadTestOrchestrator"]
