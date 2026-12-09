"""v2.2.5 production CLI actions shared by the interactive menu and ``musicvault`` commands.

Every action is read-only unless its name says otherwise. A mutation still needs an explicit approval
digest plus a journal, and an external Google write is never performed here.

The actions are thin: the decisions live in the pure core modules, so the menu and the CLI cannot
drift apart.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..config import Config
from ..db import Database

VERSION = "2.2.5"


def _export(operation: str, payload: Mapping[str, Any], *, rows: Optional[Sequence[Mapping[str, Any]]] = None, config: Config, batch: Optional[int] = None) -> Dict[str, Any]:
    from ..core.exports import write_export_pair

    return write_export_pair(
        operation,
        payload,
        version=VERSION,
        rows=rows,
        batch=batch,
        config=config,
    )


def _load(config: Config, db: Database, scope: str, limit: int = 0) -> Dict[str, Any]:
    from ..core.library_authority import load_authority_records

    return load_authority_records(db, config, scope=scope, limit=limit)


# ------------------------------------------------------------------------------------------------
# Workstream A -- acoustic modes
# ------------------------------------------------------------------------------------------------

def run_acoustic_modes(
    config: Config,
    db: Database,
    *,
    mode: Optional[str] = None,
    scope: str = "all",
    requested: Optional[Sequence[str]] = None,
    export: bool = False,
    limit: int = 0,
) -> Dict[str, Any]:
    from ..core.acoustic_modes import describe_modes, mode_from_config, plan
    from ..core.library_authority import acoustic_plan_records

    canonical = mode_from_config(config) if mode is None else mode
    loaded = _load(config, db, scope, limit=limit)
    result = plan(
        canonical,
        acoustic_plan_records(loaded),
        requested_ids=requested or [],
    )
    catalogue = describe_modes()
    print("\n=== ACOUSTIC OPERATING MODES ===")
    print(f"  Mode:                       {result['mode']} (default {catalogue['default']})")
    print(f"  Tracks:                     {result['counts']['tracks']}")
    print(f"  Fields considered:          {result['counts']['fields_considered']}")
    print(f"  Analysis recommended:       {result['counts']['analyse']}")
    print(f"  Skipped:                    {result['counts']['skip']}")
    for reason, count in sorted(result["counts"]["by_reason"].items()):
        print(f"    {reason:<38} {count}")
    print("  Acoustics assist advancement; they are not a gate.")
    if export:
        written = _export("acoustic_modes", result, rows=result["decisions"], config=config)
        print(f"[✓] JSON: {written['json_path']}")
        if written["csv_path"]:
            print(f"[✓] CSV:  {written['csv_path']}")
    return result


# ------------------------------------------------------------------------------------------------
# Workstream B -- catalogue-first BPM and key
# ------------------------------------------------------------------------------------------------

def run_catalogue_authority(
    config: Config,
    db: Database,
    *,
    file_id: Optional[str] = None,
    scope: str = "all",
    export: bool = False,
) -> Dict[str, Any]:
    from ..core.catalogue_authority import (
        permission_report,
        recording_identity,
        reference_cases,
        resolve_tempo_and_key,
    )

    permissions = permission_report(config)
    print("\n=== CATALOGUE BPM / KEY AUTHORITY ===")
    print("  Provider permissions:")
    for name, row in permissions["providers"].items():
        state = "enabled" if row["enabled_now"] else "disabled"
        print(f"    {name:<12} {row['status']:<20} {state}")

    if not file_id:
        cases = reference_cases()
        results = {}
        for name, case in cases.items():
            resolved = resolve_tempo_and_key(
                case["observations"], genre="Hardstyle", identity=case["identity"]
            )
            results[name] = resolved
            print(
                f"  {name}: bpm={resolved['bpm']['value'] or '-'} ({resolved['bpm']['state']}), "
                f"key={resolved['key']['value'] or '-'} ({resolved['key']['state']})"
            )
        payload = {"version": VERSION, "permissions": permissions, "reference_cases": results}
        if export:
            written = _export("catalogue_authority", payload, config=config)
            print(f"[✓] JSON: {written['json_path']}")
        return payload

    loaded = _load(config, db, scope)
    record = next(
        (item for item in loaded["tracks"] if str(item.get("file_id")) == str(file_id)), None
    )
    if record is None:
        raise RuntimeError(f"file ID {file_id} is not in the current library scope")
    fields = record.get("fields") or {}
    acoustic = record.get("acoustic") or {}
    identity = recording_identity(
        artist="", title="", isrc="", duration=None
    )
    observations: List[Dict[str, Any]] = []
    for name in ("bpm", "key"):
        entry = fields.get(name) or {}
        if entry.get("resolved_value"):
            observations.append(
                {
                    "family": "catalogue",
                    "field": name,
                    "value": entry.get("resolved_value"),
                    "confidence": entry.get("confidence"),
                    "identity": {**identity, "level": "HIGH", "verified": True},
                }
            )
        stored = acoustic.get(name)
        if stored is not None and str(stored).strip():
            observations.append(
                {
                    "family": "local_acoustic",
                    "field": name,
                    "value": stored,
                    "confidence": acoustic.get("confidence") or acoustic.get("key_confidence"),
                    "identity": {**identity, "level": "HIGH", "verified": True},
                }
            )
    resolved = resolve_tempo_and_key(observations, identity=identity)
    print(f"\n  File: {file_id}")
    for name in ("bpm", "key"):
        entry = resolved[name]
        print(
            f"  {name.upper():<4} value={entry['value'] or '-':<6} state={entry['state']:<10} "
            f"confidence={entry['confidence'] or '-':<6} origins={entry['independent_origins']}"
        )
        if entry["conflicts"]:
            print(f"       conflict: {entry['conflicts']}")
    payload = {"version": VERSION, "file_id": file_id, "resolved": resolved}
    if export:
        written = _export("catalogue_resolve", payload, config=config)
        print(f"[✓] JSON: {written['json_path']}")
    return payload


# ------------------------------------------------------------------------------------------------
# Workstream C -- research effectiveness
# ------------------------------------------------------------------------------------------------

def run_research_plan(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    export: bool = False,
    limit: int = 0,
) -> Dict[str, Any]:
    from ..core.library_authority import load_research_inputs, research_plan_records
    from ..core.research_eligibility import plan_research, summarize_outcomes, targeted_fallback

    loaded = _load(config, db, scope, limit=limit)
    ids = [str(record.get("file_id")) for record in loaded["tracks"]]
    inputs = load_research_inputs(db, ids)
    result = plan_research(research_plan_records(loaded, inputs), scope=scope)
    summary = summarize_outcomes(result["records"])
    fallback = targeted_fallback(result["records"])
    print("\n=== FIELD-SPECIFIC RESEARCH PLAN ===")
    print(f"  Scope:                      {result['scope']} (includes Vault: {result['includes_vault']})")
    print(f"  Tracks:                     {result['tracks']}")
    print(f"  Eligible fields:            {result['eligible_fields']}")
    print(f"  Eligible tracks:            {result['eligible_tracks']}")
    for outcome, count in sorted(result["counts"].items()):
        if count:
            print(f"    {outcome:<38} {count}")
    print(f"  Planned provider requests:  {result['eligible_fields']}")
    print(f"  Fresh requests (executed):  {summary['fresh_requests']}")
    print(f"  Cache hits:                 {summary['cache_hits']}")
    print("  Completion is not progress; only newly resolved fields count.")
    payload = {
        "version": VERSION,
        "plan": {k: v for k, v in result.items() if k != "records"},
        "summary": summary,
        "fallback": fallback,
    }
    if export:
        written = _export("research_plan", payload, rows=result["records"], config=config)
        print(f"[✓] JSON: {written['json_path']}")
        if written["csv_path"]:
            print(f"[✓] CSV:  {written['csv_path']}")
    return payload


# ------------------------------------------------------------------------------------------------
# Workstream D -- HDRR specialist authority
# ------------------------------------------------------------------------------------------------

def run_hdrr_authority(
    config: Config,
    db: Optional[Database] = None,
    *,
    suggestions_path: Optional[Path] = None,
    include_fixtures: bool = False,
    export: bool = False,
) -> Dict[str, Any]:
    import json

    from ..core.hdrr_authority import evaluate_all, operator_confirmed_fixtures
    from ..core.hdrr_store import load_hdrr_suggestions

    source = "fixtures"
    suggestions: List[Dict[str, Any]] = []
    store_report: Dict[str, Any] = {}
    if suggestions_path:
        raw = json.loads(Path(suggestions_path).read_text(encoding="utf-8"))
        suggestions = list(raw.get("suggestions") or raw) if isinstance(raw, (dict, list)) else []
        source = "import_file"
    elif db is not None:
        store_report = load_hdrr_suggestions(db)
        suggestions = list(store_report.get("suggestions") or [])
        source = "stored_hdrr"
    if include_fixtures or (db is None and not suggestions_path):
        # Fixtures are a regression reference, never a substitute for stored evidence. They are
        # used only when no database and no import file were supplied, or when asked for.
        source = "fixtures" if not suggestions else f"{source}+fixtures"
        for index, fixture in enumerate(operator_confirmed_fixtures()):
            suggestions.append(
                {
                    "file_id": f"fixture-{index + 1}",
                    "artist": fixture["artist"],
                    "title": fixture["title"],
                    "accepted_parent": fixture["previous_parent"],
                    "subgenre": fixture["subgenre"],
                    "confidence": fixture["confidence"],
                    "recording_specific": True,
                }
            )

    parents: Dict[str, str] = {}
    if db is not None and suggestions:
        from ..core.library_authority import load_authority_records

        loaded = load_authority_records(db, config, scope="all")
        for record in loaded["tracks"]:
            genre = (record.get("fields") or {}).get("genre") or {}
            if genre.get("resolved_value"):
                parents[str(record.get("file_id"))] = str(genre["resolved_value"])
    result = evaluate_all(suggestions, parents=parents, user_subgenres={})
    print("\n=== HDRR SPECIALIST AUTHORITY ===")
    print(f"  Evidence source:            {source}")
    if store_report:
        counts = store_report.get("counts") or {}
        print(f"  Stored HDRR tracks:         {(store_report.get('diagnostics') or {}).get('hdrr_tracks', 0)}")
        print(
            f"  Matches: isrc={counts.get('isrc_exact', 0)} "
            f"artist+title={counts.get('artist_title_exact', 0)} "
            f"artist-only={counts.get('artist_only', 0)} "
            f"none={counts.get('no_hdrr_evidence', 0)}"
        )
        print(
            f"  Freshness: fresh={counts.get('fresh', 0)} stale={counts.get('stale', 0)} "
            f"unknown={counts.get('unknown_age', 0)}"
        )
        print("  Zero network requests: stored evidence is reused.")
    print(f"  Suggestions evaluated:      {result['total']}")
    print(f"  Persistable as accepted:    {result['persistable']}")
    for state, count in result["counts"].items():
        print(f"    {state:<38} {count}")
    print(f"  Parent reassessment needed: {len(result['parent_reassessment'])}")
    print("  Counts describe this batch only; they are not a library-wide accuracy figure.")
    payload = {"version": VERSION, "source": source, "store": store_report, **result}
    if export:
        written = _export("hdrr_authority", payload, rows=result["records"], config=config)
        print(f"[✓] JSON: {written['json_path']}")
    return payload


# ------------------------------------------------------------------------------------------------
# Workstream E -- unified authority
# ------------------------------------------------------------------------------------------------

def run_authority_report(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    export: bool = False,
    limit: int = 0,
) -> Dict[str, Any]:
    from ..core.authority_contract import (
        library_authority,
        plan_key_provenance_correction,
        provenance_audit,
        reconcile_consumers,
    )
    from ..core.hdrr_authority import evaluate_all
    from ..core.hdrr_store import load_hdrr_suggestions
    from ..core.library_authority import key_provenance_records

    loaded = _load(config, db, scope, limit=limit)
    summary = library_authority(loaded["tracks"])
    reconciliation = reconcile_consumers(loaded["tracks"])
    provenance = provenance_audit(key_provenance_records(loaded))
    correction = plan_key_provenance_correction(key_provenance_records(loaded))
    hdrr_store = load_hdrr_suggestions(db)
    parents = {
        str(record.get("file_id")): str(
            ((record.get("fields") or {}).get("genre") or {}).get("resolved_value") or ""
        )
        for record in loaded["tracks"]
    }
    hdrr_evaluated = evaluate_all(
        hdrr_store.get("suggestions") or [], parents=parents, user_subgenres={}
    )
    print("\n=== UNIFIED METADATA AUTHORITY ===")
    print(f"  Scope:                      {loaded['scope']}")
    print(f"  Tracks:                     {summary['tracks']}")
    print(f"  Core complete (BPM+key+genre): {summary['core_complete']}")
    print(f"  Parent routing eligible:    {summary['parent_routing_eligible']}")
    print(f"  Parent routing held:        {summary['parent_routing_held']}")
    print(f"  Sheet-eligible tracks:      {summary['sheet_eligible_tracks']}")
    print("  Per field (resolved / durable / sheet-eligible / held):")
    for name, row in summary["fields"].items():
        print(
            f"    {name:<9} {row['resolved']:>5} / {row['durable']:>5} / "
            f"{row['sheet_eligible']:>5} / {row['held']:>5}"
        )
    print(f"  Consumers agree:            {reconciliation['agree']}")
    print(f"  Key provenance corrections: {correction['count']}")
    print(f"  Correction digest:          {correction['plan_sha256'][:16]}…")
    hdrr_counts = hdrr_store.get("counts") or {}
    print(f"  HDRR suggestions (stored):  {len(hdrr_store.get('suggestions') or [])}")
    print(
        f"    isrc={hdrr_counts.get('isrc_exact', 0)} "
        f"artist+title={hdrr_counts.get('artist_title_exact', 0)} "
        f"artist-only={hdrr_counts.get('artist_only', 0)} "
        f"stale={hdrr_counts.get('stale', 0)}"
    )
    for state, count in sorted((hdrr_evaluated.get("counts") or {}).items()):
        print(f"    {state:<32} {count}")
    payload = {
        "version": VERSION,
        "summary": summary,
        "reconciliation": reconciliation,
        "provenance": provenance,
        "key_provenance_correction": correction,
        "hdrr": {
            "store": {k: v for k, v in hdrr_store.items() if k != "suggestions"},
            "evaluated": hdrr_evaluated,
        },
        "authority_tables": loaded["authority_tables"],
    }
    if export:
        written = _export("authority_report", payload, config=config)
        print(f"[✓] JSON: {written['json_path']}")
    return payload


# ------------------------------------------------------------------------------------------------
# Workstream F -- Master Sheet field plan
# ------------------------------------------------------------------------------------------------

def run_sheet_field_plan(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    export: bool = False,
    limit: int = 0,
    live: bool = False,
    sheets_override: Optional[Any] = None,
    apply: bool = False,
    confirm_sha256: str = "",
    max_rows: int = 25,
) -> Dict[str, Any]:
    from ..core.sheet_field_plan import build_sheet_plan

    loaded = _load(config, db, scope, limit=limit)
    if live:
        return _run_live_sheet_plan(
            config,
            db,
            loaded,
            sheets_override=sheets_override,
            apply=apply,
            confirm_sha256=confirm_sha256,
            max_rows=max_rows,
            max_scan_rows=limit,
            export=export,
        )
    tracks = []
    for record in loaded["tracks"]:
        fields = record.get("fields") or {}
        tracks.append(
            {
                "file_id": record.get("file_id"),
                "name": record.get("name"),
                "authority_read_ok": record.get("authority_read_ok", True),
                "fields": {
                    name: {
                        "sheet_value": (fields.get(name) or {}).get("sheet_value"),
                        "resolved_value": (fields.get(name) or {}).get("resolved_value"),
                        "confidence": (fields.get(name) or {}).get("confidence"),
                        "provenance": (fields.get(name) or {}).get("provenance"),
                        "manual_lock": (fields.get(name) or {}).get("manual_lock"),
                        "conflicts": (fields.get(name) or {}).get("conflicts"),
                        "previously_resolved": (fields.get(name) or {}).get("durable_value"),
                    }
                    for name in ("bpm", "key", "genre", "subgenre")
                },
            }
        )
    plan = build_sheet_plan(tracks)
    print("\n=== MASTER SHEET FIELD PLAN (database only, no live read) ===")
    print(f"  Tracks:                     {plan['counts']['tracks']}")
    print(f"  Writes proposed:            {plan['writes']} across {plan['tracks_with_writes']} tracks")
    print(f"  Holds:                      {plan['counts']['hold']}")
    print(f"  No write (correct/manual/unresolved): {plan['counts']['none']}")
    for name, row in plan["counts"]["by_field"].items():
        print(f"    {name:<9} write={row['write']:<5} hold={row['hold']:<5} none={row['none']}")
    print(f"  Plan digest:                {plan['plan_sha256'][:16]}…")
    print("  A Sheet value is read from the live Sheet; without it, only resolved values are proposed.")
    payload = {k: v for k, v in plan.items() if k != "proposals"}
    if export:
        written = _export("master_sheet_field_plan", payload, rows=plan["proposals"], config=config)
        print(f"[✓] JSON: {written['json_path']}")
        if written["csv_path"]:
            print(f"[✓] CSV:  {written['csv_path']}")
    return plan


def _resolve_sheets(config: Config, override: Optional[Any] = None):
    from .commands import _resolve_sheets_service

    return _resolve_sheets_service(config, override)


def _resolve_controlled_sheets(config: Config, override: Optional[Any] = None):
    if override is not None:
        return override
    from ..auth import GoogleAuthManager
    from ..services.sheets import ControlledSheetsService

    creds = GoogleAuthManager(config).get_credentials()
    if not creds:
        raise RuntimeError("Google authentication is required for a controlled Sheets write.")
    return ControlledSheetsService(creds)


def _run_live_sheet_plan(
    config: Config,
    db: Database,
    loaded: Mapping[str, Any],
    *,
    sheets_override: Optional[Any],
    apply: bool,
    confirm_sha256: str,
    max_rows: int,
    max_scan_rows: int,
    export: bool,
) -> Dict[str, Any]:
    """Read the real Tracks tab, plan field-level writes, and optionally execute one approval."""
    from ..core.sheet_live import (
        CELL_STATES,
        build_live_field_plan,
        execute_live_field_plan,
        read_sheet_snapshot,
    )

    sheets = _resolve_sheets(config, sheets_override)
    if sheets is None:
        raise RuntimeError("Google authentication is required for a live Sheet read.")
    snapshot = read_sheet_snapshot(sheets, config.sheet_id, max_rows=max_scan_rows)
    plan = build_live_field_plan(
        snapshot,
        loaded["tracks"],
        approval_id=f"v225-live-{snapshot.spreadsheet_id[:8]}",
        max_row_updates=max_rows,
    )
    print("\n=== MASTER SHEET FIELD PLAN (live Tracks read) ===")
    print(f"  Spreadsheet:                {snapshot.spreadsheet_id}")
    print(f"  Read status:                {snapshot.status}")
    print(f"  Rows indexed by exact ID:   {len(snapshot.rows)}")
    print(f"  Duplicate file IDs:         {len(snapshot.duplicates)}")
    print(f"  Rows without a file ID:     {len(snapshot.missing_id_rows)}")
    print(f"  Formula render read:        {snapshot.coverage.get('formula_read')}")
    print(f"  Protected ranges:           {len(snapshot.protected_ranges)}")
    cell_counts = {state: 0 for state in CELL_STATES}
    for row in snapshot.rows.values():
        for cell in row["cells"].values():
            cell_counts[cell.state] = cell_counts.get(cell.state, 0) + 1
    print("  Cell states:                " + ", ".join(f"{k}={v}" for k, v in cell_counts.items()))
    counts = plan["counts"]
    print(f"  Tracks compared:            {counts['rows']}")
    print(f"  Cells to write:             {counts['write']}")
    print(f"  No-op cells:                {counts['noop']}")
    print(f"  Held cells/rows:            {counts['hold']}")
    print(f"  Rows planned:               {plan.get('rows_planned', 0)}")
    print(f"  Plan digest:                {str(plan.get('preview_sha256') or '')[:16]}…")
    if snapshot.errors:
        for error in snapshot.errors:
            print(f"  [!] {error}")
    reasons: Dict[str, int] = {}
    for hold in plan.get("holds") or []:
        reasons[hold["reason"]] = reasons.get(hold["reason"], 0) + 1
    for reason, count in sorted(reasons.items()):
        print(f"    hold {reason:<32} {count}")

    payload = {k: v for k, v in plan.items() if k not in ("proposals", "snapshot")}
    payload["snapshot"] = plan.get("snapshot")
    if apply:
        if not confirm_sha256:
            raise RuntimeError(
                "--apply needs --confirm-sha256 with the plan digest printed above"
            )
        controlled = _resolve_controlled_sheets(config)
        execution = execute_live_field_plan(
            config,
            db,
            controlled,
            plan,
            confirm_sha256=confirm_sha256,
            max_row_updates=max_rows,
        )
        payload["execution"] = execution
        print(f"  Apply status:               {execution.get('status')}")
        print(f"  Rows updated:               {execution.get('rows_updated')}")
        print(f"  Cells updated:              {execution.get('cells_updated')}")
        verification = execution.get("verification") or {}
        if verification:
            print(f"  Read-back:                  {verification.get('status')}")
            print(f"  Verified cells:             {verification.get('verified_cells')}")
            print(f"  Mismatched cells:           {verification.get('mismatched_count')}")
    else:
        print("  No write requested. Approve the digest to execute through the production executor.")
    if export:
        written = _export(
            "sheet_field_plan_live", payload, rows=plan.get("proposals") or [], config=config
        )
        print(f"[✓] JSON: {written['json_path']}")
        if written["csv_path"]:
            print(f"[✓] CSV:  {written['csv_path']}")
    return payload


# ------------------------------------------------------------------------------------------------
# Workstream G -- parent movement planner
# ------------------------------------------------------------------------------------------------

def run_parent_plan(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    export: bool = False,
    limit: int = 0,
) -> Dict[str, Any]:
    from ..core.library_authority import load_current_folders
    from ..core.parent_planner import benchmark_planner, plan_parent_movements

    loaded = _load(config, db, scope, limit=limit)
    folders = load_current_folders(db, [str(record.get("file_id")) for record in loaded["tracks"]])
    tracks = []
    for record in loaded["tracks"]:
        fields = record.get("fields") or {}
        genre = fields.get("genre") or {}
        tracks.append(
            {
                "file_id": record.get("file_id"),
                "name": record.get("name"),
                "parent_genre": genre.get("resolved_value"),
                "parent_confidence": genre.get("confidence"),
                "parent_provenance": genre.get("provenance"),
                "durable": genre.get("durable"),
                "manual_lock": genre.get("manual_lock"),
                "conflicts": genre.get("conflicts"),
                "identity_verified": record.get("identity_verified", True),
                "quarantined": record.get("quarantined", False),
                "authority_read_ok": record.get("authority_read_ok", True),
                "pending_genre_authority": record.get("pending_genre_authority") or [],
                "pending_unrelated_providers": record.get("pending_unrelated_providers") or [],
                "subgenre_resolved": bool((fields.get("subgenre") or {}).get("resolved_value")),
                "current_folder_id": (folders.get(str(record.get("file_id"))) or {}).get(
                    "destination", ""
                ),
                "current_folder_path": "",
                "destination_folder_id": "",
                "destination_folder_path": "",
            }
        )
    plan = plan_parent_movements(tracks)
    benchmark = benchmark_planner(tracks)
    counts = plan["counts"]
    print("\n=== PARENT MOVEMENT PLAN (LOCAL FIRST) ===")
    print(f"  Tracks:                     {plan['tracks']}")
    print(f"  Metadata eligible:          {counts['metadata_eligible']}")
    print(f"  Ready to move:              {counts['ready_to_move']}")
    print(f"  Already correctly placed:   {counts['already_correctly_placed']}")
    print(f"  Missing destination folder: {counts['missing_destination_folder']}")
    print(f"  Requires live verification: {counts['requires_live_verification']}")
    print(f"  Held for conflict:          {counts['held_for_genuine_conflict']}")
    print(f"  Held for manual authority:  {counts['held_for_manual_authority']}")
    print(f"  Held for metadata:          {counts['held_for_metadata']}")
    print(
        f"  Drive requests: before={benchmark['drive_requests_before']} "
        f"after={benchmark['drive_requests_after']} "
        f"reduction={benchmark['reduction']} ({benchmark['reduction_percent']}%)"
    )
    print("  Request counts are measured from executed planner calls; no live Drive call was made.")
    payload = {"version": VERSION, "plan": plan, "benchmark": benchmark}
    if export:
        written = _export("master_parent_plan", payload, rows=plan["proposals"], config=config)
        print(f"[✓] JSON: {written['json_path']}")
        if written["csv_path"]:
            print(f"[✓] CSV:  {written['csv_path']}")
    return payload


# ------------------------------------------------------------------------------------------------
# Workstream H -- work telemetry
# ------------------------------------------------------------------------------------------------

def run_work_report(
    config: Config,
    db: Database,
    *,
    export: bool = False,
) -> Dict[str, Any]:
    import json

    from ..core.work_telemetry import reconcile_counts

    latest: Dict[str, Any] = {}
    try:
        with db._get_connection() as conn:
            row = conn.execute(
                "SELECT run_id, scope, status, summary_json, started_utc, updated_utc "
                "FROM validation_runs ORDER BY started_utc DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                latest = {
                    "run_id": row["run_id"],
                    "scope": row["scope"],
                    "status": row["status"],
                    "started_utc": row["started_utc"],
                    "updated_utc": row["updated_utc"],
                    "summary": json.loads(row["summary_json"] or "{}"),
                }
    except Exception as exc:  # noqa: BLE001
        latest = {"error": f"{type(exc).__name__}: {exc}"}
    summary = dict(latest.get("summary") or {})
    library_size = int(summary.get("total_selected") or summary.get("total") or 0)
    processed = int(summary.get("processed") or summary.get("processed_count") or 0)
    newly = int(summary.get("newly_resolved") or 0)
    fields = summary.get("resolved_fields") or {}
    reconciled = reconcile_counts(
        library_size=library_size,
        processed=processed,
        newly_resolved=newly,
        resolved_fields=fields if isinstance(fields, dict) else {},
    )
    print("\n=== WORK REPORT ===")
    if not latest or latest.get("error"):
        print(f"  No validation run is stored. {latest.get('error', '')}".rstrip())
    else:
        print(f"  Run:                        {latest.get('run_id')} ({latest.get('status')})")
        print(f"  Scope:                      {latest.get('scope')}")
        print(f"  Library size:               {reconciled['library_size']}")
        print(f"  Processed:                  {reconciled['processed']}")
        print(f"  Newly resolved fields:      {reconciled['newly_resolved']}")
        print(f"  Counts consistent:          {reconciled['consistent']}")
        for issue in reconciled["issues"]:
            print(f"    issue: {issue['issue']}")
    print("  A heartbeat proves liveness only; the stall timer moves on real work.")
    payload = {"version": VERSION, "latest_run": latest, "reconciliation": reconciled}
    if export:
        written = _export("work_report", payload, config=config)
        print(f"[✓] JSON: {written['json_path']}")
    return payload


# ------------------------------------------------------------------------------------------------
# Workstream I -- export management
# ------------------------------------------------------------------------------------------------

def run_export_status(config: Config, *, override: Optional[Path] = None) -> Dict[str, Any]:
    from ..core.exports import describe, read_manifest, resolve_export_dir

    resolved = resolve_export_dir(config, override)
    manifest = read_manifest(resolved["path"])
    print("\n=== EXPORT DIRECTORY ===")
    print(f"  Directory:                  {resolved['path']}")
    print(f"  Source:                     {resolved['source']}")
    print(f"  Writable:                   {resolved['writable']}")
    print(f"  Exports recorded:           {len(manifest.get('exports') or [])}")
    for entry in (manifest.get("exports") or [])[-5:]:
        print(f"    {entry.get('operation')}: {entry.get('json_path')}")
    print(f"  Default:                    {describe()['default_directory']}")
    return {"version": VERSION, "directory": resolved, "manifest": manifest}


# ------------------------------------------------------------------------------------------------
# Workstream J -- guided operator workflow
# ------------------------------------------------------------------------------------------------

def run_guided_workflow(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    approve: Optional[str] = None,
    apply: bool = False,
    export: bool = False,
) -> Dict[str, Any]:
    from ..core.advance import (
        assess_library,
        compare_advancement,
        plan_advancement,
        run_advancement,
    )

    from ..core.authority_contract import library_authority
    from ..core.library_authority import load_authority_records

    print("\n=== GUIDED ADVANCEMENT (v2.2.5) ===")
    print("  1. Assessing existing metadata (read-only)…")
    before = assess_library(db, config, scope=scope)
    core = before.get("core_completion") or {}
    loaded = load_authority_records(db, config, scope=scope)
    contract = library_authority(loaded["tracks"])
    print(
        f"     resolver core complete {core.get('tracks_complete')}/{core.get('denominator')} "
        f"({core.get('percent_complete')}%)"
    )
    print(
        f"     authority core complete {contract['core_complete']}/{contract['tracks']} "
        "(durable decisions included)"
    )
    print("  2. Identifying immediately actionable decisions…")
    plan = plan_advancement(db, config, scope=scope, assessment=before)
    safe = plan.get("safe_recovery_plan") or {}
    safe_actions = sum(len(item.get("fields") or {}) for item in safe.get("items") or [])
    print(f"     safe actions: {safe_actions} across {len(safe.get('items') or [])} tracks")
    print("  3. Read-only advancement plan:")
    for step in plan.get("steps") or []:
        print(f"     [{step['mode']:<15}] {step['step']:<24} ready={step['ready']}")
    print(f"  4. Approval digest: {plan.get('safe_plan_sha256', '')[:16]}…")

    result: Dict[str, Any] = {
        "version": VERSION,
        "scope": scope,
        "before": before,
        "authority": contract,
        "plan": {k: v for k, v in plan.items() if k != "safe_recovery_plan"},
        "safe_plan_sha256": plan.get("safe_plan_sha256"),
        "applied": False,
    }
    if not apply:
        print("  5. No local write requested. Re-run with --apply and the digest to write.")
        if export:
            written = _export("guided_advancement_preview", result, config=config)
            print(f"[✓] JSON: {written['json_path']}")
        return result

    if not approve:
        raise RuntimeError("--apply needs --approve with the plan digest shown above")
    print("  5. Applying authorised field decisions…")
    run = run_advancement(
        db,
        config,
        approvals={"plan_sha256": approve},
        scope=scope,
        progress=False,
    )
    result["applied"] = True
    result["run"] = run
    after = assess_library(db, config, scope=scope)
    comparison = compare_advancement(before, after)
    result["comparison"] = comparison
    print("  6. Sheet update preview: run 'sheet-field-plan'.")
    print("  7. Parent organisation preview: run 'parent-plan'.")
    print("  8. Execute approved operations with their own commands.")
    print(
        "  9. Genuine improvements: "
        f"newly resolved {comparison['totals']['newly_resolved']}, "
        f"corrected {comparison['totals']['corrected']}, "
        f"regressed {comparison['totals']['regressed']}"
    )
    if export:
        written = _export("guided_advancement_run", result, config=config)
        print(f"[✓] JSON: {written['json_path']}")
    return result
