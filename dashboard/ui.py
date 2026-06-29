"""WETH-CBBTC Uniswap V3 LP dashboard."""

from typing import Any

try:
    import streamlit as st
except ModuleNotFoundError:
    class _FallbackStreamlit:
        @staticmethod
        def title(*_args: Any, **_kwargs: Any) -> None:
            return None

    st = _FallbackStreamlit()

_FEE_BPS_TO_PCT = {
    "100": "0.01%",
    "500": "0.05%",
    "3000": "0.30%",
    "10000": "1.00%",
}


def _parse_pool(pool: str, default_fee_tier: str) -> tuple[str, str, str]:
    """Parse ``TOKEN0/TOKEN1[/FEE_BPS]`` from ``config.json``.

    ``fee_tier`` can be either embedded in the pool string
    (``WETH/USDC/3000``) or a separate config field. Both layouts are
    seen across strategies.
    """
    parts = [p.strip() for p in pool.split("/") if p.strip()]
    if len(parts) >= 3:
        return parts[0], parts[1], _format_fee_tier(parts[2])
    if len(parts) == 2:
        return parts[0], parts[1], default_fee_tier
    return "WETH", "USDC", default_fee_tier


def _format_fee_tier(value: Any) -> str:
    """Normalise a ``fee_tier`` config value to a display string."""
    if isinstance(value, str) and value.endswith("%"):
        return value
    try:
        return _FEE_BPS_TO_PCT.get(str(int(value)), f"{int(value) / 10000:.2f}%")
    except (TypeError, ValueError):
        return "0.30%"


def render_custom_dashboard(
    deployment_id: str,
    strategy_config: dict[str, Any],
    api_client: Any,
    session_state: dict[str, Any],
) -> None:
    from almanak.framework.dashboard.templates import (
        get_uniswap_v3_config,
        prepare_lp_session_state,
        render_lp_dashboard,
    )

    st.title("WETH-CBBTC Uniswap V3 LP")

    default_fee_tier = _format_fee_tier(strategy_config.get("fee_tier", 3000))
    token0, token1, fee_tier = _parse_pool(
        str(strategy_config.get("pool", "WETH/CBBTC/500")),
        default_fee_tier=default_fee_tier,
    )

    config = get_uniswap_v3_config(
        token0=token0,
        token1=token1,
        fee_tier=fee_tier,
        chain=str(strategy_config.get("chain", "base")),
    )

    session_state = prepare_lp_session_state(
        api_client,
        session_state=session_state,
        config=config,
        deployment_id=deployment_id,
    )

    render_lp_dashboard(deployment_id, strategy_config, session_state, config, api_client=api_client)
