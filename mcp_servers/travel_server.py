"""Travel tools backed by Amadeus Self-Service APIs."""

import re
from datetime import date as Date
from decimal import Decimal, InvalidOperation

from mcp.server.fastmcp import FastMCP

from config import load_settings
from .common import failure, request_json, success

mcp = FastMCP("AgentX Travel")
BASE_URL = "https://test.api.amadeus.com"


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


@mcp.tool(structured_output=True, description="Search Amadeus test flight offers for one adult on a future date using IATA codes.")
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
    data, error = amadeus_get("/v2/shopping/flight-offers", {
        "originLocationCode": origin, "destinationLocationCode": destination,
        "departureDate": date, "adults": 1, "max": 20,
    })
    if error:
        return error
    return success(flight_results=data.get("data", []), dictionaries=data.get("dictionaries", {}),
                   environment="amadeus_test")


@mcp.tool(structured_output=True, description="Compare supplied Amadeus flight offers by total price within each currency.")
def compare_flights(flight_results: list[dict]) -> dict[str, object]:
    groups = {}
    try:
        for offer in flight_results:
            price = offer["price"]
            currency = price["currency"]
            amount = Decimal(str(price["total"]))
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
