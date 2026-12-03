"""Tests for the energy cost estimate in HA Genie reports."""
import json
import os
import sys
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

# Mock Home Assistant and Google modules before importing the component
for _mod in [
    "homeassistant",
    "homeassistant.core",
    "homeassistant.config_entries",
    "homeassistant.const",
    "homeassistant.components",
    "homeassistant.components.sensor",
    "homeassistant.helpers",
    "homeassistant.helpers.device_registry",
    "homeassistant.helpers.selector",
    "homeassistant.helpers.config_validation",
    "homeassistant.helpers.update_coordinator",
    "homeassistant.util",
    "homeassistant.util.dt",
    "google",
    "google.genai",
    "google.genai.types",
    "voluptuous",
]:
    sys.modules[_mod] = MagicMock()


class MockCoordinator:
    def __init__(self, hass, logger, name, update_interval):
        self.hass = hass
        self.data = None


sys.modules["homeassistant.helpers.update_coordinator"].DataUpdateCoordinator = MockCoordinator

sys.path.append(os.getcwd())

from custom_components.ha_genie.const import (  # noqa: E402
    CONF_CURRENCY,
    CONF_ELECTRICITY_RATE,
    CONF_ELECTRICITY_STANDING_CHARGE,
    CONF_ENTITIES_ENERGY,
    CONF_ENTITIES_GAS,
    CONF_GAS_RATE,
    CONF_GAS_STANDING_CHARGE,
    CONF_HOUSE_COUNTRY,
)
from custom_components.ha_genie.coordinator import HAGenieCoordinator  # noqa: E402
from custom_components.ha_genie.data import aggregate_data, calculate_cost_estimate  # noqa: E402


class MockState:
    def __init__(self, state, last_updated=None):
        self.state = state
        self.last_updated = last_updated or datetime.now()
        self.attributes = {}


def _history():
    return {
        "sensor.elec": [MockState("100"), MockState("150")],  # 50 kWh
        "sensor.gas": [MockState("1000"), MockState("1200")],  # 200 kWh
    }


def _config(**extra):
    config = {
        CONF_HOUSE_COUNTRY: "UK",
        CONF_ENTITIES_ENERGY: ["sensor.elec"],
        CONF_ENTITIES_GAS: ["sensor.gas"],
    }
    config.update(extra)
    return config


class TestCostEstimate(unittest.TestCase):
    def test_electricity_and_gas_with_standing_charges(self):
        config = _config(
            **{
                CONF_ELECTRICITY_RATE: 0.25,
                CONF_ELECTRICITY_STANDING_CHARGE: 0.50,
                CONF_GAS_RATE: 0.06,
                CONF_GAS_STANDING_CHARGE: 0.30,
            }
        )
        summary = aggregate_data(MagicMock(), config, _history())
        cost = summary["cost_estimate"]

        # Electricity: 50 * 0.25 = 12.50 + 7 * 0.50 = 3.50 -> 16.00
        self.assertEqual(cost["electricity"]["energy_cost"], 12.5)
        self.assertEqual(cost["electricity"]["standing_charge_cost"], 3.5)
        self.assertEqual(cost["electricity"]["total_cost"], 16.0)
        # Gas: 200 * 0.06 = 12.00 + 7 * 0.30 = 2.10 -> 14.10
        self.assertEqual(cost["gas"]["total_cost"], 14.1)
        self.assertEqual(cost["total_cost"], 30.1)
        self.assertEqual(cost["currency"], "GBP")
        self.assertEqual(cost["period_days"], 7)

    def test_no_tariff_means_no_cost_estimate(self):
        summary = aggregate_data(MagicMock(), _config(), _history())
        self.assertNotIn("cost_estimate", summary)
        # Currency is still passed through so Gemini can estimate in the right one
        self.assertEqual(summary["house_details"]["currency"], "GBP")

    def test_only_fuel_with_a_rate_is_costed(self):
        summary = aggregate_data(MagicMock(), _config(**{CONF_GAS_RATE: 0.06}), _history())
        cost = summary["cost_estimate"]
        self.assertNotIn("electricity", cost)
        self.assertEqual(cost["total_cost"], 12.0)

    def test_zero_rate_is_still_costed(self):
        cost = calculate_cost_estimate(
            _config(**{CONF_ELECTRICITY_RATE: 0}),
            {"electricity_usage_kwh": {"sensor.elec": 50.0}},
            7,
        )
        self.assertEqual(cost["total_cost"], 0.0)

    def test_binned_usage_is_summed_across_bins(self):
        aggregates = {
            "electricity_usage_kwh": {
                "sensor.elec": [{"start": "a", "value": 10.0}, {"start": "b", "value": 15.5}],
                "sensor.elec2": [{"start": "a", "value": 4.5}],
            }
        }
        cost = calculate_cost_estimate(_config(**{CONF_ELECTRICITY_RATE: 0.2, CONF_CURRENCY: "EUR"}), aggregates, 7)
        self.assertEqual(cost["electricity"]["kwh"], 30.0)
        self.assertEqual(cost["total_cost"], 6.0)
        self.assertEqual(cost["currency"], "EUR")

    def test_standing_charge_without_rate_is_ignored(self):
        cost = calculate_cost_estimate(
            _config(**{CONF_ELECTRICITY_STANDING_CHARGE: 0.5}),
            {"electricity_usage_kwh": {"sensor.elec": 50.0}},
            7,
        )
        self.assertIsNone(cost)


