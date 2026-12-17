"""The weather sources of the wind and solar availability profiles.

ESFEX names them ``open_meteo``, ``nasa_power`` and ``era5_atlite``, as
solarex does; windrex calls ERA5 through atlite ``era5``. Both packages
take a name they do not know for Open-Meteo, without a word, so a name is
checked and translated before it reaches them.
"""

from __future__ import annotations

SOURCES = ("open_meteo", "nasa_power", "era5_atlite")

# ESFEX's name -> windrex's, where they differ
_WINDREX = {"era5_atlite": "era5"}


def check_source(name: str) -> str:
    """*name* if it is a weather source, else a ValueError."""
    if name not in SOURCES:
        raise ValueError(f"Unknown weather source {name!r}: use one of {', '.join(SOURCES)}.")
    return name


def windrex_source(name: str) -> str:
    """The name windrex knows the source *name* by."""
    return _WINDREX.get(check_source(name), name)


def solarex_source(name: str) -> str:
    """The name solarex knows the source *name* by (ESFEX's own)."""
    return check_source(name)
