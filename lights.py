"""Light backends: turn a target state into commands for one kind of light.

A target is a dict with any of:  on (bool), bri (0-100), ct (kelvin), color ("#rrggbb").
Each backend exposes `name` and `async apply(target)`. Pick them in config.json:

  "lights": [
    {"type": "hue-ble"},
    {"type": "home-assistant", "url": "http://homeassistant.local:8123",
     "token": "<long-lived access token>", "entities": ["light.desk", "light.shelf"]}
  ]

To add a backend, write a class with `name` and `apply`, and register it in BACKENDS.
"""
import asyncio
import json
import urllib.request

import hue


class HueBluetooth:
    """Philips Hue light over Bluetooth, no bridge (see hue.py)."""

    def __init__(self, address=None):
        self.address = address
        self.name = f"hue-ble {address or '(saved light)'}"

    @property
    def needs_scan(self):
        return self.address is None and not hue.CONFIG.exists()

    async def apply(self, target):
        await hue.apply(target, self.address)


class HomeAssistant:
    """Any light Home Assistant controls: Zigbee (Zigbee2MQTT/ZHA), WiZ, Govee, LIFX, Hue bridge, ..."""

    def __init__(self, url, token, entities):
        self.url = url.rstrip("/")
        self.token = token
        self.entities = [entities] if isinstance(entities, str) else list(entities)
        self.name = f"home-assistant {', '.join(self.entities)}"

    @staticmethod
    def service_call(target, entities):
        """Map a target to (service, data) for Home Assistant's light domain."""
        if target.get("on") is False:
            return "turn_off", {"entity_id": entities}
        data = {"entity_id": entities}
        if "bri" in target:
            data["brightness_pct"] = max(1, min(100, round(target["bri"])))
        if "ct" in target:
            data["color_temp_kelvin"] = round(target["ct"])
        if "color" in target:
            value = target["color"].lstrip("#")
            data["rgb_color"] = [int(value[i:i + 2], 16) for i in (0, 2, 4)]
        return "turn_on", data

    def _post(self, service, data):
        request = urllib.request.Request(
            f"{self.url}/api/services/light/{service}",
            data=json.dumps(data).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read()

    async def apply(self, target):
        await asyncio.to_thread(self._post, *self.service_call(target, self.entities))


BACKENDS = {
    "hue-ble": HueBluetooth,
    "home-assistant": HomeAssistant,
}


def from_config(cfg):
    """Build the configured lights; without a "lights" key, use the saved Hue Bluetooth light."""
    lights = []
    for spec in cfg.get("lights") or [{"type": "hue-ble"}]:
        options = {k: v for k, v in spec.items() if k != "type"}
        if spec["type"] not in BACKENDS:
            raise ValueError(f"unknown light type {spec['type']!r}; known: {', '.join(BACKENDS)}")
        lights.append(BACKENDS[spec["type"]](**options))
    return lights
