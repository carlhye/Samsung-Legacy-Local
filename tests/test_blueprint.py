"""The meat probe blueprint, run as a real automation with a faked phone."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
import shutil
from unittest.mock import patch

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.template import render_complex
from homeassistant.setup import async_setup_component
import pytest
import voluptuous as vol
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.samsung_dongle_local.const import DOMAIN

BLUEPRINT = f"{DOMAIN}/meat_probe_live_notification.yaml"
SOURCE = Path(__file__).parent.parent / "blueprints" / "automation" / BLUEPRINT

TEMP = "sensor.oven_probe_temperature"
TARGET = "sensor.oven_probe_target_temperature"
PROBE = "binary_sensor.oven_probe"
RUNNING = "binary_sensor.oven_running"
PERSON = "person.cook"
TAG = "samsung_oven_probe"
ALERT = f"{TAG}_alert"

# Same as mobile_app.device_action.ACTION_SCHEMA, which cannot be imported here:
# mobile_app pulls in the camera stack.
ACTION_SCHEMA = cv.DEVICE_ACTION_BASE_SCHEMA.extend(
    {
        vol.Required("type"): "notify",
        vol.Required("message"): cv.template,
        vol.Optional("title"): cv.template,
        vol.Optional("data"): cv.template_complex,
    }
)


class Cook:
    """Drives the oven's entities and records what reaches the phone."""

    def __init__(self, hass: HomeAssistant, freezer) -> None:
        self.hass = hass
        self.freezer = freezer
        self.sent: list[dict] = []

    async def wait(self, seconds: int) -> None:
        # Not async_block_till_done: it would wait for the running automation,
        # which itself waits for the clock.
        for _ in range(seconds):
            self.freezer.tick(timedelta(seconds=1))
            async_fire_time_changed(self.hass)
            for _ in range(30):
                await asyncio.sleep(0)

    async def poll(self, wait: int = 30, **states) -> list[dict]:
        """One poll of the oven; returns the pushes it led to."""
        before = len(self.sent)
        ids = {"temp": TEMP, "target": TARGET, "probe": PROBE, "running": RUNNING}
        for key, value in states.items():
            self.hass.states.async_set(ids[key], str(value))
        await self.wait(wait)
        return self.sent[before:]

    async def person(self, state: str) -> list[dict]:
        before = len(self.sent)
        self.hass.states.async_set(PERSON, state)
        await self.wait(3)
        return self.sent[before:]


def summary(pushes: list[dict]) -> list[tuple[str, str]]:
    return [(p["data"]["tag"], p["message"]) for p in pushes]


@pytest.fixture
async def cook(hass: HomeAssistant, freezer, request):
    if getattr(request, "param", None) == "starting":
        hass.set_state(CoreState.not_running)
    dest = Path(hass.config.path("blueprints", "automation", BLUEPRINT))
    created = not Path(hass.config.path("blueprints")).exists()
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(SOURCE, dest)

    phone_entry = MockConfigEntry(domain="mobile_app")
    phone_entry.add_to_hass(hass)
    phone = dr.async_get(hass).async_get_or_create(
        config_entry_id=phone_entry.entry_id, identifiers={("mobile_app", "phone")}
    )
    driver = Cook(hass, freezer)

    async def send(_hass, config, variables, _context):
        driver.sent.append(
            {
                key: render_complex(config[key], variables)
                for key in ("title", "message", "data")
                if key in config
            }
        )

    for entity, state in (
        (TEMP, "unknown"),
        (TARGET, "unknown"),
        (PROBE, "off"),
        (RUNNING, "off"),
        (PERSON, "home"),
    ):
        hass.states.async_set(entity, state)

    with (
        patch(
            "homeassistant.components.device_automation.action"
            ".async_validate_action_config",
            side_effect=lambda _hass, config: ACTION_SCHEMA(config),
        ),
        patch(
            "homeassistant.components.device_automation.action"
            ".async_call_action_from_config",
            side_effect=send,
        ),
    ):
        assert await async_setup_component(
            hass,
            "automation",
            {
                "automation": {
                    "alias": "probe",
                    "use_blueprint": {
                        "path": BLUEPRINT,
                        "input": {
                            "probe_temperature": TEMP,
                            "probe_target": TARGET,
                            "probe_connected": PROBE,
                            "oven_running": RUNNING,
                            "phone": phone.id,
                            "person": PERSON,
                        },
                    },
                }
            },
        )
        await hass.async_block_till_done()
        assert hass.states.get("automation.probe").state == "on"
        yield driver
        await hass.services.async_call(
            "automation", "turn_off", {"entity_id": "automation.probe"}, blocking=True
        )
        await hass.async_block_till_done()
    shutil.rmtree(hass.config.path("blueprints") if created else dest.parent)


