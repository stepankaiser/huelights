import asyncio
import http.server
import json
import pathlib
import sys
import threading

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import lightd  # noqa: E402
import lights  # noqa: E402


def test_default_is_saved_hue_bluetooth_light():
    built = lights.from_config({})
    assert len(built) == 1 and isinstance(built[0], lights.HueBluetooth)


def test_unknown_type_is_a_clear_error():
    with pytest.raises(ValueError, match="unknown light type"):
        lights.from_config({"lights": [{"type": "nope"}]})


@pytest.mark.parametrize("target, expected", [
    ({"on": False}, ("turn_off", {"entity_id": ["light.a"]})),
    ({"ct": 4000, "bri": 70}, ("turn_on", {"entity_id": ["light.a"], "brightness_pct": 70, "color_temp_kelvin": 4000})),
    ({"color": "#1ed760", "bri": 80}, ("turn_on", {"entity_id": ["light.a"], "brightness_pct": 80, "rgb_color": [30, 215, 96]})),
])
def test_home_assistant_service_calls(target, expected):
    assert lights.HomeAssistant.service_call(target, ["light.a"]) == expected


def test_home_assistant_posts_to_the_api():
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, self.headers["Authorization"], json.loads(body)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        ha = lights.HomeAssistant(f"http://127.0.0.1:{server.server_port}/", "secret", "light.desk")
        asyncio.run(ha.apply({"color": "#ff0000", "bri": 50}))
    finally:
        server.shutdown()

    assert received == [("/api/services/light/turn_on", "Bearer secret",
                         {"entity_id": ["light.desk"], "brightness_pct": 50, "rgb_color": [255, 0, 0]})]


class FakeLight:
    def __init__(self, fail=False):
        self.name, self.fail, self.sent = "fake", fail, []

    async def apply(self, target):
        if self.fail:
            raise OSError("offline")
        self.sent.append(target)


def test_light_state_only_sends_changes_and_switches_off_after():
    light = FakeLight()
    state = lightd.LightState(light)
    for target in ({"ct": 4000}, {"ct": 4000}, None, None):
        asyncio.run(state.update(target, "test", turn_off_after=True))
    assert light.sent == [{"ct": 4000}, {"on": False}]


def test_offline_light_backs_off_without_blocking_others():
    good, bad = lightd.LightState(FakeLight()), lightd.LightState(FakeLight(fail=True))

    async def tick():
        await asyncio.gather(good.update({"ct": 3000}, "t", True), bad.update({"ct": 3000}, "t", True))

    asyncio.run(tick())
    assert good.applied == {"ct": 3000}
    assert bad.applied is None and bad.retry_at > 0


def test_backoff_grows_but_a_new_decision_is_tried_immediately():
    light = FakeLight(fail=True)
    state = lightd.LightState(light)
    asyncio.run(state.update({"ct": 3000}, "t", True))
    first_retry = state.retry_at
    asyncio.run(state.update({"ct": 3000}, "t", True))  # still backing off: no new attempt
    assert state.failures == 1 and state.retry_at == first_retry
    light.fail = False
    asyncio.run(state.update({"color": "#ff0000"}, "call", True))  # call started: try now
    assert light.sent == [{"color": "#ff0000"}] and state.failures == 0
