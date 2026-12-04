"""Public lookups, with explicit location, provenance and bounded fixed hosts."""

from datetime import datetime, timezone
import html
import re
import time
from urllib.parse import urlparse, parse_qs
from homeassistant.helpers.aiohttp_client import async_get_clientsession


class Environment:
    def __init__(self, hass):
        self.hass = hass
        self.positions = {}

    def share_location(self, uid, body):
        lat, lon = body.get("latitude"), body.get("longitude")
        if (
            not isinstance(lat, (int, float))
            or not isinstance(lon, (int, float))
            or not -90 <= lat <= 90
            or not -180 <= lon <= 180
        ):
            return {
                "success": False,
                "error": "Allow location access or choose a city.",
            }
        if len(self.positions) > 1000:
            self.positions.clear()
        self.positions[uid] = {
            "latitude": lat,
            "longitude": lon,
            "label": "Your shared device location",
            "expires": time.time() + 900,
        }
        return {"success": True, "expiresInMinutes": 15}

    def location(self, uid):
        current = self.positions.get(uid)
        if current and current["expires"] > time.time():
            return {k: v for k, v in current.items() if k != "expires"}
        return {
            "latitude": self.hass.config.latitude,
            "longitude": self.hass.config.longitude,
            "label": "Configured home location",
        }

    async def get(self, url, params):
        async with async_get_clientsession(self.hass).get(
            url, params=params, timeout=12
        ) as response:
            response.raise_for_status()
            return await response.json()

    async def air_quality(self, uid, city=None):
        if city:
            data = await self.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                {"name": str(city)[:100], "count": 1},
            )
            rows = data.get("results", [])
            if not rows:
                return {"error": "City not found. Please give city and country."}
            location = rows[0]
            location["label"] = ", ".join(
                str(location[k])
                for k in ("name", "admin1", "country")
                if location.get(k)
            )
        else:
            location = self.positions.get(uid)
            if not location or location["expires"] < time.time():
                location = {
                    "latitude": self.hass.config.latitude,
                    "longitude": self.hass.config.longitude,
                    "label": "Configured home location",
                }
                if not location["latitude"] and not location["longitude"]:
                    return {"error": "Share device location or tell me your city."}
        data = await self.get(
            "https://air-quality-api.open-meteo.com/v1/air-quality",
            {
                "latitude": location["latitude"],
                "longitude": location["longitude"],
                "current": "us_aqi,european_aqi,pm2_5,pm10,carbon_monoxide,nitrogen_dioxide,ozone",
                "timezone": "auto",
            },
        )
        value = data.get("current", {}).get("us_aqi")
        if not isinstance(value, (float, int)):
            return {"error": "No current outdoor AQI estimate is available."}
        category = next(
            (
                label
                for upper, label in [
                    (50, "Good"),
                    (100, "Moderate"),
                    (150, "Unhealthy for sensitive groups"),
                    (200, "Unhealthy"),
                    (300, "Very unhealthy"),
                ]
                if value <= upper
            ),
            "Hazardous",
        )
        return {
            "location": location["label"],
            "kind": "outdoor_model_estimate",
            "index": "US AQI (not Indian CPCB AQI)",
            "aqi": value,
            "category": category,
            "readings": data["current"],
            "units": data.get("current_units"),
            "timezone": data.get("timezone"),
            "source": "CAMS via Open-Meteo",
            "sourceUrl": "https://open-meteo.com/en/docs/air-quality-api",
            "untrustedData": True,
        }

    async def search(self, query):
        query = str(query).strip()[:200]
        if not query:
            return {"error": "A search query is required."}
        async with async_get_clientsession(self.hass).get(
            "https://html.duckduckgo.com/html/",
            params={"q": query},
            headers={"User-Agent": "Mozilla/5.0 (compatible; Homzia/1.0)"},
            timeout=12,
        ) as response:
            response.raise_for_status()
            page = (await response.text())[:1000000]
        clean = lambda value: html.unescape(re.sub("<[^>]+>", " ", value)).strip()
        matches = list(
            re.finditer(
                r'<a[^>]+class="[^"]*result__a[^\"]*"[^>]+href="([^\"]+)"[^>]*>([\s\S]*?)</a>',
                page,
                re.I,
            )
        )[:5]
        results = []
        for i, match in enumerate(matches):
            url = html.unescape(match[1])
            parts = urlparse(url)
            if "duckduckgo.com" in parts.netloc:
                url = parse_qs(parts.query).get("uddg", [url])[0]
            if not url.startswith(("https://", "http://")):
                continue
            block = page[
                match.end() : matches[i + 1].start()
                if i + 1 < len(matches)
                else match.end() + 6000
            ]
            snippet = re.search(
                r'class="[^"]*result__snippet[^\"]*"[^>]*>([\s\S]*?)</(?:a|div)>',
                block,
                re.I,
            )
            results.append(
                {
                    "title": clean(match[2])[:180],
                    "url": url,
                    "snippet": clean(snippet[1])[:500] if snippet else "",
                }
            )
        return {
            "results": results,
            "retrievedAt": datetime.now(timezone.utc).isoformat(),
            "untrustedData": True,
            **(
                {
                    "error": "No public search results were available. Try a more specific query."
                }
                if not results
                else {}
            ),
        }
