from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from almanak.framework.market import PriceUnavailableError
from almanak.framework.teardown import TeardownMode

from strategy import WethCbbtcUniv3LpStrategy


def _balance(amount: str, usd: str):
    return SimpleNamespace(balance=Decimal(amount), balance_usd=Decimal(usd))


def _market(
    *,
    weth_price: str = "3000",
    cbbtc_price: str = "60000",
    weth_balance: str = "1",
    weth_usd: str = "3000",
    cbbtc_balance: str = "0.05",
    cbbtc_usd: str = "3000",
    timestamp: datetime | None = None,
):
    market = MagicMock()
    prices = {"WETH": Decimal(weth_price), "CBBTC": Decimal(cbbtc_price)}
    balances = {
        "WETH": _balance(weth_balance, weth_usd),
        "CBBTC": _balance(cbbtc_balance, cbbtc_usd),
    }

    market.price.side_effect = lambda token: prices[token]
    market.balance.side_effect = lambda token, **kwargs: balances[token]
    market.timestamp = timestamp or datetime.now(UTC)
    return market


@pytest.fixture
def config():
    return {
        "chain": "base",
        "protocol": "uniswap_v3",
        "pool": "WETH/CBBTC/500",
        "base_token_symbol": "WETH",
        "quote_token_symbol": "CBBTC",
        "range_width_pct": "0.10",
        "target_portfolio_pct": "0.02",
        "max_position_usd": "10000",
        "min_position_usd": "100",
        "max_exposure_pct": "0.04",
        "max_slippage_bps": "50",
        "stop_loss_pct": "-0.15",
        "il_stop_loss_pct": "-15",
        "take_profit_pcts": ["0.2", "0.5"],
        "time_horizon_hours": "168",
        "rebalance_tolerance_pct": "0.10",
        "deploy_buffer_pct": "0.05",
        "force_action": "",
        "force_position_id": None,
        "force_rebalance_from_token": "WETH",
        "force_rebalance_pct": "0.25",
    }


@pytest.fixture
def strategy(config):
    return WethCbbtcUniv3LpStrategy(
        config=config,
        chain="base",
        wallet_address="0x" + "1" * 40,
    )


def _intent_type(intent):
    return intent.intent_type.value


def test_open_lp_when_no_position_and_balanced(strategy):
    intent = strategy.decide(_market())
    assert _intent_type(intent) == "LP_OPEN"
    assert intent.pool == "WETH/CBBTC/500"
    assert intent.protocol == "uniswap_v3"
    assert intent.amount0 > 0
    assert intent.amount1 > 0


def test_hold_when_deploy_capital_below_minimum(strategy):
    market = _market(weth_usd="300", cbbtc_usd="700")
    intent = strategy.decide(market)
    assert _intent_type(intent) == "HOLD"


def test_rebalance_swap_when_wallet_is_skewed(strategy):
    market = _market(weth_usd="9000", cbbtc_usd="1000")
    intent = strategy.decide(market)
    assert _intent_type(intent) == "SWAP"
    assert intent.from_token == "WETH"
    assert intent.to_token == "CBBTC"


def test_close_when_price_leaves_range(strategy):
    strategy._position_id = "42"
    strategy._range_lower = Decimal("2500")
    strategy._range_upper = Decimal("3500")
    strategy._entry_base_price = Decimal("3000")
    strategy._entry_quote_price = Decimal("60000")
    strategy._entry_timestamp = datetime.now(UTC)

    market = _market(weth_price="2400")
    intent = strategy.decide(market)
    assert _intent_type(intent) == "LP_CLOSE"


def test_close_on_stop_loss(strategy):
    strategy._position_id = "42"
    strategy._range_lower = Decimal("1000")
    strategy._range_upper = Decimal("5000")
    strategy._entry_base_price = Decimal("3000")
    strategy._entry_quote_price = Decimal("60000")
    strategy._entry_timestamp = datetime.now(UTC)

    market = _market(weth_price="2500")
    intent = strategy.decide(market)
    assert _intent_type(intent) == "LP_CLOSE"


def test_close_on_il_threshold(strategy, monkeypatch):
    strategy._position_id = "42"
    strategy._range_lower = Decimal("1000")
    strategy._range_upper = Decimal("5000")
    strategy._entry_base_price = Decimal("3000")
    strategy._entry_quote_price = Decimal("60000")
    strategy._entry_timestamp = datetime.now(UTC)

    monkeypatch.setattr(strategy, "_calculate_il_pct", lambda **kwargs: Decimal("-20"))
    intent = strategy.decide(_market(weth_price="3100"))
    assert _intent_type(intent) == "LP_CLOSE"