async def test_whole_cook(cook: Cook) -> None:
    first = await cook.poll(running="on", probe="on", temp=20, target=68)
    assert summary(first) == [(TAG, "20 °C of 68 °C")]
    assert first[0]["data"]["critical_text"] == "0%"

    # Far from the target, only the 10-minute update goes out.
    assert await cook.poll(temp=30) == []
    later = await cook.poll(wait=600, temp=44)
    assert summary(later) == [(TAG, "44 °C of 68 °C")]
    assert later[0]["data"]["critical_text"] == "50%"

    # Every 2 degrees for the last 5.
    assert summary(await cook.poll(temp=63)) == [(TAG, "63 °C of 68 °C")]
    assert await cook.poll(temp=64) == []
    assert summary(await cook.poll(temp=65)) == [(TAG, "65 °C of 68 °C")]

    done = await cook.poll(wait=60, temp=68)
    assert [p["data"]["tag"] for p in done] == [ALERT, TAG, ALERT]
    assert done[0]["message"] == "The meat probe has reached 68 °C"
    assert done[0]["data"]["push"]["sound"]["critical"] == 1
    assert done[1]["title"] == "Oven done"
    assert done[2]["message"] == "clear_notification"

    # Wobbling around the target does not alert again.
    assert await cook.poll(temp=67) == []
    assert await cook.poll(temp=68) == []
    # The done message goes away, and later wobbles stay quiet too.
    assert summary(await cook.poll(wait=900)) == [(TAG, "clear_notification")]
    assert await cook.poll(temp=67) == []
    assert await cook.poll(temp=68) == []

    # A new cook starts over.
    await cook.poll(wait=200, running="off", probe="off", temp="unknown", target="unknown")
    again = await cook.poll(running="on", probe="on", temp=22, target=60)
    assert summary(again) == [(TAG, "22 °C of 60 °C")]


async def test_oven_stops_itself_just_short(cook: Cook) -> None:
    """The oven drops its target in the same poll as it stops."""
    await cook.poll(running="on", probe="on", temp=60, target=68)
    await cook.poll(temp=67)
    done = await cook.poll(wait=60, running="off", target="unknown")
    assert [p["data"]["tag"] for p in done] == [ALERT, TAG, ALERT]


@pytest.mark.parametrize("change", [{"running": "off"}, {"probe": "off"}])
async def test_stopped_early(cook: Cook, change: dict) -> None:
    await cook.poll(running="on", probe="on", temp=20, target=68)
    # One missed poll is not the end of the cook.
    assert await cook.poll(**change) == []
    assert summary(await cook.poll(wait=120)) == [(TAG, "clear_notification")]


async def test_target_changes(cook: Cook) -> None:
    await cook.poll(running="on", probe="on", temp=20, target=68)
    assert summary(await cook.poll(target=80)) == [(TAG, "20 °C of 80 °C")]
    await cook.poll(temp=60)
    # Lowered to below the current reading: over, but no alert.
    assert summary(await cook.poll(target=55)) == [(TAG, "clear_notification")]


async def test_raised_after_done(cook: Cook) -> None:
    await cook.poll(running="on", probe="on", temp=66, target=68)
    await cook.poll(wait=60, temp=68)
    await cook.poll(target=75)
    assert summary(await cook.poll(temp=69)) == [(TAG, "69 °C of 75 °C")]


async def test_only_while_home(cook: Cook) -> None:
    await cook.poll(running="on", probe="on", temp=20, target=68)
    assert summary(await cook.person("not_home")) == [(TAG, "clear_notification")]
    assert await cook.poll(wait=700, temp=40) == []
    assert summary(await cook.person("home")) == [(TAG, "40 °C of 68 °C")]
    await cook.person("not_home")
    away = await cook.poll(wait=60, temp=68)
    assert [m for _, m in summary(away)] == ["clear_notification"]


async def test_picks_up_a_cook_already_on(cook: Cook) -> None:
    """After a reload the automation carries on, without waiting for a change."""
    cook.hass.states.async_set(PERSON, "not_home")
    await cook.poll(running="on", probe="on", temp=40, target=68)
    await cook.hass.services.async_call(
        "automation", "turn_off", {"entity_id": "automation.probe"}, blocking=True
    )
    await cook.hass.services.async_call(
        "automation", "turn_on", {"entity_id": "automation.probe"}, blocking=True
    )
    cook.hass.states.async_set(PERSON, "home")
    cook.hass.bus.async_fire("automation_reloaded")
    assert summary(await cook.poll()) == [(TAG, "40 °C of 68 °C")]


@pytest.mark.parametrize("cook", ["starting"], indirect=True)
async def test_restart_clears_leftovers(cook: Cook) -> None:
    """A done message from before the restart does not stay forever."""
    assert cook.sent == []
    cook.hass.set_state(CoreState.running)
    cook.hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    assert summary(await cook.poll()) == [(TAG, "clear_notification")]
