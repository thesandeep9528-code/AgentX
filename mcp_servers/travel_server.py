"""Travel tools backed by Google Flights through SerpApi, with optional Amadeus airline lookup."""

import re
from datetime import date as Date
from decimal import Decimal, InvalidOperation

from mcp.server.fastmcp import FastMCP

from config import load_settings
from .common import failure, request_json, success

mcp = FastMCP("AgentX Travel")
BASE_URL = "https://test.api.amadeus.com"
SERPAPI_URL = "https://serpapi.com/search.json"


def amadeus_get(path: str, params: dict):
    settings = load_settings()
    if not settings.amadeus_client_id or not settings.amadeus_client_secret:
        return None, failure("missing_credentials", "Configure AMADEUS_CLIENT_ID and AMADEUS_CLIENT_SECRET.")
    token, error = request_json("POST", BASE_URL + "/v1/security/oauth2/token", data={
        "grant_type": "client_credentials", "client_id": settings.amadeus_client_id,
        "client_secret": settings.amadeus_client_secret,
    })
    if error:
        return None, error
    if not isinstance(token, dict) or not token.get("access_token"):
        return None, failure("provider_error", "Amadeus did not return an access token.")
    return request_json("GET", BASE_URL + path, params=params,
                        headers={"Authorization": "Bearer " + token["access_token"]})


def _provider_failure(error):
    detail = error.get("error", {}) if isinstance(error, dict) else {}
    code = detail.get("code") if isinstance(detail, dict) else None
    message = detail.get("message", "") if isinstance(detail, dict) else ""
    if code == "http_error" and "429" in message:
        return failure("rate_limited", "SerpApi search limit reached. Check your plan or retry after its quota resets.")
    if code == "http_error" and any(status in message for status in ("401", "403")):
        return failure("provider_auth", "SerpApi rejected the configured credentials.")
    return failure("provider_error", "SerpApi flight search failed. Check provider status and account limits.")


@mcp.tool(structured_output=True, description="Search real Google Flights results through SerpApi for one adult using departure and arrival IATA codes and an outbound date. Returns provider prices, airlines, itinerary details, and any booking links or tokens returned by SerpApi in the flight_results array.")
def search_flights(origin: str, destination: str, date: str) -> dict[str, object]:
    origin, destination = origin.strip().upper(), destination.strip().upper()
    if not all(re.fullmatch(r"[A-Z]{3}", code) for code in (origin, destination)) or origin == destination:
        return failure("invalid_airport", "Provide distinct three-letter IATA airport or city codes.")
    try:
        travel_date = Date.fromisoformat(date)
        if travel_date.isoformat() != date or travel_date < Date.today():
            raise ValueError
    except ValueError:
        return failure("invalid_date", "Use a valid YYYY-MM-DD date today or later.")
    key = load_settings().serpapi_key
    if not key:
        return failure("missing_credentials", "Configure SERPAPI_KEY to enable Google Flights search.")
    data, error = request_json("GET", SERPAPI_URL, params={
        "engine": "google_flights", "departure_id": origin, "arrival_id": destination,
        "outbound_date": date, "type": 2, "adults": 1, "currency": "USD", "hl": "en", "api_key": key,
    })
    if error:
        return _provider_failure(error)
    provider_error = data.get("error")
    if provider_error:
        safe_error = str(provider_error).casefold()
        if any(marker in safe_error for marker in ("limit", "quota", "out of searches", "run out")):
            return failure("rate_limited", "SerpApi search limit reached. Check your plan or retry after its quota resets.")
        if any(marker in safe_error for marker in ("api key", "unauthorized", "authentication")):
            return failure("provider_auth", "SerpApi rejected the configured credentials.")
        return failure("provider_error", "SerpApi could not complete the flight search.")

    parameters = data.get("search_parameters", {})
    currency = parameters.get("currency", "USD") if isinstance(parameters, dict) else "USD"
    flight_results = []
    for group in ("best_flights", "other_flights"):
        offers = data.get(group, [])
        if not isinstance(offers, list):
            continue
        for offer in offers:
            if isinstance(offer, dict):
                result = dict(offer)
                result["result_group"] = group
                result.setdefault("currency", currency)
                flight_results.append(result)
    return success(flight_results=flight_results, currency=currency,
                   price_insights=data.get("price_insights"), environment="google_flights_serpapi")


@mcp.tool(structured_output=True, description="Compare supplied Google Flights or Amadeus offers by total price within each currency.")
def compare_flights(flight_results: list[dict]) -> dict[str, object]:
    groups = {}
    try:
        for offer in flight_results:
            price = offer["price"]
            if isinstance(price, dict):
                currency = price["currency"]
                amount = Decimal(str(price["total"]))
            else:
                currency = offer["currency"]
                amount = Decimal(str(price))
            if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency) or not amount.is_finite() or amount < 0:
                raise ValueError
            groups.setdefault(currency, []).append((amount, offer))
        return success(comparisons={currency: [offer for _, offer in sorted(items, key=lambda x: x[0])]
                                    for currency, items in groups.items()})
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return failure("invalid_offers", "Each offer must contain a valid price.total and price.currency.")


@mcp.tool(structured_output=True, description="Look up airline details by two-character IATA airline code in Amadeus.")
def get_airline_details(airline: str) -> dict[str, object]:
    code = airline.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{2}", code):
        return failure("invalid_airline", "Provide a two-character IATA airline code.")
    data, error = amadeus_get("/v1/reference-data/airlines", {"airlineCodes": code})
    if error:
        return error
    return success(airlines=data.get("data", []), environment="amadeus_test")


if __name__ == "__main__":
    mcp.run(transport="stdio")
