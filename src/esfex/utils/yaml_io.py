"""Reading and writing YAML with libyaml.

PyYAML's own parser and emitter are Python code, several times slower than
libyaml, which its wheels carry: the project of a large network is a file of
tens of megabytes that every Grid Builder step reads and writes. Without
libyaml (a PyYAML built from source without it) PyYAML's own do the same work.
"""

import gc
from typing import Any, TextIO, Union

import yaml

_Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_Dumper = getattr(yaml, "CDumper", yaml.Dumper)


def read_yaml(stream: Union[str, TextIO]) -> Any:
    """``yaml.safe_load``.

    Python's garbage collector is off meanwhile. It runs each time some
    number of objects were made and goes over those alive, and a large file
    makes hundreds of thousands that all stay: half of the time to read one.
    """
    collecting = gc.isenabled()
    gc.disable()
    try:
        return yaml.load(stream, Loader=_Loader)
    finally:
        if collecting:
            gc.enable()


def write_yaml(data: Any, stream: TextIO, sort_keys: bool = False) -> None:
    """``yaml.dump`` in block style, keys in their own order."""
    yaml.dump(data, stream, Dumper=_Dumper, default_flow_style=False, sort_keys=sort_keys)
