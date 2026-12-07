"""One explicit library-scope contract: ``source`` / ``vault`` / ``all`` (v2.1.7 P0A).

Before this module the repository spoke three overlapping vocabularies:

* ``source`` / ``destination`` / ``all`` (process, run, replay, scan);
* ``library`` / ``source`` / ``vault`` (validate, diagnose, review-export);
* an implicit ``is_live_source = 1`` filter inside the hydration and research selectors that
  quietly restricted engine work to the source root.

Those are the same three ideas. This module is the single normaliser so a new surface cannot invent
a fourth spelling, and so "all" always means the deduplicated exact-ID union of the configured
source **and** the Vault root (including nested folders) rather than "everything except the Vault".

The contract is deliberately conservative:

* :data:`SCOPE_SOURCE` keeps every legacy behaviour that already meant source-only. The hydration
  and research selectors default to it, so no existing mutating command silently widens scope.
* :data:`SCOPE_ALL` is the default only for the new read-only full-library audit.
* :func:`membership_clause` never invents membership: it reads ``root_membership``, which the
  scanner writes per role, so a Vault-only file is never treated as a source record and an
  overlapping file is never counted twice.
"""
from __future__ import annotations

from typing import Any, Dict, Sequence, Tuple

SCOPE_VERSION = "library_scope_v2.1.7"

SCOPE_SOURCE = "source"
SCOPE_VAULT = "vault"
SCOPE_ALL = "all"

SCOPE_ORDER: Tuple[str, ...] = (SCOPE_SOURCE, SCOPE_VAULT, SCOPE_ALL)

# Every spelling the repository uses, mapped onto the three scopes. ``library`` is the validation
# vocabulary for "the whole reconciled inventory"; ``destination`` is the older name for the Vault.
SCOPE_ALIASES: Dict[str, str] = {
    "source": SCOPE_SOURCE,
    "src": SCOPE_SOURCE,
    "s": SCOPE_SOURCE,
    "vault": SCOPE_VAULT,
    "destination": SCOPE_VAULT,
    "dest": SCOPE_VAULT,
    "d": SCOPE_VAULT,
    "all": SCOPE_ALL,
    "library": SCOPE_ALL,
    "both": SCOPE_ALL,
    "unified": SCOPE_ALL,
}

# Role names exactly as ``root_membership.role`` stores them.
_ROLE_SOURCE = "source"
_ROLE_VAULT = "destination"


def normalize_scope(value: Any, *, default: str = SCOPE_ALL) -> str:
    """Return one of the three canonical scopes, or raise on an unknown spelling.

    A blank/omitted value resolves to ``default`` so a caller can choose its own legacy default
    (the mutating pipelines pass ``default=SCOPE_SOURCE``). An unknown value is an error rather
    than a silent fallback: mis-scoping a library operation is exactly the class of bug this
    contract exists to prevent.
    """
    text = str(value or "").strip().casefold()
    if not text:
        return normalize_scope(default, default=SCOPE_ALL)
    if text in SCOPE_ALIASES:
        return SCOPE_ALIASES[text]
    raise ValueError(
        f"unknown library scope {value!r}; expected one of {', '.join(SCOPE_ORDER)} "
        "(aliases: destination, library, both)"
    )


def scope_roles(scope: Any) -> Tuple[str, ...]:
    """``root_membership.role`` values that belong to a scope."""
    canonical = normalize_scope(scope)
    if canonical == SCOPE_SOURCE:
        return (_ROLE_SOURCE,)
    if canonical == SCOPE_VAULT:
        return (_ROLE_VAULT,)
    return (_ROLE_SOURCE, _ROLE_VAULT)


