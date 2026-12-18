"""The folders the MCP server may read and write: its roots.

They are set when the server starts (``esfex mcp --root DIR``, the folder it
starts in by default). The client's MCP "roots" are not used: the 2026-07-28
specification deprecates them (SEP-2577) in favour of server configuration.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Union

from esfex.api import ApiError


class PathOutsideRootError(Exception):
    """A path the server must not touch; ``error`` is its ``errors`` entry."""

    def __init__(self, error: ApiError):
        super().__init__(error.message)
        self.error = error


class Roots:
    """The server's roots, and the paths its tools receive resolved against them."""

    def __init__(self, dirs: Iterable[Union[str, Path]]):
        self.dirs = [Path(d).expanduser().resolve() for d in dirs]
        if not self.dirs:
            raise ValueError("The MCP server needs at least one root folder.")
        for d in self.dirs:
            if not d.is_dir():
                raise ValueError(f"Root {d} is not a folder.")

    @property
    def first(self) -> Path:
        """Where relative paths start, the jobs live and a run writes by default."""
        return self.dirs[0]

    def resolve(self, path: Union[str, Path], key: str = "") -> Path:
        """*path* made absolute (relative to the first root) with its links
        followed; :class:`PathOutsideRootError` when it is not under a root.

        *key* names the tool argument in the error.
        """
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = self.first / p
        p = p.resolve()
        if any(p == d or d in p.parents for d in self.dirs):
            return p
        raise PathOutsideRootError(ApiError(
            "path_outside_root", f"{path} is outside the folders this server may use.", key=key,
            fix="Use a path under " + ", ".join(str(d) for d in self.dirs)
                + " (the server's roots: esfex mcp --root DIR).",
        ))
