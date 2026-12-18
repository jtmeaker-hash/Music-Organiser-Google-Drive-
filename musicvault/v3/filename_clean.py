"""Candidate filename-cleansing feature for MusicVault V3 (isolated, preview-first).

This extends the legacy promotional-tag / track-prefix cleaner into V3 without altering
the deployed v3.0.2 release.  It is a pure deterministic preview planner plus a guarded
exact-ID/digest executor with durable per-file journaling, verified readback and rollback.

Safety invariants:
- Preview never mutates Drive, DB, Sheet or files. Execution requires explicit confirm,
  a fresh recomputed plan digest, exact Drive IDs and a transport contract.
- Only genuine leading track indices and legacy promotional tags are removed by default;
  meaningful numeric names/titles and ambiguous single-number prefixes are preserved.
- Artist is prepended only for a title-only filename when the context explicitly supplies
  HIGH artist confidence backed by trusted recording identity/manual verification and
  compatible recording/version.  Artist is never derived from the remixer name.
- Existing Artist - Title or Title - Artist credit is never overwritten or reordered.
- Extensions, exact file ID, parent folder, audio bytes/MD5/size, embedded title, type
  metadata, locks, routes and duplicate relationships are never changed by a rename.
- Collisions (exact, case or Unicode-normalized), invalid names, locks and stale preflight
  state are held; no overwrite, merge, delete, arbitrary numbering or re-ingest occurs.
- A rename is reported applied only after readback verifies ID/name/parent/bytes and the
  DB projection/path updates commit; uncertainty is held, never false completion.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Set, Tuple

from .duplicate_identity import AUTO_ACTION_NONE
from .schema import V3Database
from .util import canonical_json, extract_version_tokens, norm, parse_artists, stable_fingerprint, utc_iso

FILENAME_FEATURE_VERSION = "v302_r2_filename_cleansing_1"
EXECUTION_CONFIRM_PHRASE = "EXECUTE FILENAME RENAMES"
MAX_EXECUTION_FILES_DEFAULT = 50

PROHIBITED_FILENAME_RE = re.compile(r'[:*?"<>|\\\x00-\x1f]')
PROMO_TAG_RE = re.compile(
    r"(?i)\s*[\[\(](?:free\s*dl|free\s*download|official\s*audio|official\s*video)[\]\)]"
)
# Clear zero-padded track indices only by default (01..09): optional disc-track, then 01-99
# when zero padded, followed by a clear separator. Unpadded indices need verified context.
PADDED_TRACK_PREFIX_RE = re.compile(
    r"^(?:(?P<disc>\d{1,2})-)?(?P<num>0[1-9])(?P<sep>\s*[\.\)]\s*|\s*[-_]\s*|\s+)(?P<rest>\S.*)$"
)
PADDED_2DIGIT_ZERO_RE = re.compile(
    r"^(?:(?P<disc>\d{1,2})-)?(?P<num>0[1-9])(?P<sep>\s*[\.\)]\s*|\s*[-_]\s*|\s+)(?P<rest>\S.*)$"
)
UNPADDED_TRACK_PREFIX_RE = re.compile(
    r"^(?:(?P<disc>\d{1,2})-)?(?P<num>[1-9]|[1-9]\d)(?P<sep>\s*[\.\)]\s*|\s+[-–—]\s+|\s+|_\s*)(?P<rest>\S.*)$"
)
AMBIGUOUS_LEADING_NUMBER_RE = re.compile(
    r"^(?P<num>[1-9]\d?)(?P<sep>\s*[\.\)]\s*|\s+[-–—]\s+|\s+)(?P<rest>\S.*)$"
)
REMIXER_SUFFIX_RE = re.compile(
    r"^(?P<remixer>.+?)\s+(?P<kind>remix|bootleg|rework|flip|refix|mashup)$", re.IGNORECASE
)
PURE_VERSION_RE = re.compile(
    r"^\s*(?:(?:extended|radio|original|club|festival|vocal|instrumental|acoustic|vip|dub|"
    r"hardstyle|rawstyle|techno|hypertechno|dnb|hardcore|happy\s+hardcore|sped\s+up|"
    r"slowed(?:\s*\+\s*reverb)?|anniversary|live)(?:\s+|/|-)*)+"
    r"(?:mix|edit|version|vip|cut|remaster(?:ed)?)?\s*$",
    re.IGNORECASE,
)
GENERIC_REMIXER_WORDS = {
    "hardstyle", "rawstyle", "hardcore", "happyhardcore", "techno", "dnb", "dubstep",
    "festival", "radio", "extended", "original", "club", "vocal", "instrumental", "acoustic",
    "live", "bootleg", "remix", "edit", "version", "mix", "vip", "unknown",
}
TRUSTED_ARTIST_EVIDENCE_TYPES = {
    "trusted_isrc", "trusted_recording_id", "verified_manual_artist",
    "manual_verified_artist", "exact_version_corroborated",
    "trusted_artist_recording_credit",
}
MANUAL_LOCK_FIELDS = ("genre", "subgenre", "bpm", "key")


class FilenameCleansingError(RuntimeError):
    pass


class FilenameHold(FilenameCleansingError):
    """Safety/precondition failure; never success."""


class FilenameDriveTransport(Protocol):
    def get_file(self, file_id: str) -> Optional[Dict[str, Any]]: ...
    def list_children(self, parent_id: str) -> List[Dict[str, Any]]: ...
    def rename_file(self, file_id: str, new_name: str) -> Dict[str, Any]: ...


class SimulatedFilenameTransport:
    """In-memory exact-ID rename transport for synthetic tests/previews only."""

    def __init__(self) -> None:
        self.files: Dict[str, Dict[str, Any]] = {}
        self.calls: List[Dict[str, Any]] = []
        self.fail_on_rename: Set[str] = set()
        self.lost_ack_once: Set[str] = set()
        self.readback_override: Dict[str, Dict[str, Any]] = {}

    def add_file(self, file_id: str, name: str, parent_id: str, *, md5: str = "", size: int = 0) -> None:
        self.files[file_id] = {
            "id": file_id, "name": name, "parent_id": parent_id, "parents": [parent_id],
            "mime_type": "audio/flac", "md5": md5, "size": size, "modified_time": "2026-12-18T00:00:00Z",
        }

    def get_file(self, file_id: str) -> Optional[Dict[str, Any]]:
        self.calls.append({"op": "get_file", "file_id": file_id})
        if file_id in self.readback_override:
            return dict(self.readback_override[file_id])
        row = self.files.get(file_id)
        return dict(row) if row else None

    def list_children(self, parent_id: str) -> List[Dict[str, Any]]:
        self.calls.append({"op": "list_children", "parent_id": parent_id})
        return sorted(
            [dict(f) for f in self.files.values() if f.get("parent_id") == parent_id],
            key=lambda x: (str(x.get("name")), str(x.get("id"))),
        )

    def rename_file(self, file_id: str, new_name: str) -> Dict[str, Any]:
        self.calls.append({"op": "rename_file", "file_id": file_id, "new_name": new_name})
        if file_id in self.fail_on_rename:
            raise FilenameHold("simulated_transport_rename_failed")
        row = self.files.get(file_id)
        if not row:
            raise FilenameHold(f"file_not_found:{file_id}")
        row["name"] = new_name
        row["modified_time"] = "2026-12-18T00:00:01Z"
        if file_id in self.lost_ack_once:
            self.lost_ack_once.discard(file_id)
            raise FilenameHold("simulated_lost_ack_after_rename")
        return dict(row)


# ---------------------------------------------------------------------------
# Filename helpers
# ---------------------------------------------------------------------------

def split_filename(filename: str) -> Tuple[str, str]:
    """Split at the final extension, preserving exact extension spelling/case."""
    text = str(filename or "")
    if not text:
        return "", ""
    idx = text.rfind(".")
    if idx > 0 and idx < len(text) - 1 and " " not in text[idx + 1:]:
        return text[:idx], text[idx:]
    return text, ""


def _collapse_spaces(text: str) -> str:
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def clean_promotional_tags(stem: str) -> Tuple[str, List[Dict[str, Any]]]:
    """Legacy-compatible promo tag removal plus forbidden character strip."""
    transforms: List[Dict[str, Any]] = []
    work = str(stem or "")
    for m in PROMO_TAG_RE.finditer(work):
        transforms.append({"type": "remove_promo_tag", "detail": m.group(0).strip()})
    new = PROMO_TAG_RE.sub("", work)
    before_collapse = new
    new = _collapse_spaces(new)
    if new != before_collapse:
        transforms.append({"type": "normalize_whitespace", "detail": "collapsed repeated or trimmed whitespace"})
    forbidden_removed = []
    for m in PROHIBITED_FILENAME_RE.finditer(new):
        forbidden_removed.append(m.group(0))
    if forbidden_removed:
        transforms.append({"type": "remove_forbidden_characters", "detail": forbidden_removed})
        new = PROHIBITED_FILENAME_RE.sub("", new)
    # Legacy rules are case-insensitive and never consume remix/version words.
    return new.strip(), transforms


def _strip_for_padded_prefix(stem: str) -> Optional[Dict[str, str]]:
    m = PADDED_TRACK_PREFIX_RE.match(stem)
    if not m:
        return None
    rest = m.group("rest").strip()
    if not norm(rest):
        return None
    return {"prefix": m.group(0)[: m.start("rest")].strip(), "number": m.group("num"),
            "disc": m.group("disc") or "", "rest": rest}


def _strip_for_verified_unpadded_prefix(stem: str, context: Mapping[str, Any]) -> Optional[Dict[str, str]]:
    tag = str(context.get("track_number_tag") or "").strip()
    verified = bool(context.get("verified_album_track_order") or context.get("verified_folder_numbering_pattern")
                    or context.get("allow_unpadded_index")
                    or context.get("track_number_verified"))
    m = UNPADDED_TRACK_PREFIX_RE.match(stem)
    if not m:
        return None
    if tag:
        digits = re.sub(r"\D", "", tag)
        if not digits or int(digits) != int(m.group("num")):
            return None
        verified = True
    if not verified:
        return None
    rest = m.group("rest").strip()
    if not norm(rest):
        return None
    return {"prefix": m.group(0)[: m.start("rest")].strip(), "number": m.group("num"),
            "disc": m.group("disc") or "", "rest": rest}


def analyze_track_prefix(stem: str, context: Mapping[str, Any]) -> Dict[str, Any]:
    """Return prefix strip decision, preserving numeric names/titles and ambiguity holds."""
    embedded_title = str(context.get("embedded_title") or context.get("title_hint") or "").strip()
    embedded_artist = str(context.get("embedded_artist") or "").strip()
    if context.get("prefix_identity_conflict"):
        return {"stripped": False, "remainder": stem, "prefix": "", "ambiguous": False,
                "hold_reason": "prefix_identity_conflict_hold", "kind": "conflict"}

    padded = _strip_for_padded_prefix(stem)
    if padded:
        # Do not strip when the embedded/verified title itself carries the same numeric
        # prefix as part of the title and does not match the remainder.
        if embedded_title and norm(embedded_title) == norm(stem) and norm(embedded_title) != norm(padded["rest"]):
            return {"stripped": False, "remainder": stem, "prefix": padded["prefix"], "ambiguous": True,
                    "hold_reason": "padded_prefix_conflicts_with_embedded_title", "kind": "conflict"}
        return {"stripped": True, "remainder": padded["rest"], "prefix": padded["prefix"],
                "number": padded["number"], "disc": padded["disc"], "ambiguous": False,
                "kind": "padded_zero_track_index"}

    unpadded = _strip_for_verified_unpadded_prefix(stem, context)
    if unpadded:
        return {"stripped": True, "remainder": unpadded["rest"], "prefix": unpadded["prefix"],
                "number": unpadded["number"], "disc": unpadded["disc"], "ambiguous": False,
                "kind": "verified_track_number_context"}

    m = AMBIGUOUS_LEADING_NUMBER_RE.match(stem)
    if m:
        num = m.group("num")
        rest = m.group("rest")
        first_segment = stem.split(" - ", 1)[0]
        if embedded_title and norm(embedded_title).startswith(norm(num)):
            return {"stripped": False, "remainder": stem, "prefix": "", "ambiguous": False,
                    "hold_reason": "", "kind": "meaningful_numeric_title_preserved_by_embedded_title"}
        if embedded_artist and norm(embedded_artist).startswith(norm(num)):
            return {"stripped": False, "remainder": stem, "prefix": "", "ambiguous": False,
                    "hold_reason": "", "kind": "meaningful_numeric_artist_preserved_by_embedded_artist"}
        if len(num) >= 3 or int(num) > 39:
            return {"stripped": False, "remainder": stem, "prefix": "", "ambiguous": False,
                    "hold_reason": "", "kind": "numeric_title_or_artist_preserved"}
        # Single/double-digit unpadded prefix: preserve and export an ambiguity hold,
        # including meaningful numeric names such as "2 Unlimited", "4 Strings" or
        # "1 Million Miles" when no verified metadata/track-order resolves it.
        return {"stripped": False, "remainder": stem, "prefix": m.group(0)[: m.start("rest")].strip(),
                "number": num, "ambiguous": True,
                "hold_reason": "ambiguous_leading_track_number_preserved",
                "kind": "numeric_artist_or_title_preserved" if re.search(r"[A-Za-zÀ-ÿ]", first_segment) else "ambiguous_unpadded_index"}
    return {"stripped": False, "remainder": stem, "prefix": "", "ambiguous": False, "hold_reason": "", "kind": "none"}


def _is_version_or_remix_segment(seg: str) -> Dict[str, Any]:
    clean = seg.strip()
    if len(clean) >= 2 and ((clean[0] == "(" and clean[-1] == ")") or (clean[0] == "[" and clean[-1] == "]")):
        clean = clean[1:-1].strip()
    if not clean:
        return {"is_qualifier": False, "remixer": "", "text": seg, "kind": "none"}
    # A segment is a qualifier only when the whole segment is a version/remix label;
    # substantive titles with a parenthetical version (e.g. "Déjà Vu (Extended Mix)") remain titles.
    if PURE_VERSION_RE.match(clean):
        return {"is_qualifier": True, "remixer": "", "text": clean, "kind": "generic_version"}
    m = REMIXER_SUFFIX_RE.match(clean)
    if m:
        remixer = m.group("remixer").strip()
        kind = m.group("kind").strip()
        if norm(remixer) in GENERIC_REMIXER_WORDS or (norm(kind) == "remix" and len(remixer.split()) > 5):
            return {"is_qualifier": True, "remixer": "", "text": clean, "kind": "generic_version"}
        if norm(remixer) in ("original", "extended", "radio", "club", "vocal", "instrumental"):
            return {"is_qualifier": True, "remixer": "", "text": clean, "kind": "generic_version"}
        # Normalize a conservative named remixer suffix.
        return {"is_qualifier": True, "remixer": remixer, "text": f"{remixer} {kind}",
                "kind": "named_remix", "original_text": clean}
    m_edit = re.match(r"^(?P<remixer>.+?)\s+edit$", clean, flags=re.IGNORECASE)
    if m_edit:
        return {"is_qualifier": True, "remixer": "", "text": clean, "kind": "generic_version"}
    if re.fullmatch(
        r"(?:extended|radio|original|club|festival|vocal|instrumental|acoustic|vip|dub|hardstyle|"
        r"rawstyle|techno|hardcore|happy\s+hardcore|dnb|sped\s+up|slowed|live|short\s+cut|radio\s+cut|"
        r"radio\s+mix|club\s+mix|vocal\s+mix|original\s+mix|extended\s+mix|radio\s+edit|short\s+edit|"
        r"original\s+edit|club\s+edit|vocal\s+edit)(?:\s+(?:mix|edit|version|vip|cut|remaster(?:ed)?))?",
        clean, flags=re.IGNORECASE,
    ):
        return {"is_qualifier": True, "remixer": "", "text": clean, "kind": "generic_version"}
    return {"is_qualifier": False, "remixer": "", "text": seg, "kind": "none"}


def _append_parenthetical(base: str, qual_text: str) -> str:
    q = qual_text.strip()
    if not q:
        return base
    if f"({q.lower()})" in base.lower():
        return base
    # Avoid double parenthesis when the same version is already present in a bracket.
    return f"{base} ({q})"


def _split_top_level_segments(stem: str) -> List[str]:
    """Split on ' - ' separators only outside parentheses/brackets."""
    out: List[str] = []
    buf: List[str] = []
    depth = 0
    i = 0
    text = str(stem or "")
    while i < len(text):
        ch = text[i]
        if ch in "([":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch in ")]":
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
            continue
        if ch == "-" and depth == 0 and buf and buf[-1].isspace():
            j = i + 1
            while j < len(text) and text[j].isspace():
                j += 1
            if j < len(text) and j > i + 1:
                seg = "".join(buf).strip()
                if seg:
                    out.append(seg)
                buf = []
                i = j
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def parse_and_normalize_remix(stem: str) -> Dict[str, Any]:
    """Normalize explicit named remix suffixes without reordering existing title/artist."""
    segments = _split_top_level_segments(stem)
    if not segments:
        return {"stem": stem, "title_only": False, "segments": [], "remixer": "",
                "qualifiers": [], "transforms": [], "orientation": "unresolved", "valid": False}
    parsed = [{"text": s, **_is_version_or_remix_segment(s)} for s in segments]
    substantive = [p for p in parsed if not p["is_qualifier"]]
    qualifiers = [p for p in parsed if p["is_qualifier"]]
    transforms: List[Dict[str, Any]] = []
    remixer = next((q["remixer"] for q in qualifiers if q.get("remixer")), "")

    if not substantive:
        return {"stem": stem, "title_only": False, "segments": parsed, "remixer": "",
                "qualifiers": qualifiers, "transforms": transforms, "orientation": "unresolved", "valid": False}

    if len(substantive) == 1:
        base = substantive[0]["text"]
        substantive_index = next(idx for idx, p in enumerate(parsed) if not p["is_qualifier"])
        # Only normalize one unambiguous trailing named remixer suffix such as
        # " - Da Tweekaz Remix".  Generic/ambiguous version suffixes and leading
        # qualifiers are preserved exactly as labelled and never dropped.
        if len(parsed) == 2 and substantive_index == 0 and parsed[1]["is_qualifier"] and parsed[1]["kind"] == "named_remix":
            q = parsed[1]
            new_base = _append_parenthetical(base, q["text"])
            if new_base != base:
                transforms.append({
                    "type": "normalize_explicit_remix_suffix",
                    "detail": f"{q.get('original_text') or q['text']} -> ({q['text']})",
                })
                return {
                    "stem": new_base, "title_only": True, "segments": parsed, "remixer": remixer,
                    "qualifiers": qualifiers, "transforms": transforms, "orientation": "title_only", "valid": True,
                }
            # The same remix parenthetical is already present; keep the explicit
            # trailing suffix unchanged rather than silently removing it.
            return {
                "stem": stem, "title_only": True, "segments": parsed, "remixer": remixer,
                "qualifiers": qualifiers, "transforms": transforms, "orientation": "title_only", "valid": True,
            }
        if substantive_index == 0:
            # A single title followed by generic/ambiguous version qualifiers:
            # keep every explicit qualifier exactly as written.
            return {
                "stem": stem, "title_only": True, "segments": parsed, "remixer": remixer,
                "qualifiers": qualifiers, "transforms": transforms, "orientation": "title_only", "valid": True,
            }
        # A leading or interleaved qualifier with one substantive segment cannot be
        # safely treated as title-only; preserve the entire original stem.
        return {
            "stem": stem, "title_only": False, "segments": parsed, "remixer": remixer,
            "qualifiers": qualifiers, "transforms": transforms,
            "orientation": "qualifier_with_single_substantive_preserved", "valid": True,
        }

    # Two or more substantive segments = existing artist credit in either orientation.
    # Never reorder or overwrite it.  Merge clearly positional version/remix qualifiers.
    rebuilt: List[str] = []
    pending: List[Dict[str, Any]] = []

    def attach_pending_to(index: int) -> None:
        nonlocal pending
        base = rebuilt[index]
        for q in pending:
            if q.get("kind") == "named_remix" or q.get("kind") == "generic_version":
                new_base = _append_parenthetical(base, q["text"])
                if new_base != base:
                    transforms.append({
                        "type": "merge_explicit_version_qualifier",
                        "detail": f"{q.get('original_text') or q['text']} -> ({q['text']})",
                    })
                    base = new_base
        rebuilt[index] = base
        pending = []

    for p in parsed:
        if p["is_qualifier"]:
            pending.append(p)
            continue
        text = p["text"]
        if pending and rebuilt:
            # Qualifier between/after substantive segments attaches to the preceding
            # title segment (e.g. "Title - Remix - Artists" -> "Title (Remix) - Artists").
            attach_pending_to(len(rebuilt) - 1)
        elif pending and not rebuilt:
            # Leading qualifier before first substantive: preserve as leading qualifier.
            prefix = " ".join(q["text"] for q in pending)
            text = f"{prefix} {text}".strip()
            pending = []
        rebuilt.append(text)
    if pending and rebuilt:
        # Trailing qualifier attaches to last substantive (e.g. "Artist - Title - Remix").
        attach_pending_to(len(rebuilt) - 1)
    new_stem = " - ".join(rebuilt)
    orientation = "artist_credit_ambiguous_orientation"
    return {
        "stem": new_stem, "title_only": False, "segments": parsed, "remixer": remixer,
        "qualifiers": qualifiers, "transforms": transforms, "orientation": orientation, "valid": True,
    }


def update_observed_path(observed_path: str, old_name: str, new_name: str) -> str:
    path = str(observed_path or "").replace("\\", "/")
    if not path:
        return ""
    segments = [s for s in path.split("/") if s]
    if segments and segments[-1] == old_name:
        segments[-1] = new_name
        return "/".join(segments)
    if segments and "/" in path:
        # Path is usually folder/filename; if last segment differs, keep directory + new name.
        return "/".join(segments[:-1] + [new_name])
    return new_name


def _name_key(name: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFKC", str(name or ""))).casefold()


def _artifact_has_duplicate_paren(base: str, version_phrase: str) -> bool:
    return f"({version_phrase.lower()})" in base.lower() or f"remix remix" in base.lower()


def _artist_decision(context: Mapping[str, Any], remixer: str, stem_after: str) -> Dict[str, Any]:
    confidence = str(context.get("artist_confidence") or "").strip().upper()
    evidence_type = str(context.get("artist_evidence_type") or "").strip().lower()
    credit = str(context.get("artist_credit") or "").strip()
    reasons: List[str] = []
    if not confidence:
        reasons.append("artist_enrichment_held_artist_confidence_missing")
    elif confidence != "HIGH":
        reasons.append(f"artist_enrichment_held_artist_confidence_{confidence.lower()}")
    if evidence_type not in TRUSTED_ARTIST_EVIDENCE_TYPES:
        reasons.append(f"artist_enrichment_held_evidence_type_{evidence_type or 'missing'}")
    if context.get("recording_version_match") is not True:
        reasons.append("artist_enrichment_held_recording_version_not_verified")
    if not credit:
        reasons.append("artist_enrichment_held_missing_artist_credit")
    if context.get("artist_conflict") or context.get("conflicting_artist_credits"):
        reasons.append("artist_enrichment_held_conflicting_artist_credits")
    if context.get("artist_partial") or context.get("incomplete_artist_credit"):
        reasons.append("artist_enrichment_held_incomplete_artist_credit")
    if remixer and norm(credit) == norm(remixer) and evidence_type not in (
        "trusted_isrc", "trusted_recording_id", "verified_manual_artist", "manual_verified_artist"
    ):
        reasons.append("artist_enrichment_held_credit_equals_remixer_requires_independent_evidence")
    if not reasons and credit and norm(credit) in norm(stem_after):
        reasons.append("artist_already_present_no_duplicate_prepend")
        return {"action": "existing_or_embedded_artist_present", "reasons": reasons, "credit": credit}
    if reasons:
        return {"action": "held", "reasons": reasons, "credit": credit}
    return {"action": "prepend", "reasons": [], "credit": credit}


def analyze_filename(record: Mapping[str, Any], context: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Pure single-filename analysis returning current/proposed/name evidence/holds."""
    ctx = dict(context or record.get("filename_context") or record.get("context") or {})
    filename = str(record.get("file_name") or record.get("name") or record.get("filename") or "")
    stem_orig, extension = split_filename(filename)
    transforms: List[Dict[str, Any]] = []
    hold_reasons: List[str] = []
    blocking_holds: List[str] = []

    # Keep metadata context available to numeric prefix protection.
    if record.get("embedded_title") and not ctx.get("embedded_title"):
        ctx["embedded_title"] = str(record.get("embedded_title") or "")
    if record.get("embedded_artist") and not ctx.get("embedded_artist"):
        ctx["embedded_artist"] = str(record.get("embedded_artist") or "")

    work, promo_transforms = clean_promotional_tags(stem_orig)
    transforms.extend(promo_transforms)

    prefix = analyze_track_prefix(work, ctx)
    if prefix.get("stripped"):
        transforms.append({"type": "strip_leading_track_index", "detail": f"{prefix['prefix']} removed ({prefix['kind']})"})
        work = prefix["remainder"]
    elif prefix.get("hold_reason"):
        hold_reasons.append(prefix["hold_reason"])
    elif prefix.get("kind") not in ("none", ""):
        transforms.append({"type": "preserve_numeric_identity", "detail": prefix["kind"]})

    parsed = parse_and_normalize_remix(work)
    transforms.extend(parsed.get("transforms") or [])
    if not parsed.get("valid"):
        blocking_holds.append("unresolved_filename_identity")
        proposed_stem = stem_orig
        title_only = False
        remixer = ""
    else:
        proposed_stem = parsed["stem"]
        title_only = bool(parsed.get("title_only"))
        remixer = str(parsed.get("remixer") or "")

    artist_confidence = str(ctx.get("artist_confidence") or "UNCLASSIFIED").strip() or "UNCLASSIFIED"
    artist_evidence_type = str(ctx.get("artist_evidence_type") or "unavailable")
    artist_evidence = {k: ctx.get(k) for k in (
        "artist_evidence_type", "recording_version_match", "verified_recording_id",
        "trusted_isrc", "artist_conflict", "artist_partial", "notes",
    ) if k in ctx}
    version_confidence = str(ctx.get("version_confidence") or ctx.get("recording_version_confidence") or "UNCLASSIFIED")
    version_evidence = {k: ctx.get(k) for k in (
        "version_confidence", "recording_version_confidence", "remixer_confidence",
        "recording_version_match", "version_evidence_type", "remixer_name",
    ) if k in ctx}
    artist_action = "not_applicable"
    artist_reasons: List[str] = []
    existing_credit_present = bool(parsed.get("valid") and not title_only and len([s for s in parsed.get("segments") or [] if not s.get("is_qualifier")]) >= 2)
    verified_credit = str(ctx.get("artist_credit") or "").strip()

    if existing_credit_present:
        artist_action = "existing_credit_preserved"
        if verified_credit and ctx.get("artist_confidence", "").strip().upper() == "HIGH" and ctx.get("artist_evidence_type", "").strip().lower() in TRUSTED_ARTIST_EVIDENCE_TYPES:
            # Check disagreement with any existing substantive segment without reordering/overwriting.
            existing_tokens: Set[str] = set()
            for seg in parsed.get("segments") or []:
                if not seg.get("is_qualifier"):
                    existing_tokens.update(parse_artists(seg["text"]))
                    existing_tokens.add(norm(seg["text"]))
            ver_tokens = set(parse_artists(verified_credit)) or {norm(verified_credit)}
            overlap = bool(existing_tokens & ver_tokens) or norm(verified_credit) in norm(proposed_stem)
            if not overlap:
                artist_action = "held_existing_credit_disagreement"
                blocking_holds.append("artist_credit_disagreement_with_existing_filename_review_required")
                artist_reasons.append("existing_artist_credit_preserved_engine_artist_differs_review")
            else:
                artist_reasons.append("existing_artist_credit_matches_verified_artist_preserved")
        else:
            artist_reasons.append("existing_artist_credit_preserved_no_enrichment")
    elif title_only:
        decision = _artist_decision(ctx, remixer, proposed_stem)
        artist_action = decision["action"]
        artist_reasons = decision["reasons"]
        if artist_action == "prepend":
            credit = decision["credit"]
            if PROHIBITED_FILENAME_RE.search(credit) or "/" in credit:
                blocking_holds.append("invalid_filename_character_in_verified_artist_credit")
                artist_action = "held_invalid_credit"
            elif not norm(credit):
                hold_reasons.extend(["artist_enrichment_held_missing_artist_credit"])
                artist_action = "held"
            else:
                proposed_stem = f"{credit} - {proposed_stem}"
                transforms.append({"type": "prepend_verified_artist", "detail": f"HIGH trusted artist credit: {credit}"})
        else:
            hold_reasons.extend(artist_reasons)
            if not artist_reasons:
                hold_reasons.append("artist_enrichment_held_artist_confidence_not_high")
    else:
        artist_action = "unresolved"
        hold_reasons.extend(artist_reasons)

    # Optional remix enrichment: append only with independently HIGH exact recording/version and remixer.
    existing_version_note = ""
    title_tokens_base, title_tokens, title_remixer = extract_version_tokens(proposed_stem)
    has_version_marker = bool(title_tokens or title_remixer or parsed.get("qualifiers"))
    remixer_name = str(ctx.get("remixer_name") or "").strip()
    if remixer_name:
        remixer_conf = str(ctx.get("remixer_confidence") or "").strip().upper()
        rec_ver_conf = str(ctx.get("recording_version_confidence") or ctx.get("version_confidence") or "").strip().upper()
        version_match = ctx.get("recording_version_match") is True
        kind_raw = str(ctx.get("version_kind") or "Remix").strip()
        generic_bad = norm(remixer_name) in GENERIC_REMIXER_WORDS or not norm(remixer_name)
        can_append = (
            remixer_conf == "HIGH" and rec_ver_conf == "HIGH" and version_match
            and not generic_bad and not ctx.get("remixer_conflict")
            and not ctx.get("version_conflict") and not ctx.get("ambiguous_edit")
        )
        if has_version_marker:
            existing_version_note = "existing_version_marker_preserved"
            if can_append:
                hold_reasons.append("existing_version_marker_preserved_no_remix_replacement")
        elif can_append:
            phrase = f"{remixer_name} {kind_raw}".strip()
            if not _artifact_has_duplicate_paren(proposed_stem, phrase):
                proposed_stem = f"{proposed_stem} ({phrase})"
                transforms.append({"type": "append_verified_remix", "detail": phrase})
        else:
            hold_reasons.append("remixer_enrichment_held_confidence_not_both_HIGH")
    else:
        if ctx.get("remixer_confidence") and str(ctx.get("remixer_confidence")).strip().upper() != "HIGH":
            hold_reasons.append("remixer_enrichment_held_confidence_not_HIGH")
        if has_version_marker:
            existing_version_note = "existing_version_marker_preserved"

    collapsed_stem = _collapse_spaces(proposed_stem)
    if collapsed_stem != proposed_stem:
        transforms.append({"type": "normalize_whitespace", "detail": "collapsed repeated or trimmed whitespace"})
        proposed_stem = collapsed_stem
    trimmed_stem = proposed_stem.rstrip(" .")
    if trimmed_stem != proposed_stem:
        transforms.append({"type": "trim_trailing_space_or_dot", "detail": "removed trailing space or dot before extension"})
        proposed_stem = trimmed_stem
    if not proposed_stem or not norm(proposed_stem):
        blocking_holds.append("empty_or_unresolved_proposed_filename")
    proposed_filename = f"{proposed_stem}{extension}" if proposed_stem else filename
    if "empty_or_unresolved_proposed_filename" in blocking_holds or "unresolved_filename_identity" in blocking_holds:
        proposed_filename = filename
    if proposed_filename != filename and not transforms:
        # Defensive audit guard: never change a filename without an explicit transformation record.
        transforms.append({"type": "formatting_cleanup", "detail": "whitespace, separator or punctuation normalization"})

    # Extension invariant.
    if split_filename(proposed_filename)[1] != extension:
        blocking_holds.append("extension_change_forbidden")
    if proposed_filename != filename and not extension:
        if split_filename(filename)[1] != split_filename(proposed_filename)[1]:
            blocking_holds.append("extension_change_forbidden")

    # Validation (legacy cleaner removes most; explicit artist credits could introduce invalid chars).
    invalid_chars = sorted(set(PROHIBITED_FILENAME_RE.findall(proposed_filename)))
    if "/" in proposed_filename or "\\" in proposed_filename or invalid_chars:
        blocking_holds.append("invalid_filename_character")
    if len(proposed_filename.encode("utf-8")) > 255 or len(proposed_filename) > 255:
        blocking_holds.append("filename_length_exceeds_255")
    if proposed_filename in (".", "..") or proposed_filename.startswith(".") and not filename.startswith("."):
        blocking_holds.append("invalid_filename_boundary")
    if proposed_filename.endswith(" ") or proposed_filename.endswith("."):
        blocking_holds.append("invalid_trailing_space_or_dot")

    # Manual locks block automated rename when a change would be needed.
    locks = list(record.get("manual_locks") or [])
    if locks and proposed_filename != filename:
        blocking_holds.append("manual_lock_present_rename_blocked")

    changed = proposed_filename != filename
    if not changed and not blocking_holds:
        status = "already_correct"
    elif blocking_holds:
        status = "held"
    else:
        status = "proposed"
    if record.get("preview_only"):
        status = "preview_only"

    current_path = str(record.get("observed_path") or "")
    resulting_path = update_observed_path(current_path, filename, proposed_filename) if current_path else ""
    hold_reasons = list(dict.fromkeys(hold_reasons + blocking_holds))
    return {
        "file_id": str(record.get("file_id") or ""),
        "cohort": str(record.get("cohort") or ("incoming_preview" if record.get("preview_only") else "active")),
        "preview_only": bool(record.get("preview_only")),
        "mutable_target": not bool(record.get("preview_only")),
        "current_filename": filename,
        "proposed_filename": proposed_filename if status != "held" or not blocking_holds or proposed_stem else filename,
        "changed": changed,
        "status": status,
        "actionable": status == "proposed" and not record.get("preview_only") and not blocking_holds,
        "parent_id": str(record.get("observed_parent_id") or record.get("parent_id") or ""),
        "parent_key": str(record.get("parent_key") or record.get("observed_parent_id") or ""),
        "observed_path": current_path,
        "resulting_path": resulting_path,
        "root_role": str(record.get("root_role") or record.get("observed_root_role") or ""),
        "membership_status": str(record.get("membership_status") or "active"),
        "current_md5": str(record.get("md5") or ""),
        "current_size": int(record.get("size") or 0),
        "content_version": str(record.get("content_version") or ""),
        "recording_id": str(record.get("recording_id") or ""),
        "extension_before": extension,
        "extension_after": split_filename(proposed_filename)[1],
        "transformations": transforms,
        "artist_confidence": artist_confidence,
        "artist_confidence_explicit": artist_confidence,
        "artist_evidence": artist_evidence,
        "artist_action": artist_action,
        "artist_reasons": artist_reasons,
        "version_confidence": version_confidence,
        "version_evidence": version_evidence,
        "existing_version_note": existing_version_note,
        "remixer_hint": remixer,
        "hold_reasons": hold_reasons,
        "blocking_holds": list(dict.fromkeys(blocking_holds)),
        "manual_locks": locks,
        "orientation": parsed.get("orientation") if parsed.get("valid") else "unresolved",
        "auto_action": AUTO_ACTION_NONE if not changed else "preview_only_no_mutation",
    }


