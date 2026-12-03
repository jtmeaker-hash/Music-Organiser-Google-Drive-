"""
Bounded, resumable acoustic batch analysis and unified stage-checkpoint scan orchestration (`v2.0.6`).

Prepares MusicVault for unified multi-stage resumable orchestration:
  `inventory -> hydrate -> acoustic -> research -> preview`
while supporting bounded single-folder (`--folder-id`) validation with strict byte budgets,
zero full-library hydration, and zero Google Drive file moves.
"""
from __future__ import annotations

import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..config import Config
from ..db import Database, _utc_iso
from ..models import Candidate, Track
from ..providers.base import canonical_provider_family
from ..services.range_reader import BudgetExceededError, ByteBudgetTracker, HydrationTransportError
from .acoustic import (
    ACOUSTIC_ANALYZER_VERSION,
    AcousticAnalysisResult,
    analyze_drive_track_ranged,
    analyze_local_audio_file,
)
from .acoustic_evidence import assess_acoustic_evidence
from .artist_rules import load_artist_rules
from .hydrator import apply_fallback_identity
from .matcher import is_valid_bpm, is_valid_camelot, normalize_key_to_camelot
from .rules import build_track_proposal


def select_tracks_for_orchestration(
    conn: Any,
    db: Database,
    config: Config,
    *,
    scope: str = "source",
    folder_id: str = "",
    file_ids: Optional[List[str]] = None,
    limit: int = 0,
    only_missing_acoustic: bool = False,
    min_analyzer_version: str = "",
) -> List[Track]:
    """Select non-quarantined tracks deterministically by scope, single folder_id, or explicit file_ids."""
    where_parts = ["COALESCE(t.quarantined, 0) = 0"]
    params: List[Any] = []

    if folder_id:
        where_parts.append(
            "(t.parent_id = ? OR t.observed_parent_id = ? OR EXISTS ("
            "SELECT 1 FROM root_membership rm WHERE rm.file_id = t.file_id AND rm.parent_id = ?))"
        )
        params.extend([folder_id, folder_id, folder_id])
    elif scope in ("source", "destination"):
        root_id = config.source_folder_id if scope == "source" else config.vault_folder_id
        where_parts.append(
            "EXISTS (SELECT 1 FROM root_membership rm WHERE rm.file_id = t.file_id AND rm.role = ? AND rm.root_id = ?)"
        )
        params.extend([scope, root_id])
    elif scope == "all":
        has_rm = conn.execute("SELECT COUNT(*) FROM root_membership").fetchone()[0]
        if has_rm:
            where_parts.append(
                "EXISTS (SELECT 1 FROM root_membership rm WHERE rm.file_id = t.file_id "
                "AND ((rm.role='source' AND rm.root_id=?) OR (rm.role='destination' AND rm.root_id=?)))"
            )
            params.extend([config.source_folder_id, config.vault_folder_id])

    if file_ids:
        clean_ids = sorted(set(file_ids))
        where_parts.append(f"t.file_id IN ({','.join('?' for _ in clean_ids)})")
        params.extend(clean_ids)

    if min_analyzer_version:
        where_parts.append(
            "NOT EXISTS ("
            "SELECT 1 FROM acoustic_analyses aa WHERE aa.file_id = t.file_id "
            "AND aa.status = 'completed' "
            "AND (aa.content_version = '' OR t.version = '' OR aa.content_version = t.version) "
            "AND COALESCE(aa.analyzer_version, '1.0') = ?)"
        )
        params.append(str(min_analyzer_version))
    elif only_missing_acoustic:
        where_parts.append(
            "NOT EXISTS ("
            "SELECT 1 FROM acoustic_analyses aa WHERE aa.file_id = t.file_id "
            "AND aa.status = 'completed' "
            "AND (aa.content_version = '' OR t.version = '' OR aa.content_version = t.version))"
        )

    sql = f"SELECT t.* FROM tracks t WHERE {' AND '.join(where_parts)} ORDER BY t.name ASC, t.file_id ASC"
    rows = conn.execute(sql, tuple(params)).fetchall()
    if limit and limit > 0:
        rows = rows[: int(limit)]
    return [db._row_to_track(r) for r in rows]


