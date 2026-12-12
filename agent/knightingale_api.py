"""
Where Klarra reads and writes Knightingale's records: the Knightingale app's Data API on Vercel.

Bubble is gone (switch-over 22 Nov). The app serves a Bubble-shaped Data API over its own Supabase
tables at /api/1.1/obj/<type>, so Klarra's calls keep the same shape, but they go to the app on
Vercel, never to Bubble. Every module imports BASE and headers() from here: nothing else should
hold an API address.

  KNIGHTINGALE_API_BASE   optional; defaults to the app's Vercel address (it can never resolve to Bubble)
  KNIGHTINGALE_API_TOKEN  a token from the app's DATA_API_TOKENS (Vercel). BUBBLE_API_TOKEN is still read
                          as a fallback so services keep running until the variable is renamed.
"""
import os

DEFAULT_BASE = "https://knightingale.vercel.app/api/1.1/obj"

BASE = (os.environ.get("KNIGHTINGALE_API_BASE") or DEFAULT_BASE).rstrip("/")
if "bubble" in BASE.lower() or "version-test" in BASE.lower():
    raise RuntimeError(f"KNIGHTINGALE_API_BASE points at Bubble ({BASE}); Klarra only talks to the Knightingale app")


def token() -> str:
    t = (os.environ.get("KNIGHTINGALE_API_TOKEN") or os.environ.get("BUBBLE_API_TOKEN") or "").strip()
    if not t:
        raise RuntimeError("KNIGHTINGALE_API_TOKEN is not set")
    return t


def headers() -> dict:
    return {"Authorization": f"Bearer {token()}"}
