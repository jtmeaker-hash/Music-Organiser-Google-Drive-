"""Canonical V3 classification taxonomy and safe folder paths.

Owner's exact simplified labels:
  Hardstyle -> Euphoric, Mainstream, Rawstyle, Party Hardstyle
  Hardcore  -> HappyHardcore, Slowtempo
Slowtempo belongs under Hardcore, not Hardstyle.
Other supported hardcore branches (Frenchcore, Uptempo, etc.) and other genre families are
preserved.  Ambiguous hybrid labels (for example Rawphoric) require explicit policy + evidence
and are never silently flattened.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from .util import norm

TAXONOMY_VERSION = "v3_owner_taxonomy_v2"

# Canonical parent -> canonical subgenre options.  Order is stable and used by Sheet dropdowns.
OWNER_TAXONOMY: Dict[str, Tuple[str, ...]] = {
    "Hardstyle": ("Euphoric", "Mainstream", "Rawstyle", "Party Hardstyle", "HappyHardcore"),
    "Hardcore": (
        "Slowtempo", "Frenchcore", "Uptempo", "Gabber",
        "Mainstream Hardcore", "Frenchtempo / Hybrid", "Doomcore", "Speedcore", "J-Core",
    ),
    "Techno": ("Hypertechno", "Hard Techno", "Industrial Techno", "Acid Techno", "Peak Time Techno"),
    "Trance": ("Psytrance", "Hard Trance", "Uplifting Trance", "Tech Trance", "Progressive Trance"),
    "Drum & Bass": ("Jump Up", "Liquid", "Neurofunk", "Dancefloor"),
    "House": (
        "Progressive House", "Electro House", "Deep House", "Euro House", "Big Room",
        "Tribal House", "Bass House", "Slap House", "Tech House", "Future House", "Tropical House",
    ),
    "Dubstep": ("Melodic Dubstep", "Riddim", "Brostep"),
    "Pop & Alternative": ("Dance Pop", "Alt Pop"),
    "Rock": ("Pop Punk", "Alternative Rock", "Indie Rock", "Metalcore"),
    "Hip-Hop & Rap": ("Phonk", "Drift Phonk", "Melodic Rap", "Hardcore Hip-Hop", "East Coast Hip-Hop", "Pop Rap"),
    "Dance & Club": (),
    "UK Garage": (),
    "Hard Bounce": (),
    "Reggae": (),
    "Jungle": (),
    "Bassline": (),
    "Ambient": (),
    "Disco": (),
    "Funk": (),
    "Soul": (),
    "Jazz": (),
    "Classical": (),
    "Breakbeat": (),
    "Electro": (),
    "Trap": (),
    "R&B": (),
    "Country": (),
}

# Parent label aliases -> canonical parent display name.
PARENT_ALIASES: Dict[str, str] = {
    "hardstyle": "Hardstyle",
    "hard style": "Hardstyle",
    "hs": "Hardstyle",
    "hardcore": "Hardcore",
    "hard core": "Hardcore",
    "hc": "Hardcore",
    "happy hardcore": "Hardcore",
    "happyhardcore": "Hardcore",
    "uk hardcore": "Hardcore",
    "ukhardcore": "Hardcore",
    "frenchcore": "Hardcore",
    "uptempo": "Hardcore",
    "uptempo hardcore": "Hardcore",
    "gabber": "Hardcore",
    "speedcore": "Hardcore",
    "techno": "Techno",
    "trance": "Trance",
    "drum & bass": "Drum & Bass",
    "drum and bass": "Drum & Bass",
    "drum n bass": "Drum & Bass",
    "dnb": "Drum & Bass",
    "d&b": "Drum & Bass",
    "house": "House",
    "dubstep": "Dubstep",
    "pop": "Pop & Alternative",
    "pop & alternative": "Pop & Alternative",
    "pop and alternative": "Pop & Alternative",
    "rock": "Rock",
    "hip-hop": "Hip-Hop & Rap",
    "hip hop": "Hip-Hop & Rap",
    "hip-hop & rap": "Hip-Hop & Rap",
    "hip hop & rap": "Hip-Hop & Rap",
    "rap": "Hip-Hop & Rap",
    "dance & club": "Dance & Club",
    "dance and club": "Dance & Club",
    "dance club": "Dance & Club",
    "dance": "Dance & Club",
    "club": "Dance & Club",
    "uk garage": "UK Garage",
    "hard bounce": "Hard Bounce",
    "reggae": "Reggae",
    "jungle": "Jungle",
    "bassline": "Bassline",
    "ambient": "Ambient",
    "disco": "Disco",
    "funk": "Funk",
    "soul": "Soul",
    "jazz": "Jazz",
    "classical": "Classical",
    "breakbeat": "Breakbeat",
    "electro": "Electro",
    "trap": "Trap",
    "r&b": "R&B",
    "rnb": "R&B",
    "country": "Country",
}

# Subgenre aliases -> canonical (parent, subgenre).
SUBGENRE_ALIASES: Dict[str, Tuple[str, str]] = {}


def _add_sub_aliases() -> None:
    for parent, subs in OWNER_TAXONOMY.items():
        for sub in subs:
            SUBGENRE_ALIASES[norm(sub)] = (parent, sub)
    extra = {
        "euphoric": ("Hardstyle", "Euphoric"),
        "euphorichardstyle": ("Hardstyle", "Euphoric"),
        "euphoricclassic": ("Hardstyle", "Euphoric"),
        "melodichardstyle": ("Hardstyle", "Euphoric"),
        "mainstream": ("Hardstyle", "Mainstream"),
        "mainstreamhardstyle": ("Hardstyle", "Mainstream"),
        "festivalhardstyle": ("Hardstyle", "Mainstream"),
        "mainstreamfestivalhardstyle": ("Hardstyle", "Mainstream"),
        "rawstyle": ("Hardstyle", "Rawstyle"),
        "rawstylemodern": ("Hardstyle", "Rawstyle"),
        "partuhardstyle": ("Hardstyle", "Party Hardstyle"),
        "partyhardstyle": ("Hardstyle", "Party Hardstyle"),
        "happyhardcore": ("Hardstyle", "HappyHardcore"),
        "ukhardcore": ("Hardstyle", "HappyHardcore"),
        "uk hardcore": ("Hardstyle", "HappyHardcore"),
        "slowtempo": ("Hardcore", "Slowtempo"),
        "slow tempo": ("Hardcore", "Slowtempo"),
        "deephappyhardcore": ("Hardstyle", "HappyHardcore"),
        "frenchcore": ("Hardcore", "Frenchcore"),
        "uptempo": ("Hardcore", "Uptempo"),
        "uptempohardcore": ("Hardcore", "Uptempo"),
        "gabba": ("Hardcore", "Gabber"),
        "earlyhardcore": ("Hardcore", "Gabber"),
        "mainstreamhardcore": ("Hardcore", "Mainstream Hardcore"),
        "hardcoretechno": ("Hardcore", "Mainstream Hardcore"),
        "frenchtempo": ("Hardcore", "Frenchtempo / Hybrid"),
        "frenchtempohybrid": ("Hardcore", "Frenchtempo / Hybrid"),
        "frenchcorehybrid": ("Hardcore", "Frenchtempo / Hybrid"),
        "jcore": ("Hardcore", "J-Core"),
        "doomcore": ("Hardcore", "Doomcore"),
        "speedcore": ("Hardcore", "Speedcore"),
        "jumpup": ("Drum & Bass", "Jump Up"),
        "liquiddnb": ("Drum & Bass", "Liquid"),
        "liquid": ("Drum & Bass", "Liquid"),
        "neurofunk": ("Drum & Bass", "Neurofunk"),
        "dancefloor": ("Drum & Bass", "Dancefloor"),
        "dancefloordnb": ("Drum & Bass", "Dancefloor"),
        "bigroomhouse": ("House", "Big Room"),
        "riddimdubstep": ("Dubstep", "Riddim"),
        "bedroompop": ("Pop & Alternative", "Alt Pop"),
        "hardcorerap": ("Hip-Hop & Rap", "Hardcore Hip-Hop"),
        "eastcoastrap": ("Hip-Hop & Rap", "East Coast Hip-Hop"),
        "phonk": ("Hip-Hop & Rap", "Phonk"),
        "driftphonk": ("Hip-Hop & Rap", "Drift Phonk"),
    }
    for alias, pair in extra.items():
        SUBGENRE_ALIASES.setdefault(norm(alias), pair)


_add_sub_aliases()

# Ambiguous labels that require explicit mapping policy + evidence before any automatic route.
AMBIGUOUS_SUBGENRES: Dict[str, Dict[str, Any]] = {
    norm("Rawphoric"): {
        "label": "Rawphoric",
        "possible_parents": ["Hardstyle"],
        "possible_subgenres": ["Rawstyle", "Euphoric"],
        "reason": "rawphoric_hybrid_requires_explicit_policy",
    },
    norm("Euphoric Party"): {
        "label": "Euphoric Party",
        "possible_parents": ["Hardstyle"],
        "possible_subgenres": ["Euphoric", "Party Hardstyle"],
        "reason": "euphoric_party_hybrid_requires_explicit_policy",
    },
    norm("Euphoric Rawstyle"): {
        "label": "Euphoric Rawstyle",
        "possible_parents": ["Hardstyle"],
        "possible_subgenres": ["Euphoric", "Rawstyle"],
        "reason": "euphoric_rawstyle_hybrid_requires_explicit_policy",
    },
}

# Labels explicitly known to conflict with the owner taxonomy and must be reviewed, not converted.
EXPLICIT_REVIEW_ALIASES: Dict[str, str] = {
    norm("slowtempo hardstyle"): "slowtempo_belongs_under_hardcore_not_hardstyle",
    norm("rawphoric"): "rawphoric_hybrid_requires_explicit_policy",
}

SUBGENRE_PARENT: Dict[str, str] = {
    sub: parent for parent, subs in OWNER_TAXONOMY.items() for sub in subs
}


class TaxonomyError(ValueError):
    pass


def _clean(text: Any) -> str:
    return " ".join(str(text or "").replace("_", " ").replace("-", " ").split())


def resolve_parent(label: Any) -> Dict[str, Any]:
    raw = str(label or "").strip()
    if not raw:
        return {"canonical": "", "status": "missing", "raw": raw, "reason": "no_parent_label"}
    n = norm(raw)
    if n in EXPLICIT_REVIEW_ALIASES:
        return {"canonical": "", "status": "review", "raw": raw, "reason": EXPLICIT_REVIEW_ALIASES[n]}
    if n in SUBGENRE_ALIASES:
        parent, _sub = SUBGENRE_ALIASES[n]
        return {
            "canonical": parent, "status": "aliased", "raw": raw,
            "reason": f"subgenre_label_maps_to_parent:{parent}",
            "implied_subgenre": _sub,
        }
    for alias, canonical in PARENT_ALIASES.items():
        if norm(alias) == n:
            return {"canonical": canonical, "status": "aliased" if alias != canonical else "canonical", "raw": raw, "reason": "parent_alias"}
    return {"canonical": "", "status": "unknown", "raw": raw, "reason": "unknown_parent_label"}


def resolve_subgenre(label: Any) -> Dict[str, Any]:
    raw = str(label or "").strip()
    if not raw:
        return {"canonical": "", "parent": "", "status": "missing", "raw": raw, "reason": "no_subgenre_label"}
    # Strip historical review marker for classification but preserve raw provenance.
    work = re.sub(r"(?i)\s*\(review\)\s*$", "", raw).strip()
    n = norm(work)
    if n in AMBIGUOUS_SUBGENRES:
        info = dict(AMBIGUOUS_SUBGENRES[n])
        return {
            "canonical": "", "parent": "", "status": "review", "raw": raw, "reason": info["reason"],
            "possible_subgenres": info["possible_subgenres"], "possible_parents": info["possible_parents"],
        }
    if n in EXPLICIT_REVIEW_ALIASES:
        return {"canonical": "", "parent": "", "status": "review", "raw": raw, "reason": EXPLICIT_REVIEW_ALIASES[n]}
    if n in SUBGENRE_ALIASES:
        parent, sub = SUBGENRE_ALIASES[n]
        return {
            "canonical": sub, "parent": parent,
            "status": "aliased" if norm(work) != norm(sub) else "canonical",
            "raw": raw, "reason": "subgenre_alias",
        }
    return {"canonical": "", "parent": "", "status": "unknown", "raw": raw, "reason": "unknown_subgenre_label"}


def subgenre_options_for_parent(parent: Any) -> List[str]:
    resolved = resolve_parent(parent)["canonical"]
    if not resolved:
        return []
    return list(OWNER_TAXONOMY.get(resolved, ()))


def all_parent_genres() -> List[str]:
    return list(OWNER_TAXONOMY.keys())


def validate_taxonomy_contract() -> Dict[str, Any]:
    """Assert owner's exact simplified Hardstyle/Hardcore labels and ambiguous hybrid review."""
    errors: List[str] = []
    if OWNER_TAXONOMY.get("Hardstyle") != ("Euphoric", "Mainstream", "Rawstyle", "Party Hardstyle", "HappyHardcore"):
        errors.append("hardstyle_labels_mismatch")
    if OWNER_TAXONOMY.get("Hardcore", ())[:1] != ("Slowtempo",):
        errors.append("hardcore_labels_mismatch")
    if SUBGENRE_PARENT.get("HappyHardcore") != "Hardstyle":
        errors.append("happyhardcore_not_under_hardstyle")
    if SUBGENRE_PARENT.get("Slowtempo") != "Hardcore":
        errors.append("slowtempo_not_under_hardcore")
    for extra in ("Frenchcore", "Uptempo"):
        if SUBGENRE_PARENT.get(extra) != "Hardcore":
            errors.append(f"missing_hardcore_branch:{extra}")
    for label in ("Rawphoric", "Euphoric Party", "Euphoric Rawstyle"):
        r = resolve_subgenre(label)
        if r.get("status") != "review":
            errors.append(f"ambiguous_not_review:{label}")
    return {"ok": not errors, "errors": errors}


