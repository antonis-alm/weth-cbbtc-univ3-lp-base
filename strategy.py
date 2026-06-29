import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from almanak.framework.data import DataSourceUnavailable, ILCalculator, InvalidPriceError
from almanak.framework.intents import Intent
from almanak.framework.market import MarketSnapshot, MarketSnapshotError
from almanak.framework.strategies import IntentStrategy, almanak_strategy
from almanak.framework.teardown import (
    PositionInfo,
    PositionType,
    TeardownMode,
    TeardownPositionSummary,
)

logger = logging.getLogger(__name__)


@almanak_strategy(
    name="weth_cbbtc_univ3_lp",
    description="WETH/CBBTC Uniswap V3 LP on Base with range and risk exits",
    version="1.0.0",
    author="Almanak",
    tags=["lp", "uniswap_v3", "base", "weth", "cbbtc"],
    supported_chains=["base"],
    supported_protocols=["uniswap_v3"],
    intent_types=["LP_OPEN", "LP_CLOSE", "SWAP", "HOLD"],
    default_chain="base",
    quote_asset="USD",
)
class WethCbbtcUniv3LpStrategy(IntentStrategy):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        def cfg(key: str, default: Any) -> Any:
            if isinstance(self.config, dict):
                return self.config.get(key, default)
            return getattr(self.config, key, default)

        self.config_chain = str(cfg("chain", "base"))
        self.protocol = str(cfg("protocol", "uniswap_v3"))
        self.pool = str(cfg("pool", "WETH/CBBTC/500"))
        self.base_token = str(cfg("base_token_symbol", "WETH"))
        self.quote_token = str(cfg("quote_token_symbol", "CBBTC"))

        self.range_width_pct = Decimal(str(cfg("range_width_pct", "0.10")))
        self.target_portfolio_pct = Decimal(str(cfg("target_portfolio_pct", "0.02")))
        self.max_position_usd = Decimal(str(cfg("max_position_usd", "10000")))
        self.min_position_usd = Decimal(str(cfg("min_position_usd", "100")))
        self.max_exposure_pct = Decimal(str(cfg("max_exposure_pct", "0.04")))
        self.max_slippage_bps = Decimal(str(cfg("max_slippage_bps", "50")))

        self.stop_loss_pct = Decimal(str(cfg("stop_loss_pct", "-0.15")))
        self.il_stop_loss_pct = Decimal(str(cfg("il_stop_loss_pct", "-15")))
        raw_take_profit = cfg("take_profit_pcts", ["0.2", "0.5"])
        if isinstance(raw_take_profit, str):
            take_profit_values = [v.strip() for v in raw_take_profit.split(",") if v.strip()]
        else:
            take_profit_values = list(raw_take_profit)
        self.take_profit_pcts = tuple(sorted(Decimal(str(v)) for v in take_profit_values))
        self.time_horizon_hours = Decimal(str(cfg("time_horizon_hours", "168")))

        self.rebalance_tolerance_pct = Decimal(str(cfg("rebalance_tolerance_pct", "0.10")))
        self.deploy_buffer_pct = Decimal(str(cfg("deploy_buffer_pct", "0.05")))

        self.force_action = str(cfg("force_action", "")).strip().lower()
        self.force_position_id = cfg("force_position_id", None)
        self.force_rebalance_from_token = str(cfg("force_rebalance_from_token", self.base_token))
        self.force_rebalance_pct = Decimal(str(cfg("force_rebalance_pct", "0.25")))

        self._position_id: str | None = None
        self._range_lower: Decimal | None = None
        self._range_upper: Decimal | None = None
        self._entry_base_price: Decimal | None = None
        self._entry_quote_price: Decimal | None = None
        self._entry_timestamp: datetime | None = None
        self._pending_open_context: dict[str, Any] | None = None
        self._il_calculator = ILCalculator()

    def decide(self, market: MarketSnapshot) -> Intent:
        if self.force_action:
            return self._forced_intent(market)

        try:
            base_price = self._require_positive_price(market, self.base_token)
            quote_price = self._require_positive_price(market, self.quote_token)
            base_balance = market.balance(self.base_token, price=base_price)
            quote_balance = market.balance(self.quote_token, price=quote_price)
            now = market.timestamp
        except (MarketSnapshotError, DataSourceUnavailable, ValueError) as exc:
            return Intent.hold(reason=f"market data unavailable: {exc}")

        if self._position_id:
            return self._manage_open_position(base_price=base_price, quote_price=quote_price, now=now)

        return self._manage_no_position(
            base_price=base_price,
            quote_price=quote_price,
            base_balance=base_balance,
            quote_balance=quote_balance,
            now=now,
            allow_swap_rebalance=True,
        )

    def _forced_intent(self, market: MarketSnapshot) -> Intent:
        if self.force_action == "close":
            position_id = self.force_position_id or self._position_id
            if not position_id:
                return Intent.hold(reason="force close requires position id")
            return self._build_lp_close_intent(str(position_id), reason="forced close")

        try:
            base_price = self._require_positive_price(market, self.base_token)
            quote_price = self._require_positive_price(market, self.quote_token)
            base_balance = market.balance(self.base_token, price=base_price)
            quote_balance = market.balance(self.quote_token, price=quote_price)
            now = market.timestamp
        except (MarketSnapshotError, DataSourceUnavailable, ValueError) as exc:
            return Intent.hold(reason=f"forced action data unavailable: {exc}")

        if self.force_action == "open":
            return self._manage_no_position(
                base_price=base_price,
                quote_price=quote_price,
                base_balance=base_balance,
                quote_balance=quote_balance,
                now=now,
                allow_swap_rebalance=False,
            )

        if self.force_action == "rebalance":
            return self._forced_rebalance_intent(base_balance=base_balance, quote_balance=quote_balance)

        return Intent.hold(reason=f"unsupported force_action: {self.force_action}")

    def _manage_open_position(self, base_price: Decimal, quote_price: Decimal, now: datetime) -> Intent:
        if self._range_lower is None or self._range_upper is None:
            return Intent.hold(reason="position range unavailable")

        if base_price < self._range_lower or base_price > self._range_upper:
            return self._build_lp_close_intent(self._position_id, reason="price left range")

        if self._entry_base_price is None or self._entry_quote_price is None or self._entry_timestamp is None:
            return Intent.hold(reason="position entry context unavailable")

        return_pct = (base_price / self._entry_base_price) - Decimal("1")
        if return_pct <= self.stop_loss_pct:
            return self._build_lp_close_intent(self._position_id, reason="stop loss")

        il_pct = self._calculate_il_pct(
            entry_base_price=self._entry_base_price,
            entry_quote_price=self._entry_quote_price,
            current_base_price=base_price,
            current_quote_price=quote_price,
        )
        if il_pct is None:
            return Intent.hold(reason="il unavailable")
        if il_pct <= self.il_stop_loss_pct:
            return self._build_lp_close_intent(self._position_id, reason="il threshold breached")

        if self.take_profit_pcts:
            higher_tp = self.take_profit_pcts[-1]
            lower_tp = self.take_profit_pcts[0]
            if return_pct >= higher_tp:
                return self._build_lp_close_intent(self._position_id, reason=f"take profit {higher_tp}")
            if return_pct >= lower_tp:
                return self._build_lp_close_intent(self._position_id, reason=f"take profit {lower_tp}")

        elapsed_hours = Decimal(str((now - self._entry_timestamp).total_seconds() / 3600))
        if elapsed_hours >= self.time_horizon_hours:
            return self._build_lp_close_intent(self._position_id, reason="time horizon")

        return Intent.hold(reason="position in range")

    def _manage_no_position(
        self,
        base_price: Decimal,
        quote_price: Decimal,
        base_balance: Any,
        quote_balance: Any,
        now: datetime,
        allow_swap_rebalance: bool,
    ) -> Intent:
        base_usd = Decimal(str(base_balance.balance_usd))
        quote_usd = Decimal(str(quote_balance.balance_usd))
        total_usd = base_usd + quote_usd

        deploy_usd = self._compute_deploy_usd(total_usd)
        if deploy_usd < self.min_position_usd:
            return Intent.hold(reason="insufficient deploy capital")

        if allow_swap_rebalance:
            rebalance_intent = self._rebalance_swap_intent(base_usd, quote_usd)
            if rebalance_intent is not None:
                return rebalance_intent

        amount0_cap = Decimal(str(base_balance.balance)) * (Decimal("1") - self.deploy_buffer_pct)
        amount1_cap = Decimal(str(quote_balance.balance)) * (Decimal("1") - self.deploy_buffer_pct)
        target_leg_usd = deploy_usd / Decimal("2")
        amount0 = min(target_leg_usd / base_price, amount0_cap)
        amount1 = min(target_leg_usd / quote_price, amount1_cap)

        if amount0 <= 0 or amount1 <= 0:
            return Intent.hold(reason="insufficient token balances")

        return self._build_lp_open_intent(
            base_price=base_price,
            quote_price=quote_price,
            amount0=amount0,
            amount1=amount1,
            now=now,
        )

    def _forced_rebalance_intent(self, base_balance: Any, quote_balance: Any) -> Intent:
        from_token = self.force_rebalance_from_token.upper()
        if from_token == self.base_token.upper():
            source_balance = base_balance
            to_token = self.quote_token
        elif from_token == self.quote_token.upper():
            source_balance = quote_balance
            to_token = self.base_token
        else:
            return Intent.hold(reason="force_rebalance_from_token must be base or quote token")

        source_usd = Decimal(str(source_balance.balance_usd))
        amount_usd = source_usd * self.force_rebalance_pct
        if amount_usd <= 0:
            return Intent.hold(reason="no balance for forced rebalance")

        return Intent.swap(
            from_token=from_token,
            to_token=to_token,
            amount_usd=amount_usd,
            max_slippage=self.max_slippage_bps / Decimal("10000"),
            protocol=self.protocol,
            chain=self.config_chain,
        )

    def _rebalance_swap_intent(self, base_usd: Decimal, quote_usd: Decimal) -> Intent | None:
        total = base_usd + quote_usd
        half = total / Decimal("2")
        imbalance = base_usd - half
        tolerance = total * self.rebalance_tolerance_pct
        if abs(imbalance) <= tolerance:
            return None

        if imbalance > 0:
            from_token = self.base_token
            to_token = self.quote_token
            amount_usd = imbalance
        else:
            from_token = self.quote_token
            to_token = self.base_token
            amount_usd = -imbalance

        if amount_usd <= 0:
            return None

        return Intent.swap(
            from_token=from_token,
            to_token=to_token,
            amount_usd=amount_usd,
            max_slippage=self.max_slippage_bps / Decimal("10000"),
            protocol=self.protocol,
            chain=self.config_chain,
        )

    def _build_lp_open_intent(
        self,
        base_price: Decimal,
        quote_price: Decimal,
        amount0: Decimal,
        amount1: Decimal,
        now: datetime,
    ) -> Intent:
        half_width = self.range_width_pct / Decimal("2")
        range_lower = base_price * (Decimal("1") - half_width)
        range_upper = base_price * (Decimal("1") + half_width)

        self._pending_open_context = {
            "entry_base_price": base_price,
            "entry_quote_price": quote_price,
            "entry_timestamp": now,
            "range_lower": range_lower,
            "range_upper": range_upper,
        }

        return Intent.lp_open(
            pool=self.pool,
            amount0=amount0,
            amount1=amount1,
            range_lower=range_lower,
            range_upper=range_upper,
            protocol=self.protocol,
            chain=self.config_chain,
        )

    def _build_lp_close_intent(self, position_id: str | None, reason: str) -> Intent:
        if position_id is None:
            return Intent.hold(reason=f"cannot close: {reason}")
        return Intent.lp_close(
            position_id=str(position_id),
            pool=self.pool,
            collect_fees=True,
            protocol=self.protocol,
            chain=self.config_chain,
        )

    def _compute_deploy_usd(self, total_wallet_usd: Decimal) -> Decimal:
        target = total_wallet_usd * self.target_portfolio_pct
        max_exposure = total_wallet_usd * self.max_exposure_pct
        available = total_wallet_usd * (Decimal("1") - self.deploy_buffer_pct)
        deploy = min(target, max_exposure, self.max_position_usd, available)
        return deploy if deploy > 0 else Decimal("0")

    def _calculate_il_pct(
        self,
        entry_base_price: Decimal,
        entry_quote_price: Decimal,
        current_base_price: Decimal,
        current_quote_price: Decimal,
    ) -> Decimal | None:
        try:
            result = self._il_calculator.calculate_il(
                entry_price_a=entry_base_price,
                entry_price_b=entry_quote_price,
                current_price_a=current_base_price,
                current_price_b=current_quote_price,
            )
        except InvalidPriceError:
            return None
        return Decimal(str(result.il_percent))

    def _require_positive_price(self, market: MarketSnapshot, token: str) -> Decimal:
        price = Decimal(str(market.price(token)))
        if price <= 0:
            raise ValueError(f"non-positive price for {token}")
        return price

    def on_intent_executed(self, intent: Any, success: bool, result: Any):
        if not success:
            return

        intent_type = getattr(intent, "intent_type", None)
        intent_type_value = getattr(intent_type, "value", str(intent_type))

        if intent_type_value == "LP_OPEN":
            position_id = getattr(result, "position_id", None)
            if position_id is not None:
                self._position_id = str(position_id)
            if self._pending_open_context:
                self._entry_base_price = self._pending_open_context["entry_base_price"]
                self._entry_quote_price = self._pending_open_context["entry_quote_price"]
                self._entry_timestamp = self._pending_open_context["entry_timestamp"]
                self._range_lower = self._pending_open_context["range_lower"]
                self._range_upper = self._pending_open_context["range_upper"]
            self._pending_open_context = None

        if intent_type_value == "LP_CLOSE":
            self._position_id = None
            self._range_lower = None
            self._range_upper = None
            self._entry_base_price = None
            self._entry_quote_price = None
            self._entry_timestamp = None

    def get_persistent_state(self):
        return {
            "position_id": self._position_id,
            "range_lower": str(self._range_lower) if self._range_lower is not None else None,
            "range_upper": str(self._range_upper) if self._range_upper is not None else None,
            "entry_base_price": str(self._entry_base_price) if self._entry_base_price is not None else None,
            "entry_quote_price": str(self._entry_quote_price) if self._entry_quote_price is not None else None,
            "entry_timestamp": self._entry_timestamp.isoformat() if self._entry_timestamp is not None else None,
        }

    def load_persistent_state(self, state):
        if not state:
            return

        self._position_id = state.get("position_id")
        range_lower = state.get("range_lower")
        range_upper = state.get("range_upper")
        entry_base_price = state.get("entry_base_price")
        entry_quote_price = state.get("entry_quote_price")
        entry_timestamp = state.get("entry_timestamp")

        self._range_lower = Decimal(range_lower) if range_lower else None
        self._range_upper = Decimal(range_upper) if range_upper else None
        self._entry_base_price = Decimal(entry_base_price) if entry_base_price else None
        self._entry_quote_price = Decimal(entry_quote_price) if entry_quote_price else None
        self._entry_timestamp = datetime.fromisoformat(entry_timestamp) if entry_timestamp else None

    def get_open_positions(self) -> TeardownPositionSummary:
        positions: list[PositionInfo] = []
        if self._position_id is not None:
            positions.append(
                PositionInfo(
                    position_type=PositionType.LP,
                    position_id=self._position_id,
                    chain=self.config_chain,
                    protocol=self.protocol,
                    value_usd=Decimal("0"),
                    details={
                        "pool": self.pool,
                        "range_lower": str(self._range_lower) if self._range_lower is not None else None,
                        "range_upper": str(self._range_upper) if self._range_upper is not None else None,
                    },
                )
            )

        return TeardownPositionSummary(
            deployment_id=getattr(self, "deployment_id", "weth_cbbtc_univ3_lp"),
            timestamp=datetime.now(UTC),
            positions=positions,
        )

    def generate_teardown_intents(self, mode: TeardownMode, market=None) -> list[Intent]:
        if self._position_id is None:
            return []
        return [
            Intent.lp_close(
                position_id=self._position_id,
                pool=self.pool,
                collect_fees=True,
                protocol=self.protocol,
                chain=self.config_chain,
            )
        ]

    def get_status(self) -> dict[str, Any]:
        return {
            "strategy": "weth_cbbtc_univ3_lp",
            "chain": self.config_chain,
            "pool": self.pool,
            "protocol": self.protocol,
            "position_id": self._position_id,
            "range_lower": str(self._range_lower) if self._range_lower is not None else None,
            "range_upper": str(self._range_upper) if self._range_upper is not None else None,
            "force_action": self.force_action,
        }
