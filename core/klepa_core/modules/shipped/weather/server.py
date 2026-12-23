"""The weather forecast for a place, from Open-Meteo.com: an MCP server on stdin and stdout, with Python's own library
only. It keeps nothing. Open-Meteo is free without a key for use that is not commercial, a home assistant among it; its
data is under CC BY 4.0, so each answer names it."""

import json
import sys
import urllib.parse
import urllib.request
from typing import Any

PLACES = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST = "https://api.open-meteo.com/v1/forecast"
SOURCE = "Weather data by Open-Meteo.com (https://open-meteo.com/, CC BY 4.0). Places from GeoNames."
SECONDS = 8  # for each of the two questions: Klepa waits 20 for the answer
MOST_BYTES = 200_000
DAILY = (
    "weather_code",
    "temperature_2m_max",
    "temperature_2m_min",
    "precipitation_sum",
    "precipitation_probability_max",
    "wind_speed_10m_max",
)
# WMO's codes, as Open-Meteo's documentation lists them
SKY = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "rime fog",
    51: "light drizzle", 53: "drizzle", 55: "dense drizzle", 56: "light freezing drizzle", 57: "freezing drizzle",
    61: "slight rain", 63: "rain", 65: "heavy rain", 66: "light freezing rain", 67: "heavy freezing rain",
    71: "slight snowfall", 73: "snowfall", 75: "heavy snowfall", 77: "snow grains",
    80: "slight rain showers", 81: "rain showers", 82: "violent rain showers", 85: "slight snow showers",
    86: "heavy snow showers", 95: "thunderstorm", 96: "thunderstorm with slight hail", 97: "heavy thunderstorm",
    99: "thunderstorm with heavy hail",
}  # fmt: skip
TOOLS = [
    {
        "name": "forecast",
        "description": "Weather by day. place: a town, best in English, with its country after a comma when there are "
        "several. days: 1 to 7 from today, 3 if left out.",
        "inputSchema": {
            "type": "object",
            "properties": {"place": {"type": "string"}, "days": {"type": "integer"}},
            "required": ["place"],
        },
    }
]


class Refused(Exception):
    """Its text is the answer."""


def ask(url: str, **query: object) -> Any:
    with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(query)}", timeout=SECONDS) as answer:
        return json.loads(answer.read(MOST_BYTES))


def forecast(place: object = None, days: object = 3) -> str:
    if not isinstance(place, str) or not place.strip():
        raise Refused("place must name a town.")
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 7:
        raise Refused("days must be a number from 1 to 7.")
    found = ask(PLACES, name=place.strip(), count=1, language="en", format="json").get("results") or []
    if not found:
        raise Refused("There is no place of this name. Try its English name, or a larger town near it.")
    where = found[0]
    names = [where[key] for key in ("name", "admin1", "country") if where.get(key)]
    daily = ask(
        FORECAST,
        latitude=where["latitude"],
        longitude=where["longitude"],
        daily=",".join(DAILY),
        forecast_days=days,
        timezone="auto",
    )["daily"]
    lines = [day(daily, at) for at in range(len(daily["time"]))]
    return "\n".join([", ".join(dict.fromkeys(names)) + ":", *lines, SOURCE])


def day(daily: dict[str, Any], at: int) -> str:
    code, high, low, wet, chance, wind = ((daily.get(name) or {at: None})[at] for name in DAILY)
    said = []
    if code is not None:
        said.append(SKY.get(int(code), f"weather code {int(code)}"))
    if low is not None and high is not None:
        said.append(f"{whole(low)} to {whole(high)} °C")
    if wet is not None:
        said.append(f"precipitation {wet:g} mm" + ("" if chance is None else f" (chance {whole(chance)}%)"))
    if wind is not None:
        said.append(f"wind up to {whole(wind)} km/h")
    return f"{daily['time'][at]}: {', '.join(said) or 'no data'}"


def whole(number: float) -> int:
    return round(number)


def call(params: dict[str, Any]) -> dict[str, Any]:
    """An answer to tools/call. What went wrong is said in words of its own, never in the service's."""
    try:
        if params["name"] != "forecast":
            raise Refused("There is no such tool.")
        return {"content": [{"type": "text", "text": forecast(**params.get("arguments", {}))}]}
    except Refused as refused:
        text = str(refused)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        text = "The weather service does not answer now."
    return {"content": [{"type": "text", "text": text}], "isError": True}


def main() -> None:
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message.get("method")
        answer: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "initialize":
            version = message["params"]["protocolVersion"]
            answer["result"] = {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "weather", "version": "0.1.0"},
            }
        elif method == "tools/list":
            answer["result"] = {"tools": TOOLS}
        elif method == "tools/call":
            answer["result"] = call(message["params"])
        else:
            answer["error"] = {"code": -32601, "message": "there is no such method"}
        print(json.dumps(answer), flush=True)


if __name__ == "__main__":
    main()
