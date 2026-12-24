"""The weather sources of the wind and solar profiles (windrex's and solarex's)
and the download that all the places of a profile share."""

from __future__ import annotations

from typing import Iterable

from windrex.data.sources import SOURCES, check_source

__all__ = ["SOURCES", "check_source", "download_shared", "source_label"]


def source_label(name: str) -> str:
    """Translated name of the source *name*."""
    from esfex.visualization.i18n import tr

    return tr(f"weather_sources.{name}")


def download_shared(
    source: str, year: int,
    solar: Iterable[tuple[float, float]] = (), wind: Iterable[tuple[float, float]] = (),
) -> None:
    """Bring at once what the ``(lat, lon)`` places share in *source*. Copernicus
    takes minutes to hours to answer, so it gets one request for the box of all
    the solar places and one for the wind ones; the other sources answer place
    by place, and nothing is done."""
    if source != "era5_atlite":
        return
    if solar := list(solar):
        from solarex.data.era5 import download_era5
        download_era5(solar, year)
    if wind := list(wind):
        from windrex.data.era5 import download_era5
        download_era5(wind, year)
