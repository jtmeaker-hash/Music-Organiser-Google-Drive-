"""
Bounded, resumable acoustic batch analysis and unified stage-checkpoint scan orchestration (`v2.0.6`).

Prepares MusicVault for unified multi-stage resumable orchestration:
  `inventory -> hydrate -> acoustic -> research -> preview`
while supporting bounded single-folder (`--folder-id`) validation with strict byte budgets,
zero full-library hydration, and zero Google Drive file moves.

v2.1.2: selection and execution share the canonical acoustic evidence rule
(`acoustic_evidence.assess_acoustic_evidence`). A stored row is reusable only when it is
``completed`` at the current content version AND the exact current analyzer version; a stale
completed row is *not* "already analysed" and must reach the analyzer exactly once. Every planned ID
is reported with an explicit outcome (attempted / skipped / deferred) and reason.
"""
from __future__ import annotations

import time
from collections import Counter
from contextlib import closing
from dataclasses import replace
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
from .acoustic_evidence import (
    CURRENCY_CURRENT,
    REASON_CURRENT_EVIDENCE,
    REASON_CURRENT_FAILURE,
    REASON_FORCED,
    acoustic_work_gate,
    assess_acoustic_evidence,
)
from .artist_rules import load_artist_rules
from .hydrator import apply_fallback_identity
from .matcher import is_valid_bpm, is_valid_camelot, normalize_key_to_camelot
from .rules import build_track_proposal

OUTCOME_ATTEMPTED = "attempted"
OUTCOME_SKIPPED = "skipped"
OUTCOME_DEFERRED = "deferred"

REASON_MISSING_SOURCE = "missing_audio_source"
REASON_BUDGET = "total_byte_budget_exhausted"
REASON_RUN_LIMIT = "run_limit_reached"