def build_resumable_scan_plan(
    db: Database,
    config: Config,
    *,
    scope: str = "all",
    folder_id: str = "",
    file_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Inspect per-stage resumable readiness (`inventory -> hydrate -> acoustic -> research -> preview`)
    across a single folder or library scope with zero network requests.
    """
    db._ensure_additive_v3_extensions()
    with closing(db._get_connection()) as conn:
        tracks = select_tracks_for_orchestration(
            conn, db, config, scope=scope, folder_id=folder_id, file_ids=file_ids
        )
        acoustic_by_id = {
            r["file_id"]: dict(r)
            for r in conn.execute("SELECT * FROM acoustic_analyses").fetchall()
        }

        stage_counts = Counter()
        for tr in tracks:
            ver = tr.metadata.version or tr.md5 or tr.modified_time or ""
            stage_counts["inventory_ready"] += 1
            hyd_ok = bool(
                not tr.content_stale
                and (not ver or tr.hydration_version == ver or tr.metadata.version == ver)
                and tr.hydration_status in ("success", "partial", "unresolved")
            )
            if hyd_ok:
                stage_counts["hydration_complete"] += 1
            else:
                stage_counts["hydration_pending"] += 1

            aa = acoustic_by_id.get(tr.file_id)
            evidence = assess_acoustic_evidence(aa, ver)
            if evidence.is_current:
                stage_counts["acoustic_complete"] += 1
                if evidence.bpm_confidence in ("HIGH", "MEDIUM"):
                    stage_counts["acoustic_bpm_promoted"] += 1
                if evidence.key_confidence == "HIGH":
                    stage_counts["acoustic_key_promoted"] += 1
            elif evidence.currency == "stale_analyzer":
                # Stale algorithm evidence is NOT complete and is eligible for targeted reanalysis.
                stage_counts["acoustic_outdated_version"] += 1
                stage_counts["acoustic_pending"] += 1
            elif evidence.currency == "stale_content":
                stage_counts["acoustic_stale_content"] += 1
                stage_counts["acoustic_pending"] += 1
            elif evidence.retryable:
                stage_counts["acoustic_pending"] += 1
            else:
                # Current-version decode/permanent failure: visible, never re-run automatically.
                stage_counts["acoustic_blocked"] += 1

            if not tr.content_stale and tr.research_status in ("success", "partial", "no_match") and not tr.research_incomplete:
                stage_counts["research_complete"] += 1
            else:
                stage_counts["research_pending"] += 1

        return {
            "scope": scope,
            "folder_id": folder_id,
            "analyzer_version": ACOUSTIC_ANALYZER_VERSION,
            "total_selected": len(tracks),
            "stages": [
                {"stage": "inventory", "completed": stage_counts["inventory_ready"], "pending": 0},
                {
                    "stage": "hydration",
                    "completed": stage_counts["hydration_complete"],
                    "pending": stage_counts["hydration_pending"],
                },
                {
                    "stage": "acoustic",
                    "completed": stage_counts["acoustic_complete"],
                    "pending": stage_counts["acoustic_pending"],
                    "outdated_version": stage_counts["acoustic_outdated_version"],
                    "stale_content": stage_counts["acoustic_stale_content"],
                    "blocked_current_failure": stage_counts["acoustic_blocked"],
                    "bpm_promoted": stage_counts["acoustic_bpm_promoted"],
                    "key_promoted": stage_counts["acoustic_key_promoted"],
                },
                {
                    "stage": "research",
                    "completed": stage_counts["research_complete"],
                    "pending": stage_counts["research_pending"],
                },
            ],
        }


def execute_acoustic_batch(
    config: Config,
    db: Database,
    drive_service: Optional[Any],
    *,
    scope: str = "source",
    folder_id: str = "",
    file_ids: Optional[List[str]] = None,
    limit: int = 10,
    max_mib: float = 64.0,
    max_file_mib: float = 10.0,
    force: bool = False,
    reanalyze_outdated: bool = False,
    hydrate_headers: bool = True,
    header_cap_kib: int = 128,
    sheet_identities: Optional[Dict[str, Tuple[str, str]]] = None,
    local_files_by_id: Optional[Dict[str, Path]] = None,
    progress_callback: Optional[Callable[[int, int, Track, AcousticAnalysisResult], None]] = None,
) -> Dict[str, Any]:
    """
    Execute bounded, resumable first-party local acoustic BPM + Camelot key analysis,
    optionally paired with bounded `64–128 KiB` header hydration in a single shared Range session:
    - Never performs full-library hydration or Drive moves.
    - `reanalyze_outdated=True` requires explicit `--folder-id` or `--file-id` scoping (unless `force=True`)
      and revisits ONLY tracks analyzed under an older `analyzer_version` without breaking normal idempotency!
    - Reuses cached hydration metadata when already hydrated at the current file version (`0` extra requests).
    - Separates reliable independent catalogue corroboration (`HIGH_LOCKED` eligible) from unverified
      embedded tags (normalized to Camelot, provenance recorded, disagreements flagged, never auto-locked!).
    """
    if reanalyze_outdated and not force and not folder_id and not file_ids:
        raise ValueError(
            "Version-aware reanalysis (--reanalyze-outdated) requires explicit --folder-id or --file-id scoping."
        )

    t0 = time.monotonic()
    db._ensure_additive_v3_extensions()
    budget_cap = max(65536, int(float(max_mib) * 1024 * 1024))
    per_file_cap = max(131072, int(float(max_file_mib) * 1024 * 1024))
    hdr_cap_bytes = max(32768, int(header_cap_kib) * 1024)
    budget = ByteBudgetTracker(max_bytes=budget_cap)

    disabled = {
        canonical_provider_family(x.strip())
        for x in (config.get("DISABLED_RESEARCH_PROVIDERS", "") or "").split(",")
        if x.strip()
    }
    active_rules = load_artist_rules(db=db, config=config, active_only=True)

    with closing(db._get_connection()) as conn:
        queue = select_tracks_for_orchestration(
            conn,
            db,
            config,
            scope=scope,
            folder_id=folder_id,
            file_ids=file_ids,
            limit=limit,
            only_missing_acoustic=(not force and not reanalyze_outdated),
            min_analyzer_version=ACOUSTIC_ANALYZER_VERSION if (reanalyze_outdated and not force) else "",
        )

    stats = Counter()
    results_out: List[Dict[str, Any]] = []
    paused_budget = False

    for idx, tr in enumerate(queue, 1):
        if budget.exhausted and not (local_files_by_id and tr.file_id in local_files_by_id):
            paused_budget = True
            break

        ver = tr.metadata.version or tr.md5 or tr.modified_time or ""
        already_hydrated = bool(
            not tr.content_stale
            and tr.hydration_status in ("success", "partial", "unresolved")
            and (not ver or tr.hydration_version == ver or tr.metadata.version == ver)
        )
        do_hydrate_hdr = bool(hydrate_headers and not already_hydrated)
        if hydrate_headers and already_hydrated:
            stats["cached_hydration_reused"] += 1

        existing_cands = [
            c
            for c in db.get_candidates(tr.file_id)
            if not c.is_stale
            and canonical_provider_family(c.source_family or c.provider) not in disabled
            and canonical_provider_family(c.source_family or c.provider) != "local_acoustic"
        ]
        prior_prop = build_track_proposal(
            tr.metadata, existing_cands, artist_rules=active_rules, file_id=tr.file_id
        )
        parent_g = str(prior_prop.get("genre") or "")
        sub_g = str(prior_prop.get("subgenre") or "")
        if sub_g == "CONFLICT":
            sub_g = ""

        # Separate reliable independent catalogue references from unverified embedded tags!
        ref_bpms: List[float] = []
        for c in existing_cands:
            if c.verification in ("ISRC supported", "Duration supported") and c.bpm and is_valid_bpm(c.bpm):
                ref_bpms.append(float(c.bpm))

        ref_keys: List[str] = []
        for c in existing_cands:
            if c.verification in ("ISRC supported", "Duration supported") and c.key:
                nk = normalize_key_to_camelot(c.key)
                if is_valid_camelot(nk):
                    ref_keys.append(nk)

        emb_bpm_hint: Optional[float] = None
        if tr.metadata.embedded_bpm and is_valid_bpm(tr.metadata.embedded_bpm):
            emb_bpm_hint = float(tr.metadata.embedded_bpm)

        emb_key_hint: str = ""
        if tr.metadata.embedded_key:
            nk = normalize_key_to_camelot(tr.metadata.embedded_key)
            if is_valid_camelot(nk):
                emb_key_hint = nk

        try:
            if local_files_by_id and tr.file_id in local_files_by_id:
                lf = local_files_by_id[tr.file_id]
                if do_hydrate_hdr:
                    from .audio import extract_embedded_tags_from_stream
                    with lf.open("rb") as lfh:
                        l_meta, l_rec = extract_embedded_tags_from_stream(lfh, filename=tr.name, version_id=ver)
                    if l_rec:
                        fin_m, h_stat, h_suf = apply_fallback_identity(
                            l_meta, tr.name, (sheet_identities or {}).get(tr.file_id)
                        )
                        db.update_hydration_result(
                            tr.file_id,
                            status=h_stat,
                            version=ver,
                            method=f"combined_local_header+{h_suf}" if h_suf != "embedded" else "combined_local_header",
                            bytes_read=0,
                            metadata=fin_m,
                        )
                        tr.metadata = fin_m
                        tr.hydration_status = h_stat
                        tr.hydration_version = ver
                        stats["hydrated_tracks"] += 1
                        if emb_bpm_hint is None and fin_m.embedded_bpm and is_valid_bpm(fin_m.embedded_bpm):
                            emb_bpm_hint = float(fin_m.embedded_bpm)
                        if not emb_key_hint and fin_m.embedded_key:
                            nk2 = normalize_key_to_camelot(fin_m.embedded_key)
                            if is_valid_camelot(nk2):
                                emb_key_hint = nk2
                res = analyze_local_audio_file(
                    lf,
                    file_id=tr.file_id,
                    content_version=ver,
                    parent_genre=parent_g,
                    subgenre=sub_g,
                    corroborating_bpms=ref_bpms,
                    corroborating_keys=ref_keys,
                    embedded_bpm_hint=emb_bpm_hint,
                    embedded_key_hint=emb_key_hint,
                )
            elif drive_service is not None:
                res = analyze_drive_track_ranged(
                    tr,
                    drive_service,
                    budget,
                    max_file_bytes=per_file_cap,
                    parent_genre=parent_g,
                    subgenre=sub_g,
                    corroborating_bpms=ref_bpms,
                    corroborating_keys=ref_keys,
                    embedded_bpm_hint=emb_bpm_hint,
                    embedded_key_hint=emb_key_hint,
                    hydrate_header=do_hydrate_hdr,
                    header_cap_bytes=hdr_cap_bytes,
                )
                if do_hydrate_hdr and res.hydrated_metadata is not None and res.hydrated_recognized:
                    fin_m, h_stat, h_suf = apply_fallback_identity(
                        res.hydrated_metadata, tr.name, (sheet_identities or {}).get(tr.file_id)
                    )
                    db.update_hydration_result(
                        tr.file_id,
                        status=h_stat,
                        version=ver,
                        method=f"combined_header_ranged+{h_suf}" if h_suf != "embedded" else "combined_header_ranged",
                        bytes_read=res.hydration_bytes,
                        metadata=fin_m,
                    )
                    tr.metadata = fin_m
                    tr.hydration_status = h_stat
                    tr.hydration_version = ver
                    stats["hydrated_tracks"] += 1
            else:
                res = AcousticAnalysisResult(
                    file_id=tr.file_id,
                    content_version=ver,
                    status="decode_error",
                    error_text="No Drive service or local file provided",
                )
        except BudgetExceededError:
            paused_budget = True
            break
        except HydrationTransportError as exc:
            res = AcousticAnalysisResult(
                file_id=tr.file_id,
                content_version=ver,
                status="decode_error",
                error_text=config.redact(exc),
            )

        res_dict = res.to_dict()
        db.save_acoustic_analysis(res_dict)
        cand = res.to_candidate(tr)
        with closing(db._get_connection()) as conn, conn:
            if cand is not None:
                db._merge_candidates_conn(conn, tr.file_id, ver, [cand], _utc_iso())
                stats["candidates_promoted"] += 1
            else:
                # Ensure no outdated prior `local_acoustic` candidate remains active if reanalysis downgraded to LOW!
                conn.execute(
                    """
                    DELETE FROM candidate_provenance WHERE candidate_id IN (
                        SELECT id FROM candidates WHERE file_id = ? AND lower(COALESCE(source_family, provider)) LIKE '%acoustic%'
                    )
                    """,
                    (tr.file_id,),
                )
                conn.execute(
                    "DELETE FROM candidates WHERE file_id = ? AND lower(COALESCE(source_family, provider)) LIKE '%acoustic%'",
                    (tr.file_id,),
                )

        stats["attempted"] += 1
        stats["range_requests"] += int(res.range_requests or 0)
        stats["hydration_bytes"] += int(res.hydration_bytes or 0)
        stats[f"status:{res.status}"] += 1
        stats[f"bpm:{res.bpm_confidence}"] += 1
        stats[f"key:{res.key_confidence}"] += 1
        if res.octave_corrected:
            stats["octave_corrected"] += 1
        if res.bpm_disagreement:
            stats["bpm_disagreements"] += 1
        if res.key_disagreement:
            stats["key_disagreements"] += 1
        results_out.append({"name": tr.name, **res_dict})

        if progress_callback:
            progress_callback(idx, len(queue), tr, res)

    elapsed_s = round(time.monotonic() - t0, 3)
    return {
        "scope": scope,
        "folder_id": folder_id,
        "analyzer_version": ACOUSTIC_ANALYZER_VERSION,
        "selected_count": len(queue),
        "attempted": stats["attempted"],
        "candidates_promoted": stats["candidates_promoted"],
        "hydrated_tracks": stats["hydrated_tracks"],
        "cached_hydration_reused": stats["cached_hydration_reused"],
        "hydration_bytes": stats["hydration_bytes"],
        "range_requests": stats["range_requests"],
        "bpm_disagreements": stats["bpm_disagreements"],
        "key_disagreements": stats["key_disagreements"],
        "bpm_confidence_counts": {
            "HIGH": stats["bpm:HIGH"],
            "MEDIUM": stats["bpm:MEDIUM"],
            "LOW": stats["bpm:LOW"],
        },
        "key_confidence_counts": {
            "HIGH": stats["key:HIGH"],
            "MEDIUM": stats["key:MEDIUM"],
            "LOW": stats["key:LOW"],
        },
        "octave_corrected_count": stats["octave_corrected"],
        "paused_budget_exhausted": paused_budget,
        "bytes_transferred": budget.bytes_used,
        "byte_budget_cap": budget_cap,
        "external_provider_http_requests": 0,
        "elapsed_seconds": elapsed_s,
        "avg_ms_per_track": round((elapsed_s * 1000.0) / stats["attempted"], 1) if stats["attempted"] else 0.0,
        "results": results_out,
    }
