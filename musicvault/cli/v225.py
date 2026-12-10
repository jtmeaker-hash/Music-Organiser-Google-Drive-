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

VERSION = "2.2.8.1"

SHEET_BATCH_MAX_ROWS = 25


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
    from ..db_lock import ensure_database_lock

    if apply:
        with ensure_database_lock(config.db_path):
            return _run_live_sheet_plan_body(
                config,
                db,
                loaded,
                sheets_override=sheets_override,
                apply=apply,
                confirm_sha256=confirm_sha256,
                max_rows=max_rows,
                max_scan_rows=max_scan_rows,
                export=export,
            )
    return _run_live_sheet_plan_body(
        config,
        db,
        loaded,
        sheets_override=sheets_override,
        apply=apply,
        confirm_sha256=confirm_sha256,
        max_rows=max_rows,
        max_scan_rows=max_scan_rows,
        export=export,
    )


def _run_live_sheet_plan_body(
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
    print(
        f"    fill / correction / placeholder: {counts.get('fill_write', 0)} / "
        f"{counts.get('correction_write', 0)} / {counts.get('placeholder_write', 0)}"
    )
    print(f"  No-op cells:                {counts['noop']}")
    print(f"  Held cells/rows:            {counts['hold']}")
    print(f"  Rows planned:               {plan.get('rows_planned', 0)}")
    print(f"  Plan digest:                {str(plan.get('preview_sha256') or '')[:16]}…")
    if plan.get("batch_estimate"):
        print(f"  Bounded batches needed:     {plan['batch_estimate']} at 25 rows each")
        print("  The full ledger is kept. Use option 60 to prepare executable batches.")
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

def _folder_inventory(config: Config, *, live: bool = True, cache: Any = None):
    """Build a verified folder inventory from the real Drive service, or report why not.

    Without credentials the inventory has no lister. Every unresolved path is then UNKNOWN, never
    VERIFIED_MISSING, so a preview cannot propose a duplicate folder from no evidence.
    """
    from ..core.folder_inventory import FolderInventory

    if cache is not None and hasattr(cache, "get_children_folders"):
        return FolderInventory(cache.get_children_folders), cache
    if not live:
        return FolderInventory(None), None
    try:
        from ..auth import GoogleAuthManager
        from ..services.drive import DriveService

        creds = GoogleAuthManager(config).get_credentials(allow_interactive=False)
        if not creds:
            return FolderInventory(None), None
        service = DriveService(creds)
        return FolderInventory(service.get_children_folders), service
    except Exception as exc:  # noqa: BLE001 - the inventory reports the limitation
        print(f"  [!] Live folder inventory unavailable: {type(exc).__name__}: {exc}")
        return FolderInventory(None), None


def _parent_verify(service: Any, limit: int) -> Optional[Any]:
    """A bounded, read-only verification callback for eligible candidates."""
    if service is None or int(limit or 0) <= 0:
        return None
    state = {"used": 0}

    def verify(file_id: str) -> Dict[str, Any]:
        if state["used"] >= int(limit):
            return {"verified": False, "detail": "the verification budget is exhausted"}
        state["used"] += 1
        info = service.inspect_file(file_id) or {}
        parents = list(info.get("parents") or [])
        return {
            "verified": len(parents) == 1 and not info.get("trashed"),
            "current_folder_id": parents[0] if len(parents) == 1 else "",
            "current_folder_path": "",
            "trashed": bool(info.get("trashed")),
            "missing": False,
        }

    return verify


def run_parent_plan(
    config: Config,
    db: Database,
    *,
    scope: str = "all",
    export: bool = False,
    limit: int = 0,
    live_folders: bool = True,
    verify_limit: int = 0,
    drive: Optional[Any] = None,
    sheets_override: Optional[Any] = None,
    file_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Canonical v2.2.7 Parent Routing preview (F-05/F-06/F-07 Option B consolidation).

    When a live Drive service and Tracks sheet are available, delegates directly to
    :func:`musicvault.core.parent_route_batch.build_parent_route_batch_plan` with
    ``master=True, max_items=0, field_level_eligibility=True, enforce_licensing=True``,
    guaranteeing exact preview-ready == executor-eligible parity without the >25 batch crash
    and using the shared Vault-only alias contract (Pop -> Pop & Alternative, Hip-Hop -> Hip-Hop & Rap).

    When run offline (``live_folders=False`` or no live auth), falls back cleanly to the read-only
    local summary using canonical membership roles (``destination`` -> ``vault``) and never claims
    any track is ready to move without live verification.
    """
    from ..core.library_authority import load_current_folders
    from ..core.manual_state import build_manual_snapshot
    from ..core.parent_planner import benchmark_planner, plan_parent_movements
    from ..core.parent_route_batch import build_parent_route_batch_plan

    roots = {
        "source": config.source_folder_id,
        "vault": config.vault_folder_id,
    }
    inventory, service = _folder_inventory(config, live=live_folders, cache=drive)
    gate_sheets = _resolve_sheets(config, sheets_override) if live_folders else sheets_override

    # Canonical Option B path: single planner & executor via parent_route_batch (unbounded read-only preview)
    if live_folders and service is not None and gate_sheets is not None and config.sheet_id:
        ids_arg = list(file_ids) if file_ids else None
        snapshot = build_manual_snapshot(
            db,
            sheets=gate_sheets,
            spreadsheet_id=config.sheet_id,
            file_ids=ids_arg,
        )
        canonical_plan = build_parent_route_batch_plan(
            config,
            db,
            service,
            scope=scope,
            file_ids=ids_arg,
            max_items=int(limit or 0),
            manual_snapshot=snapshot,
            master=True,
            field_level_eligibility=True,
            enforce_licensing=True,
        )
        c_counts = canonical_plan["counts"]
        ready_items = list(canonical_plan.get("items") or [])
        already_items = list(canonical_plan.get("already_correct") or [])
        folder_props = list(canonical_plan.get("folder_proposals") or [])
        holds = list(canonical_plan.get("holds") or [])
        proposals = (
            [{"file_id": i["file_id"], "outcome": "ready_to_move", **i} for i in ready_items]
            + [{"file_id": a["file_id"], "outcome": "already_correctly_placed", **a} for a in already_items]
            + [{"file_id": p["file_id"], "outcome": "missing_destination_folder", **p} for p in folder_props]
            + [{"file_id": h["file_id"], "outcome": f"held:{h.get('reason')}", **h} for h in holds]
        )
        plan = {
            "version": "v2.2.7_canonical_parent_route",
            "canonical_engine": "parent_route_batch",
            "tracks": c_counts["evaluated"],
            "plan_sha256": canonical_plan["plan_sha256"],
            "field_level_eligibility": True,
            "enforce_licensing": True,
            "vault_listing_complete": canonical_plan.get("vault_listing_complete", True),
            "counts": {
                "metadata_eligible": c_counts["eligible"] + c_counts["already_correct"] + c_counts["folder_proposals"],
                "ready_to_move": len(ready_items),
                "already_correctly_placed": len(already_items),
                "missing_destination_folder": len(folder_props),
                "destination_folder_unknown": sum(1 for h in holds if h.get("reason") == "destination_folder_unknown"),
                "destination_folder_ambiguous": sum(1 for h in holds if h.get("reason") == "held_ambiguous_destination"),
                "requires_live_verification": 0,
                "held_for_genuine_conflict": sum(1 for h in holds if "conflict" in str(h.get("reason") or "")),
                "held_for_manual_authority": sum(1 for h in holds if "manual" in str(h.get("reason") or "")),
                "held_for_metadata": len(holds),
                "held_for_authority_conflict": sum(1 for h in holds if h.get("reason") == "membership_conflict"),
                "rejected": sum(1 for h in holds if h.get("reason") in ("trashed", "inspect_failed")),
            },
            "ready_file_ids": [i["file_id"] for i in ready_items],
            "proposals": proposals,
            "proposed_folders": canonical_plan.get("proposed_folders") or [],
            "executable_plan": canonical_plan,
            "reconciliation": {
                "candidates": c_counts["evaluated"],
                "proposals": len(proposals),
                "accounted": len(ready_items) + len(already_items) + len(folder_props) + len(holds),
                "balanced": c_counts["evaluated"] == (len(ready_items) + len(already_items) + len(folder_props) + len(holds)),
            },
        }
        print("\n=== PARENT MOVEMENT PLAN (CANONICAL v2.2.7 PARITY ENGINE) ===")
        print(f"  Scope:                      {scope}")
        print(f"  Evaluated tracks:           {c_counts['evaluated']}")
        print(f"  Vault root:                 {roots['vault'] or '(not configured)'}")
        print(f"  Ready to move:              {len(ready_items)} (exact parity with executor)")
        print(f"  Already correctly placed:   {len(already_items)}")
        print(f"  Verified missing folders:   {len(folder_props)} ({len(plan['proposed_folders'])} distinct folder(s))")
        print(f"  Held:                       {len(holds)}")
        print(f"  Plan digest:                {canonical_plan['plan_sha256']}")
        payload = {"version": VERSION, "plan": plan, "canonical_plan": canonical_plan}
        if export:
            written = _export("master_parent_plan", payload, rows=proposals, config=config)
            print(f"[✓] JSON: {written['json_path']}")
            if written["csv_path"]:
                print(f"[✓] CSV:  {written['csv_path']}")
        return payload

    # Offline / local-only read-only fallback (no live Drive/Sheet auth)
    loaded = _load(config, db, scope, limit=limit)
    ids = [str(record.get("file_id")) for record in loaded["tracks"]]
    folders = load_current_folders(db, ids)
    tracks = []
    for record in loaded["tracks"]:
        fid = str(record.get("file_id"))
        fields = record.get("fields") or {}
        genre = fields.get("genre") or {}
        membership = folders.get(fid) or {}
        role = str(membership.get("role") or "")
        current_id = (
            str(membership.get("vault") or "")
            if role == "vault"
            else str(membership.get("source") or "")
            if role == "source"
            else ""
        )
        tracks.append(
            {
                "file_id": fid,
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
                "current_folder_id": current_id,
                "current_folder_path": "",
                "sheet_genre": (fields.get("genre") or {}).get("sheet_value") or "",
                "source_root": role,
                "destination_root": "vault",
            }
        )
    verify = _parent_verify(service, verify_limit)
    plan = plan_parent_movements(
        tracks,
        inventory=inventory,
        roots=roots,
        destination_root_id=roots["vault"],
        destination_root_path="",
        verify=verify,
    )
    benchmark = benchmark_planner(
        tracks,
        inventory=inventory,
        roots=roots,
        destination_root_id=roots["vault"],
        verify=None,
    )
    counts = plan["counts"]
    print("\n=== PARENT MOVEMENT PLAN (OFFLINE / READ-ONLY SUMMARY) ===")
    print(f"  Scope:                      {loaded['scope']}")
    print(f"  Tracks:                     {plan['tracks']}")
    print(f"  Vault root:                 {roots['vault'] or '(not configured)'}")
    inv = plan.get("folder_inventory") or {}
    print(f"  Folder reads:               {inv.get('requests', 0)} (cache hits {inv.get('cache_hits', 0)})")
    print(f"  Metadata eligible:          {counts['metadata_eligible']}")
    print(f"  Ready to move:              {counts['ready_to_move']}")
    print(f"  Already correctly placed:   {counts['already_correctly_placed']}")
    print(f"  Missing destination folder: {counts['missing_destination_folder']} (verified missing only)")
    print(f"  Destination folder unknown: {counts['destination_folder_unknown']}")
    print(f"  Destination ambiguous:     {counts['destination_folder_ambiguous']}")
    print(f"  Requires live verification: {counts['requires_live_verification']}")
    print(f"  Held for conflict:          {counts['held_for_genuine_conflict']}")
    print(f"  Held for manual authority:  {counts['held_for_manual_authority']}")
    print(f"  Held for metadata:          {counts['held_for_metadata']}")
    print(f"  Held for authority conflict:{counts['held_for_authority_conflict']:>5}")
    print(f"  Rejected (missing/trashed): {counts['rejected']}")
    recon = plan.get("reconciliation") or {}
    print(f"  Outcomes reconcile:         {recon.get('balanced')} ({recon.get('accounted')}/{recon.get('candidates')})")
    split = recon.get("by_source") or {}
    print(f"  Source split:               source={split.get('source', 0)} vault={split.get('vault', 0)} unknown={split.get('unknown', 0)}")
    print(
        f"  Drive calls: modelled-before={benchmark['modelled_before_calls']} "
        f"observed-after={benchmark['observed_after_calls']} "
        f"evidence={benchmark['evidence']}"
    )
    if verify is None:
        print("  No per-file verification ran, so no track is reported ready to move.")
    payload = {"version": VERSION, "plan": plan, "benchmark": benchmark}
    if export:
        written = _export("master_parent_plan", payload, rows=plan["proposals"], config=config)
        print(f"[✓] JSON: {written['json_path']}")
        if written["csv_path"]:
            print(f"[✓] CSV:  {written['csv_path']}")
    return payload


# ------------------------------------------------------------------------------------------------
# Workstream L -- bounded Sheet batch queue
# ------------------------------------------------------------------------------------------------

def _export_root(config: Config) -> Path:
    from ..core.exports import resolve_export_dir

    return Path(str(resolve_export_dir(config)["path"]))


def _write_json_file(config: Config, name: str, payload: Mapping[str, Any]) -> Path:
    """Atomic, collision-safe JSON write inside the resolved export directory."""
    import json

    base = _export_root(config)
    base.mkdir(parents=True, exist_ok=True)
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target = base / f"{name}_{VERSION}_{stamp}.json"
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False), encoding="utf-8")
    temp.replace(target)
    return target


def _read_json_file(path: Any) -> Dict[str, Any]:
    import json

    return dict(json.loads(Path(str(path)).read_text(encoding="utf-8")))


def load_sheet_queue(path: Any) -> Dict[str, Any]:
    """Load a saved Sheet batch queue for the menu and the CLI."""
    payload = _read_json_file(path)
    return dict(payload.get("queue") or payload)


def _semver_tuple(version_str: Any) -> tuple:
    parts = []
    for token in str(version_str or "").strip().lstrip("v").split("."):
        try:
            parts.append(int(token))
        except ValueError:
            parts.append(0)
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts[:4])


def _parse_queue_timestamp(path: Path, payload: Mapping[str, Any], queue: Mapping[str, Any]) -> str:
    """Extract a validated ISO UTC timestamp from manifest/queue or filename, else file mtime."""
    from datetime import datetime, timezone
    import re

    manifest = queue.get("manifest") or {}
    for candidate in (manifest.get("generated_utc"), queue.get("generated_utc"), payload.get("generated_utc")):
        text = str(candidate or "").strip()
        if text:
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            except ValueError:
                pass
    match = re.search(r"(\d{8}T\d{6}\d*Z)", path.name)
    if match:
        raw = match.group(1)
        for fmt in ("%Y%m%dT%H%M%S%fZ", "%Y%m%dT%H%M%SZ"):
            try:
                dt = datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
                return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            except ValueError:
                continue
    try:
        dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    except OSError:
        return ""


def _parse_version_from_file(path: Path, payload: Mapping[str, Any], queue: Mapping[str, Any]) -> str:
    import re

    for raw in (payload.get("version"), queue.get("app_version")):
        text = str(raw or "").strip()
        if text and any(ch.isdigit() for ch in text):
            return text
    match = re.search(r"(?:sheet_batch_queue|bpm_type_repair_queue)_(\d+(?:\.\d+)+)_", path.name)
    if match:
        return match.group(1)
    qver = str(queue.get("version") or "")
    m2 = re.search(r"v?(\d+(?:\.\d+)+)", qver)
    return m2.group(1) if m2 else "0.0.0"


def discover_sheet_queues(export_dir: Any) -> Dict[str, Any]:
    """Discover and sort Sheet batch queue artifacts by validated timestamp + semantic version (F-04).

    Never sorts lexicographically on raw version-prefixed filenames (which sorted ``2.2.6.1`` before
    ``2.2.6``). Skips corrupt/unreadable JSON files with explicit per-file diagnostics instead of
    aborting the menu. Marks pre-v2.2.7 queues as ``compatible=False`` so they stay inspectable and
    recoverable but cannot execute live writes under the new policy without a fresh preview.
    """
    from ..core.sheet_batch_queue import is_queue_compatible

    root = Path(str(export_dir))
    queues: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    if not root.exists():
        return {"queues": [], "skipped": []}

    candidate_paths = sorted(
        set(root.glob("sheet_batch_queue_*.json")) | set(root.glob("bpm_type_repair_queue_*.json"))
    )
    for path in candidate_paths:
        if path.name.endswith(".approval.json"):
            continue
        try:
            payload = _read_json_file(path)
            queue = dict(payload.get("queue") or payload)
            if not isinstance(queue, dict) or not queue.get("queue_sha256"):
                raise ValueError("missing queue_sha256")
        except Exception as exc:  # noqa: BLE001
            skipped.append({"path": str(path), "name": path.name, "error": f"{type(exc).__name__}: {exc}"[:200]})
            continue
        ver = _parse_version_from_file(path, payload, queue)
        ts = _parse_queue_timestamp(path, payload, queue)
        counts = dict(queue.get("counts") or {})
        compatible = is_queue_compatible(queue)
        queues.append(
            {
                "path": path,
                "name": path.name,
                "version": ver,
                "semver": _semver_tuple(ver),
                "generated_utc": ts,
                "label": str(queue.get("label") or "bulk").lower(),
                "queue_sha256": str(queue.get("queue_sha256") or ""),
                "counts": counts,
                "compatible": compatible,
                "queue": queue,
            }
        )

    queues.sort(key=lambda item: (item["generated_utc"], item["semver"], item["name"]))
    return {"queues": queues, "skipped": skipped}


def _parse_allowed_fields(fields: Optional[Sequence[str]]) -> Tuple[str, ...]:
    valid = ("bpm", "key", "genre", "subgenre")
    if not fields:
        return valid
    parsed: List[str] = []
    for raw in fields:
        for part in str(raw or "").split(","):
            tok = part.strip().lower()
            if not tok:
                continue
            if tok not in valid:
                raise RuntimeError(f"Unsupported --field value {tok!r}; expected one of {', '.join(valid)}")
            if tok not in parsed:
                parsed.append(tok)
    if not parsed:
        return valid
    return tuple(parsed)


def run_sheet_batches(
    config: Config,
    db: Database,
    *,
    action: str = "prepare",
    scope: str = "all",
    max_rows: int = SHEET_BATCH_MAX_ROWS,
    selected_file_ids: Optional[Sequence[str]] = None,
    fields: Optional[Sequence[str]] = None,
    fill_only: bool = False,
    queue_path: Optional[Any] = None,
    journal_path: Optional[Any] = None,
    confirm_sha256: str = "",
    batch_id: str = "",
    max_batches: int = 1,
    export: bool = False,
    live: bool = True,
    sheets_override: Optional[Any] = None,
    executor_override: Optional[Any] = None,
    tab: str = "Tracks",
    label: str = "bulk",
) -> Dict[str, Any]:
    """Prepare, approve, run, resume, preview, recover and reconcile bounded Sheet batches.

    ``prepare`` reads the live Tracks tab once and writes the full queue with one digest per batch.
    ``approve`` binds the exact displayed queue digest and a named batch. ``run`` executes at most one
    approved batch through the production executor, with real read-back. ``resume`` rechecks every
    batch precondition before it continues. ``reconcile`` reports every queued row exactly once.
    ``preview`` shows the exact per-cell provenance. ``recover`` reads the evidence of an uncertain
    batch and never writes.
    """
    from ..core.sheet_batch_queue import (
        CLASS_BEFORE,
        JOURNAL_NAME,
        KIND_RECOVERY,
        PRECONDITION_HELD_REASONS,
        PRECONDITION_READY,
        SHEET_OP_KIND,
        SHEET_RECOVERY_KIND,
        STATE_PRE_WRITE_REFUSED,
        STATE_ROLLED_BACK,
        approve_queue,
        batch_payload,
        batch_precondition,
        build_batch_queue,
        classify_batches,
        is_queue_compatible,
        load_combined_sheet_history,
        load_sqlite_sheet_records,
        next_runnable_batch,
        observations_from_snapshot,
        plan_resume,
        reconcile_queue,
        save_sqlite_sheet_record,
        scoped_record,
        split_journal,
        verify_approval,
        verify_queue_integrity,
    )
    from ..core.sheet_live import (
        build_live_field_plan,
        enrich_snapshot_raw_types,
        execute_live_field_plan,
        read_sheet_snapshot,
        snapshot_fingerprint,
    )
    from ..core.sheets_sync import PreWriteRefusalError, apply_marker_id
    from ..db_lock import ensure_database_lock

    action = str(action or "prepare").strip().lower()
    journal = Path(str(journal_path)) if journal_path else _export_root(config) / JOURNAL_NAME
    tab = str(tab or "Tracks")

    def _history() -> List[Dict[str, Any]]:
        return load_combined_sheet_history(db, journal)

    def _read_live_observations(sheets_reader: Any, queue_obj: Mapping[str, Any], target_batches: Optional[Sequence[Mapping[str, Any]]] = None):
        snap = read_sheet_snapshot(sheets_reader, config.sheet_id, tab=tab)
        if snap.status != "ok":
            return snap, {}, {"ok": False, "method": "unavailable", "error": "; ".join(snap.errors)[:300]}
        batches_to_check = list(target_batches if target_batches is not None else (queue_obj.get("batches") or []))
        has_type_repair = bool(queue_obj.get("type_only_repair", False))
        typed_ranges: List[str] = []
        for b in batches_to_check:
            for r in b.get("rows") or []:
                for cw in r.get("cell_writes") or []:
                    is_tr = bool(cw.get("type_only_repair", False))
                    if is_tr:
                        has_type_repair = True
                    if is_tr or str(cw.get("value_type") or "") == "number":
                        rng = str(cw.get("range") or "").strip()
                        if rng:
                            typed_ranges.append(rng)
        enrich_info: Dict[str, Any] = {"ok": True, "method": "none", "checked": 0, "unknown_count": 0, "error": ""}
        if typed_ranges:
            enrich_info = enrich_snapshot_raw_types(
                sheets_reader,
                snap,
                typed_ranges,
                db=db,
                check_bpm_locks=has_type_repair,
            )
        return snap, observations_from_snapshot(snap), enrich_info

    def _classify_refusal_category(
        precondition: Mapping[str, Any],
        enrich_info: Mapping[str, Any],
        snap: Any,
        batch_obj: Optional[Mapping[str, Any]] = None,
    ) -> str:
        if getattr(snap, "status", "") != "ok" or not enrich_info.get("ok", True):
            return "transport_failure"
        diags = dict(precondition.get("diagnostics") or {})
        if diags.get("protected"):
            return "protected"
        if diags.get("manual_locked"):
            return "manual_locked"
        if diags.get("identity_mismatch") or diags.get("tab_mismatch"):
            return "identity_mismatch"
        dups = getattr(snap, "duplicates", None) or {}
        if batch_obj and any(str(fid) in dups for fid in (batch_obj.get("file_ids") or [])):
            return "identity_mismatch"
        if diags.get("raw_type_unavailable") or diags.get("cell_unavailable"):
            return "raw_type_unavailable"
        return "stale_or_changed_value"

    def _export_refusal(reason_code: str, details: Mapping[str, Any]) -> str:
        refusal_path = _write_json_file(
            config,
            "sheet_refusal",
            {
                "version": VERSION,
                "action": action,
                "reason": reason_code,
                **dict(details),
            },
        )
        print(f"  [i] Diagnostic exported: {refusal_path}")
        return str(refusal_path)

    if action == "prepare":
        if not live:
            raise RuntimeError("Preparing Sheet batches needs a live Tracks read.")
        sheets = _resolve_sheets(config, sheets_override)
        if sheets is None:
            raise RuntimeError("Google authentication is required for a live Sheet read.")
        snapshot = read_sheet_snapshot(sheets, config.sheet_id)
        loaded = _load(config, db, scope)
        allowed_fields = _parse_allowed_fields(fields)
        plan = build_live_field_plan(
            snapshot,
            loaded["tracks"],
            fields=allowed_fields,
            fill_only=bool(fill_only),
            approval_id=f"v228-{snapshot.spreadsheet_id[:8]}",
            max_row_updates=max_rows,
        )
        queue = build_batch_queue(
            plan,
            max_rows=max_rows,
            selected_file_ids=selected_file_ids,
            label=label,
            tab=tab,
        )
        print("\n=== SHEET WRITE QUEUE (FULL LEDGER, BOUNDED BATCHES) ===")
        print(f"  Scope label:                {str(label).upper()}")
        print(f"  Allowed fields:             {', '.join(allowed_fields)}{' (fill-only)' if fill_only else ''}")
        print(f"  Spreadsheet:                {snapshot.spreadsheet_id}")
        print(f"  Read status:                {snapshot.status}")
        print(f"  Write rows in ledger:       {plan.get('counts', {}).get('write', 0)}")
        full_w = (plan.get("full_counts") or {}).get("write")
        if full_w is not None and full_w != plan.get("counts", {}).get("write", 0):
            print(f"  Full 4-field ledger writes: {full_w} (filtered out: {len(plan.get('filtered_out_writes') or [])})")
        counts = plan.get("counts") or {}
        print(f"  Fill / correction / placeholder: {counts.get('fill_write', 0)} / {counts.get('correction_write', 0)} / {counts.get('placeholder_write', 0)}")
        if queue.get("status") != "queued":
            print(f"  [!] {queue.get('detail')}")
            return {"version": VERSION, "action": action, "queue": queue}
        qcounts = queue["counts"]
        print(f"  Batches:                    {qcounts['batches']} (max {queue['max_rows_per_batch']} rows each)")
        print(f"  Rows queued:                {qcounts['rows']} (each row exactly once)")
        print(f"  Cells queued:               {qcounts['cells']}")
        provenance = queue.get("preview_counts") or {}
        print(f"  Preview cells:              {provenance.get('cells', 0)} (reconciled: {queue.get('preview_reconciled')})")
        print(f"  Categories:                 {provenance.get('by_category') or {}}")
        print(f"  Evidence sources:           {provenance.get('by_evidence_source') or {}}")
        if provenance.get("missing_provenance"):
            print(f"  [!] Missing provenance:     {provenance['missing_provenance']} cell(s) — review before approval")
        missing_selected = queue.get("missing_selected_ids") or []
        if missing_selected:
            print(f"  [!] Selected IDs with no write: {len(missing_selected)} (exact IDs kept, nothing invented)")
        print(f"  Queue digest:               {queue['queue_sha256']}")
        for batch in queue["batches"][:5]:
            print(
                f"    {batch['batch_id']} rows={batch['row_count']} cells={batch['cell_count']} "
                f"digest={batch['digest'][:16]}…"
            )
        if len(queue["batches"]) > 5:
            print(f"    … {len(queue['batches']) - 5} more batches in the manifest")
        path = _write_json_file(config, "sheet_batch_queue", {"version": VERSION, "queue": queue})
        print(f"[✓] Queue file: {path}")
        print("  Approve this exact digest before any write. Each batch is revalidated and read back.")
        if export:
            written = _export(
                "sheet_batch_queue",
                {k: v for k, v in queue.items() if k not in ("batches",)},
                rows=[
                    {"batch_id": b["batch_id"], "digest": b["digest"], "row_count": b["row_count"]}
                    for b in queue["batches"]
                ],
                config=config,
            )
            print(f"[✓] Manifest JSON: {written['json_path']}")
        return {"version": VERSION, "action": action, "queue": queue, "queue_path": str(path)}

    # Every other action works from a saved queue.
    if not queue_path:
        raise RuntimeError(f"--queue-path is required for the '{action}' action")
    payload = _read_json_file(queue_path)
    queue = dict(payload.get("queue") or payload)
    if not queue.get("queue_sha256"):
        raise RuntimeError("the queue file has no queue digest")
    if action in ("approve", "run", "resume"):
        q_integrity = verify_queue_integrity(queue)
        if not q_integrity.get("valid"):
            raise RuntimeError(
                f"the queue file failed SHA-256 integrity verification ({q_integrity.get('reason')}); "
                "prepare a fresh queue"
            )

    if action == "approve":
        given_digest = str(confirm_sha256 or "").strip()
        if not given_digest:
            raise RuntimeError(
                "approve needs the exact queue digest printed by prepare (--confirm-sha256); "
                "nothing was approved"
            )
        if given_digest != str(queue["queue_sha256"]):
            raise RuntimeError("the supplied digest does not match this queue; nothing was approved")
        if not batch_id and not selected_file_ids:
            raise RuntimeError(
                "an approval must name one exact batch (--batch-id) or exact file IDs (--file-id); "
                "a whole-queue approval is not offered"
            )
        approval = approve_queue(
            queue,
            queue_sha256=given_digest,
            batch_ids=[batch_id] if batch_id else None,
            approved_file_ids=list(selected_file_ids) if selected_file_ids else None,
        )
        target = Path(str(queue_path)).with_name(Path(str(queue_path)).stem + ".approval.json")
        target.write_text(
            __import__("json").dumps(approval, sort_keys=True, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        print("\n=== QUEUE APPROVAL ===")
        print(f"  Queue digest:               {queue['queue_sha256']}")
        print(f"  Scope label:                {str(queue.get('label') or 'bulk').upper()}")
        print(f"  Approved batches:           {len(approval['batches'])}")
        for item in approval["batches"]:
            print(f"    {item['batch_id']} rows={item['row_count']} digest={item['digest'][:16]}…")
        print(f"  Approval digest:            {approval['approval_sha256']}")
        print(f"[✓] Approval file: {target}")
        print("  Only these exact batches and digests can execute.")
        return {"version": VERSION, "action": action, "approval": approval, "approval_path": str(target)}

    if action == "preview":
        target_id = str(batch_id or "").strip()
        batches = list(queue.get("batches") or [])
        chosen = [b for b in batches if not target_id or str(b.get("batch_id")) == target_id]
        if not chosen:
            raise RuntimeError(f"batch {target_id!r} is not in this queue")
        print("\n=== SHEET BATCH CELL REVIEW (EXACT PAYLOAD) ===")
        print(f"  Queue digest:               {queue['queue_sha256']}")
        print(f"  Scope label:                {str(queue.get('label') or 'bulk').upper()}")
        for batch in chosen[:1]:
            print(f"  Batch:                      {batch['batch_id']} rows={batch['row_count']} cells={batch['cell_count']}")
            print(f"  Batch digest:               {batch['digest']}")
            for item in batch.get("preview") or []:
                print(f"    {item['file_id']} row {item['row_num']} {item.get('name') or ''}")
                for change in item.get("changes") or []:
                    source = change.get("evidence_source") or "none"
                    vtype = change.get("value_type") or ("legacy_string" if change.get("field") == "bpm" else "string")
                    btype = change.get("before_value_type") or ""
                    flag = " [!] no provenance" if change.get("missing_provenance") else ""
                    if change.get("type_only_repair"):
                        cbpm = change.get("canonical_bpm")
                        print(
                            f"      {change['field']:<9} {change['range']:<12} "
                            f"'{change['before']}' ({btype or 'string'}) -> '{change['after']}' ({vtype})  "
                            f"canonical_bpm={cbpm if cbpm is not None else change['after']} "
                            f"type={vtype} category={change.get('category')} confidence={change.get('confidence') or '-'} "
                            f"evidence={source}{flag}"
                        )
                    else:
                        print(
                            f"      {change['field']:<9} {change['range']:<12} "
                            f"'{change['before']}' -> '{change['after']}'  "
                            f"type={vtype} category={change.get('category')} confidence={change.get('confidence') or '-'} "
                            f"evidence={source}{flag}"
                        )
        return {"version": VERSION, "action": action, "queue": queue, "batches": chosen}

    if action == "reconcile":
        sheets = _resolve_sheets(config, sheets_override)
        if sheets is None:
            raise RuntimeError("Google authentication is required for a live Sheet read.")
        snapshot, observations, _enrich = _read_live_observations(sheets, queue)
        preconditions = {
            str(batch.get("batch_id")): batch_precondition(batch, observations=observations, tab=tab)
            for batch in queue.get("batches") or []
        }
        history = _history()
        resume = plan_resume(queue, history, batch_preconditions=preconditions)
        reconciled = reconcile_queue(queue, history, batch_preconditions=preconditions)
        print("\n=== SHEET QUEUE RECONCILIATION (READ-ONLY) ===")
        print(f"  Queue digest:               {queue['queue_sha256']}")
        print(f"  Live read status:           {snapshot.status}")
        for state, count in (resume.get("totals") or {}).items():
            print(f"    {state:<28} {count}")
        counts = reconciled["counts"]
        print(f"  Queued rows:                {counts['queued_rows']}")
        print(f"  Verified rows:              {counts['verified_rows']}")
        print(f"  Uncertain rows:             {counts['uncertain_rows']}")
        print(f"  Not attempted rows:         {counts['not_attempted_rows']}")
        print(f"  Totals reconcile:           {reconciled['reconciled']}")
        for item in resume["batches"]:
            precondition = preconditions.get(item["batch_id"]) or {}
            print(
                f"    {item['batch_id']:<14} {item['state']:<26} "
                f"cells={precondition.get('counts') or {}}"
            )
            if item.get("reason"):
                print(f"      {item['reason']}")
        if reconciled.get("held_legacy_records"):
            print(
                f"  [!] {reconciled['held_legacy_records']} journal record(s) have no provable queue "
                "ownership; they are held and not counted for this queue."
            )
        if resume.get("needs_reconcile"):
            print(f"  [!] Recheck before retry:   {', '.join(resume['needs_reconcile'])}")
            print("      Use the recover action (menu 62) for read-only evidence.")
        print("  This reconcile wrote nothing to the Sheet.")
        return {
            "version": VERSION,
            "action": action,
            "resume": resume,
            "reconciled": reconciled,
            "preconditions": preconditions,
            "snapshot_status": snapshot.status,
        }

    if action == "rollback":
        if str(confirm_sha256 or "") != str(queue.get("queue_sha256")):
            raise RuntimeError("rollback needs the exact queue digest as explicit approval")
        from ..core.sheets_sync import rollback_sheets_manifest

        with ensure_database_lock(config.db_path):
            records = _history()
            scope = split_journal(records, queue)
            verified = [
                record
                for record in scope["records"]
                if str(record.get("state")) == "verified"
                and record.get("manifest_id")
                and str(record.get("spreadsheet_id") or queue.get("spreadsheet_id")) == str(queue.get("spreadsheet_id"))
            ]
            if batch_id:
                verified = [record for record in verified if str(record.get("batch_id")) == str(batch_id)]
            if scope["held_records"]:
                print(
                    f"  [i] {len(scope['held_records'])} journal/operation record(s) belong to other "
                    "queues; they are left untouched."
                )
            if not verified:
                print("  No verified batch with a rollback manifest was found in this queue's scope.")
                return {
                    "version": VERSION,
                    "action": action,
                    "status": "nothing_to_rollback",
                    "held_legacy_records": len(scope["held_records"]),
                }
            controlled = _resolve_controlled_sheets(config, executor_override)
            results = []
            for record in reversed(verified):
                try:
                    outcome = rollback_sheets_manifest(
                        config, db, controlled, str(record["manifest_id"])
                    )
                    results.append({"batch_id": record["batch_id"], **outcome})
                    save_sqlite_sheet_record(
                        db,
                        scoped_record(
                            queue,
                            {
                                "batch_id": record["batch_id"],
                                "digest": record.get("digest"),
                                "state": STATE_ROLLED_BACK,
                                "file_ids": list(record.get("file_ids") or []),
                                "manifest_id": record["manifest_id"],
                                "detail": str(outcome.get("status") or ""),
                            },
                        ),
                        store_kind=SHEET_OP_KIND,
                    )
                    print(
                        f"  {record['batch_id']}: {outcome.get('status')} "
                        f"cells_restored={outcome.get('cells_restored', 0)}"
                    )
                except Exception as exc:  # noqa: BLE001 - reported, never forced
                    results.append(
                        {"batch_id": record["batch_id"], "status": "failed", "error": f"{type(exc).__name__}: {exc}"}
                    )
                    print(f"  [!] {record['batch_id']}: rollback failed: {type(exc).__name__}: {exc}")
        return {"version": VERSION, "action": action, "status": "rolled_back", "results": results}

    if action == "recover":
        from ..core.sheet_batch_recovery import reconcile_batch_recovery

        with ensure_database_lock(config.db_path):
            target_id = str(batch_id or "").strip()
            history = _history()
            scope = split_journal(history, queue)
            if not target_id:
                for record in reversed(scope["records"]):
                    if str(record.get("state")) in ("started", "uncertain"):
                        target_id = str(record.get("batch_id") or "")
                        break
            if not target_id:
                # Also check legacy/prior unresolved records overlapping any batch of this queue
                for b in queue.get("batches") or []:
                    b_fids = set(b.get("file_ids") or [])
                    if any(
                        str(r.get("state")) in ("started", "uncertain")
                        and (str(r.get("digest")) == str(b.get("digest")) or bool(set(r.get("file_ids") or []) & b_fids))
                        for r in history
                    ):
                        target_id = str(b.get("batch_id") or "")
                        break
            if not target_id:
                print("  No started or uncertain batch was found for this queue; nothing to recover.")
                return {"version": VERSION, "action": action, "status": "nothing_to_recover"}
            batch = next(
                (b for b in queue.get("batches") or [] if str(b.get("batch_id")) == target_id), None
            )
            if batch is None:
                raise RuntimeError(f"batch {target_id!r} is not in this queue")
            sheets = _resolve_sheets(config, sheets_override)
            if sheets is None:
                raise RuntimeError("Google authentication is required for a live Sheet read.")
            snapshot, observations, _enrich = _read_live_observations(sheets, queue, target_batches=[batch])
            manifest: Dict[str, Any] = {}
            marker: Dict[str, Any] = {}
            for record in reversed(scope["records"]):
                if str(record.get("batch_id")) != target_id:
                    continue
                manifest_id = str(record.get("manifest_id") or "")
                if manifest_id:
                    manifest = dict(db.get_rollback_manifest(manifest_id) or {})
                if manifest:
                    break
            if manifest.get("apply_marker"):
                marker = dict(db.get_rollback_manifest(str(manifest["apply_marker"])) or {})
            else:
                # Check SQLite apply_marker directly by batch digest even if legacy journal lacked manifest_id
                direct_marker = db.get_rollback_manifest(apply_marker_id(str(batch.get("digest") or "")))
                if direct_marker:
                    marker = dict(direct_marker)
            evidence_manifest: Optional[Dict[str, Any]] = None
            if manifest or marker:
                evidence_manifest = {
                    **manifest,
                    "preview_sha256": manifest.get("preview_sha256") or marker.get("preview_sha256") or "",
                    "manifest_id": manifest.get("manifest_id") or marker.get("manifest_id") or "",
                    "state": marker.get("state") or manifest.get("state") or "",
                    "verification": manifest.get("verification") or marker.get("verification") or {},
                }
            recovery = reconcile_batch_recovery(
                queue=queue,
                batch=batch,
                journal_records=history,
                observations=observations,
                snapshot_status=snapshot.status,
                manifest=evidence_manifest,
            )
            print("\n=== PILOT RECOVERY (READ-ONLY EVIDENCE) ===")
            print(f"  Queue digest:               {queue['queue_sha256']}")
            print(f"  Batch:                      {target_id} ({batch['row_count']} rows, {batch['cell_count']} cells)")
            print(f"  Live read status:           {snapshot.status}")
            print(f"  Decision:                   {recovery['decision']}")
            print(f"  Cells still at before:      {recovery['evidence']['cell_counts'].get('expected_before', 0)}")
            print(f"  Cells already at after:     {recovery['evidence']['cell_counts'].get('expected_after', 0)}")
            print(f"  Cells other/unknown:        {recovery['evidence']['cell_counts'].get('other', 0)} / {recovery['evidence']['cell_counts'].get('unknown', 0)}")
            for cell in recovery["evidence"]["cells"]:
                print(
                    f"    {cell['file_id']} {cell['field']:<9} {cell['range']:<12} "
                    f"before='{cell['expected_before']}' after='{cell['expected_after']}' "
                    f"now='{cell['actual']}' [{cell['status']}]"
                )
            print(f"  Journal evidence:           {recovery['evidence']['journal']}")
            print(f"  Manifest evidence:          {recovery['evidence']['manifest']}")
            print(f"  Detail:                     {recovery['detail']}")
            target = _write_json_file(
                config, "sheet_pilot_recovery", {"version": VERSION, "recovery": recovery}
            )
            # Persist recovery decision durably in SQLite (NEVER mutating legacy sheet_batch_journal.jsonl!)
            reconciled_fps = list((recovery["evidence"].get("journal") or {}).get("reconciled_fingerprints") or [])
            save_sqlite_sheet_record(
                db,
                scoped_record(
                    queue,
                    {
                        "kind": KIND_RECOVERY,
                        "batch_id": target_id,
                        "digest": batch["digest"],
                        "state": recovery["decision"],
                        "retry_allowed": bool(recovery["retry_allowed"]),
                        "decision_sha256": recovery["decision_sha256"],
                        "reconciled_fingerprints": reconciled_fps,
                        "detail": recovery["detail"][:300],
                    },
                    batch=batch,
                ),
                store_kind=SHEET_RECOVERY_KIND,
            )
            print(f"[✓] Recovery evidence: {target}")
            print(f"  SQLite store:               durable recovery recorded (legacy {journal.name} untouched)")
            if recovery["retry_allowed"]:
                print(f"  No write was observed. A retry needs a fresh v{VERSION} prepare, review and approval.")
            else:
                print("  No replay is allowed. This batch is held for investigation.")
            return {
                "version": VERSION,
                "action": action,
                "status": recovery["decision"],
                "recovery": recovery,
                "recovery_path": str(target),
            }

    if action not in ("run", "resume"):
        raise RuntimeError(f"unknown batch action {action!r}")

    if not is_queue_compatible(queue):
        msg = (
            f"Refusing live write: queue version {queue.get('version')!r} predates the v2.2.7 policy "
            f"contract (licensing, truthful provenance, and subgenre lock safety). Prepare a fresh v{VERSION} "
            "queue and approve it explicitly."
        )
        print(f"  [!] {msg}")
        refusal_path = _export_refusal(
            "incompatible_legacy_queue",
            {
                "queue_path": str(queue_path),
                "queue_version": queue.get("version"),
                "queue_sha256": queue.get("queue_sha256"),
                "detail": msg,
            },
        )
        return {
            "version": VERSION,
            "action": action,
            "status": "held",
            "executions": [],
            "held": [{"status": "incompatible_legacy_queue", "reason": msg}],
            "refusal_path": refusal_path,
        }

    approval_path = Path(str(queue_path)).with_name(Path(str(queue_path)).stem + ".approval.json")
    if not approval_path.exists():
        raise RuntimeError("approve the queue digest first; no approval file was found")
    approval = _read_json_file(approval_path)
    if str(approval.get("queue_sha256")) != str(queue.get("queue_sha256")):
        raise RuntimeError("the approval belongs to a different queue digest")
    integrity = verify_approval(approval)
    if not integrity["valid"]:
        raise RuntimeError(
            "the approval file failed its own SHA-256 verification; approve the queue again"
        )

    approved_batches = {
        str(item.get("batch_id")): str(item.get("digest"))
        for item in approval.get("batches") or []
    }
    if not approved_batches:
        raise RuntimeError("the approval names no batch; approve one exact batch first")

    # Preflight, before any journal line: the production executor must be importable, the write
    # transport must resolve and the exact payload must still build. A failure here is provably
    # pre-write, so nothing is journaled as started and nothing is marked uncertain.
    if not callable(execute_live_field_plan):
        raise RuntimeError(
            "the production executor is unavailable; nothing was journaled and nothing was written"
        )
    sheets = _resolve_sheets(config, sheets_override)
    if sheets is None:
        raise RuntimeError("Google authentication is required for a live Sheet read.")
    controlled = _resolve_controlled_sheets(config, executor_override)
    if controlled is None:
        raise RuntimeError("a controlled Sheets transport is required; nothing was written")

    executions: List[Dict[str, Any]] = []
    held: List[Dict[str, Any]] = []
    refusal_path = ""
    rounds = 1 if action == "run" else max(1, int(max_batches or 1))
    with ensure_database_lock(config.db_path):
        for _ in range(rounds):
            snapshot, observations, enrich_info = _read_live_observations(sheets, queue)
            if snapshot.status != "ok":
                print(f"  [!] The live Tracks read failed ({snapshot.status}). No batch was attempted.")
                held.append(
                    {
                        "status": "read_failed",
                        "refusal_category": "transport_failure",
                        "detail": "; ".join(snapshot.errors)[:300],
                    }
                )
                break
            preconditions = {
                str(batch.get("batch_id")): batch_precondition(batch, observations=observations, tab=tab)
                for batch in queue.get("batches") or []
            }
            current_fingerprint = snapshot_fingerprint(snapshot)
            history = _history()
            target_batch = None
            if batch_id and not executions:
                target_batch = next(
                    (b for b in queue["batches"] if str(b["batch_id"]) == str(batch_id)), None
                )
                if target_batch is None:
                    raise RuntimeError(f"batch {batch_id!r} is not in this queue")
                if approved_batches.get(str(batch_id)) != str(target_batch.get("digest")):
                    raise RuntimeError(
                        f"batch {batch_id!r} is not approved with its exact digest; approve it first"
                    )
            if target_batch is None:
                target_batch = next_runnable_batch(
                    queue,
                    journal=history,
                    approval=approval,
                    current_snapshot_fingerprint=current_fingerprint,
                    batch_preconditions=preconditions,
                )
            if not target_batch:
                stale_approved = [
                    item
                    for item in classify_batches(
                        queue, history, approval=approval, batch_preconditions=preconditions
                    )
                    if item.get("approved") and str(item.get("state")) == "stale"
                ]
                if stale_approved:
                    st = stale_approved[0]
                    st_pc = preconditions.get(st["batch_id"]) or {}
                    st_b = next(
                        (b for b in queue.get("batches") or [] if str(b.get("batch_id")) == st["batch_id"]),
                        None,
                    )
                    ref_cat = _classify_refusal_category(st_pc, enrich_info, snapshot, st_b)
                    print(
                        f"  [!] Approved batch {st['batch_id']} is held ({ref_cat}): "
                        f"{st.get('reason') or 'preconditions do not hold'}"
                    )
                    held.append(
                        {
                            "batch_id": st["batch_id"],
                            "status": str(st_pc.get("status") or "stale"),
                            "refusal_category": ref_cat,
                            "diagnostics": dict(st_pc.get("diagnostics") or {}),
                            "detail": str(enrich_info.get("error") or ""),
                            "reason": str(st.get("reason") or ""),
                        }
                    )
                else:
                    print("  No runnable batch remains for this approval.")
                break
            if target_batch.get("blocked_by"):
                blocked_pc = preconditions.get(str(target_batch["blocked_by"])) or {}
                blocked_b = next(
                    (b for b in queue.get("batches") or [] if str(b.get("batch_id")) == str(target_batch["blocked_by"])),
                    None,
                )
                print(
                    f"  [!] Batch {target_batch['blocked_by']} needs reconciliation: "
                    f"{target_batch.get('reason') or 'its outcome is not proven'}"
                )
                print("      Run the reconcile and recover actions first. Nothing is replayed automatically.")
                held.append(
                    {
                        "batch_id": target_batch["blocked_by"],
                        "status": "needs_reconcile",
                        "refusal_category": _classify_refusal_category(blocked_pc, enrich_info, snapshot, blocked_b),
                        "reason": str(target_batch.get("reason") or ""),
                    }
                )
                break
            batch_state = next(
                (
                    item
                    for item in classify_batches(
                        queue, history, approval=approval, batch_preconditions=preconditions
                    )
                    if str(item.get("batch_id")) == str(target_batch["batch_id"])
                ),
                {},
            )
            if str(batch_state.get("state")) in ("skipped_already_verified", "verified"):
                print(f"  {target_batch['batch_id']} is already verified; it is never replayed.")
                executions.append({"batch_id": target_batch["batch_id"], "status": "skipped_already_verified"})
                break
            if str(batch_state.get("state")) == "uncertain":
                unc_pc = preconditions.get(str(target_batch["batch_id"])) or {}
                print(
                    f"  [!] Batch {target_batch['batch_id']} needs reconciliation: "
                    f"{batch_state.get('reason') or 'its outcome is not proven'}"
                )
                print("      Use the recover action first. Nothing is replayed automatically.")
                held.append(
                    {
                        "batch_id": target_batch["batch_id"],
                        "status": "needs_reconcile",
                        "refusal_category": _classify_refusal_category(unc_pc, enrich_info, snapshot, target_batch),
                        "reason": str(batch_state.get("reason") or ""),
                    }
                )
                break
            precondition = preconditions.get(str(target_batch["batch_id"])) or {}
            if str(precondition.get("status")) != PRECONDITION_READY:
                ref_cat = _classify_refusal_category(precondition, enrich_info, snapshot, target_batch)
                print(
                    f"  [!] Batch {target_batch['batch_id']} is held ({ref_cat}): "
                    f"{PRECONDITION_HELD_REASONS.get(str(precondition.get('status')), 'preconditions do not hold')}"
                )
                if enrich_info.get("error"):
                    print(f"      Raw grid error: {enrich_info['error']}")
                for cell in precondition.get("cells") or []:
                    if str(cell.get("status")) != CLASS_BEFORE:
                        diag = f" ({cell['diagnostic']})" if cell.get("diagnostic") else ""
                        print(
                            f"      {cell['range']} expected '{cell['expected_before']}' "
                            f"found '{cell['actual']}' [{cell['status']}]{diag}"
                        )
                held.append(
                    {
                        "batch_id": target_batch["batch_id"],
                        "status": str(precondition.get("status")),
                        "refusal_category": ref_cat,
                        "diagnostics": dict(precondition.get("diagnostics") or {}),
                        "detail": str(enrich_info.get("error") or ""),
                        "reason": PRECONDITION_HELD_REASONS.get(str(precondition.get("status")), ""),
                    }
                )
                break
            try:
                write_payload = batch_payload(queue, target_batch, approval=approval)
            except RuntimeError as exc:
                print(f"  [!] {exc}. Nothing was written.")
                held.append(
                    {"batch_id": target_batch["batch_id"], "status": "payload_changed", "detail": str(exc)}
                )
                break
            started_op = save_sqlite_sheet_record(
                db,
                scoped_record(
                    queue,
                    {
                        "state": "started",
                        "approval_id": approval.get("approval_id"),
                        "approval_sha256": str(approval.get("approval_sha256") or ""),
                        "before_values_verified": True,
                    },
                    batch=target_batch,
                ),
                store_kind=SHEET_OP_KIND,
            )
            op_id = str(started_op.get("operation_id") or "")
            print(f"\n  Executing {target_batch['batch_id']} ({target_batch['row_count']} rows, {target_batch['cell_count']} cells)…")
            try:
                execution = execute_live_field_plan(
                    config,
                    db,
                    controlled,
                    write_payload,
                    confirm_sha256=write_payload["preview_sha256"],
                    max_row_updates=int(queue.get("max_rows_per_batch") or max_rows),
                )
            except PreWriteRefusalError as exc:
                # Provably refused BEFORE remote transport invocation: record pre_write_refused
                # (never taint the batch as uncertain!) and export refusal diagnostics.
                save_sqlite_sheet_record(
                    db,
                    scoped_record(
                        queue,
                        {
                            "operation_id": op_id,
                            "state": STATE_PRE_WRITE_REFUSED,
                            "approval_id": approval.get("approval_id"),
                            "detail": f"{type(exc).__name__}: {exc}"[:300],
                        },
                        batch=target_batch,
                    ),
                    store_kind=SHEET_OP_KIND,
                )
                print(f"  [!] Pre-write refusal (0 cells written): {exc}")
                executions.append({"batch_id": target_batch["batch_id"], "status": STATE_PRE_WRITE_REFUSED})
                held.append(
                    {
                        "batch_id": target_batch["batch_id"],
                        "status": STATE_PRE_WRITE_REFUSED,
                        "detail": f"{type(exc).__name__}: {exc}"[:300],
                    }
                )
                break
            except Exception as exc:  # noqa: BLE001 - post-transport error is uncertain, never retried blindly
                save_sqlite_sheet_record(
                    db,
                    scoped_record(
                        queue,
                        {
                            "operation_id": op_id,
                            "state": "uncertain",
                            "approval_id": approval.get("approval_id"),
                            "detail": f"{type(exc).__name__}: {exc}"[:300],
                        },
                        batch=target_batch,
                    ),
                    store_kind=SHEET_OP_KIND,
                )
                print(f"  [!] Execution outcome is uncertain: {type(exc).__name__}: {exc}")
                print("      Nothing is replayed automatically. Run the reconcile and recover actions.")
                executions.append({"batch_id": target_batch["batch_id"], "status": "uncertain"})
                held.append(
                    {
                        "batch_id": target_batch["batch_id"],
                        "status": "uncertain",
                        "detail": f"{type(exc).__name__}: {exc}"[:300],
                    }
                )
                break
            verification = execution.get("verification") or {}
            verified = str(verification.get("status") or "") == "verified"
            state = "verified" if verified else "failed"
            save_sqlite_sheet_record(
                db,
                scoped_record(
                    queue,
                    {
                        "operation_id": op_id,
                        "state": state,
                        "approval_id": approval.get("approval_id"),
                        "cells_updated": execution.get("cells_updated"),
                        "rows_updated": execution.get("rows_updated"),
                        "manifest_id": execution.get("manifest_id"),
                        "verification": verification,
                        "apply_state": execution.get("apply_state"),
                        "detail": "" if verified else "read-back did not confirm every cell",
                    },
                    batch=target_batch,
                ),
                store_kind=SHEET_OP_KIND,
            )
            print(f"  Status: {execution.get('status')}  rows={execution.get('rows_updated')} cells={execution.get('cells_updated')}")
            print(
                f"  Read-back: {verification.get('status')} verified={verification.get('verified_cells')} "
                f"mismatched={verification.get('mismatched_count')} "
                f"type_verified={verification.get('type_verified', False)}"
            )
            executions.append(
                {
                    "batch_id": target_batch["batch_id"],
                    "status": execution.get("status"),
                    "verification": verification,
                    "execution": execution,
                }
            )
            if not verified:
                print("  [!] The read-back did not verify this batch. It is not replayed automatically.")
                held.append(
                    {
                        "batch_id": target_batch["batch_id"],
                        "status": "read_back_not_verified",
                        "detail": str(verification.get("status") or ""),
                    }
                )
                break

        final_snapshot, final_obs, _final_enrich = _read_live_observations(sheets, queue)
        final_preconditions = (
            {
                str(batch.get("batch_id")): batch_precondition(
                    batch, observations=final_obs, tab=tab
                )
                for batch in queue.get("batches") or []
            }
            if final_snapshot.status == "ok"
            else {}
        )
        final_history = _history()
        resume = plan_resume(
            queue,
            final_history,
            approval=approval,
            batch_preconditions=final_preconditions,
        )
        reconciled = reconcile_queue(
            queue,
            final_history,
            approval=approval,
            batch_preconditions=final_preconditions,
        )
        print(f"\n  Queue totals: {resume['totals']}")
        print(f"  Queued rows: {reconciled['counts']['queued_rows']} (verified {reconciled['counts']['verified_rows']}, uncertain {reconciled['counts']['uncertain_rows']}, not attempted {reconciled['counts']['not_attempted_rows']})")
        print(f"  Totals reconcile: {reconciled['reconciled']}")
        if reconciled.get("held_legacy_records"):
            print(f"  [i] {reconciled['held_legacy_records']} record(s) belong to other queues/legacy history.")
        print(f"  Durable store: SQLite rollback_manifests (legacy {journal.name} read-only)")
        verified_count = sum(
            1 for item in executions if item.get("status") in ("applied_verified", "applied_verified_recovered", "already_applied_verified")
        )
        status = "executed" if verified_count else "held" if held else "nothing_to_do"
        if status == "held":
            refusal_path = _export_refusal(
                str((held[0] if held else {}).get("status") or "held"),
                {
                    "queue_path": str(queue_path),
                    "queue_sha256": queue.get("queue_sha256"),
                    "held": held,
                    "executions": executions,
                    "resume": resume,
                    "reconciled": reconciled,
                    "preconditions": final_preconditions,
                },
            )
        sqlite_ops = len(load_sqlite_sheet_records(db))
    return {
        "version": VERSION,
        "action": action,
        "status": status,
        "executions": executions,
        "held": held,
        "resume": resume,
        "reconciled": reconciled,
        "preconditions": final_preconditions,
        "journal_path": str(journal),
        "refusal_path": refusal_path,
        "sqlite_operations": sqlite_ops,
    }


# ------------------------------------------------------------------------------------------------
# Workstream H -- work telemetry
# ------------------------------------------------------------------------------------------------

def run_genre_quality(config: Config, db: Database, *, scope: str = "all", export: bool = False) -> Dict[str, Any]:
    """Explain genre and HDRR quality from stored evidence. No writes, no new labels."""
    from ..core.genre_diagnostics import build_genre_quality_report
    from ..core.hdrr_store import load_hdrr_suggestions

    loaded = _load(config, db, scope)
    store = load_hdrr_suggestions(db)
    report = build_genre_quality_report(loaded["tracks"], store.get("suggestions") or [])
    print("\n=== GENRE / HDRR QUALITY DIAGNOSTICS ===")
    placeholders = report.get("placeholder_counts") or {}
    for field, count in placeholders.items():
        print(f"  Placeholder {field:<10} {count}")
    breakdown = report.get("hdrr_unknown_breakdown") or {}
    for reason, count in sorted(breakdown.items()):
        print(f"    unknown {reason:<28} {count}")
    print(f"  Specialist conflicts:       {len(report.get('specialist_conflicts') or [])}")
    agreement = report.get("parent_evidence_agreement") or {}
    for state, count in sorted(agreement.items()):
        print(f"    parent agreement {state:<22} {count}")
    print(f"  Suggestions without parent: {report.get('suggestions_without_parent_count', 0)}")
    print("  These are diagnostics, not writes. They do not authorise a route or a Sheet value.")
    payload = {"version": VERSION, "report": report}
    if export:
        written = _export("genre_quality", payload, config=config)
        print(f"[✓] JSON: {written['json_path']}")
    return payload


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


def run_bpm_type_audit(
    config: Config,
    db: Database,
    *,
    tab: str = "Tracks",
    propose_repair: bool = False,
    selected_file_ids: Optional[Sequence[str]] = None,
    max_rows: int = SHEET_BATCH_MAX_ROWS,
    label: str = "bpm_type_repair",
    export: bool = False,
    sheets_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Read-only audit of Google Sheets BPM raw cell types, with optional digest-bound repair proposal."""
    from ..core.bpm_type_audit import audit_bpm_cell_types, build_bpm_type_repair_queue

    sheets = _resolve_sheets(config, sheets_override)
    if sheets is None:
        raise RuntimeError("Google authentication is required for a live Sheet read.")
    audit = audit_bpm_cell_types(sheets, config.sheet_id, tab=tab, db=db)
    counts = audit.get("counts") or {}
    print("\n=== BPM RAW CELL TYPE AUDIT (READ-ONLY) ===")
    print(f"  Spreadsheet:                {config.sheet_id}")
    print(f"  Inspection method:          {audit.get('type_inspection_method')}")
    print(f"  Rows audited:               {audit.get('rows_audited', 0)}")
    print(f"  Numeric integer BPM:        {counts.get('numeric_integer', 0)}")
    print(f"  String-typed integer BPM:   {counts.get('string_integer', 0)}")
    print(f"  Empty BPM cells:            {counts.get('empty', 0)}")
    other_cnt = counts.get('numeric_float', 0) + counts.get('string_non_integer', 0) + counts.get('other', 0)
    print(f"  Formula / protected / other: {counts.get('formula', 0)} / {counts.get('protected', 0)} / {other_cnt}")
    if counts.get("manual_locked"):
        print(f"  Manual-locked BPM cells:    {counts.get('manual_locked', 0)}")
    if counts.get("unknown"):
        print(f"  Unknown / unreadable cells: {counts.get('unknown', 0)}")
    print("  No Sheet cells were modified.")

    result: Dict[str, Any] = {"version": VERSION, "audit": audit, "repair_queue": None, "repair_queue_path": ""}
    if propose_repair:
        queue = build_bpm_type_repair_queue(
            audit,
            selected_file_ids=selected_file_ids,
            max_rows=max_rows,
            label=label,
        )
        result["repair_queue"] = queue
        ineligible = queue.get("ineligible_selected_ids") or []
        if ineligible:
            print(f"  [!] Selected IDs excluded (not repairable string BPM): {len(ineligible)}")
            for ex in ineligible[:10]:
                print(f"      {ex['file_id']}: {ex['reason']}")
        if queue.get("status") == "queued":
            qpath = _write_json_file(config, "bpm_type_repair_queue", {"version": VERSION, "queue": queue})
            result["repair_queue_path"] = str(qpath)
            qcounts = queue.get("counts") or {}
            print(f"\n  [Proposal] Type-only repair queue: {qcounts.get('rows', 0)} rows in {qcounts.get('batches', 0)} batch(es)")
            print(f"  [Proposal] Queue digest:           {queue.get('queue_sha256')}")
            print(f"  [Proposal] Queue file:             {qpath}")
            print("  Not executed. Review, preview, and explicitly approve one batch before any write.")
        else:
            print(f"  [Proposal] {queue.get('detail') or 'No repairable string-typed integer BPM cells found.'}")
    if export:
        written = _export(
            "bpm_type_audit",
            result,
            rows=list(audit.get("string_integer_cells") or []),
            config=config,
        )
        print(f"[✓] JSON: {written['json_path']}")
    return result


def run_trust_benchmark(
    config: Config,
    db: Database,
    *,
    reference_path: Optional[Any] = None,
    scope: str = "all",
    export: bool = False,
) -> Dict[str, Any]:
    """Read-only, zero-network trust benchmark and confidence calibration report."""
    from ..core.trust_benchmark import (
        format_trust_benchmark_summary,
        load_reference_dataset,
        score_trust_benchmark,
    )

    ref_file = Path(str(reference_path)) if reference_path else (
        Path(__file__).resolve().parents[2] / "docs" / "benchmark_v228_reference.csv"
    )
    if not ref_file.exists():
        raise RuntimeError(f"Reference benchmark dataset not found: {ref_file}")
    refs = load_reference_dataset(ref_file)
    loaded = _load(config, db, scope)
    report = score_trust_benchmark(
        refs,
        loaded["tracks"],
        label=f"v{VERSION}_cached_replay",
    )
    print("\n" + format_trust_benchmark_summary(report))
    if export:
        flat_rows = [
            {"field": f, **t}
            for f in ("bpm", "key", "genre", "subgenre")
            for t in (report.get("independent_metrics", {}).get(f, {}).get("tracks") or [])
        ]
        written = _export("trust_benchmark", report, rows=flat_rows, config=config)
        print(f"[✓] JSON: {written['json_path']}")
        if written.get("csv_path"):
            print(f"[✓] CSV:  {written['csv_path']}")
    return {"version": VERSION, "report": report, "reference_path": str(ref_file)}