def validate_taxonomy() -> Dict[str, Any]:
    """Detect alias collisions and invalid canonical pairs at import/startup time."""
    collisions: List[Dict[str, Any]] = []
    seen: Dict[str, str] = {}
    for alias, parent in PARENT_ALIASES.items():
        key = norm(alias)
        if key in seen and seen[key] != parent:
            collisions.append({"kind": "parent_alias", "alias": alias, "first": seen[key], "second": parent})
        seen[key] = parent
    sub_seen: Dict[str, Tuple[str, str]] = {}
    for alias, pair in SUBGENRE_ALIASES.items():
        key = norm(alias)
        if key in sub_seen and sub_seen[key] != pair:
            collisions.append({"kind": "subgenre_alias", "alias": alias, "first": list(sub_seen[key]), "second": list(pair)})
        sub_seen[key] = pair
    for parent, subs in OWNER_TAXONOMY.items():
        for sub in subs:
            if SUBGENRE_PARENT.get(sub) != parent:
                collisions.append({"kind": "subgenre_parent_mismatch", "parent": parent, "subgenre": sub})
    return {
        "taxonomy_version": TAXONOMY_VERSION,
        "parents": len(OWNER_TAXONOMY),
        "subgenres": len(SUBGENRE_PARENT),
        "collisions": collisions,
        "valid": not collisions,
    }


