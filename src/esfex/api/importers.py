"""Projects from other models' files.

:func:`import_pypsa` writes a PyPSA network (netCDF, HDF5 or a CSV
folder) as an ESFEX project (``.esfexp``) and returns what it imported:
the elements created, the carriers' ESFEX type and fuel, every element
left out or translated with a difference (by name, with a reason code),
the ESFEX settings it wrote and the options it used.

Where PyPSA and ESFEX differ and more than one translation is reasonable,
the choice is the user's: :class:`PypsaImportOptions` holds one field per
friction point (a mapping or a YAML/JSON file read by
:func:`load_options` works too). :func:`inspect_pypsa` says what a network
holds, which friction points concern it and its starting options, before
anything is written. The ``esfex import pypsa`` command and the Studio's
import window use the same three functions.

The project is built with the Studio's data model, as the Grid Builder
builds one, so PySide6 must be installed; like :mod:`esfex.api.grid`,
this module imports Qt (on first use), but needs no display.
"""

from __future__ import annotations

from esfex.io.pypsa_import import (
    ImportNote,
    PypsaImportError,
    PypsaImportOptions,
    PypsaImportReport,
    PypsaInspection,
    import_pypsa,
    inspect_pypsa,
    load_options,
)

__all__ = ["ImportNote", "PypsaImportError", "PypsaImportOptions", "PypsaImportReport",
           "PypsaInspection", "import_pypsa", "inspect_pypsa", "load_options"]