class TestCoordinatorCost(unittest.IsolatedAsyncioTestCase):
    async def _run(self, config):
        hass = MagicMock()

        async def fake_executor_job(target, *args, **kwargs):
            return target(*args, **kwargs)

        hass.async_add_executor_job = fake_executor_job
        gemini_reply = {
            "status": "Good",
            "good_points": [],
            "bad_points": [],
            "comparison": "ok",
            "cost_summary": "About 30 pounds this week.",
            "suggestions": [],
        }
        response = MagicMock()
        response.text = json.dumps(gemini_reply)

        with patch("custom_components.ha_genie.coordinator.get_history_data", new_callable=AsyncMock) as hist, \
             patch("custom_components.ha_genie.coordinator.genai") as genai_mod, \
             patch("custom_components.ha_genie.coordinator.dr"):
            hist.return_value = _history()
            client = genai_mod.Client.return_value
            client.models.generate_content.return_value = response
            coordinator = HAGenieCoordinator(hass, config, "key")
            coordinator.config = config
            result = await coordinator._async_update_data()
            prompt = client.models.generate_content.call_args[1]["contents"]
        return result, prompt, hass

    async def test_configured_tariff_is_attached_and_prompted(self):
        config = _config(**{CONF_ELECTRICITY_RATE: 0.25, CONF_GAS_RATE: 0.06})
        result, prompt, hass = await self._run(config)

        self.assertEqual(result["analysis"]["cost_estimate"]["total_cost"], 24.5)
        self.assertEqual(result["analysis"]["cost_summary"], "About 30 pounds this week.")
        self.assertIn("calculated locally", prompt)
        self.assertIn('"total_cost": 24.5', prompt)
        self.assertIn("cost_summary", prompt)

        event_data = hass.bus.async_fire.call_args[0][1]
        self.assertEqual(event_data["estimated_cost"], 24.5)
        self.assertEqual(event_data["currency"], "GBP")

    async def test_no_tariff_asks_gemini_for_indicative_estimate(self):
        result, prompt, hass = await self._run(_config())

        self.assertNotIn("cost_estimate", result["analysis"])
        self.assertIn("No tariff is configured", prompt)
        event_data = hass.bus.async_fire.call_args[0][1]
        self.assertIsNone(event_data["estimated_cost"])
        self.assertEqual(event_data["cost_summary"], "About 30 pounds this week.")


if __name__ == "__main__":
    unittest.main()
