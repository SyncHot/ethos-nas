"""Downloads — .nzb (Newzbin XML) parsing for queued Usenet tasks (#506).

An ``.nzb`` file is an index of NNTP articles: ``<file>`` elements carry the
post subject and groups, each with ``<segments>`` listing every part
(``bytes`` / ``number`` / message-id text). The Download Station treats NZB as
a first-class task type; this module is the core-side parser so the queue can
accept ``.nzb`` uploads exactly like it accepts ``.torrent`` (bencode) files.

Scope (#506): parse + validate + queue metadata only. There is no NNTP client
yet — a queued ``kind="nzb"`` task surfaces ``NNTP_NOT_IMPLEMENTED`` instead of
downloading (the news-server client lands in a follow-up ticket, split of
ethos-packages#235). The full segment list stays on the task (persisted with
``downloads_tasks.json``) for that future client; ``_public`` exposes only the
per-file summary.

Parsing is stdlib-only (``xml.etree.ElementTree``) with hard limits so an
upload cannot exhaust memory: payload size, file count and segment counts are
capped, and DTD/ENTITY declarations are rejected outright (nzb 1.0 needs no
DOCTYPE — the rejection also blocks entity-expansion / XXE style payloads).
"""

import logging
import xml.etree.ElementTree as ET

logger = logging.getLogger("ethos-nas.services.download_nzb")

# Hard limits (#506) — generous for real posts, small enough that a malformed
# or hostile upload cannot grow the task store without bound.
MAX_PAYLOAD_BYTES = 8 * 1024 * 1024  # 8 MiB of .nzb XML
MAX_FILES = 200  # <file> entries per .nzb
MAX_SEGMENTS_PER_FILE = 5000
MAX_TOTAL_SEGMENTS = 20000

# Shown on a queued kind="nzb" task: the pump refuses to feed a metadata-only
# task to the HTTP engine (same readable-message pattern as the torrent /
# streaming ENGINE_MISSING notices).
NNTP_NOT_IMPLEMENTED = (
    "NNTP downloading is not implemented yet — the .nzb task was queued with "
    "its file/segment metadata; the news-server client arrives in a follow-up release."
)


class NzbParseError(ValueError):
    """The payload is not a usable .nzb index (message is user-facing)."""


def _local(tag: str) -> str:
    """Local name of an element tag, dropping any ``{namespace}`` prefix."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _int_attr(elem: ET.Element, name: str, *, required: bool = False, default: int = 0) -> int:
    """Read an integer attribute; ``required`` raises with element context."""
    raw = elem.get(name)
    if raw is None or str(raw).strip() == "":
        if required:
            raise NzbParseError(f"<{_local(elem.tag)}> is missing the '{name}' attribute")
        return default
    try:
        return int(str(raw).strip())
    except ValueError as exc:
        raise NzbParseError(f"<{_local(elem.tag)} '{name}'> is not a number: {str(raw)[:40]!r}") from exc


def parse_nzb(data: bytes) -> dict:
    """Parse an .nzb payload → ``{files, file_count, segment_count, total_bytes}``.

    Each entry of ``files`` is ``{name, groups, segments, size}`` where a
    segment is ``{bytes, number, message_id}`` (nzb 1.0 schema). Namespaced
    and non-namespaced documents are both accepted (generators differ).

    Raises:
        NzbParseError: oversized payload, DTD/ENTITY declaration, malformed
            XML, wrong root element, no ``<file>`` entries, or a limit /
            structure violation. The message names the offending file/segment
            so the router can report it per upload without aborting the batch.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise NzbParseError("payload must be bytes")
    if len(data) > MAX_PAYLOAD_BYTES:
        raise NzbParseError(f".nzb file is larger than {MAX_PAYLOAD_BYTES // (1024 * 1024)} MiB")
    # nzb 1.0 never needs a DOCTYPE; rejecting it up front also blocks
    # entity-expansion (billion laughs) and external-entity payloads before
    # the parser sees them.
    head = bytes(data[:4096]).upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise NzbParseError("DTD/ENTITY declarations are not allowed in .nzb files")

    try:
        root = ET.fromstring(bytes(data))
    except ET.ParseError as exc:
        raise NzbParseError(f"not valid XML: {exc}") from exc
    if _local(root.tag) != "nzb":
        raise NzbParseError(f"unexpected root element <{_local(root.tag)}>, expected <nzb>")

    files: list[dict] = []
    total_segments = 0
    for elem in root.iter():
        if _local(elem.tag) != "file":
            continue
        if len(files) >= MAX_FILES:
            raise NzbParseError(f".nzb has more than {MAX_FILES} <file> entries")
        subject = str(elem.get("subject") or "").strip()
        groups = [g for g in str(elem.get("groups") or "").split() if g]
        segments_node = next((c for c in elem if _local(c.tag) == "segments"), None)
        if segments_node is None:
            raise NzbParseError(f"<file '{subject or len(files) + 1}'> has no <segments> element")
        segments: list[dict] = []
        for seg in segments_node:
            if _local(seg.tag) != "segment":
                continue
            if len(segments) >= MAX_SEGMENTS_PER_FILE:
                raise NzbParseError(
                    f"<file '{subject or len(files) + 1}'> has more than {MAX_SEGMENTS_PER_FILE} <segment> entries"
                )
            size = _int_attr(seg, "bytes", required=True)
            if size < 0:
                raise NzbParseError(f"<file '{subject or len(files) + 1}'> has a negative segment size")
            number = _int_attr(seg, "number", default=len(segments) + 1)
            segments.append(
                {
                    "bytes": size,
                    "number": number,
                    "message_id": (seg.text or "").strip(),
                }
            )
        if not segments:
            raise NzbParseError(f"<file '{subject or len(files) + 1}'> has no <segment> entries")
        total_segments += len(segments)
        if total_segments > MAX_TOTAL_SEGMENTS:
            raise NzbParseError(f".nzb has more than {MAX_TOTAL_SEGMENTS} segments in total")
        files.append(
            {
                "name": subject or f"part-{len(files) + 1:04d}",
                "groups": groups,
                "segments": segments,
                "size": sum(s["bytes"] for s in segments),
            }
        )

    if not files:
        raise NzbParseError("no <file> entries found — is this really an .nzb file?")

    logger.info(
        "Parsed .nzb: %d files, %d segments, %d bytes",
        len(files),
        total_segments,
        sum(f["size"] for f in files),
    )
    return {
        "files": files,
        "file_count": len(files),
        "segment_count": total_segments,
        "total_bytes": sum(f["size"] for f in files),
    }
