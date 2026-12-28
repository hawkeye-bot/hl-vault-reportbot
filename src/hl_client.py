import time

from hyperliquid.info import Info
from hyperliquid.utils import constants

# The SDK's underlying `requests` session has no timeout by default, so a
# hung connection would block the whole event loop forever (this class's
# methods are synchronous calls made directly from async code, not offloaded
# to a thread). Bound every request instead.
REQUEST_TIMEOUT_SECONDS = 15


class HyperliquidClient:
    def __init__(self, vault_address: str, user_address: str):
        self.vault_address = vault_address
        self.user_address = user_address
        self.info = Info(constants.MAINNET_API_URL, skip_ws=True, timeout=REQUEST_TIMEOUT_SECONDS)
        self._spot_pair_names: dict[str, str] = {}

    def get_margin_summary(self) -> dict:
        state = self.info.user_state(self.vault_address)
        return state.get("marginSummary", {})

    def get_maintenance_margin(self) -> float:
        """The vault's cross maintenance margin requirement - the equity
        floor below which its positions get liquidated."""
        state = self.info.user_state(self.vault_address)
        return float(state.get("crossMaintenanceMarginUsed", 0) or 0)

    def get_open_positions(self) -> list[dict]:
        state = self.info.user_state(self.vault_address)
        return state.get("assetPositions", [])

    def get_fills_since(self, start_time_ms: int) -> list[dict]:
        return self.info.user_fills_by_time(self.vault_address, start_time_ms)

    def get_user_fills_since(self, start_time_ms: int) -> list[dict]:
        """Fills for USER_ADDRESS directly (this depositor's own account -
        spot trades, HYPE DCA, etc.) rather than the vault it follows. Spot
        fills' "coin" is the pair's internal name (e.g. "@107" for
        HYPE/USDC, see get_spot_pair_name), not the token's own symbol.
        """
        return self.info.user_fills_by_time(self.user_address, start_time_ms)

    def get_open_orders(self) -> list[dict]:
        return self.info.open_orders(self.vault_address)

    def get_user_margin_summary(self) -> dict:
        """Margin summary for USER_ADDRESS's own perp account (direct
        trading on this account, not through the vault) - "accountValue"
        here is this account's own perp equity, unrelated to the vault's
        pooled capital `get_margin_summary` reports."""
        state = self.info.user_state(self.user_address)
        return state.get("marginSummary", {})

    def get_user_maintenance_margin(self) -> float:
        """`get_maintenance_margin`'s counterpart for USER_ADDRESS's own
        perp positions."""
        state = self.info.user_state(self.user_address)
        return float(state.get("crossMaintenanceMarginUsed", 0) or 0)

    def get_user_account_equity(self) -> float | None:
        """USER_ADDRESS's real equity backing its own perp trading: spot
        USDC `total`.

        This account is in Hyperliquid's "unified account" mode, where a
        single USDC balance collateralizes both spot and every cross perp
        position, and Hyperliquid's own docs say the per-dex perp state
        (`user_state`'s `marginSummary.accountValue`) is "not meaningful"
        there - it only reflects the slice currently held for perp margin
        (it tracks spot USDC's `hold`), so using it as the denominator
        inflated every Perps %-figure several times over. `total` already
        includes the open perp positions' unrealized PnL (undocumented, but
        measured: it moves one-for-one with it), so nothing is added.
        """
        return self.get_user_usdc_balance()

    def get_user_cash_balance(self) -> float | None:
        """USER_ADDRESS's USDC without open perp positions' unrealized PnL:
        what's left if that PnL is ignored, so it only changes when money is
        realized or moved."""
        usdc = self.get_user_usdc_balance()
        if usdc is None:
            return None
        return usdc - sum(
            float(ap.get("position", {}).get("unrealizedPnl", 0) or 0)
            for ap in self.get_user_open_positions()
        )

    def get_user_usdc_balance(self) -> float | None:
        """USER_ADDRESS's spot USDC `total`, which includes open perp
        positions' unrealized PnL (None if it holds no USDC entry)."""
        usdc = next(
            (b for b in self.get_spot_balances() if b.get("coin") == "USDC"), None
        )
        return float(usdc.get("total", 0) or 0) if usdc is not None else None

    def get_user_open_positions(self) -> list[dict]:
        """Open perp positions on USER_ADDRESS's own account directly, as
        opposed to `get_open_positions`, which is the vault's."""
        state = self.info.user_state(self.user_address)
        return state.get("assetPositions", [])

    def get_user_open_orders(self) -> list[dict]:
        """Resting orders on USER_ADDRESS's own account directly, as
        opposed to `get_open_orders`, which is the vault's. Like
        `get_user_fills_since`, this can include spot orders alongside
        perp ones with no explicit asset-class field - callers should
        filter to `get_perp_coin_names()` the same way fills are filtered.
        """
        return self.info.open_orders(self.user_address)

    def get_perp_coin_names(self) -> set[str]:
        """Every coin traded on the perp market. `user_fills_by_time` for
        USER_ADDRESS returns both perp and spot fills with no explicit
        asset-class field - this is how a perp fill is told apart from a
        spot one (whose "coin" is an internal spot pair name instead, e.g.
        "@107"), since this set only ever contains perp coin names.
        """
        return {a["name"] for a in self.info.meta()["universe"]}

    def get_perp_price_refs(self) -> dict[str, tuple[int, float]]:
        """Per perp coin: (szDecimals, a reference price - mid, else mark).
        Together they fix the coin's price tick on Hyperliquid (see
        state_tracker.price_decimals), so displayed prices can use the
        exchange's own precision. One `metaAndAssetCtxs` call covers every
        coin; its universe and ctxs lists are index-aligned.
        """
        meta, ctxs = self.info.meta_and_asset_ctxs()
        refs = {}
        for asset, ctx in zip(meta["universe"], ctxs):
            ref = ctx.get("midPx") or ctx.get("markPx")
            if ref:
                refs[asset["name"]] = (int(asset["szDecimals"]), float(ref))
        return refs

    def get_candles(self, coin: str, interval: str, lookback_ms: int) -> list[dict]:
        end = int(time.time() * 1000)
        return self.info.candles_snapshot(coin, interval, end - lookback_ms, end)

    def get_candles_since(self, coin: str, start_time_ms: int) -> list[dict]:
        """Candles from `start_time_ms` until now, at the finest interval
        that fits Hyperliquid's 5000-candle limit."""
        end = int(time.time() * 1000)
        minutes = (end - start_time_ms) / 60_000
        interval = "1m" if minutes < 4900 else "5m"
        return self.info.candles_snapshot(coin, interval, start_time_ms, end)

    def get_portfolio(self) -> list:
        """Account-wide (spot + perp + vault) value/PnL/volume history per
        period (day/week/month/allTime, plus perp-only variants) - the same
        data behind Hyperliquid's own Portfolio page. Scoped to user_address,
        not the vault - this is this depositor's whole account, not just
        their stake in the one vault the rest of this bot watches.
        """
        return self.info.portfolio(self.user_address)

    def get_staking_summary(self) -> dict:
        """This user's HYPE staking summary: delegated, undelegated, and
        pending-withdrawal amounts."""
        return self.info.user_staking_summary(self.user_address)

    def get_mid_prices(self) -> dict[str, str]:
        """Mid price per coin (e.g. "HYPE"), market-wide - not scoped to
        the vault or this user."""
        return self.info.all_mids()

    def get_spot_balances(self) -> list[dict]:
        """This user's spot wallet balances (token, total, hold, entryNtl)."""
        return self.info.spot_user_state(self.user_address).get("balances", [])

    def _token_names_and_prices(self) -> tuple[dict[int, str], dict[str, float]]:
        """Token index -> name, and token name -> USD mid price (from each
        token's USDC-quoted spot pair - all_mids doesn't cover spot tokens
        directly, only perps and the raw "@<index>" pair names). Tokens
        with no direct USDC pair are omitted from the price dict. Shared by
        get_spot_prices and get_earn_value, which both need to resolve raw
        token indices to something valuable.
        """
        meta, ctxs = self.info.spot_meta_and_asset_ctxs()
        # Token list position doesn't always match its declared "index"
        # (it's sparse - e.g. 485 tokens but indices up to 858), so this
        # must be looked up by index, not by position.
        token_name_by_index = {t["index"]: t["name"] for t in meta["tokens"]}
        ctx_by_pair_name = {c["coin"]: c for c in ctxs}
        prices = {"USDC": 1.0}
        for pair in meta["universe"]:
            base_idx, quote_idx = pair["tokens"]
            if quote_idx != 0:  # only USDC-quoted pairs give a direct USD price
                continue
            mid_px = ctx_by_pair_name.get(pair["name"], {}).get("midPx")
            token_name = token_name_by_index.get(base_idx)
            if mid_px is None or token_name is None:
                continue
            prices[token_name] = float(mid_px)
        return token_name_by_index, prices

    def get_spot_prices(self) -> dict[str, float]:
        """USD mid price per spot token name (e.g. "UBTC")."""
        _, prices = self._token_names_and_prices()
        return prices

    def get_spot_pair_name(self, token_name: str) -> str | None:
        """The internal pair name (e.g. "@107") for `token_name`'s
        USDC-quoted spot market - candleSnapshot and similar endpoints need
        this, not the token's own symbol, and it's often a raw "@<index>"
        rather than something human-readable. Returns None if the token has
        no USDC-quoted spot market. Cached, since a pair's name doesn't change.
        """
        if token_name in self._spot_pair_names:
            return self._spot_pair_names[token_name]
        name = self._find_spot_pair_name(token_name)
        if name:
            self._spot_pair_names[token_name] = name
        return name

    def _find_spot_pair_name(self, token_name: str) -> str | None:
        meta, _ = self.info.spot_meta_and_asset_ctxs()
        token_idx = next(
            (t["index"] for t in meta["tokens"] if t["name"] == token_name), None
        )
        if token_idx is None:
            return None
        for pair in meta["universe"]:
            base_idx, quote_idx = pair["tokens"]
            if base_idx == token_idx and quote_idx == 0:
                return pair["name"]
        return None

    def get_earn_value(self) -> float:
        """Net USD value of this user's Hyperliquid lending ("Earn")
        positions - total supplied minus borrowed, across every token,
        valued at each token's current price. Not wrapped by the SDK, so
        this goes straight to the "borrowLendUserState" info type.
        """
        state = self.info.post(
            "/info", {"type": "borrowLendUserState", "user": self.user_address}
        )
        token_name_by_index, prices = self._token_names_and_prices()
        total = 0.0
        for idx, entry in state.get("tokenToState", []):
            price = prices.get(token_name_by_index.get(idx))
            if price is None:
                continue
            supply_value = float((entry.get("supply") or {}).get("value", 0) or 0)
            borrow_value = float((entry.get("borrow") or {}).get("value", 0) or 0)
            total += (supply_value - borrow_value) * price
        return total

    def get_vault_details(self) -> dict:
        """Vault details plus this user's follower state (equity, all-time PnL, etc.)."""
        try:
            return self.info.post(
                "/info",
                {
                    "type": "vaultDetails",
                    "vaultAddress": self.vault_address,
                    "user": self.user_address,
                },
            )
        except Exception:
            return {}

    def get_user_fills_paginated(self, start_time_ms: int) -> list[dict]:
        """All of USER_ADDRESS's fills since `start_time_ms`, oldest first.
        `user_fills_by_time` returns at most 2000 per call, so this pages
        forward from the last fill's time until a short page comes back."""
        fills: list[dict] = []
        seen: set = set()
        start = start_time_ms
        while True:
            page = self.info.user_fills_by_time(self.user_address, start)
            new = [f for f in page if f.get("tid") not in seen]
            for f in new:
                seen.add(f.get("tid"))
            fills.extend(new)
            if len(page) < 2000 or not new:
                break
            start = max(f["time"] for f in page)
        return sorted(fills, key=lambda f: f["time"])

    def get_user_ledger_since(self, start_time_ms: int) -> list[dict]:
        """USER_ADDRESS's non-funding ledger updates (deposits, withdrawals,
        vault deposits/withdrawals, transfers, lending, staking moves) since
        `start_time_ms`, oldest first, paged the same way as fills."""
        updates: list[dict] = []
        seen: set = set()
        start = start_time_ms
        while True:
            page = self.info.user_non_funding_ledger_updates(self.user_address, start)
            new = [u for u in page if (u.get("hash"), u.get("time"), str(u.get("delta"))) not in seen]
            for u in new:
                seen.add((u.get("hash"), u.get("time"), str(u.get("delta"))))
            updates.extend(new)
            if len(page) < 2000 or not new:
                break
            start = max(u["time"] for u in page)
        return sorted(updates, key=lambda u: u["time"])

    def get_user_funding_since(self, start_time_ms: int) -> list[dict]:
        """USER_ADDRESS's funding payments since `start_time_ms`, oldest first
        (`delta.usdc` positive = received), paged forward like fills since
        each call returns a limited number of entries."""
        entries: list[dict] = []
        seen: set = set()
        start = start_time_ms
        while True:
            page = self.info.user_funding_history(self.user_address, start)
            new = [e for e in page if (e["time"], e["delta"].get("coin")) not in seen]
            for e in new:
                seen.add((e["time"], e["delta"].get("coin")))
            entries.extend(new)
            if len(page) < 500 or not new:
                break
            start = max(e["time"] for e in page)
        return sorted(entries, key=lambda e: e["time"])
