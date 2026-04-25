"""
NexusBridge — Live FX Rate Module
Fetches real USD/INR rate from ExchangeRate-API.
Caches for 30 seconds to avoid hammering the API.
Falls back to last known rate if API is down.
"""
 
import os
import time
import logging
import requests
from decimal import Decimal
from dotenv import load_dotenv
 
load_dotenv()
 
logger = logging.getLogger(__name__)
 
API_KEY    = os.environ.get("EXCHANGE_RATE_API_KEY", "")
API_URL    = f"https://v6.exchangerate-api.com/v6/{API_KEY}/pair/USD/INR"
CACHE_TTL  = 30   # seconds
FALLBACK   = Decimal("84.20")
 
# Cache state
_cached_rate: Decimal = FALLBACK
_cached_at:   float   = 0.0
 
 
def get_usd_inr_rate() -> Decimal:
    """
    Returns live USD/INR rate.
    Cached for 30 seconds. Falls back to last known rate on failure.
    """
    global _cached_rate, _cached_at
 
    now = time.time()
    if now - _cached_at < CACHE_TTL:
        return _cached_rate
 
    if not API_KEY:
        logger.warning("No EXCHANGE_RATE_API_KEY set — using fallback rate")
        return _cached_rate
 
    try:
        resp = requests.get(API_URL, timeout=3)
        data = resp.json()
 
        if data.get("result") == "success":
            rate = Decimal(str(data["conversion_rate"])).quantize(Decimal("0.0001"))
            _cached_rate = rate
            _cached_at   = now
            logger.info(f"FX rate refreshed: 1 USD = {rate} INR")
            return rate
        else:
            logger.error(f"FX API error: {data.get('error-type', 'unknown')}")
            return _cached_rate
 
    except Exception as e:
        logger.error(f"FX fetch failed: {e} — using last rate {_cached_rate}")
        return _cached_rate
 
 
def get_rate_info() -> dict:
    """Returns rate + metadata for the dashboard."""
    rate = get_usd_inr_rate()
    age  = time.time() - _cached_at
    return {
        "usd_inr":    float(rate),
        "source":     "ExchangeRate-API" if API_KEY else "fallback",
        "cache_age_s": round(age, 1),
        "live":       API_KEY != "" and age < CACHE_TTL,
    }
 