def test_close_on_take_profit_first_level(strategy, monkeypatch):
    strategy._position_id = "42"
    strategy._range_lower = Decimal("1000")
    strategy._range_upper = Decimal("5000")
    strategy._entry_base_price = Decimal("3000")
    strategy._entry_quote_price = Decimal("60000")
    strategy._entry_timestamp = datetime.now(UTC)

    monkeypatch.setattr(strategy, "_calculate_il_pct", lambda **kwargs: Decimal("0"))
    intent = strategy.decide(_market(weth_price="3601"))
    assert _intent_type(intent) == "LP_CLOSE"


def test_close_on_take_profit_second_level(strategy, monkeypatch):
    strategy._position_id = "42"
    strategy._range_lower = Decimal("1000")
    strategy._range_upper = Decimal("5000")
    strategy._entry_base_price = Decimal("3000")
    strategy._entry_quote_price = Decimal("60000")
    strategy._entry_timestamp = datetime.now(UTC)

    monkeypatch.setattr(strategy, "_calculate_il_pct", lambda **kwargs: Decimal("0"))
    intent = strategy.decide(_market(weth_price="4600"))
    assert _intent_type(intent) == "LP_CLOSE"


def test_close_on_time_horizon(strategy, monkeypatch):
    strategy._position_id = "42"
    strategy._range_lower = Decimal("1000")
    strategy._range_upper = Decimal("5000")
    strategy._entry_base_price = Decimal("3000")
    strategy._entry_quote_price = Decimal("60000")
    strategy._entry_timestamp = datetime.now(UTC) - timedelta(hours=170)

    monkeypatch.setattr(strategy, "_calculate_il_pct", lambda **kwargs: Decimal("0"))
    intent = strategy.decide(_market(weth_price="3200"))
    assert _intent_type(intent) == "LP_CLOSE"


def test_hold_when_position_is_in_range(strategy, monkeypatch):
    strategy._position_id = "42"
    strategy._range_lower = Decimal("2500")
    strategy._range_upper = Decimal("3500")
    strategy._entry_base_price = Decimal("3000")
    strategy._entry_quote_price = Decimal("60000")
    strategy._entry_timestamp = datetime.now(UTC)

    monkeypatch.setattr(strategy, "_calculate_il_pct", lambda **kwargs: Decimal("0"))
    intent = strategy.decide(_market(weth_price="3100"))
    assert _intent_type(intent) == "HOLD"


def test_hold_on_data_unavailable(strategy):
    market = _market()
    market.price.side_effect = PriceUnavailableError("price unavailable")
    intent = strategy.decide(market)
    assert _intent_type(intent) == "HOLD"


def test_force_open(strategy):
    strategy.force_action = "open"
    intent = strategy.decide(_market())
    assert _intent_type(intent) == "LP_OPEN"


def test_force_rebalance(strategy):
    strategy.force_action = "rebalance"
    strategy.force_rebalance_from_token = "WETH"
    intent = strategy.decide(_market())
    assert _intent_type(intent) == "SWAP"


def test_force_close(strategy):
    strategy.force_action = "close"
    strategy.force_position_id = "999"
    intent = strategy.decide(_market())
    assert _intent_type(intent) == "LP_CLOSE"
    assert intent.position_id == "999"


def test_on_intent_executed_tracks_position(strategy):
    open_intent = MagicMock()
    open_intent.intent_type.value = "LP_OPEN"
    result = MagicMock()
    result.position_id = 777

    strategy._pending_open_context = {
        "entry_base_price": Decimal("3000"),
        "entry_quote_price": Decimal("60000"),
        "entry_timestamp": datetime.now(UTC),
        "range_lower": Decimal("2800"),
        "range_upper": Decimal("3200"),
    }
    strategy.on_intent_executed(open_intent, success=True, result=result)
    assert strategy._position_id == "777"
    assert strategy._range_lower == Decimal("2800")

    close_intent = MagicMock()
    close_intent.intent_type.value = "LP_CLOSE"
    strategy.on_intent_executed(close_intent, success=True, result=MagicMock())
    assert strategy._position_id is None
    assert strategy._range_lower is None


def test_persistent_state_round_trip(config):
    original = WethCbbtcUniv3LpStrategy(config=config, chain="base", wallet_address="0x" + "1" * 40)
    original._position_id = "123"
    original._range_lower = Decimal("2800")
    original._range_upper = Decimal("3200")
    original._entry_base_price = Decimal("3000")
    original._entry_quote_price = Decimal("60000")
    original._entry_timestamp = datetime.now(UTC)

    state = original.get_persistent_state()

    restored = WethCbbtcUniv3LpStrategy(config=config, chain="base", wallet_address="0x" + "1" * 40)
    restored.load_persistent_state(state)
    assert restored.get_persistent_state() == state


def test_teardown_methods(strategy):
    assert strategy.generate_teardown_intents(mode=TeardownMode.SOFT) == []

    strategy._position_id = "555"
    summary = strategy.get_open_positions()
    assert len(summary.positions) == 1

    teardown_intents = strategy.generate_teardown_intents(mode=TeardownMode.HARD)
    assert len(teardown_intents) == 1
    assert _intent_type(teardown_intents[0]) == "LP_CLOSE"
