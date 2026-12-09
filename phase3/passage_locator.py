"""Opt-in passage evidence and local retention of exact UTF-8 snapshots."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import InitVar, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from phase3.datamodel.evidence import (
    Evidence,
    SourceLocator,
    make_evidence_id,
    make_quote_sha256,
)

MAX_DOCUMENT_BYTES = 16 * 1024 * 1024
MAX_PASSAGE_CHARS = 64 * 1024
MAX_PROVENANCE_BYTES = 8 * 1024
_ID_PREFIX = "utf8-text-v1:sha256:"
_DOCUMENT_ID = re.compile(re.escape(_ID_PREFIX) + r"([0-9a-f]{64})")
_PROVENANCE_DIGEST = "snapshot_provenance_sha256"
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _passage_evidence_id(locator: SourceLocator, raw_value: str) -> str:
    passage_ref = f"{locator.document_id}:{locator.char_start}:{locator.char_end}"
    return make_evidence_id("plain_text", passage_ref, raw_value)


@dataclass(frozen=True)
class PlainTextDocument:
    """The exact bytes decoded as strict UTF-8, with no text transformations.

    ``utf8-text-v1:sha256:<digest>`` identifies both the representation
    version and the original bytes. Newline sequences, a BOM, and Unicode
    composition are preserved. Offsets count Unicode code points from the
    start of the whole text, with an inclusive start and exclusive end.
    Section is an advisory caller-supplied label. Plain text has no pages
    or passage URLs in this adapter.
    """

    content: InitVar[bytes]
    text: str = field(init=False, repr=False)
    document_id: str = field(init=False)

    def __post_init__(self, content: bytes) -> None:
        if not isinstance(content, bytes):
            raise TypeError("PlainTextDocument requires immutable bytes")
        if len(content) > MAX_DOCUMENT_BYTES:
            raise ValueError("Document exceeds the UTF-8 snapshot byte limit")
        object.__setattr__(self, "text", content.decode("utf-8"))
        digest = hashlib.sha256(content).hexdigest()
        object.__setattr__(self, "document_id", _ID_PREFIX + digest)

    def _passage(self, start: int | None, end: int | None) -> str:
        if type(start) is not int or type(end) is not int:
            raise ValueError("Passage requires integer start and end offsets")
        if not 0 <= start < end <= len(self.text):
            raise ValueError("Passage offsets must satisfy 0 <= start < end <= document length")
        if end - start > MAX_PASSAGE_CHARS:
            raise ValueError("Passage exceeds the code point limit")
        passage = self.text[start:end]
        if not passage.strip():
            raise ValueError("Passage must contain non-whitespace text")
        return passage

    def locate(self, start: int, end: int, *, section: str = "") -> SourceLocator:
        """Build a citation for the exact range the caller selected."""
        if not isinstance(section, str):
            raise ValueError("Passage section must be a text label")
        return SourceLocator(
            document_id=self.document_id,
            section=section,
            char_start=start,
            char_end=end,
            quote_sha256=make_quote_sha256(self._passage(start, end)),
        )

    def resolve(self, locator: SourceLocator | None) -> str:
        """Return the original slice after verifying the document and quote."""
        if locator is None or not locator.document_id or not locator.quote_sha256:
            raise ValueError("Passage requires a locator with a document ID and quote hash")
        if locator.document_id != self.document_id:
            raise ValueError("Passage document ID does not match this text snapshot")
        if locator.page is not None:
            raise ValueError("Plain-text passage locators do not support page numbers")
        if locator.source_url != "":
            raise ValueError("Plain-text passage locators do not support source URLs")
        passage = self._passage(locator.char_start, locator.char_end)
        if make_quote_sha256(passage) != locator.quote_sha256:
            raise ValueError("Passage quote hash does not match the selected text")
        return passage

    def make_evidence(
        self,
        start: int,
        end: int,
        *,
        source_ref: str,
        raw_value: str,
        description: str,
        timestamp: datetime,
        section: str = "",
    ) -> Evidence:
        """Attach a passage to a caller-supplied value and its source reference."""
        if not isinstance(source_ref, str) or not source_ref.strip():
            raise ValueError("Passage evidence requires a source reference")
        locator = self.locate(start, end, section=section)
        return Evidence(
            evidence_id=_passage_evidence_id(locator, raw_value),
            source_type="plain_text",
            source_ref=source_ref,
            raw_value=raw_value,
            description=description,
            timestamp=timestamp,
            locator=locator,
        )


class SnapshotIntegrityError(ValueError):
    """The local archive or persisted evidence failed an integrity check."""


@dataclass(frozen=True)
class ResolvedPassage:
    """Exact passage and the intake provenance bound to the evidence."""

    text: str
    provenance: dict[str, str]


def _snapshot_name(document_id: str) -> str:
    match = _DOCUMENT_ID.fullmatch(document_id) if isinstance(document_id, str) else None
    if match is None:
        raise ValueError("Unsupported or malformed snapshot document ID")
    return match[1] + ".snapshot"


def _provenance_json(provenance: Mapping[str, str]) -> bytes:
    fields: dict[str, str] = {}
    minimum_size = 2  # Object braces.
    for key, value in provenance.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError("Snapshot provenance must contain text keys and values")
        # Each character needs at least one byte, plus the quotes, colon and separator.
        minimum_size += len(key) + len(value) + 5 + bool(fields)
        if minimum_size > MAX_PROVENANCE_BYTES:
            raise ValueError("Snapshot provenance exceeds the JSON byte limit")
        fields[key] = value
    if not fields.get("source_ref", "").strip():
        raise ValueError("Snapshot provenance requires a source reference")
    data = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode("ascii")
    if len(data) > MAX_PROVENANCE_BYTES:
        raise ValueError("Snapshot provenance exceeds the JSON byte limit")
    return data


def _provenance_digest(document_id: str, data: bytes) -> str:
    return hashlib.sha256(document_id.encode("ascii") + b"\n" + data).hexdigest()


class DocumentSnapshotStore:
    """A local archive rooted at an explicitly selected private directory.

    Each immutable entry holds a bounded provenance header and the original
    bytes. Intake records provenance, and the resolver checks its binding.
    Source references are data and are never opened or fetched.
    """

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)
        if self._root.anchor != "/" or len(self._root.parts) < 2 or ".." in self._root.parts:
            raise ValueError("Snapshot archive requires an absolute directory without traversal")

    @contextmanager
    def _directory(self) -> Iterator[int]:
        directory = os.open("/", _DIRECTORY_FLAGS)
        try:
            for component in self._root.parts[1:]:
                try:
                    child = os.open(component, _DIRECTORY_FLAGS, dir_fd=directory)
                except OSError as exc:
                    raise SnapshotIntegrityError("Snapshot archive directory is unavailable or unsafe") from exc
                os.close(directory)
                directory = child
            info = os.fstat(directory)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise SnapshotIntegrityError("Snapshot archive directory must be owned by the caller and mode 0700")
            yield directory
        finally:
            os.close(directory)

    @staticmethod
    def _read(directory: int, document_id: str) -> tuple[PlainTextDocument, dict[str, str], str]:
        name = _snapshot_name(document_id)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"Snapshot is missing for {document_id}") from exc
        except OSError as exc:
            raise SnapshotIntegrityError(f"Snapshot cannot be safely opened for {document_id}") from exc
        with os.fdopen(fd, "rb") as entry:
            info = os.fstat(entry.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o400
            ):
                raise SnapshotIntegrityError("Snapshot must be a private, read-only regular file")
            header = entry.readline(MAX_PROVENANCE_BYTES + 67)
            digest, separator, data = header[:-1].partition(b" ")
            expected = _provenance_digest(document_id, data)
            if not header.endswith(b"\n") or not separator or digest != expected.encode("ascii"):
                raise SnapshotIntegrityError("Snapshot provenance header failed integrity verification")
            try:
                provenance = json.loads(data)
                if not isinstance(provenance, dict) or _provenance_json(provenance) != data:
                    raise ValueError("Noncanonical snapshot provenance")
                document = PlainTextDocument(entry.read(MAX_DOCUMENT_BYTES + 1))
            except (ValueError, RecursionError) as exc:
                raise SnapshotIntegrityError("Snapshot contains invalid provenance or UTF-8 content") from exc
            if document.document_id != document_id:
                raise SnapshotIntegrityError("Snapshot content does not match its document ID")
        return document, provenance, expected

    def retain(self, content: bytes, *, provenance: Mapping[str, str]) -> PlainTextDocument:
        """Publish a complete entry once. Repeated identical intake is idempotent."""
        document = PlainTextDocument(content)
        name = _snapshot_name(document.document_id)
        data = _provenance_json(provenance)
        digest = _provenance_digest(document.document_id, data)
        with self._directory() as directory:
            temporary = ".intake-" + uuid4().hex
            fd = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600, dir_fd=directory,
            )
            try:
                with os.fdopen(fd, "wb") as entry:
                    entry.write(digest.encode("ascii") + b" " + data + b"\n")
                    entry.write(content)
                    entry.flush()
                    os.fchmod(entry.fileno(), 0o400)
                    os.fsync(entry.fileno())
                try:
                    os.link(
                        temporary, name, src_dir_fd=directory, dst_dir_fd=directory,
                        follow_symlinks=False,
                    )
                except FileExistsError:
                    _, _, existing = self._read(directory, document.document_id)
                    if existing != digest:
                        raise SnapshotIntegrityError("Snapshot already has different retained provenance")
                os.fsync(directory)
            finally:
                os.unlink(temporary, dir_fd=directory)
        return document

    def make_evidence(
        self, document_id: str, start: int, end: int, *, raw_value: str,
        description: str, timestamp: datetime, section: str = "",
    ) -> Evidence:
        """Issue evidence with the source reference and provenance pin from intake."""
        with self._directory() as directory:
            document, provenance, digest = self._read(directory, document_id)
        evidence = document.make_evidence(
            start, end, source_ref=provenance["source_ref"], raw_value=raw_value,
            description=description, timestamp=timestamp, section=section,
        )
        return replace(evidence, metadata={_PROVENANCE_DIGEST: digest})

    def resolve(self, locator: SourceLocator | None) -> str:
        """Verify an archived locator and return the exact excerpt."""
        if locator is None:
            raise ValueError("Passage requires a snapshot locator")
        with self._directory() as directory:
            document, _, _ = self._read(directory, locator.document_id)
        return document.resolve(locator)

    def resolve_evidence(self, evidence: Evidence) -> ResolvedPassage:
        """Verify reloaded archive-backed evidence and return its bound provenance."""
        if evidence.locator is None or evidence.source_type != "plain_text":
            raise SnapshotIntegrityError("Evidence requires a plain-text snapshot locator")
        locator = evidence.locator
        with self._directory() as directory:
            document, provenance, digest = self._read(directory, locator.document_id)
        if (
            evidence.source_ref != provenance["source_ref"]
            or evidence.metadata.get(_PROVENANCE_DIGEST) != digest
        ):
            raise SnapshotIntegrityError("Evidence does not match retained snapshot provenance")
        passage = document.resolve(locator)
        if evidence.evidence_id != _passage_evidence_id(locator, evidence.raw_value):
            raise SnapshotIntegrityError("Evidence ID does not match the resolved document range and value")
        return ResolvedPassage(passage, provenance)