def _track_version(track: Track) -> str:
    """Current content version stamp used by every acoustic decision (same rule as the planner)."""
    return track.metadata.version or track.md5 or track.modified_time or ""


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
    """Select non-quarantined tracks deterministically by scope, single folder_id, or explicit file_ids.

    The acoustic filters now use the canonical evidence rule in Python instead of a SQL
    ``NOT EXISTS(completed row)`` shortcut, which treated a stale-analyzer row as already done.
    ``limit`` is applied *after* eligibility filtering, so a bounded run never reports an empty
    queue while eligible IDs exist further down the list.
    """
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

    sql = f"SELECT t.* FROM tracks t WHERE {' AND '.join(where_parts)} ORDER BY t.name ASC, t.file_id ASC"
    rows = conn.execute(sql, tuple(params)).fetchall()
    tracks = [db._row_to_track(r) for r in rows]

    if min_analyzer_version or only_missing_acoustic:
        acoustic_map = {
            str(r["file_id"]): dict(r)
            for r in conn.execute("SELECT * FROM acoustic_analyses").fetchall()
        }
        wanted_version = str(min_analyzer_version or "").strip()
        filtered: List[Track] = []
        for track in tracks:
            evidence = assess_acoustic_evidence(acoustic_map.get(track.file_id), _track_version(track))
            if wanted_version:
                already_current = (
                    evidence.status == "completed"
                    and evidence.content_version_matches
                    and (evidence.analyzer_version or "").strip() == wanted_version
                )
                if already_current:
                    continue
            elif not evidence.retryable:
                # Missing/stale evidence is due; a current completed row or a current-version
                # failure is explicit evidence and is never re-run automatically.
                continue
            filtered.append(track)
        tracks = filtered

    if limit and limit > 0:
        tracks = tracks[: int(limit)]
    return tracks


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
            ver = _track_version(tr)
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
    - Eligibility uses the canonical acoustic evidence rule (missing, stale analyzer or stale
      content -> one bounded reanalysis; current evidence and current-version failures -> skip).
    - `reanalyze_outdated=True` requires explicit `--folder-id` or `--file-id` scoping (unless `force=True`).
    - Reuses cached hydration metadata when already hydrated at the current file version (`0` extra requests).
    - Separates reliable independent catalogue corroboration (`HIGH_LOCKED` eligible) from unverified
      embedded tags (normalized to Camelot, provenance recorded, disagreements flagged, never auto-locked!).
    - Reports every planned ID with an explicit outcome and reason (attempted / skipped / deferred),
      plus configured and effective byte allowances and actual transferred bytes.
    """
    # v2.2.10 hard acoustic retirement: never read audio or create acoustic jobs.
    from .acoustic_retirement import retired_noop
    _retired = retired_noop("execute_acoustic_batch")
    _retired.update({
        "attempted": 0, "selected_count": 0, "candidates_promoted": 0,
        "planned_count": 0, "eligible_count": 0, "completed": 0, "failed": 0,
        "skipped": 0, "deferred": 0, "bytes_transferred": 0, "range_requests": 0,
        "hydration_bytes": 0, "elapsed_seconds": 0.0, "avg_ms_per_track": 0.0,
        "bpm_confidence_counts": {"HIGH": 0, "MEDIUM": 0, "LOW": 0},
        "key_confidence_counts": {"HIGH": 0, "MEDIUM": 0, "LOW": 0},
        "octave_corrected_count": 0, "bpm_disagreements": 0, "key_disagreements": 0,
        "hydrated_tracks": 0, "cached_hydration_reused": 0, "results": [], "skip_reason_counts": {},
    })
    return _retired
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
        planned = select_tracks_for_orchestration(
            conn, db, config, scope=scope, folder_id=folder_id, file_ids=file_ids, limit=0
        )
        acoustic_map = {
            str(r["file_id"]): dict(r)
            for r in conn.execute("SELECT * FROM acoustic_analyses").fetchall()
        }

    stats = Counter()
    results_out: List[Dict[str, Any]] = []
    per_file: List[Dict[str, Any]] = []
    eligible: List[Tuple[Track, Dict[str, Any]]] = []
    paused_budget = False

    for tr in planned:
        ver = _track_version(tr)
        evidence = assess_acoustic_evidence(acoustic_map.get(tr.file_id), ver)
        is_eligible, reason = acoustic_work_gate(evidence, force=force)
        entry: Dict[str, Any] = {
            "file_id": tr.file_id,
            "name": tr.name,
            "content_version": ver,
            "size_bytes": int(tr.size or 0),
            "size_known": bool(tr.size and int(tr.size) > 0),
            "size_over_per_file_cap": bool(tr.size and int(tr.size) > per_file_cap),
            "analyzer_before": evidence.analyzer_version if evidence.present else "",
            "evidence_status_before": evidence.status,
            "evidence_currency_before": evidence.currency,
            "evidence_retryable_before": bool(evidence.retryable),
            "bpm_confidence_before": evidence.bpm_confidence,
            "key_confidence_before": evidence.key_confidence,
            "outcome": OUTCOME_DEFERRED if is_eligible else OUTCOME_SKIPPED,
            "reason": reason,
            "status": "",
            "bytes": 0,
            "analyzer_after": "",
            "evidence_currency_after": "",
            "bpm_candidate": None,
            "key_candidate": None,
            "bpm_confidence_after": "",
            "key_confidence_after": "",
            "decode_method": "",
            # Remaining allowance is snapshotted again immediately before each attempt, so the value
            # reflects the sequential budget the executor actually charged (v2.1.3).
            "budget_remaining_at_plan": budget.remaining_bytes,
            "budget_remaining_before": None,
        }
        per_file.append(entry)
        if is_eligible:
            eligible.append((tr, entry))

    queue = eligible[: int(limit)] if limit and int(limit) > 0 else list(eligible)
    for _tr, entry in eligible[len(queue) :]:
        entry["outcome"] = OUTCOME_DEFERRED
        entry["reason"] = REASON_RUN_LIMIT

    for idx, (tr, entry) in enumerate(queue, 1):
        local_path = (local_files_by_id or {}).get(tr.file_id)
        if budget.exhausted and local_path is None:
            paused_budget = True
            entry["outcome"] = OUTCOME_DEFERRED
            entry["reason"] = REASON_BUDGET
            entry["budget_remaining_before"] = budget.remaining_bytes
            continue
        if local_path is None and drive_service is None:
            entry["outcome"] = OUTCOME_SKIPPED
            entry["reason"] = REASON_MISSING_SOURCE
            continue

        ver = _track_version(tr)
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

        entry["budget_remaining_before"] = budget.remaining_bytes
        started_used = int(budget.bytes_used)
        try:
            if local_path is not None:
                if do_hydrate_hdr:
                    from .audio import extract_embedded_tags_from_stream

                    with local_path.open("rb") as lfh:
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
                    local_path,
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
            else:  # pragma: no cover - guarded by the precheck above
                entry["outcome"] = OUTCOME_SKIPPED
                entry["reason"] = REASON_MISSING_SOURCE
                continue
        except BudgetExceededError:
            paused_budget = True
            entry["outcome"] = OUTCOME_DEFERRED
            entry["reason"] = REASON_BUDGET
            entry["bytes"] = max(0, int(budget.bytes_used) - started_used)
            continue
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
            elif res.status == "completed":
                # A completed current-analyzer result that is not promotable (LOW) must not leave an
                # older `local_acoustic` candidate looking current. Its key is stale, but a previously
                # accepted BPM from compatible evidence measures the same file and is NOT invalidated
                # by a key-algorithm change: keep that BPM (key removed) instead of discarding it.
                from .acoustic_evidence import analyzer_version_supports_field

                preserved_cands = []
                for prior in db.get_candidates(tr.file_id):
                    if canonical_provider_family(prior.source_family or prior.provider) != "local_acoustic":
                        continue
                    meta = prior.source_metadata or {}
                    prior_version = str(meta.get("analyzer_version") or "")
                    prior_content = str(prior.content_version or meta.get("content_version") or "")
                    bpm_accepted = str(meta.get("bpm_confidence") or "").upper() in ("HIGH", "MEDIUM")
                    if (
                        prior.bpm is not None
                        and bpm_accepted
                        and analyzer_version_supports_field(prior_version, "bpm")
                        and (not prior_content or not ver or prior_content == ver)
                    ):
                        scoped_meta = dict(meta)
                        scoped_meta["key_dropped_reason"] = "reanalysis_completed_key_not_promotable"
                        scoped_meta["key_confidence"] = ""
                        preserved_cands.append(
                            replace(prior, key=None, content_version=ver or prior.content_version, source_metadata=scoped_meta)
                        )
                if preserved_cands:
                    db._merge_candidates_conn(conn, tr.file_id, ver, preserved_cands, _utc_iso())
                    stats["bpm_evidence_preserved"] += 1
                else:
                    conn.execute(
                        """
                        UPDATE candidates SET is_stale = 1, updated_utc = ?
                        WHERE file_id = ? AND lower(COALESCE(source_family, provider)) LIKE '%acoustic%'
                        """
,
                        (_utc_iso(), tr.file_id),
                    )

        stats["attempted"] += 1
        stats["range_requests"] += int(res.range_requests or 0)
        stats["hydration_bytes"] += int(res.hydration_bytes or 0)
        stats[f"status:{res.status}"] += 1
        stats[f"bpm:{res.bpm_confidence}"] += 1
        stats[f"key:{res.key_confidence}"] += 1
        if res.status == "completed":
            stats["completed"] += 1
        if res.octave_corrected:
            stats["octave_corrected"] += 1
        if res.bpm_disagreement:
            stats["bpm_disagreements"] += 1
        if res.key_disagreement:
            stats["key_disagreements"] += 1
        entry.update(
            outcome=OUTCOME_ATTEMPTED,
            status=res.status,
            bytes=int(res.bytes_transferred or 0),
            analyzer_after=res.analyzer_version,
            evidence_currency_after=assess_acoustic_evidence(res_dict, ver).currency,
            bpm_candidate=res.bpm,
            key_candidate=res.key,
            bpm_confidence_after=res.bpm_confidence,
            key_confidence_after=res.key_confidence,
            decode_method=res.decode_method,
        )
        results_out.append({"name": tr.name, **res_dict})

        if progress_callback:
            progress_callback(idx, len(queue), tr, res)

    # Every planned ID has an outcome; an eligible ID that never reached the analyzer is deferred.
    for _tr, entry in queue:
        if entry["outcome"] not in (OUTCOME_ATTEMPTED, OUTCOME_SKIPPED, OUTCOME_DEFERRED):
            entry["outcome"] = OUTCOME_DEFERRED
            entry["reason"] = entry["reason"] or REASON_BUDGET

    attempted_entries = [e for e in per_file if e["outcome"] == OUTCOME_ATTEMPTED]
    skipped_entries = [e for e in per_file if e["outcome"] == OUTCOME_SKIPPED]
    deferred_entries = [e for e in per_file if e["outcome"] == OUTCOME_DEFERRED]
    reason_counts = Counter(
        str(e["reason"])
        for e in per_file
        if e["outcome"] in (OUTCOME_SKIPPED, OUTCOME_DEFERRED)
    )
    failed_count = max(0, stats["attempted"] - stats["completed"])
    # Exact reconciliation: every planned ID is attempted, skipped or deferred; the selected queue
    # contains no ID that was dropped without an outcome.
    queued_ids = {tr.file_id for tr, _entry in queue}
    queued_skipped = len([e for e in skipped_entries if e["file_id"] in queued_ids])
    queued_deferred = len([e for e in deferred_entries if e["file_id"] in queued_ids])
    reconciles = bool(
        len(per_file) == len(attempted_entries) + len(skipped_entries) + len(deferred_entries)
        and len(planned) == len(per_file)
        # An eligible ID is attempted, deferred by budget/limit, or skipped for a missing dependency.
        and len(eligible) == len(attempted_entries) + len(deferred_entries) + queued_skipped
        and len(queue) == stats["attempted"] + queued_skipped + queued_deferred
    )

    elapsed_s = round(time.monotonic() - t0, 3)
    return {
        "scope": scope,
        "folder_id": folder_id,
        "analyzer_version": ACOUSTIC_ANALYZER_VERSION,
        "selected_count": len(queue),
        "requested_count": len(file_ids) if file_ids else len(per_file),
        "planned_count": len(per_file),
        "eligible_count": len(eligible),
        "attempted": stats["attempted"],
        "completed": stats["completed"],
        "failed": failed_count,
        "skipped": len(skipped_entries),
        "deferred": len(deferred_entries),
        "outcome_counts": {
            OUTCOME_ATTEMPTED: len(attempted_entries),
            OUTCOME_SKIPPED: len(skipped_entries),
            OUTCOME_DEFERRED: len(deferred_entries),
        },
        "skip_reason_counts": dict(reason_counts),
        "candidates_promoted": stats["candidates_promoted"],
        "bpm_evidence_preserved": stats["bpm_evidence_preserved"],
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
        "budget": {
            "max_mib": float(max_mib),
            "max_file_mib": float(max_file_mib),
            "total_cap_bytes": budget_cap,
            "per_file_cap_bytes": per_file_cap,
            "header_cap_bytes": hdr_cap_bytes,
            "bytes_used": budget.bytes_used,
            "remaining_bytes": budget.remaining_bytes,
            "exhausted": budget.exhausted,
            # A single already-started bounded request can finish past the cap; report the overrun
            # instead of implying the allowance was never exceeded.
            "over_cap_bytes": max(0, int(budget.bytes_used) - budget_cap),
        },
        "per_file": per_file,
        "reconciles": reconciles,
        "external_provider_http_requests": 0,
        "elapsed_seconds": elapsed_s,
        "avg_ms_per_track": round((elapsed_s * 1000.0) / stats["attempted"], 1) if stats["attempted"] else 0.0,
        "results": results_out,
    }
