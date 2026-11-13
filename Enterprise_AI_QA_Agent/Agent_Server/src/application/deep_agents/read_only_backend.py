from __future__ import annotations

import codecs
import logging
from pathlib import Path, PurePosixPath
from typing import Any


logger = logging.getLogger(__name__)


def build_read_only_filesystem_backend(
    root: Path,
    *,
    max_file_size_mb: int,
    max_output_chars: int = 120000,
    read_denied_paths: tuple[str, ...] = (),
) -> Any:
    """Build the official filesystem backend with bounded text reads.

    No upstream counterpart (checked: local Deep Agents 0.7.13 backend API and
    project-cached Deep Agents backend docs): ``max_file_size_mb`` is applied by
    the upstream Python grep fallback, but ripgrep and ``read`` can still load
    an oversized file. The subclass bounds those reads and enforces the same
    server-side deny policy at upstream's resolved-path boundaries; virtual-root
    containment, file traversal and the BackendProtocol remain upstream.
    """
    from deepagents.backends import FilesystemBackend
    from deepagents.backends.protocol import ReadResult
    from wcmatch import glob as wcglob

    max_bytes = max(1, int(max_file_size_mb)) * 1024 * 1024
    bounded_output_chars = max(1000, int(max_output_chars))
    # No upstream counterpart (checked: pinned 0.7.13 _check_fs_permission,
    # _resolve_path, _to_virtual_path and Python search): middleware matches
    # only requested paths and omits dot directories. Apply its same patterns
    # to lexical and canonical ancestors, including hidden names, before read
    # or discovery. Do not duplicate ls/glob/grep implementations or mutate SDK.
    denied_matcher = wcglob.compile(read_denied_paths,
        flags=wcglob.BRACE | wcglob.GLOBSTAR | wcglob.DOTGLOB) if read_denied_paths else None

    class BoundedFilesystemBackend(FilesystemBackend):
        def _read_permission_denied(self, requested: Path, resolved: Path) -> bool:
            if denied_matcher is None:
                return False
            for boundary, candidate in (("requested", requested), ("resolved", resolved)):
                virtual = PurePosixPath("/" + candidate.relative_to(self.cwd).as_posix())
                if any(denied_matcher.match(str(path)) for path in (virtual, *virtual.parents)):
                    logger.info("framework_filesystem_read_denied", extra={"filesystem_boundary": boundary})
                    return True
            return False

        def _resolve_path(self, key: str) -> Path:
            resolved = super()._resolve_path(key)
            if self._read_permission_denied(self.cwd / key.lstrip("/"), resolved):
                # OSError is surfaced by each upstream direct tool entry.
                raise PermissionError(f"permission denied for read on {key}")
            return resolved

        def _to_virtual_path(self, path: Path) -> str:
            virtual = super()._to_virtual_path(path)
            if self._read_permission_denied(path, self.cwd / virtual.lstrip("/")):
                # Upstream discovery skips ValueError before emitting a path;
                # its Python grep also performs this check before opening it.
                raise ValueError("permission denied for read")
            return virtual

        def _ripgrep_search(self, pattern, base_path, glob, max_count):
            # Force the upstream bounded Python search instead of an unbounded
            # ripgrep result.  Its implementation skips files over the same
            # max_file_size_bytes threshold.
            return None, False

        def read(self, file_path: str, offset: int = 0, limit: int = 2000):
            try:
                resolved = self._resolve_path(file_path)
                if resolved.is_file() and resolved.stat().st_size > max_bytes:
                    return ReadResult(
                        error=(
                            f"File '{file_path}' exceeds the DA-E2 read limit "
                            f"of {max_bytes} bytes."
                        )
                    )
                if resolved.is_file():
                    sample_limit = min(max_bytes, 65536)
                    with resolved.open("rb") as handle:
                        sample = handle.read(sample_limit)
                    if b"\x00" in sample:
                        logger.info("framework_filesystem_sample_rejected", extra={"filesystem_boundary": "nul_sample"})
                        return ReadResult(
                            error=f"Binary file reads are not enabled for '{file_path}'."
                        )
                    try:
                        # A bounded sample can end within a valid code point.
                        # Only a short read proves EOF; upstream still strictly
                        # decodes the full text and owns line pagination.
                        codecs.getincrementaldecoder("utf-8")(errors="strict").decode(
                            sample, final=len(sample) < sample_limit)
                    except UnicodeDecodeError:
                        logger.info("framework_filesystem_sample_rejected", extra={"filesystem_boundary": "invalid_utf8_sample"})
                        return ReadResult(
                            error=f"Binary file reads are not enabled for '{file_path}'."
                        )
            except (OSError, RuntimeError, ValueError) as exc:
                return ReadResult(error=f"Error reading file '{file_path}': {exc}")
            result = super().read(file_path, offset, limit)
            if (
                result.error is None
                and result.file_data is not None
                and result.file_data.get("encoding") == "utf-8"
                and len(result.file_data.get("content") or "") > bounded_output_chars
            ):
                return ReadResult(
                    error=(
                        f"Read window for '{file_path}' exceeds the DA-E2 output limit "
                        f"of {bounded_output_chars} characters; narrow the line range "
                        "or locate content with grep first."
                    )
                )
            return result

    return BoundedFilesystemBackend(
        root_dir=root,
        virtual_mode=True,
        max_file_size_mb=max(1, int(max_file_size_mb)),
    )
