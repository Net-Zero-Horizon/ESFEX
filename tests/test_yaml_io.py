"""Projects are read and written with libyaml, as PyYAML's own code does."""

import contextlib
import gc
import io

import pytest
import yaml

from esfex.utils.yaml_io import read_yaml, write_yaml

DATA = {
    "name": "변전소 ñandú", "long": "word " * 60, "text": "line 1\nline 2\n",
    "strings": ["", "null", "1e3", "0o7", "yes", " lead", "a: b # c", "tab\there"],
    "numbers": [1, -0.0, 1e-300, 1e16, 0.1, float("inf")],
    "others": [True, None, [], {}, {1: 2}],
}


def test_a_project_survives_and_pyyaml_reads_the_same():
    out = io.StringIO()
    write_yaml(DATA, out)
    text = out.getvalue()
    assert read_yaml(text) == DATA == yaml.safe_load(text)
    assert list(read_yaml(text)) == list(DATA)


def test_libyaml_does_it_where_pyyaml_has_it():
    from esfex.utils import yaml_io
    if not yaml.__with_libyaml__:
        pytest.skip("PyYAML built without libyaml")
    assert yaml_io._Loader is yaml.CSafeLoader and yaml_io._Dumper is yaml.CDumper


def test_only_plain_data_is_read():
    with pytest.raises(yaml.YAMLError):
        read_yaml("!!python/object/apply:os.getcwd []")


@pytest.mark.parametrize("collecting", [True, False])
@pytest.mark.parametrize("text", ["a: 1", "a: [1"])
def test_the_garbage_collector_is_left_as_it_was(collecting, text):
    """It is off while a file is read, also when the file is not valid."""
    was = gc.isenabled()
    (gc.enable if collecting else gc.disable)()
    try:
        with contextlib.suppress(yaml.YAMLError):
            read_yaml(text)
        assert gc.isenabled() is collecting
    finally:
        (gc.enable if was else gc.disable)()
