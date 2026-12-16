"""Opt-in owner organisation taxonomy routing policy (v2.2.9 RC3 follow-up).

Separates **musical classification** from **physical Vault organisation**:

* Musical classification (provider evidence, canonical genre/subgenre, confidence, provenance)
  is NEVER relabeled or overwritten.
* Under the opt-in policy ``hardstyle_happy_hardcore`` (default ``default`` preserves existing
  behaviour for all other users), exact whole-label matches for ``Happy Hardcore`` and
  ``UK Hardcore`` (case/spacing-normalised by :func:`musicvault.core.matcher.norm`) route to one
  canonical physical Vault path: ``Hardstyle/Happy Hardcore``.
* No substring matching of ``Hardcore``, ``Hardstyle``, or unrelated hybrids is ever performed.
* Weak, ineligible, unverified, or conflicting evidence never triggers this override.
* Resolution requires proving ``Hardstyle`` is a unique live direct child of configured Vault and
  ``Happy Hardcore`` is a unique live non-trashed direct child of that ``Hardstyle`` folder, with
  complete listings and non-overlapping ancestry. Missing, ambiguous, or incomplete folders hold
  closed — never falling back to Vault root, ``Hardstyle`` alone, or ``Hardcore/Happy Hardcore``.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from .genre import canonical_genre, canonical_subgenre
from .matcher import norm

OWNER_TAXONOMY_POLICY_VERSION = "owner_taxonomy_v1"

POLICY_DEFAULT = "default"
POLICY_HARDSTYLE_HAPPY_HARDCORE = "hardstyle_happy_hardcore"
VALID_OWNER_TAXONOMY_POLICIES = (
    POLICY_DEFAULT,
    POLICY_HARDSTYLE_HAPPY_HARDCORE,
)

# Exact whole-label aliases ONLY (normalised via musicvault.core.matcher.norm).
# Deliberately excludes bare "hardcore", "hardstyle", "deephappyhardcore", and unrelated hybrids.
HAPPY_HARDCORE_EXACT_ALIASES = frozenset({"happyhardcore", "ukhardcore"})

CANONICAL_ORG_PARENT = "Hardstyle"
CANONICAL_ORG_SUBGENRE = "Happy Hardcore"
CANONICAL_ORG_PATH = f"{CANONICAL_ORG_PARENT}/{CANONICAL_ORG_SUBGENRE}"


def normalize_owner_taxonomy_policy(value: Any) -> str:
    """Normalise an owner taxonomy policy token, failing closed on unknown values."""
    raw = str(value or "").strip().lower()
    if not raw or raw in ("default", "off", "none", "false", "0"):
        return POLICY_DEFAULT
    if raw in (
        POLICY_HARDSTYLE_HAPPY_HARDCORE,
        "owner_v1",
        "owner_hardstyle_happy_hardcore",
        "hardstyle/happy_hardcore",
        "hardstyle/happy hardcore",
    ):
        return POLICY_HARDSTYLE_HAPPY_HARDCORE
    raise ValueError(
        f"Unsupported owner taxonomy policy {value!r}. "
        f"Use one of: {', '.join(VALID_OWNER_TAXONOMY_POLICIES)}."
    )


def owner_taxonomy_policy_from_config(config: Any) -> str:
    """Resolve the configured opt-in owner taxonomy policy (defaults to ``default``)."""
    if config is None:
        return POLICY_DEFAULT
    raw = ""
    try:
        raw = str(config.get("OWNER_TAXONOMY_POLICY", "") or "").strip()
    except Exception:
        raw = str(getattr(config, "owner_taxonomy_policy", "") or "").strip()
    if raw:
        return normalize_owner_taxonomy_policy(raw)
    try:
        if bool(config.get_bool("OWNER_TAXONOMY_HARDSTYLE_HAPPY_HARDCORE", False)):
            return POLICY_HARDSTYLE_HAPPY_HARDCORE
    except Exception:
        pass
    return POLICY_DEFAULT


def is_exact_happy_hardcore_alias(label: Any) -> bool:
    """Return True ONLY for exact whole-label ``Happy Hardcore`` or ``UK Hardcore`` aliases.

    Case/spacing/punctuation normalised by the established ``norm()`` normaliser. Never matches
    substrings like ``Hardcore``, ``Hardstyle``, ``Mainstream Hardcore``, or ``Deep Happy Hardcore``.
    """
    raw = str(label or "").strip()
    if not raw:
        return False
    return norm(raw) in HAPPY_HARDCORE_EXACT_ALIASES


def aliases_agree_happy_hardcore(left: Any, right: Any) -> bool:
    """Return True when two labels are both exact Happy Hardcore / UK Hardcore aliases."""
    return is_exact_happy_hardcore_alias(left) and is_exact_happy_hardcore_alias(right)


def resolve_organisation_route(
    *,
    policy: Any,
    parent_eligible: bool,
    musical_parent: Any,
    musical_subgenre: Any = "",
    raw_genre_label: Any = "",
    manual_locked_genre: Any = "",
    manual_locked_subgenre: Any = "",
    manual_ok: bool = True,
) -> Dict[str, Any]:
    """Compute physical Vault organisation target strictly separate from musical classification.

    Weak/ineligible evidence (``parent_eligible=False``) or held manual authority
    (``manual_ok=False``) NEVER triggers the override. Original musical labels are preserved
    intact alongside the organisation path.
    """
    norm_policy = normalize_owner_taxonomy_policy(policy)
    m_parent = canonical_genre(str(musical_parent or "")) or str(musical_parent or "").strip()
    m_sub = canonical_subgenre(str(musical_subgenre or "")) or str(musical_subgenre or "").strip()
    raw_lbl = str(raw_genre_label or "").strip()
    locked_g = str(manual_locked_genre or "").strip()
    locked_s = str(manual_locked_subgenre or "").strip()

    default_path = f"{m_parent}/{m_sub}" if (m_parent and m_sub) else m_parent
    base: Dict[str, Any] = {
        "policy": norm_policy,
        "policy_version": OWNER_TAXONOMY_POLICY_VERSION if norm_policy != POLICY_DEFAULT else "",
        "override_applied": False,
        "musical_parent": m_parent,
        "musical_subgenre": m_sub,
        "org_parent": m_parent,
        "org_subgenre": m_sub,
        "org_path": default_path,
        "require_exact_nested": False,
        "matched_alias": "",
        "reason": "default_taxonomy" if norm_policy == POLICY_DEFAULT else "no_owner_taxonomy_override",
    }

    if norm_policy != POLICY_HARDSTYLE_HAPPY_HARDCORE:
        return base
    if not parent_eligible or not manual_ok or not m_parent:
        base["reason"] = "override_not_applied_ineligible_or_held"
        return base

    # Check explicit manual parent lock first: if the operator locked a different parent (e.g.
    # Hardcore or Techno), honour that explicit parent and never trigger the Happy Hardcore override.
    if locked_g and not is_exact_happy_hardcore_alias(locked_g):
        base["reason"] = f"manual_parent_lock_preserved:{locked_g}"
        return base

    # Match ONLY exact whole-label aliases (Happy Hardcore / UK Hardcore) on the accepted musical
    # parent or explicit locked alias (never substring matching, never weak/unaccepted hints).
    # Note: Deep Happy Hardcore is a distinct label (norm='deephappyhardcore') and must NOT match
    # unless the explicit accepted label itself is Happy Hardcore / UK Hardcore.
    if m_sub and norm(m_sub) not in HAPPY_HARDCORE_EXACT_ALIASES:
        # e.g., Deep Happy Hardcore subgenre is a distinct label, not an exact alias
        base["reason"] = f"distinct_subgenre_not_exact_alias:{m_sub}"
        return base

    matched_alias = ""
    for candidate_label in (locked_g, locked_s, raw_lbl, m_parent, m_sub):
        if candidate_label and is_exact_happy_hardcore_alias(candidate_label):
            matched_alias = str(candidate_label).strip()
            break

    if not matched_alias or m_parent != "Happy Hardcore":
        return base

    return {
        "policy": norm_policy,
        "policy_version": OWNER_TAXONOMY_POLICY_VERSION,
        "override_applied": True,
        "musical_parent": m_parent,
        "musical_subgenre": m_sub,
        "org_parent": CANONICAL_ORG_PARENT,
        "org_subgenre": CANONICAL_ORG_SUBGENRE,
        "org_path": CANONICAL_ORG_PATH,
        "require_exact_nested": True,
        "matched_alias": matched_alias,
        "reason": (
            f"owner_taxonomy_v1: exact alias {matched_alias!r} routes physically to "
            f"{CANONICAL_ORG_PATH} while preserving musical classification {m_parent!r}"
        ),
    }
