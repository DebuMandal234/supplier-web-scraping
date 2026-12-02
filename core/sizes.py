"""Bed sizes shown in the store with their UK size in feet, for every supplier:

    Small Single -> 2'6 Small Single        Double       -> 4'6 Double
    Single       -> 3'0 Single              King         -> 5'0 King
    Small Double -> 4'0 Small Double        Superking    -> 6'0 Superking

Only a variant value that IS one of these sizes (any upper/lower case; "King Size"/"Kingsize" = King,
"Super King"/"Super-King" = Superking) is renamed. Everything else (colours, "Double (4ft6)", "135cm", ...)
is left exactly as the supplier wrote it.
"""
import re

SIZES = {
    "small single": "2'6 Small Single",
    "single": "3'0 Single",
    "small double": "4'0 Small Double",
    "double": "4'6 Double",
    "king": "5'0 King",
    "king size": "5'0 King",
    "kingsize": "5'0 King",
    "superking": "6'0 Superking",
    "super king": "6'0 Superking",
    "super kingsize": "6'0 Superking",
    "super king size": "6'0 Superking",
}


def display_size(value):
    """'Double' -> "4'6 Double"; anything that is not exactly one of the sizes is returned unchanged."""
    key = re.sub(r"[\s_-]+", " ", str(value or "")).strip().lower()
    return SIZES.get(key, value)
