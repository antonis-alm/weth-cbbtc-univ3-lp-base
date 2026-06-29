import importlib
import sys
import types
from unittest.mock import MagicMock


def _load_dashboard_ui():
    if "streamlit" not in sys.modules:
        streamlit_stub = types.ModuleType("streamlit")
        streamlit_stub.title = lambda *args, **kwargs: None
        sys.modules["streamlit"] = streamlit_stub

    sys.modules.pop("dashboard.ui", None)
    return importlib.import_module("dashboard.ui")


def _install_templates_stub():
    templates_stub = types.ModuleType("almanak.framework.dashboard.templates")
    templates_stub.get_uniswap_v3_config = MagicMock()
    templates_stub.prepare_lp_session_state = MagicMock()
    templates_stub.render_lp_dashboard = MagicMock()
    sys.modules["almanak.framework.dashboard.templates"] = templates_stub
    return templates_stub


def test_dashboard_module_imports():
    ui = _load_dashboard_ui()
    assert callable(ui.render_custom_dashboard)
    assert ui._format_fee_tier(500) == "0.05%"


def test_parse_pool_fallbacks_to_default_fee_tier():
    ui = _load_dashboard_ui()
    token0, token1, fee_tier = ui._parse_pool("WETH/CBBTC", default_fee_tier="0.30%")
    assert (token0, token1, fee_tier) == ("WETH", "CBBTC", "0.30%")


def test_render_custom_dashboard_uses_lp_template(monkeypatch):
    ui = _load_dashboard_ui()
    templates_stub = _install_templates_stub()

    title_mock = MagicMock()
    monkeypatch.setattr(ui.st, "title", title_mock)

    deployment_id = "dep-1"
    strategy_config = {"chain": "base", "pool": "WETH/CBBTC/500"}
    session_state = {"foo": "bar"}
    api_client = MagicMock()

    config_obj = object()
    enriched_state = {"is_active": True}
    templates_stub.get_uniswap_v3_config.return_value = config_obj
    templates_stub.prepare_lp_session_state.return_value = enriched_state

    ui.render_custom_dashboard(deployment_id, strategy_config, api_client, session_state)

    title_mock.assert_called_once_with("WETH-CBBTC Uniswap V3 LP")
    templates_stub.get_uniswap_v3_config.assert_called_once_with(
        token0="WETH",
        token1="CBBTC",
        fee_tier="0.05%",
        chain="base",
    )
    templates_stub.prepare_lp_session_state.assert_called_once_with(
        api_client,
        session_state=session_state,
        config=config_obj,
        deployment_id=deployment_id,
    )
    templates_stub.render_lp_dashboard.assert_called_once_with(
        deployment_id,
        strategy_config,
        enriched_state,
        config_obj,
        api_client=api_client,
    )
