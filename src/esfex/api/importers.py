"""Projects from other models' files.

:func:`import_pypsa` writes a PyPSA network (netCDF, HDF5 or a CSV
folder) as an ESFEX project (``.esfexp``) and returns what it imported:
the elements created, the carriers' ESFEX type and fuel, every element
left out or translated with a difference (by name, with a reason code),
the ESFEX settings it wrote and the options it used; :func:`load_network`
reads the network once for both (``network=``).
:func:`import_osemosys` does the same for an OSeMOSYS model (a MathProg
data file, a CSV folder or an Excel workbook, read by otoole).

Where the other model and ESFEX differ and more than one translation is
reasonable, the choice is the user's: :class:`PypsaImportOptions` and
:class:`OsemosysImportOptions` hold one field per friction point (a
mapping or a YAML/JSON file read by :func:`load_options` or
:func:`load_osemosys_options` works too). :func:`inspect_pypsa` and
:func:`inspect_osemosys` say what a model holds, which friction points
concern it and its starting options, before anything is written. The
``esfex import`` commands and the Studio's import windows use the same
functions.

The project is built with the Studio's data model, as the Grid Builder
builds one, so PySide6 must be installed; like :mod:`esfex.api.grid`,
this module imports Qt (on first use), but needs no display.
"""

from __future__ import annotations

from esfex.io.osemosys_import import (
    OsemosysImportError,
    OsemosysImportOptions,
    OsemosysImportReport,
    OsemosysInspection,
    import_osemosys,
    inspect_osemosys,
)
from esfex.io.osemosys_import import load_options as load_osemosys_options
from esfex.io.pypsa_import import (
    ImportNote,
    PypsaImportError,
    PypsaImportOptions,
    PypsaImportReport,
    PypsaInspection,
    import_pypsa,
    inspect_pypsa,
    load_network,
    load_options,
)

__all__ = ["ImportNote", "OsemosysImportError", "OsemosysImportOptions",
           "OsemosysImportReport", "OsemosysInspection", "PypsaImportError",
           "PypsaImportOptions", "PypsaImportReport", "PypsaInspection", "import_osemosys",
           "import_pypsa", "inspect_osemosys", "inspect_pypsa", "load_network",
           "load_options", "load_osemosys_options"]
