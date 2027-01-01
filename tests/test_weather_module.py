"""The weather module that comes with Klepa (#635): against a stand-in for both hosts of Open-Meteo."""

import asyncio
import importlib.util
import json
import shutil
import subprocess
import threading
import zipfile
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from klepa_core.modules import desk
from klepa_core.modules.budget import modules_part, tokens
from klepa_core.modules.bundle import pinned, read_bundle
from klepa_core.modules.store import described
from klepa_core.processing.sandbox import sandbox_available

SHIPPED = desk.SHIPPED / "weather"
FILES = ("plugin.json", "mcp.json", "server.py", "io.github.pagrom.klepa/klepa-module.toml")
PLACE = {"name": "Porto", "admin1": "Porto District", "country": "Portugal", "latitude": 41.15, "longitude": -8.61}
DAILY = {
    "time": ["2026-12-23", "2026-12-24"],
    "weather_code": [61, 4],
    "temperature_2m_max": [14.6, 13.0],
    "temperature_2m_min": [8.4, -0.4],
    "precipitation_sum": [2.4, 0.0],
    "precipitation_probability_max": [70, None],
    "wind_speed_10m_max": [31.7, 9.0],
}


class Service:
    def __init__(self):
        self.asked, self.places, self.daily, self.status, self.raw = [], [PLACE], DAILY, 200, None

    def answer(self, path, query):
        self.asked.append((path, query))
        if path == "/v1/search":
            return {"results": self.places} if self.places else {"generationtime_ms": 0.1}
        return {"daily": self.daily}


@contextmanager
def serving(service):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            answer = service.answer(url.path, {name: value[0] for name, value in parse_qs(url.query).items()})
            body = json.dumps(answer).encode() if service.raw is None else service.raw
            self.send_response(service.status)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def service():
    return Service()


@pytest.fixture
def weather(service, monkeypatch):
    spec = importlib.util.spec_from_file_location("klepa_weather_server", SHIPPED / "server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with serving(service) as url:
        monkeypatch.setattr(module, "PLACES", f"{url}/v1/search")
        monkeypatch.setattr(module, "FORECAST", f"{url}/v1/forecast")
        yield module


def ask(weather, **args):
    result = weather.call({"name": "forecast", "arguments": args})
    [part] = result["content"]
    return part["text"], result.get("isError", False)


def test_a_known_place(weather, service):
    text, failed = ask(weather, place="Porto", days=2)
    assert not failed
    assert text.splitlines() == [
        "Porto, Porto District, Portugal:",
        "2026-12-23: slight rain, 8 to 15 °C, precipitation 2.4 mm (chance 70%), wind up to 32 km/h",
        "2026-12-24: weather code 4, 0 to 13 °C, precipitation 0 mm, wind up to 9 km/h",
        "Weather data by Open-Meteo.com (https://open-meteo.com/, CC BY 4.0). Places from GeoNames.",
    ]
    (_, place), (_, forecast) = service.asked
    assert (place["name"], place["count"]) == ("Porto", "1")
    assert (forecast["latitude"], forecast["longitude"]) == ("41.15", "-8.61")
    assert (forecast["forecast_days"], forecast["timezone"]) == ("2", "auto")


def test_three_days_unless_told(weather, service):
    ask(weather, place="Porto")
    assert service.asked[1][1]["forecast_days"] == "3"


def test_an_unknown_place(weather, service):
    service.places = []
    text, failed = ask(weather, place="Nowhereville")
    assert failed
    assert "no place" in text
    assert len(service.asked) == 1


@pytest.mark.parametrize(
    "args", [{"days": 0}, {"days": 8}, {"days": "2"}, {"days": True}, {"place": " "}, {"place": 1}]
)
def test_days_out_of_range_and_no_place(weather, service, args):
    _, failed = ask(weather, **({"place": "Porto"} | args))
    assert failed
    assert service.asked == []


@pytest.mark.parametrize(("status", "raw"), [(503, b"busy"), (200, b"<html>"), (200, b"[]"), (200, b'{"results": 1}')])
def test_the_service_down(weather, service, status, raw):
    service.status, service.raw = status, raw
    text, failed = ask(weather, place="Porto")
    assert failed
    assert text == "The weather service does not answer now."


def test_a_forecast_with_holes(weather, service):
    service.daily = {"time": ["2026-12-23"], "temperature_2m_max": [None]}
    text, failed = ask(weather, place="Porto")
    assert not failed
    assert "2026-12-23: no data" in text


@pytest.mark.skipif(not sandbox_available(), reason="needs macOS's sandbox")
def test_it_is_a_module_klepa_takes(cfg_hosts):
    bundle = read_bundle(SHIPPED, forbidden_hosts=cfg_hosts)
    tools = pinned(bundle, asyncio.run(desk.list_tools(bundle)))
    assert list(tools) == ["forecast"]
    assert tools["forecast"]["class"] == "query"
    assert tokens(modules_part([described(bundle, tools)])) < 350  # with the lines that all modules share


@pytest.fixture
def cfg_hosts(make_config):
    return desk.forbidden_hosts(make_config())


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv builds the wheel")
def test_the_wheel_holds_the_shipped_modules(tmp_path):
    root = Path(__file__).parents[1]  # what uv built this checkout with is in its cache: nothing is fetched
    build = ["uv", "build", "--wheel", "--offline", "--no-config", "--out-dir", str(tmp_path), str(root)]
    subprocess.run(build, check=True, capture_output=True)
    [wheel] = tmp_path.glob("*.whl")
    names = set(zipfile.ZipFile(wheel).namelist())
    wanted = {f"klepa_core/modules/shipped/weather/{one}" for one in FILES}
    assert wanted <= names
    assert "klepa_core/CHANGELOG.md" in names  # what is new after an upgrade is told from it (#1267)