def _validate_filename_for_plan(name: str, extension: str) -> List[str]:
    issues: List[str] = []
    if not name:
        issues.append("empty_proposed_filename")
        return issues
    if split_filename(name)[1] != extension:
        issues.append("extension_change_forbidden")
    if PROHIBITED_FILENAME_RE.search(name) or "/" in name or "\\" in name:
        issues.append("invalid_filename_character")
    if len(name.encode("utf-8")) > 255 or len(name) > 255:
        issues.append("filename_length_exceeds_255")
    if name in (".", ".."):
        issues.append("invalid_filename_boundary")
    if name.endswith(" ") or name.endswith("."):
        issues.append("invalid_trailing_space_or_dot")
    return issues


def build_filename_plan(
    records: Sequence[Mapping[str, Any]],
    *,
    incoming_preview: Sequence[Mapping[str, Any]] = (),
    contexts: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build deterministic read-only filename-cleansing plan with collision checks."""
    ctx_map = contexts or {}
    items: List[Dict[str, Any]] = []
    for rec in list(records) + list(incoming_preview):
        fid = str(rec.get("file_id") or "")
        ctx = dict(ctx_map.get(fid) or rec.get("filename_context") or rec.get("context") or {})
        base = analyze_filename(rec, ctx)
        base["context_fingerprint"] = stable_fingerprint("filename_context", canonical_json({
            k: ctx.get(k) for k in sorted(ctx.keys()) if k not in ("embedded_title", "embedded_artist")
        }))
        base["original_embedded_title"] = str(rec.get("embedded_title") or "")
        base["original_embedded_artist"] = str(rec.get("embedded_artist") or "")
        base["original_embedded_version"] = str(rec.get("embedded_version") or "")
        items.append(base)

    # Build sibling groups by exact parent ID; incoming preview-only rows with no parent
    # are grouped by their capture folder path label so preview collisions are still checked.
    def group_key(it: Mapping[str, Any]) -> str:
        if it.get("parent_key"):
            return str(it["parent_key"])
        if it.get("parent_id"):
            return str(it["parent_id"])
        p = str(it.get("observed_path") or "").replace("\\", "/")
        return "path:" + (p.rsplit("/", 1)[0] if "/" in p else "")

    groups: Dict[str, List[Dict[str, Any]]] = {}
    for it in items:
        key = group_key(it)
        it["parent_key"] = key
        groups.setdefault(key, []).append(it)

    for key, group in groups.items():
        for it in group:
            name = it["proposed_filename"]
            ext = it.get("extension_before") or ""
            validation = _validate_filename_for_plan(name, ext)
            target_key = _name_key(name)
            collisions: List[Dict[str, Any]] = []
            for other in group:
                if other is it or other["file_id"] == it["file_id"]:
                    continue
                other_current = other["current_filename"]
                other_proposed = other["proposed_filename"]
                if _name_key(other_current) == target_key:
                    collisions.append({"file_id": other["file_id"], "name": other_current,
                                       "relation": "sibling_current_name"})
                elif _name_key(other_proposed) == target_key and other_proposed != other_current:
                    collisions.append({"file_id": other["file_id"], "name": other_proposed,
                                       "relation": "sibling_proposed_name"})
            for issue in validation:
                if issue not in it["blocking_holds"]:
                    it["blocking_holds"].append(issue)
            if collisions:
                if "sibling_filename_collision" not in it["blocking_holds"]:
                    it["blocking_holds"].append("sibling_filename_collision")
            it["hold_reasons"] = list(dict.fromkeys(list(it.get("hold_reasons") or []) + list(it["blocking_holds"])))
            it["collision_checks"] = {
                "parent_key": key,
                "sibling_count": max(0, len(group) - 1),
                "candidate_normalized": target_key,
                "collisions": collisions,
                "collision": bool(collisions),
                "casefold_unicode_normalized_check": True,
                "filename_chars": len(name),
                "filename_utf8_bytes": len(name.encode("utf-8")),
                "valid_filename": not validation,
                "extension_preserved": split_filename(name)[1] == ext,
                "race_preflight_required_at_execution": True,
            }
            it["changed"] = it["proposed_filename"] != it["current_filename"]
            if it["blocking_holds"]:
                it["status"] = "held"
                it["actionable"] = False
            elif it.get("preview_only"):
                it["status"] = "preview_only"
                it["actionable"] = False
            elif it["changed"]:
                it["status"] = "proposed"
                it["actionable"] = True
            else:
                it["status"] = "already_correct"
                it["actionable"] = False
            if it["resulting_path"] and it["changed"]:
                it["resulting_path"] = update_observed_path(it["observed_path"], it["current_filename"], it["proposed_filename"]) if it["observed_path"] else ""
            it["auto_action"] = "preview_only_no_mutation" if it["changed"] else AUTO_ACTION_NONE

    items.sort(key=lambda x: (x.get("cohort") != "active", x["file_id"]))
    active_items = [it for it in items if not it.get("preview_only")]
    preview_items = [it for it in items if it.get("preview_only")]

    def item_summary(it: Mapping[str, Any], for_execution: bool = False) -> Dict[str, Any]:
        fields = (
            "file_id", "current_filename", "proposed_filename", "status", "actionable",
            "parent_id", "parent_key", "observed_path", "resulting_path",
            "transformations", "artist_confidence", "artist_evidence", "artist_action",
            "artist_reasons", "version_confidence", "version_evidence", "hold_reasons",
            "blocking_holds", "manual_locks", "extension_before", "extension_after",
            "current_md5", "current_size", "content_version", "recording_id",
        )
        out = {k: it.get(k) for k in fields}
        out["parent_key"] = group_key(it)
        out["context_fingerprint"] = it.get("context_fingerprint")
        return out

    active_digest = stable_fingerprint(
        FILENAME_FEATURE_VERSION, "active_plan",
        canonical_json([item_summary(it) for it in active_items]),
    )
    preview_digest = stable_fingerprint(
        FILENAME_FEATURE_VERSION, "preview_plan",
        canonical_json([item_summary(it) for it in items]),
    )

    reason_counts: Dict[str, int] = {}
    transform_counts: Dict[str, int] = {}
    for it in items:
        for r in it.get("hold_reasons") or []:
            reason_counts[r] = reason_counts.get(r, 0) + 1
        for t in it.get("transformations") or []:
            tt = str(t.get("type") or "")
            transform_counts[tt] = transform_counts.get(tt, 0) + 1
    counts = {
        "total_preview_items": len(items),
        "active_files_total": len(active_items),
        "incoming_preview_only_total": len(preview_items),
        "proposed": sum(1 for it in active_items if it["status"] == "proposed"),
        "actionable_proposed": sum(1 for it in active_items if it["actionable"]),
        "already_correct": sum(1 for it in active_items if it["status"] == "already_correct"),
        "held": sum(1 for it in active_items if it["status"] == "held"),
        "incoming_preview_only_unchanged": sum(1 for it in preview_items if not it["changed"]),
        "incoming_preview_only_changed": sum(1 for it in preview_items if it["changed"]),
        "incoming_preview_only_held": sum(1 for it in preview_items if it["status"] == "held"),
        "changed_total_including_preview": sum(1 for it in items if it["changed"]),
        "artist_prepended": sum(1 for it in items if any(t.get("type") == "prepend_verified_artist" for t in it.get("transformations") or [])),
        "artist_enrichment_held": sum(1 for it in items if str(it.get("artist_action") or "").startswith(("held", "held_"))),
        "manual_lock_held": sum(1 for it in active_items if "manual_lock_present_rename_blocked" in (it.get("blocking_holds") or [])),
        "collision_held": sum(1 for it in active_items if "sibling_filename_collision" in (it.get("blocking_holds") or [])),
        "extension_changes": sum(1 for it in items if it.get("extension_before") != it.get("extension_after")),
        "hold_reasons": dict(sorted(reason_counts.items())),
        "transformations": dict(sorted(transform_counts.items())),
        "source_or_vault_roles": _role_counts(active_items),
    }
    return {
        "schema": "musicvault_v302_filename_cleansing_plan_v1",
        "feature_version": FILENAME_FEATURE_VERSION,
        "generated_utc": utc_iso(),
        "mode": "read_only_preview_plan_no_mutation",
        "auto_action": "none_no_live_rename_executed_in_this_preview",
        "active_plan_digest": active_digest,
        "plan_digest": active_digest,
        "preview_digest": preview_digest,
        "counts": counts,
        "items": items,
        "incoming_preview_only": True,
        "incoming_preview_note": (
            "Incoming Electric Fox items are preview-only and excluded from the mutable plan; "
            "existing read-only 95-item capture has no embedded tags and was not re-ingested or renamed."
        ),
    }


def _role_counts(items: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for it in items:
        r = str(it.get("root_role") or "unknown")
        out[r] = out.get(r, 0) + 1
    return dict(sorted(out.items()))


def plan_filename_cleansing_from_db(
    db: V3Database,
    *,
    contexts: Optional[Mapping[str, Mapping[str, Any]]] = None,
    incoming_preview: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    """Read-only plan from DB files + locks + locations + recording links."""
    with db.reader() as conn:
        files = [dict(r) for r in conn.execute("SELECT * FROM files ORDER BY file_id").fetchall()]
        locks: Dict[str, List[Dict[str, Any]]] = {}
        for r in conn.execute("SELECT file_id, field_name, value, source FROM manual_locks ORDER BY file_id, field_name"):
            locks.setdefault(str(r["file_id"]), []).append(dict(r))
        locations: Dict[str, List[Dict[str, Any]]] = {}
        for r in conn.execute("SELECT file_id, role, root_id, parent_id, path_json FROM file_locations ORDER BY file_id, role"):
            locations.setdefault(str(r["file_id"]), []).append(dict(r))
        rec_links = {str(r["file_id"]): str(r["recording_id"]) for r in conn.execute(
            "SELECT file_id, recording_id FROM file_recordings ORDER BY file_id"
        ).fetchall()}
        org = {str(r["file_id"]): dict(r) for r in conn.execute("SELECT file_id, observed_path FROM organisation_state").fetchall()}
    records: List[Dict[str, Any]] = []
    for fr in files:
        fid = str(fr["file_id"])
        locs = locations.get(fid, [])
        vault = [l for l in locs if str(l.get("role") or "").lower() in ("vault", "destination")]
        source = [l for l in locs if str(l.get("role") or "").lower() == "source"]
        primary = vault[0] if vault else (source[0] if source else {})
        root_role = "vault" if vault else ("source" if source else str(fr.get("observed_root_role") or "unknown"))
        obs_path = str(fr.get("observed_path") or (org.get(fid) or {}).get("observed_path") or "")
        if not obs_path and primary.get("path_json"):
            try:
                segs = json.loads(str(primary.get("path_json") or "[]"))
                if isinstance(segs, list):
                    obs_path = "/".join(str(x) for x in segs)
            except Exception:
                pass
        records.append({
            "file_id": fid,
            "file_name": str(fr.get("file_name") or ""),
            "cohort": "active",
            "root_role": root_role,
            "membership_status": str(fr.get("membership_status") or ""),
            "observed_parent_id": str((primary or {}).get("parent_id") or fr.get("observed_parent_id") or ""),
            "observed_path": obs_path,
            "embedded_artist": str(fr.get("embedded_artist") or ""),
            "embedded_title": str(fr.get("embedded_title") or ""),
            "embedded_version": str(fr.get("embedded_version") or ""),
            "embedded_isrc": str(fr.get("embedded_isrc") or ""),
            "md5": str(fr.get("md5") or ""),
            "size": int(fr.get("size") or 0),
            "content_version": str(fr.get("content_version") or ""),
            "duration": fr.get("duration"),
            "recording_id": rec_links.get(fid, ""),
            "manual_locks": locks.get(fid, []),
        })
    return build_filename_plan(records, incoming_preview=incoming_preview, contexts=contexts)


# ---------------------------------------------------------------------------
# Guarded exact-ID/digest executor with journal, readback and rollback
# ---------------------------------------------------------------------------

def _transport_row_matches(remote: Mapping[str, Any], *, fid: str, name: str, parent_id: str,
                           md5: str, size: int) -> Tuple[bool, List[str]]:
    mismatches: List[str] = []
    if str(remote.get("id") or "") != fid:
        mismatches.append("id_mismatch")
    if str(remote.get("name") or "") != name:
        mismatches.append("name_mismatch")
    rp = str(remote.get("parent_id") or ((remote.get("parents") or [""])[0] if remote.get("parents") else ""))
    if rp != parent_id:
        mismatches.append("parent_mismatch")
    rmd5 = str(remote.get("md5") or "").lower()
    if md5 and rmd5 and rmd5 != md5.lower():
        mismatches.append("md5_mismatch")
    if size and remote.get("size") not in (None, "") and int(remote.get("size") or 0) != int(size):
        mismatches.append("size_mismatch")
    return not mismatches, mismatches


def _db_file_row(conn: sqlite3.Connection, file_id: str) -> Optional[Dict[str, Any]]:
    r = conn.execute("SELECT * FROM files WHERE file_id=?", (file_id,)).fetchone()
    return dict(r) if r else None


def execute_filename_plan(
    db: V3Database,
    plan_digest: str,
    *,
    transport: FilenameDriveTransport,
    confirm: bool = False,
    exact_file_ids: Optional[Sequence[str]] = None,
    contexts: Optional[Mapping[str, Mapping[str, Any]]] = None,
    max_files: int = MAX_EXECUTION_FILES_DEFAULT,
    actor: str = "owner",
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute exact approved filename proposals only after all fresh preflight gates."""
    if not confirm:
        raise FilenameHold("execution_requires_explicit_confirmation")
    if not str(plan_digest or "").strip():
        raise FilenameHold("missing_plan_digest")
    raw_ids = [str(x).strip() for x in (exact_file_ids or [])]
    if not raw_ids or any(not x for x in raw_ids):
        raise FilenameHold("exact_file_ids_required")
    if len(set(raw_ids)) != len(raw_ids):
        raise FilenameHold("exact_file_ids_duplicate")
    if len(raw_ids) > max(1, int(max_files)):
        raise FilenameHold(f"exact_file_ids_exceed_max_files:{max_files}")
    if not hasattr(transport, "rename_file") or not hasattr(transport, "get_file") or not hasattr(transport, "list_children"):
        raise FilenameHold("invalid_transport_contract")

    fresh = plan_filename_cleansing_from_db(db, contexts=contexts)
    if fresh.get("active_plan_digest") != plan_digest:
        raise FilenameHold("plan_digest_mismatch_replan_required")
    item_by_id = {str(it["file_id"]): it for it in fresh.get("items") or [] if not it.get("preview_only")}
    bad: List[str] = []
    for fid in raw_ids:
        it = item_by_id.get(fid)
        if not it:
            bad.append(f"{fid}:not_in_active_plan")
        elif not it.get("actionable") or it.get("status") != "proposed":
            bad.append(f"{fid}:not_actionable:{it.get('status')}:{','.join(it.get('blocking_holds') or [])}")
        elif it.get("preview_only"):
            bad.append(f"{fid}:preview_only")
    if bad:
        raise FilenameHold("exact_file_ids_not_runnable:" + ";".join(bad[:10]))
    runnable = [item_by_id[fid] for fid in raw_ids]

    now = utc_iso()
    job_id = job_id or f"fn-{now.replace(':', '').replace('-', '')}-{stable_fingerprint(plan_digest, canonical_json(sorted(raw_ids)))[:8]}"
    with db.writer() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO jobs(job_id, job_type, status, stage, total, created_utc, updated_utc, last_heartbeat_utc)
               VALUES (?,?,?,?,?,?,?,?)""",
            (job_id, "filename_execute", "running", "preflight", len(runnable), now, now, now),
        )
        conn.execute(
            "UPDATE jobs SET status='running', stage='preflight', total=?, updated_utc=?, last_heartbeat_utc=? WHERE job_id=?",
            (len(runnable), now, now, job_id),
        )

    renamed: List[Dict[str, Any]] = []
    held_items: List[Dict[str, Any]] = []
    processed = 0
    aborted = False
    abort_reason = ""

    def journal(conn: sqlite3.Connection, *, before_name: str, after_name: str, before_path: str,
                after_path: str, parent_id: str, status: str, detail: Mapping[str, Any],
                journal_id: Optional[int] = None) -> int:
        ts = utc_iso()
        if journal_id is not None:
            conn.execute(
                "UPDATE operation_journal SET status=?, detail_json=?, updated_utc=? WHERE journal_id=?",
                (status, canonical_json(dict(detail)), ts, journal_id),
            )
            return journal_id
        cur = conn.execute(
            """INSERT INTO operation_journal(job_id, operation, file_id, before_parent_id, after_parent_id,
               before_path, after_path, status, detail_json, created_utc, updated_utc)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                job_id, "rename_file", str(detail.get("file_id") or ""), parent_id, parent_id,
                before_path, after_path, status, canonical_json(dict(detail)), ts, ts,
            ),
        )
        return int(cur.lastrowid or 0)

    try:
        for item in runnable:
            fid = str(item["file_id"])
            old_name = str(item["current_filename"])
            new_name = str(item["proposed_filename"])
            parent_id = str(item.get("parent_id") or "")
            processed += 1
            try:
                if not parent_id:
                    raise FilenameHold("missing_parent_id_preflight")
                if new_name == old_name:
                    raise FilenameHold("no_change_requested")
                # DB preflight: exact current row, locks, identity fields unchanged.
                with db.reader() as conn:
                    row = _db_file_row(conn, fid)
                    lock_count = int(conn.execute("SELECT COUNT(*) FROM manual_locks WHERE file_id=?", (fid,)).fetchone()[0])
                if not row:
                    raise FilenameHold("db_file_not_found")
                if str(row.get("file_name") or "") != old_name:
                    raise FilenameHold("stale_db_filename_precondition")
                if str(row.get("observed_parent_id") or "") != parent_id:
                    raise FilenameHold("stale_db_parent_precondition")
                if str(row.get("md5") or "").lower() != str(item.get("current_md5") or "").lower():
                    raise FilenameHold("stale_db_md5_precondition")
                if int(row.get("size") or 0) != int(item.get("current_size") or 0):
                    raise FilenameHold("stale_db_size_precondition")
                if str(row.get("content_version") or "") != str(item.get("content_version") or ""):
                    raise FilenameHold("stale_db_content_version_precondition")
                if str(row.get("membership_status") or "") != "active":
                    raise FilenameHold("membership_not_active_precondition")
                if lock_count:
                    raise FilenameHold("manual_lock_present_preflight")

                # Remote exact-ID preflight.
                remote = transport.get_file(fid)
                if not remote:
                    raise FilenameHold("file_not_found_on_transport")
                ok, mismatches = _transport_row_matches(
                    remote, fid=fid, name=old_name, parent_id=parent_id,
                    md5=str(item.get("current_md5") or ""), size=int(item.get("current_size") or 0),
                )
                if not ok:
                    if "name_mismatch" in mismatches and str(remote.get("name") or "") == new_name:
                        raise FilenameHold("remote_already_target_name_db_not_updated_reconcile_required")
                    raise FilenameHold("stale_remote_precondition:" + ",".join(mismatches))
                # Sibling collision recheck immediately before mutation.
                children = transport.list_children(parent_id)
                target_key = _name_key(new_name)
                conflicts = [c for c in children if str(c.get("id") or "") != fid and _name_key(str(c.get("name") or "")) == target_key]
                if conflicts:
                    raise FilenameHold("sibling_collision_preflight:" + ",".join(sorted(str(c.get("id")) for c in conflicts)[:5]))

                before_path = str(item.get("observed_path") or old_name)
                after_path = str(item.get("resulting_path") or update_observed_path(before_path, old_name, new_name) or new_name)
                journal_marker = {
                    "file_id": fid, "plan_digest": plan_digest, "job_id": job_id,
                    "before_name": old_name, "after_name": new_name,
                    "before_md5": str(item.get("current_md5") or ""), "size": int(item.get("current_size") or 0),
                    "content_version": str(item.get("content_version") or ""),
                    "parent_id": parent_id, "actor": actor,
                }
                with db.writer() as conn:
                    journal_id = journal(
                        conn, before_name=old_name, after_name=new_name, before_path=before_path,
                        after_path=after_path, parent_id=parent_id, status="in_flight", detail=journal_marker,
                    )

                lost_ack = False
                readback = None
                try:
                    transport.rename_file(fid, new_name)
                except Exception as exc:
                    # Lost/ambiguous ACK: reconcile by exact-ID readback, never blindly retry.
                    rb = transport.get_file(fid)
                    if rb and str(rb.get("id") or "") == fid and str(rb.get("name") or "") == new_name:
                        ok_rb, mism = _transport_row_matches(
                            rb, fid=fid, name=new_name, parent_id=parent_id,
                            md5=str(item.get("current_md5") or ""), size=int(item.get("current_size") or 0),
                        )
                        if ok_rb:
                            lost_ack = True
                            readback = rb
                        else:
                            raise FilenameHold("lost_ack_readback_mismatch:" + ",".join(mism)) from exc
                    else:
                        with db.writer() as conn:
                            journal(
                                conn, before_name=old_name, after_name=new_name, before_path=before_path,
                                after_path=after_path, parent_id=parent_id, status="uncertain_ack_not_completed",
                                detail={**journal_marker, "error": str(exc)[:300], "db_updated": False}, journal_id=journal_id,
                            )
                        raise FilenameHold("rename_transport_uncertain_ack_no_completion") from exc

                if not lost_ack:
                    readback = transport.get_file(fid)
                    if not readback:
                        raise FilenameHold("readback_file_missing_after_rename")
                    ok_rb, mism = _transport_row_matches(
                        readback, fid=fid, name=new_name, parent_id=parent_id,
                        md5=str(item.get("current_md5") or ""), size=int(item.get("current_size") or 0),
                    )
                    if not ok_rb:
                        with db.writer() as conn:
                            journal(
                                conn, before_name=old_name, after_name=new_name, before_path=before_path,
                                after_path=after_path, parent_id=parent_id, status="readback_mismatch_no_db_update",
                                detail={**journal_marker, "readback": readback, "mismatches": mism, "db_updated": False},
                                journal_id=journal_id,
                            )
                        raise FilenameHold("readback_verification_failed:" + ",".join(mism))

                # Readback verified. Commit DB filename/path projection only; no identity/route/title edits.
                with db.writer() as conn:
                    current = _db_file_row(conn, fid)
                    lock_now = int(conn.execute("SELECT COUNT(*) FROM manual_locks WHERE file_id=?", (fid,)).fetchone()[0])
                    if (not current or str(current.get("file_name") or "") != old_name
                            or str(current.get("observed_parent_id") or "") != parent_id or lock_now):
                        conn.execute(
                            "UPDATE operation_journal SET status='concurrent_db_change_no_update', detail_json=?, updated_utc=? WHERE journal_id=?",
                            (canonical_json({**journal_marker, "readback": readback, "db_updated": False}), utc_iso(), journal_id),
                        )
                        raise FilenameHold("concurrent_db_change_after_remote_rename_no_db_update")
                    new_obs_path = update_observed_path(str(current.get("observed_path") or ""), old_name, new_name) if current.get("observed_path") else str(current.get("observed_path") or "")
                    conn.execute(
                        "UPDATE files SET file_name=?, observed_path=?, updated_utc=? WHERE file_id=?",
                        (new_name, new_obs_path or current.get("observed_path") or "", utc_iso(), fid),
                    )
                    for loc in conn.execute("SELECT role, root_id, file_id, parent_id, path_json FROM file_locations WHERE file_id=?", (fid,)).fetchall():
                        try:
                            segs = json.loads(str(loc["path_json"] or "[]"))
                        except Exception:
                            continue
                        if isinstance(segs, list) and segs and str(segs[-1]) == old_name:
                            segs[-1] = new_name
                            conn.execute(
                                "UPDATE file_locations SET path_json=?, observed_utc=? WHERE role=? AND root_id=? AND file_id=?",
                                (canonical_json(segs), utc_iso(), loc["role"], loc["root_id"], fid),
                            )
                    org_row = conn.execute("SELECT observed_path FROM organisation_state WHERE file_id=?", (fid,)).fetchone()
                    if org_row and str(org_row["observed_path"] or "").endswith(old_name):
                        conn.execute(
                            "UPDATE organisation_state SET observed_path=?, updated_utc=? WHERE file_id=?",
                            (update_observed_path(str(org_row["observed_path"]), old_name, new_name), utc_iso(), fid),
                        )
                    journal(
                        conn, before_name=old_name, after_name=new_name, before_path=before_path,
                        after_path=after_path, parent_id=parent_id, status="verified",
                        detail={
                            **journal_marker, "db_updated": True, "lost_ack_reconciled": lost_ack,
                            "readback": readback, "readback_verified": True,
                            "identity_invariance": {
                                "file_id": fid, "parent_id": parent_id,
                                "md5": str(item.get("current_md5") or ""),
                                "size": int(item.get("current_size") or 0),
                                "content_version": str(item.get("content_version") or ""),
                                "embedded_title_unchanged": True, "route_unchanged": True,
                            },
                        }, journal_id=journal_id,
                    )
                entry = {
                    "file_id": fid, "before_name": old_name, "after_name": new_name,
                    "before_path": before_path, "after_path": after_path, "parent_id": parent_id,
                    "md5": str(item.get("current_md5") or ""), "size": int(item.get("current_size") or 0),
                    "content_version": str(item.get("content_version") or ""),
                    "journal_id": journal_id, "lost_ack_reconciled": lost_ack,
                    "readback_verified": True,
                }
                renamed.append(entry)
            except Exception as exc:
                held_items.append({"file_id": fid, "reason": str(exc), "status": "held"})
                with db.writer() as conn:
                    conn.execute(
                        """INSERT INTO operation_journal(job_id, operation, file_id, before_parent_id, after_parent_id,
                           before_path, after_path, status, detail_json, created_utc, updated_utc)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            job_id, "rename_file", fid, parent_id, parent_id,
                            str(item.get("observed_path") or old_name), str(item.get("resulting_path") or new_name),
                            "held", canonical_json({"reason": str(exc), "plan_digest": plan_digest}),
                            utc_iso(), utc_iso(),
                        ),
                    )
                # Transport/readback/uncertainty errors fail closed; deterministic stale-preflight
                # holds also stop this bounded pilot so no further files mutate after a failure.
                aborted = True
                abort_reason = f"{fid}:{exc}"
                break

        manifest_id = "rb-fn-" + stable_fingerprint("filename_rollback", job_id, plan_digest, canonical_json(sorted(raw_ids)))[:24]
        manifest = {
            "manifest_id": manifest_id, "job_id": job_id, "feature_version": FILENAME_FEATURE_VERSION,
            "plan_digest": plan_digest, "actor": actor, "created_utc": utc_iso(),
            "exact_file_ids": raw_ids, "renamed_files": renamed, "held_items": held_items,
            "note": "Rollback renames back by exact Drive ID only after local/remote precondition checks; never overwrites concurrent edits.",
        }
        complete = (not aborted) and (len(renamed) == len(runnable)) and not held_items
        status = "completed" if complete else "held"
        with db.writer() as conn:
            conn.execute(
                """INSERT INTO rollback_manifests(manifest_id, job_id, status, created_utc, manifest_json)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(manifest_id) DO UPDATE SET status=excluded.status, manifest_json=excluded.manifest_json""",
                (manifest_id, job_id, "applied" if renamed else "prepared", manifest["created_utc"], canonical_json(manifest)),
            )
            conn.execute(
                """UPDATE jobs SET status=?, stage='completed', processed=?, succeeded=?, failed=?, held=?, updated_utc=?,
                   last_heartbeat_utc=?, progress_json=?, error_text=? WHERE job_id=?""",
                (
                    "completed" if complete else "failed", processed, len(renamed), len(held_items), len(held_items),
                    utc_iso(), utc_iso(),
                    canonical_json({"total": len(runnable), "processed": processed, "renamed": len(renamed), "held": len(held_items)}),
                    abort_reason[:500], job_id,
                ),
            )
            conn.execute(
                "INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
                (job_id, "filename_plan", canonical_json({
                    "processed": processed, "renamed": len(renamed), "held": len(held_items),
                    "aborted": aborted, "abort_reason": abort_reason[:300],
                }), utc_iso()),
            )
        return {
            "job_id": job_id,
            "status": status,
            "plan_digest": plan_digest,
            "requested": len(runnable),
            "processed": processed,
            "renamed": len(renamed),
            "renamed_items": renamed,
            "held": len(held_items),
            "held_items": held_items,
            "rollback_manifest_id": manifest_id,
            "exact_file_ids": raw_ids,
            "auto_action": AUTO_ACTION_NONE,
            "aborted": aborted,
            "abort_reason": abort_reason,
        }
    except Exception as exc:
        with db.writer() as conn:
            conn.execute(
                "UPDATE jobs SET status='failed', error_text=?, updated_utc=? WHERE job_id=?",
                (str(exc)[:500], utc_iso(), job_id),
            )
            conn.execute(
                "INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
                (job_id, "interrupted", canonical_json({
                    "processed": processed, "renamed": len(renamed), "held": len(held_items), "error": str(exc)[:300],
                }), utc_iso()),
            )
        raise


def rollback_filename_renames(
    db: V3Database,
    manifest_id: str,
    *,
    transport: FilenameDriveTransport,
    confirm: bool = False,
    actor: str = "owner",
) -> Dict[str, Any]:
    """Exact-ID rollback of verified filename renames from an applied manifest."""
    if not confirm:
        raise FilenameHold("rollback_requires_explicit_confirmation")
    with db.reader() as conn:
        row = conn.execute("SELECT * FROM rollback_manifests WHERE manifest_id=?", (manifest_id,)).fetchone()
    if not row:
        raise FilenameHold("rollback_manifest_not_found")
    manifest = json.loads(str(row["manifest_json"] or "{}"))
    if str(row["status"]) == "rolled_back":
        return {"manifest_id": manifest_id, "status": "already_rolled_back", "restored": 0, "held": 0, "held_items": []}
    restored = 0
    held: List[Dict[str, Any]] = []
    job_id = str(manifest.get("job_id") or "")
    for entry in manifest.get("renamed_files") or []:
        fid = str(entry.get("file_id") or "")
        before_name = str(entry.get("before_name") or "")
        after_name = str(entry.get("after_name") or "")
        parent_id = str(entry.get("parent_id") or "")
        if not fid or not before_name or not after_name:
            held.append({"file_id": fid, "reason": "invalid_manifest_entry"})
            continue
        try:
            with db.reader() as conn:
                dbf = _db_file_row(conn, fid)
                lock_count = int(conn.execute("SELECT COUNT(*) FROM manual_locks WHERE file_id=?", (fid,)).fetchone()[0])
            if not dbf:
                raise FilenameHold("db_file_not_found")
            remote = transport.get_file(fid)
            if not remote:
                raise FilenameHold("file_not_found_on_transport")
            if str(remote.get("name") or "") == before_name and str(dbf.get("file_name") or "") == before_name:
                restored += 1
                continue
            if lock_count:
                raise FilenameHold("manual_lock_present_rollback_blocked")
            if str(dbf.get("file_name") or "") != after_name:
                raise FilenameHold("stale_rollback_db_filename_changed")
            ok, mism = _transport_row_matches(
                remote, fid=fid, name=after_name, parent_id=parent_id,
                md5=str(entry.get("md5") or ""), size=int(entry.get("size") or 0),
            )
            if not ok:
                raise FilenameHold("stale_rollback_remote_precondition:" + ",".join(mism))
            children = transport.list_children(parent_id)
            old_key = _name_key(before_name)
            conflicts = [c for c in children if str(c.get("id") or "") != fid and _name_key(str(c.get("name") or "")) == old_key]
            if conflicts:
                raise FilenameHold("rollback_target_name_collision:" + ",".join(sorted(str(c.get("id")) for c in conflicts)[:5]))
            transport.rename_file(fid, before_name)
            rb = transport.get_file(fid)
            if not rb:
                raise FilenameHold("rollback_readback_missing")
            ok_rb, mism_rb = _transport_row_matches(
                rb, fid=fid, name=before_name, parent_id=parent_id,
                md5=str(entry.get("md5") or ""), size=int(entry.get("size") or 0),
            )
            if not ok_rb:
                raise FilenameHold("rollback_readback_mismatch:" + ",".join(mism_rb))
            with db.writer() as conn:
                cur = _db_file_row(conn, fid)
                if not cur or str(cur.get("file_name") or "") != after_name:
                    raise FilenameHold("concurrent_db_change_after_rollback_remote")
                old_obs = str(cur.get("observed_path") or "")
                restored_path = update_observed_path(old_obs, after_name, before_name) if old_obs else old_obs
                conn.execute(
                    "UPDATE files SET file_name=?, observed_path=?, updated_utc=? WHERE file_id=?",
                    (before_name, restored_path, utc_iso(), fid),
                )
                for loc in conn.execute("SELECT role, root_id, file_id, parent_id, path_json FROM file_locations WHERE file_id=?", (fid,)).fetchall():
                    try:
                        segs = json.loads(str(loc["path_json"] or "[]"))
                    except Exception:
                        continue
                    if isinstance(segs, list) and segs and str(segs[-1]) == after_name:
                        segs[-1] = before_name
                        conn.execute(
                            "UPDATE file_locations SET path_json=?, observed_utc=? WHERE role=? AND root_id=? AND file_id=?",
                            (canonical_json(segs), utc_iso(), loc["role"], loc["root_id"], fid),
                        )
                org_row = conn.execute("SELECT observed_path FROM organisation_state WHERE file_id=?", (fid,)).fetchone()
                if org_row and str(org_row["observed_path"] or "").endswith(after_name):
                    conn.execute(
                        "UPDATE organisation_state SET observed_path=?, updated_utc=? WHERE file_id=?",
                        (update_observed_path(str(org_row["observed_path"]), after_name, before_name), utc_iso(), fid),
                    )
                conn.execute(
                    """INSERT INTO operation_journal(job_id, operation, file_id, before_parent_id, after_parent_id,
                       before_path, after_path, status, detail_json, created_utc, updated_utc)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        job_id, "rollback_rename_file", fid, parent_id, parent_id,
                        str(entry.get("after_path") or after_name), str(entry.get("before_path") or before_name),
                        "verified", canonical_json({"manifest_id": manifest_id, "actor": actor, "readback_verified": True}),
                        utc_iso(), utc_iso(),
                    ),
                )
            restored += 1
        except Exception as exc:
            held.append({"file_id": fid, "reason": str(exc)})
    status = "rolled_back" if not held else "rollback_partial_hold"
    with db.writer() as conn:
        conn.execute(
            "UPDATE rollback_manifests SET status=? WHERE manifest_id=?",
            ("rolled_back" if not held else "applied", manifest_id),
        )
        conn.execute(
            "INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
            (job_id or manifest_id, "rollback", canonical_json({"restored": restored, "held": held, "status": status}), utc_iso()),
        )
    return {"manifest_id": manifest_id, "status": status, "restored": restored, "held": len(held), "held_items": held}