def scope_locations(scope: Any) -> Tuple[str, ...]:
    """Validation location buckets a scope covers.

    ``all`` keeps the unknown/stale-root buckets so an unmapped file is reported explicitly
    instead of disappearing from the totals (unknown is not success).
    """
    from .validation import (
        LOCATION_BOTH,
        LOCATION_DESTINATION,
        LOCATION_SOURCE,
        LOCATION_STALE_ROOT,
        LOCATION_UNMAPPED,
    )

    canonical = normalize_scope(scope)
    if canonical == SCOPE_SOURCE:
        return (LOCATION_SOURCE, LOCATION_BOTH)
    if canonical == SCOPE_VAULT:
        return (LOCATION_DESTINATION, LOCATION_BOTH)
    return (LOCATION_SOURCE, LOCATION_DESTINATION, LOCATION_BOTH, LOCATION_UNMAPPED, LOCATION_STALE_ROOT)


def membership_clause(
    scope: Any,
    *,
    table_alias: str = "tracks",
    file_column: str = "file_id",
) -> Tuple[str, Tuple[str, ...]]:
    """SQL ``EXISTS`` clause plus parameters selecting records in ``scope``.

    The clause reads membership rather than ``is_live_source``, so a file that lives only in the
    Vault is selectable when the caller explicitly asks for the Vault or the whole library. It is
    used as an *additional* filter: existing quarantine/staleness/version predicates stay in force.
    """
    canonical = normalize_scope(scope)
    roles = scope_roles(canonical)
    placeholders = ", ".join("?" for _ in roles)
    clause = (
        "EXISTS (SELECT 1 FROM root_membership rm "
        f"WHERE rm.file_id = {table_alias}.{file_column} AND rm.role IN ({placeholders}))"
    )
    return clause, tuple(roles)


def membership_sql_literal(
    scope: Any,
    *,
    table_alias: str = "tracks",
    file_column: str = "file_id",
) -> str:
    """Same filter as :func:`membership_clause`, with the fixed role constants inlined.

    Used by the DB selectors, which build a larger SQL string with positional parameters that must
    keep their existing order. The inlined values come only from this module's private constants, so
    no caller input reaches the SQL text.
    """
    roles = scope_roles(scope)
    quoted = ", ".join("'" + role.replace("'", "''") + "'" for role in roles)
    return (
        "EXISTS (SELECT 1 FROM root_membership rm "
        f"WHERE rm.file_id = {table_alias}.{file_column} AND rm.role IN ({quoted}))"
    )


def membership_count_clause(scope: Any, *, column: str = "file_id") -> Tuple[str, Tuple[str, ...]]:
    """SQL condition for counting distinct IDs in a scope (used by audit/report totals)."""
    canonical = normalize_scope(scope)
    roles = scope_roles(canonical)
    placeholders = ", ".join("?" for _ in roles)
    return (
        f"SELECT COUNT(DISTINCT rm.{column}) FROM root_membership rm WHERE rm.role IN ({placeholders})",
        tuple(roles),
    )


def describe_scope(scope: Any = SCOPE_ALL) -> Dict[str, Any]:
    """Machine-readable description for reports, plans and the menu."""
    canonical = normalize_scope(scope)
    roles = scope_roles(canonical)
    return {
        "scope": canonical,
        "roles": list(roles),
        "locations": list(scope_locations(canonical)),
        "includes_source": _ROLE_SOURCE in roles,
        "includes_vault": _ROLE_VAULT in roles,
        "deduplicated_exact_ids": True,
        "description": {
            SCOPE_SOURCE: "configured source root only",
            SCOPE_VAULT: "configured Vault root only, including nested folders",
            SCOPE_ALL: "deduplicated exact-ID union of the source root and the Vault root",
        }[canonical],
    }


def scope_label(scope: Any) -> str:
    """Short human label used in terminal summaries."""
    canonical = normalize_scope(scope)
    return {
        SCOPE_SOURCE: "source",
        SCOPE_VAULT: "vault",
        SCOPE_ALL: "all (source + vault)",
    }[canonical]


def scope_summary_line(scope: Any, counts: Dict[str, Any]) -> str:
    """One-line, denominator-explicit scope sentence (no inferred counts)."""
    canonical = normalize_scope(scope)
    return (
        f"scope={scope_label(canonical)} | source={int(counts.get('source', 0))} "
        f"vault={int(counts.get('vault', 0))} union={int(counts.get('union', 0))} "
        f"overlap={int(counts.get('overlap', 0))}"
    )