def classify(parent_label: Any = "", subgenre_label: Any = "", *, explicit_policy: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Resolve raw labels to canonical parent/subgenre and a safe organisation path."""
    raw_parent = str(parent_label or "").strip()
    raw_sub = str(subgenre_label or "").strip()
    p_res = resolve_parent(raw_parent) if raw_parent else {"canonical": "", "status": "missing", "raw": "", "reason": "no_parent_label"}
    s_res = resolve_subgenre(raw_sub) if raw_sub else {"canonical": "", "parent": "", "status": "missing", "raw": "", "reason": "no_subgenre_label"}

    parent = p_res.get("canonical") or ""
    sub = s_res.get("canonical") or ""
    # If parent is an alias whose exact label is Happy Hardcore / UK Hardcore, derive owner subgenre.
    if raw_parent and norm(raw_parent) in ("happyhardcore", "ukhardcore"):
        parent = "Hardstyle"
        if not sub:
            sub = "HappyHardcore"
            s_res = {"canonical": sub, "parent": "Hardstyle", "status": "aliased", "raw": raw_parent, "reason": "happy_hardcore_parent_label_maps_to_hardstyle_subgenre"}
    # Migrate the legacy owner pair Hardcore/HappyHardcore to its corrected parent.
    # This keeps existing persisted decisions routable without rewriting evidence history.
    if parent == "Hardcore" and sub == "HappyHardcore":
        parent = "Hardstyle"
        p_res = {
            "canonical": "Hardstyle",
            "status": "aliased",
            "raw": raw_parent,
            "reason": "legacy_happyhardcore_parent_migrated_to_hardstyle",
        }
    # If only a subgenre was provided, use its canonical parent.
    if not parent and sub:
        parent = SUBGENRE_PARENT.get(sub, "")
    if not parent and s_res.get("status") == "review" and explicit_policy:
        policy_parent = ""
        policy_sub = ""
        if isinstance(explicit_policy, Mapping):
            if explicit_policy.get("parent") or explicit_policy.get("subgenre"):
                policy_parent = str(explicit_policy.get("parent") or "").strip()
                policy_sub = str(explicit_policy.get("subgenre") or "").strip()
            else:
                mapped = explicit_policy.get(raw_sub) or explicit_policy.get(norm(raw_sub)) or {}
                if isinstance(mapped, Mapping):
                    policy_parent = str(mapped.get("parent") or "").strip()
                    policy_sub = str(mapped.get("subgenre") or mapped.get("canonical") or "").strip()
                else:
                    policy_sub = str(mapped or "").strip()
        if policy_sub:
            sub_res = resolve_subgenre(policy_sub)
            sub_can = str(sub_res.get("canonical") or "")
            if sub_can:
                canonical_parent = SUBGENRE_PARENT.get(sub_can, "")
                parent_res = resolve_parent(policy_parent) if policy_parent else {"canonical": canonical_parent}
                if parent_res.get("canonical") == canonical_parent:
                    parent = canonical_parent
                    sub = sub_can
                    s_res = {"canonical": sub, "parent": parent, "status": "explicit_policy", "raw": raw_sub, "reason": "explicit_owner_mapping_policy"}

    requires_review = False
    reasons: List[str] = []
    if p_res.get("status") == "review":
        requires_review = True
        reasons.append(p_res.get("reason") or "parent_review")
    if s_res.get("status") == "review":
        requires_review = True
        reasons.append(s_res.get("reason") or "subgenre_review")
    if not parent:
        reasons.append("parent_unresolved")
    if sub:
        configured_parent = SUBGENRE_PARENT.get(sub)
        if not configured_parent:
            requires_review = True
            reasons.append(f"unknown_canonical_subgenre:{sub}")
        elif parent and configured_parent != parent:
            requires_review = True
            reasons.append(f"subgenre_parent_mismatch:{sub}->{configured_parent}")
            # Do not silently convert parent/label; keep parent and mark subgenre unusable.
            sub = ""
    if raw_sub and not sub and s_res.get("status") not in ("missing", "review"):
        requires_review = True
        reasons.append(f"subgenre_unmapped:{raw_sub}")
    if raw_parent and not parent:
        requires_review = True
        reasons.append(f"parent_unmapped:{raw_parent}")

    segments: List[str] = []
    path = ""
    if parent and not requires_review:
        segments.append(parent)
        if sub:
            segments.append(sub)
        path = "/".join(_safe_segment(seg) for seg in segments)

    return {
        "taxonomy_version": TAXONOMY_VERSION,
        "parent": parent,
        "subgenre": sub if parent and not any(r.startswith("subgenre_parent_mismatch") for r in reasons) else sub,
        "path_segments": segments,
        "folder_path": path,
        "requires_review": requires_review,
        "reasons": sorted(set(reasons)),
        "raw_parent": raw_parent,
        "raw_subgenre": raw_sub,
        "parent_resolution": p_res,
        "subgenre_resolution": s_res,
        "alias_matched": p_res.get("status") == "aliased" or s_res.get("status") == "aliased",
    }


def _safe_segment(segment: str) -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "", str(segment or "")).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        raise TaxonomyError(f"Unsafe taxonomy folder segment: {segment!r}")
    return cleaned


def organisation_path(parent: Any, subgenre: Any = "") -> str:
    """Return a canonical Vault-relative folder path or raise TaxonomyError if not routable."""
    res = classify(parent, subgenre)
    if res["requires_review"] or not res["parent"]:
        raise TaxonomyError(";".join(res["reasons"]) or "classification_requires_review")
    # Ensure a mismatched/unknown subgenre is never forced into a parent folder silently.
    return res["folder_path"]


def folder_name_to_classification(folder_name: str) -> Dict[str, Any]:
    """Best-effort classification of an existing Vault child folder label."""
    return classify(folder_name, "")
