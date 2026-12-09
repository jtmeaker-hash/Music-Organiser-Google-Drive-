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

VERSION = "2.2.6.3"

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


def _parent_verify(
    service: Any, limit: int, *, source_id: str = "", vault_id: str = ""
) -> Optional[Any]:
    """A bounded, read-only verification callback for eligible candidates.

    The callback proves the immediate parent, then walks the live parent chain to a configured root.
    A parent ID alone does not prove root membership, so the walk result is returned as ``origin``
    evidence. An exhausted budget is reported as unverified, never as success.
    """
    if service is None or int(limit or 0) <= 0:
        return None
    from ..core.parent_route_batch import _ancestry

    state = {"used": 0, "ancestry_reads": 0}
    cache: Dict[str, List[str]] = {}

    def verify(file_id: str) -> Dict[str, Any]:
        if state["used"] >= int(limit):
            return {
                "verified": False,
                "detail": "the verification budget is exhausted",
                "budget_exhausted": True,
            }
        state["used"] += 1
        info = service.inspect_file(file_id) or {}
        parents = [str(p) for p in (info.get("parents") or []) if str(p)]
        result: Dict[str, Any] = {
            "verified": len(parents) == 1 and not info.get("trashed"),
            "current_folder_id": parents[0] if len(parents) == 1 else "",
            "current_folder_path": "",
            "trashed": bool(info.get("trashed")),
            "missing": False,
        }
        if source_id and vault_id and len(parents) == 1 and not info.get("trashed"):
            before = len(cache)
            lineage = _ancestry(
                service,
                parents,
                source_folder_id=source_id,
                vault_folder_id=vault_id,
                cache=cache,
            )
            state["ancestry_reads"] += max(0, len(cache) - before)
            result["origin"] = str(lineage.get("origin") or "")
            result["origin_reason"] = str(lineage.get("reason") or "")
            result["ancestry_chain"] = list(lineage.get("chain") or [])
        return result

    verify.counter = state  # type: ignore[attr-defined]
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
    file_ids: Optional[Sequence[str]] = None,
    sheets: Optional[Any] = None,
) -> Dict[str, Any]:
    """Plan parent movements, then prove every ready item is executable (v2.2.6.2).

    The membership role is read through the canonical scope contract, so the stored Vault role
    ``destination`` is never mistaken for a source file. The destination resolves strictly inside
    the Vault root. A file is ``ready_to_move`` only when the guarded parent-route planner accepts
    the same exact ID, so this preview and the executor share one contract.
    """
    from ..core.library_authority import load_membership_evidence
    from ..core.parent_planner import apply_execution_parity, plan_parent_movements

    wanted = [str(f).strip() for f in (file_ids or []) if str(f).strip()]
    loaded = _load(config, db, scope, limit=limit)
    scope_ids = {str(record.get("file_id")) for record in loaded["tracks"]}
    records = [
        record
        for record in loaded["tracks"]
        if not wanted or str(record.get("file_id")) in set(wanted)
    ]
    ids = [str(record.get("file_id")) for record in records]
    membership = load_membership_evidence(db, ids)
    roots = {
        "source": config.source_folder_id,
        "vault": config.vault_folder_id,
    }
    inventory, service = _folder_inventory(config, live=live_folders, cache=drive)
    tracks = []
    for record in records:
        fid = str(record.get("file_id"))
        fields = record.get("fields") or {}
        genre = fields.get("genre") or {}
        evidence = membership.get(fid) or {}
        role = str(evidence.get("role") or "unknown")
        current_id = str(evidence.get("vault_parent_id") or evidence.get("source_parent_id") or "")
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
                "source_root": role if role in ("source", "vault") else "unknown",
                "membership_role": role,
                "membership_detail": str(evidence.get("detail") or ""),
                "destination_root": "vault",
            }
        )
    verify = _parent_verify(
        service,
        verify_limit,
        source_id=roots["source"],
        vault_id=roots["vault"],
    )
    plan = plan_parent_movements(
        tracks,
        inventory=inventory,
        roots=roots,
        destination_root_id=roots["vault"],
        destination_root_path="",
        verify=verify,
        destination_root_only=True,
    )

    # ---- Execution parity: ready_to_move must pass the real guarded preflight ------------------
    ready_ids = [
        str(item.get("file_id"))
        for item in plan["proposals"]
        if item.get("outcome") == "ready_to_move"
    ]
    executable_plan: Optional[Dict[str, Any]] = None
    parity_reasons: Dict[str, str] = {}
    gate_detail = ""
    if ready_ids:
        gate_sheets = sheets
        if service is None:
            gate_detail = "no live Drive read: the executable preflight did not run"
            parity_reasons = {fid: "no live Drive read" for fid in ready_ids}
        else:
            if gate_sheets is None:
                try:
                    from .commands import _resolve_sheets_service

                    gate_sheets = _resolve_sheets_service(config)
                except Exception:  # noqa: BLE001 - reported as a hold, never assumed
                    gate_sheets = None
            if gate_sheets is None:
                gate_detail = "the Tracks sheet was not read: manual authority is never assumed"
                parity_reasons = {fid: "manual_sheet_unavailable" for fid in ready_ids}
            else:
                from ..core.manual_state import build_manual_snapshot
                from ..core.parent_route_batch import (
                    BATCH_HARD_CAP_ITEMS,
                    build_parent_route_batch_plan,
                )

                snapshot = build_manual_snapshot(
                    db,
                    sheets=gate_sheets,
                    spreadsheet_id=config.sheet_id,
                    file_ids=ready_ids,
                )
                executable_plan = build_parent_route_batch_plan(
                    config,
                    db,
                    service,
                    file_ids=ready_ids,
                    max_items=min(len(ready_ids), BATCH_HARD_CAP_ITEMS),
                    manual_snapshot=snapshot,
                )
                accepted = {str(item.get("file_id")) for item in executable_plan["items"]}
                reasons: Dict[str, str] = {}
                for hold in executable_plan.get("holds") or []:
                    reasons[str(hold.get("file_id"))] = (
                        f"{hold.get('reason')}: {hold.get('detail')}".strip(": ")
                    )
                for item in executable_plan.get("already_correct") or []:
                    reasons[str(item.get("file_id"))] = "already correctly placed"
                for proposal in executable_plan.get("folder_proposals") or []:
                    reasons[str(proposal.get("file_id"))] = (
                        "destination_folder_missing_requires_approved_creation"
                    )
                parity_reasons = {
                    fid: reasons.get(fid, "the execution preflight held this file")
                    for fid in ready_ids
                    if fid not in accepted
                }
                if not accepted:
                    gate_detail = "the guarded executor accepted none of the ready IDs"
    plan = apply_execution_parity(
        plan,
        executable_ids=[
            str(item.get("file_id")) for item in ((executable_plan or {}).get("items") or [])
        ],
        reasons=parity_reasons,
        checked=executable_plan is not None,
        detail=gate_detail,
    )

    # ---- Observed telemetry from this single run (no second, modelled benchmark) ---------------
    counter = getattr(verify, "counter", {}) if verify is not None else {}
    inv = plan.get("folder_inventory") or {}
    observed_calls = int(counter.get("used", 0)) + int(inv.get("requests", 0) or 0)
    telemetry = {
        "version": VERSION,
        "modelled_before_calls": plan["tracks"],
        "modelled_before_note": "one live inspection per track under the v2.2.4 order; a model",
        "observed_verification_calls": int(counter.get("used", 0)),
        "observed_ancestry_reads": int(counter.get("ancestry_reads", 0)),
        "observed_folder_reads": int(inv.get("requests", 0) or 0),
        "observed_folder_cache_hits": int(inv.get("cache_hits", 0) or 0),
        "observed_executor_preflight": bool(executable_plan is not None),
        "observed_after_calls": observed_calls,
        "measured": service is not None,
        "evidence": "modelled_before_vs_observed_after" if service is not None else "no_live_read",
        "note": (
            "The before figure is a model of the old order. The after figure counts the requests "
            "this single run made. No second benchmark was run."
        ),
    }

    counts = plan["counts"]
    recon = plan.get("reconciliation") or {}
    print("\n=== PARENT MOVEMENT PLAN (REAL ROOTS, VAULT-ONLY DESTINATION) ===")
    print(f"  Scope:                      {loaded['scope']}")
    print(f"  Tracks evaluated:           {plan['tracks']}")
    if wanted:
        absent = [fid for fid in wanted if fid not in scope_ids]
        print(f"  Exact pilot IDs:            {len(wanted) - len(absent)} in scope, {len(absent)} not in scope")
        for fid in absent:
            print(f"    [!] not in scope:         {fid}")
    print(f"  Vault root:                 {roots['vault'] or '(not configured)'}")
    print(f"  Destination policy:         {plan.get('destination_policy')}")
    print(f"  Folder reads:               {inv.get('requests', 0)} (cache hits {inv.get('cache_hits', 0)})")
    print(f"  Metadata eligible:          {counts['metadata_eligible']}")
    print(f"  Ready to move:              {counts['ready_to_move']} (executable preflight passed)")
    print(f"  Held, not executable:       {counts.get('held_not_executable', 0)}")
    print(f"  Already correctly placed:   {counts['already_correctly_placed']}")
    print(f"  Missing destination folder: {counts['missing_destination_folder']} (verified missing only)")
    print(f"  Destination folder unknown: {counts['destination_folder_unknown']}")
    print(f"  Destination ambiguous:      {counts['destination_folder_ambiguous']}")
    print(f"  Requires live verification: {counts['requires_live_verification']}")
    print(f"  Held for conflict:          {counts['held_for_genuine_conflict']}")
    print(f"  Held for manual authority:  {counts['held_for_manual_authority']}")
    print(f"  Held for metadata:          {counts['held_for_metadata']}")
    print(f"  Held for authority conflict:{counts['held_for_authority_conflict']:>5}")
    print(f"  Held for membership:        {counts.get('held_for_membership', 0)}")
    print(f"  Rejected (missing/trashed): {counts['rejected']}")
    print(f"  Outcomes reconcile:         {recon.get('balanced')} ({recon.get('accounted')}/{recon.get('candidates')})")
    split = recon.get("by_source") or {}
    print(f"  Membership split:           source={split.get('source', 0)} vault={split.get('vault', 0)} unknown={split.get('unknown', 0)}")
    parity = plan.get("parity") or {}
    print(f"  Execution parity:           checked={parity.get('checked')} executable={parity.get('executable', 0)}")
    if parity.get("detail"):
        print(f"    [!] {parity['detail']}")
    for item in plan["proposals"]:
        if item.get("outcome") == "held_not_executable":
            print(f"    [hold] {item['file_id']} {item.get('name', '')}: {item.get('execution_hold', '')}")
    print(
        f"  Calls (observed, this run): verify={telemetry['observed_verification_calls']} "
        f"ancestry={telemetry['observed_ancestry_reads']} "
        f"folders={telemetry['observed_folder_reads']} "
        f"cache_hits={telemetry['observed_folder_cache_hits']}"
    )
    print(f"  Calls (modelled, old order): {telemetry['modelled_before_calls']} (not a measurement)")
    if verify is None:
        print("  No per-file verification ran, so no track is reported ready to move.")
    if executable_plan is not None:
        print(f"  Executable plan digest:     {executable_plan.get('plan_sha256')}")
        print(f"  Executable items:           {len(executable_plan.get('items') or [])}")
        for item in executable_plan.get("items") or []:
            print(
                f"    {item['file_id']} -> Vault/{item.get('destination_parent_path') or item.get('parent_genre', '')} "
                f"({item.get('route_kind')})"
            )

    payload: Dict[str, Any] = {"version": VERSION, "plan": plan, "telemetry": telemetry}
    if executable_plan is not None:
        payload["executable_plan"] = executable_plan
    if export:
        written = _export("master_parent_plan", payload, rows=plan["proposals"], config=config)
        print(f"[✓] JSON: {written['json_path']}")
        if written["csv_path"]:
            print(f"[✓] CSV:  {written['csv_path']}")
        if executable_plan is not None:
            target = _write_json_file(config, "parent_executable_plan", executable_plan)
            payload["executable_plan_path"] = str(target)
            print(f"[✓] Executable plan: {target}")
            print(f"    Approve with digest {executable_plan.get('plan_sha256')}")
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


def _sheet_attempt_report(
    config: Config,
    *,
    action: str,
    status: str,
    queue: Optional[Mapping[str, Any]] = None,
    batch: Optional[Mapping[str, Any]] = None,
    approval: Optional[Mapping[str, Any]] = None,
    executor_called: bool = False,
    transport_attempted: bool = False,
    read_back: Optional[Mapping[str, Any]] = None,
    next_action: str = "",
    error: str = "",
    extra: Optional[Mapping[str, Any]] = None,
) -> str:
    """Write one standalone attempt report, including a pre-write refusal (v2.2.6.3).

    Every attempt leaves evidence in the export directory, so a refusal is never silent and an
    uncertain transport outcome is never confused with a refusal. Token values never enter the
    report. A failed export is printed and returned as ``""``; it never hides the attempt.
    """
    from datetime import datetime, timezone

    report = {
        "version": VERSION,
        "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "action": str(action or ""),
        "status": str(status or ""),
        "scope": {
            "spreadsheet_id": str((queue or {}).get("spreadsheet_id") or ""),
            "tab": str((queue or {}).get("tab") or "Tracks"),
            "queue_sha256": str((queue or {}).get("queue_sha256") or ""),
            "queue_label": str((queue or {}).get("label") or ""),
            "batch_id": str((batch or {}).get("batch_id") or ""),
            "batch_digest": str((batch or {}).get("digest") or ""),
            "row_count": int((batch or {}).get("row_count") or 0),
            "cell_count": int((batch or {}).get("cell_count") or 0),
            "file_ids": list((batch or {}).get("file_ids") or []),
        },
        "approval": {
            "approval_id": str((approval or {}).get("approval_id") or ""),
            "approval_sha256": str((approval or {}).get("approval_sha256") or ""),
            "queue_sha256": str((approval or {}).get("queue_sha256") or ""),
            "batch_ids": [str(item.get("batch_id")) for item in (approval or {}).get("batches") or []],
        },
        "executor_called": bool(executor_called),
        "transport_attempted": bool(transport_attempted),
        "read_back": dict(read_back or {}),
        "next_action": str(next_action or ""),
        "error": str(error or ""),
        "wrote_sheet": bool(read_back) and str((read_back or {}).get("status") or "") in (
            "verified",
            "applied_verified",
        ),
        "detail": dict(extra or {}),
    }
    try:
        target = _write_json_file(
            config,
            "sheet_attempt_report",
            {"version": VERSION, "report": report},
        )
    except Exception as exc:  # noqa: BLE001 - an export failure must be visible, never fatal
        print(f"  [!] The attempt report could not be exported: {type(exc).__name__}: {exc}")
        return ""
    print(f"  Attempt report: {target}")
    return str(target)


def run_sheet_batches(
    config: Config,
    db: Database,
    *,
    action: str = "prepare",
    scope: str = "all",
    max_rows: int = SHEET_BATCH_MAX_ROWS,
    selected_file_ids: Optional[Sequence[str]] = None,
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
    from ..core.sheet_batch_linkage import evaluate_link, link_record
    from ..core.sheet_batch_queue import (
        CLASS_BEFORE,
        JOURNAL_NAME,
        KIND_LINK,
        PRECONDITION_HELD_REASONS,
        PRECONDITION_READY,
        STATE_RECOVERED,
        _journal_records,
        append_journal,
        approve_queue,
        batch_payload,
        batch_precondition,
        build_batch_queue,
        classify_batches,
        next_runnable_batch,
        observations_from_snapshot,
        plan_resume,
        reconcile_queue,
        record_in_scope,
        scoped_record,
        split_journal,
        verify_approval,
    )
    # v2.2.6.1 P0: the genuine production executor must be bound in this workflow. The v2.2.6
    # entry point called ``execute_live_field_plan`` without importing it, so every pilot batch
    # raised NameError after the operator had approved it.
    from ..core.sheet_live import (
        build_live_field_plan,
        execute_live_field_plan,
        read_sheet_snapshot,
        snapshot_fingerprint,
    )

    action = str(action or "prepare").strip().lower()
    journal = Path(str(journal_path)) if journal_path else _export_root(config) / JOURNAL_NAME
    tab = str(tab or "Tracks")

    if action == "prepare":
        if not live:
            raise RuntimeError("Preparing Sheet batches needs a live Tracks read.")
        sheets = _resolve_sheets(config, sheets_override)
        if sheets is None:
            raise RuntimeError("Google authentication is required for a live Sheet read.")
        snapshot = read_sheet_snapshot(sheets, config.sheet_id)
        loaded = _load(config, db, scope)
        plan = build_live_field_plan(
            snapshot,
            loaded["tracks"],
            approval_id=f"v226-{snapshot.spreadsheet_id[:8]}",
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
        print(f"  Spreadsheet:                {snapshot.spreadsheet_id}")
        print(f"  Read status:                {snapshot.status}")
        print(f"  Write rows in ledger:       {plan.get('counts', {}).get('write', 0)}")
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
                    flag = " [!] no provenance" if change.get("missing_provenance") else ""
                    print(
                        f"      {change['field']:<9} {change['range']:<12} "
                        f"'{change['before']}' -> '{change['after']}'  "
                        f"category={change.get('category')} confidence={change.get('confidence') or '-'} "
                        f"evidence={source}{flag}"
                    )
        return {"version": VERSION, "action": action, "queue": queue, "batches": chosen}

    if action == "reconcile":
        sheets = _resolve_sheets(config, sheets_override)
        if sheets is None:
            raise RuntimeError("Google authentication is required for a live Sheet read.")
        snapshot = read_sheet_snapshot(sheets, config.sheet_id, tab=tab)
        observations = observations_from_snapshot(snapshot) if snapshot.status == "ok" else {}
        preconditions = {
            str(batch.get("batch_id")): batch_precondition(batch, observations=observations, tab=tab)
            for batch in queue.get("batches") or []
        }
        resume = plan_resume(queue, journal, batch_preconditions=preconditions)
        reconciled = reconcile_queue(queue, journal, batch_preconditions=preconditions)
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
        import json as _json

        from ..core.sheets_sync import rollback_sheets_manifest

        records = []
        if journal.exists():
            for line in journal.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        records.append(_json.loads(line))
                    except _json.JSONDecodeError:
                        continue
        # v2.2.6.1: a shared journal is scoped to this exact queue. A verified record from another
        # queue can never be selected by state or manifest for this rollback.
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
                f"  [i] {len(scope['held_records'])} journal record(s) do not provably belong to this "
                "queue; they are left untouched."
            )
        if not verified:
            print("  No verified batch with a rollback manifest was found in this queue's journal scope.")
            return {
                "version": VERSION,
                "action": action,
                "status": "nothing_to_rollback",
                "held_legacy_records": len(scope["held_records"]),
            }
        controlled = _resolve_controlled_sheets(config)
        results = []
        for record in reversed(verified):
            try:
                outcome = rollback_sheets_manifest(
                    config, db, controlled, str(record["manifest_id"])
                )
                results.append({"batch_id": record["batch_id"], **outcome})
                append_journal(
                    journal,
                    {
                        **scoped_record(
                            queue,
                            {
                                "batch_id": record["batch_id"],
                                "digest": record.get("digest"),
                                "state": "rolled_back",
                                "file_ids": list(record.get("file_ids") or []),
                                "manifest_id": record["manifest_id"],
                                "detail": str(outcome.get("status") or ""),
                            },
                        ),
                    },
                )
                print(
                    f"  {record['batch_id']}: {outcome.get('status')} "
                    f"rows_restored={outcome.get('rows_restored')}"
                )
            except Exception as exc:  # noqa: BLE001 - reported, never forced
                results.append(
                    {"batch_id": record["batch_id"], "status": "failed", "error": f"{type(exc).__name__}: {exc}"}
                )
                print(f"  [!] {record['batch_id']}: rollback failed: {type(exc).__name__}: {exc}")
        return {"version": VERSION, "action": action, "status": "rolled_back", "results": results}

    if action == "recover":
        from ..core.sheet_batch_recovery import reconcile_batch_recovery

        target_id = str(batch_id or "").strip()
        scope = split_journal(journal, queue)
        if not target_id:
            for record in reversed(scope["records"]):
                if str(record.get("state")) in ("started", "uncertain"):
                    target_id = str(record.get("batch_id") or "")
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
        # Read-only: one bounded read of the exact tab. A failed read is a result, never a retry.
        snapshot = read_sheet_snapshot(sheets, config.sheet_id, tab=tab)
        observations = observations_from_snapshot(snapshot) if snapshot.status == "ok" else {}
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
        evidence_manifest = {
            **manifest,
            "state": marker.get("state") or manifest.get("state") or "",
            "verification": manifest.get("verification") or marker.get("verification") or {},
        }
        recovery = reconcile_batch_recovery(
            queue=queue,
            batch=batch,
            journal_records=scope["records"],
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
        append_journal(
            journal,
            scoped_record(
                queue,
                {
                    "kind": "recovery_decision",
                    "batch_id": target_id,
                    "digest": batch["digest"],
                    "state": recovery["decision"],
                    "retry_allowed": bool(recovery["retry_allowed"]),
                    "decision_sha256": recovery["decision_sha256"],
                    "detail": recovery["detail"][:300],
                },
                batch=batch,
            ),
        )
        print(f"[✓] Recovery evidence: {target}")
        print(f"  Journal:                    {journal} (original lines preserved)")
        if recovery["retry_allowed"]:
            print("  No write was observed. A retry needs a fresh prepare, a fresh review and a new approval.")
        else:
            print("  No replay is allowed. This batch is held for investigation.")
        return {
            "version": VERSION,
            "action": action,
            "status": recovery["decision"],
            "recovery": recovery,
            "recovery_path": str(target),
        }

    if action == "authorize":
        # Read-only: may this uncertain batch be retried once through a fresh approval?
        from ..core.sheet_batch_linkage import evaluate_link

        target_id = str(batch_id or "").strip()
        sheets = _resolve_sheets(config, sheets_override)
        if sheets is None:
            raise RuntimeError("Google authentication is required for a live Sheet read.")
        snapshot = read_sheet_snapshot(sheets, config.sheet_id, tab=tab)
        observations = observations_from_snapshot(snapshot) if snapshot.status == "ok" else {}
        records = _journal_records(journal)
        batches = [
            batch
            for batch in queue.get("batches") or []
            if not target_id or str(batch.get("batch_id")) == target_id
        ]
        if not batches:
            raise RuntimeError(f"batch {target_id!r} is not in this queue")
        print("\n=== RETRY AUTHORIZATION (READ-ONLY) ===")
        print(f"  Queue digest:               {queue['queue_sha256']}")
        print(f"  Live read status:           {snapshot.status}")
        results: List[Dict[str, Any]] = []
        for batch in batches:
            precondition = batch_precondition(batch, observations=observations, tab=tab)
            evaluation = evaluate_link(
                queue=queue,
                batch=batch,
                records=records,
                cell_statuses=[
                    str(cell.get("status") or "") for cell in precondition.get("cells") or []
                ],
                tab=tab,
            )
            results.append(
                {"batch_id": str(batch.get("batch_id")), "evaluation": evaluation, "precondition": precondition}
            )
            print(f"  Batch:                      {batch.get('batch_id')}")
            print(f"  Retry authorized:           {evaluation['available']}")
            for name, outcome in (evaluation.get("checks") or {}).items():
                mark = "ok  " if outcome["ok"] else "HOLD"
                print(f"    [{mark}] {name:<28} {outcome['detail']}")
            print(f"  Detail:                     {evaluation['reason']}")
            if evaluation.get("link_id"):
                print(f"  Link:                       {evaluation['link_id']}")
        report_path = _sheet_attempt_report(
            config,
            action=action,
            status="authorization_read_only",
            queue=queue,
            batch=batches[0] if len(batches) == 1 else None,
            next_action=(
                "Prepare a fresh queue and approve exactly one batch, then run it once."
                if any(item["evaluation"]["available"] for item in results)
                else "Resolve the failing checks above; nothing may be retried."
            ),
            extra={"evaluations": results},
        )
        print("  This check wrote nothing to the Sheet or the journal.")
        return {
            "version": VERSION,
            "action": action,
            "status": "authorization_read_only",
            "evaluations": results,
            "snapshot_status": snapshot.status,
            "report_path": report_path,
        }

    if action not in ("run", "resume"):
        raise RuntimeError(f"unknown batch action {action!r}")

    def _refuse_pre_write(reason: str, *, approval_file: Optional[Mapping[str, Any]] = None) -> None:
        """Record a refusal that is provably before any transport call, then stop."""
        _sheet_attempt_report(
            config,
            action=action,
            status="pre_write_refused",
            queue=queue,
            batch=next(
                (
                    item
                    for item in queue.get("batches") or []
                    if str(item.get("batch_id")) == str(batch_id)
                ),
                None,
            )
            if batch_id
            else None,
            approval=approval_file,
            next_action="Read the reason, fix it, then approve the exact batch again if correct.",
            error=reason,
        )
        raise RuntimeError(reason)

    approval_path = Path(str(queue_path)).with_name(Path(str(queue_path)).stem + ".approval.json")
    if not approval_path.exists():
        _refuse_pre_write("approve the queue digest first; no approval file was found")
    approval = _read_json_file(approval_path)
    if str(approval.get("queue_sha256")) != str(queue.get("queue_sha256")):
        _refuse_pre_write(
            "the approval belongs to a different queue digest", approval_file=approval
        )
    integrity = verify_approval(approval)
    if not integrity["valid"]:
        _refuse_pre_write(
            "the approval file failed its own SHA-256 verification; approve the queue again",
            approval_file=approval,
        )

    approved_batches = {
        str(item.get("batch_id")): str(item.get("digest"))
        for item in approval.get("batches") or []
    }
    if not approved_batches:
        _refuse_pre_write(
            "the approval names no batch; approve one exact batch first", approval_file=approval
        )

    # Preflight, before any journal line: the production executor must be importable, the write
    # transport must resolve and the exact payload must still build. A failure here is provably
    # pre-write, so nothing is journaled as started and nothing is marked uncertain.
    if not callable(execute_live_field_plan):
        _refuse_pre_write(
            "the production executor is unavailable; nothing was journaled and nothing was written",
            approval_file=approval,
        )
    sheets = _resolve_sheets(config, sheets_override)
    if sheets is None:
        _refuse_pre_write(
            "Google authentication is required for a live Sheet read.", approval_file=approval
        )
    controlled = _resolve_controlled_sheets(config, executor_override)
    if controlled is None:
        _refuse_pre_write(
            "a controlled Sheets transport is required; nothing was written", approval_file=approval
        )

    executions: List[Dict[str, Any]] = []
    held: List[Dict[str, Any]] = []
    rounds = 1 if action == "run" else max(1, int(max_batches or 1))
    for _ in range(rounds):
        # v2.2.6.1: re-read the exact tab before every batch and judge only this batch's own cells.
        # The queue's own earlier writes change other cells; that never makes a later batch stale.
        snapshot = read_sheet_snapshot(sheets, config.sheet_id, tab=tab)
        if snapshot.status != "ok":
            print(f"  [!] The live Tracks read failed ({snapshot.status}). No batch was attempted.")
            held.append({"status": "read_failed", "detail": "; ".join(snapshot.errors)[:300]})
            break
        observations = observations_from_snapshot(snapshot)
        preconditions = {
            str(batch.get("batch_id")): batch_precondition(batch, observations=observations, tab=tab)
            for batch in queue.get("batches") or []
        }
        current_fingerprint = snapshot_fingerprint(snapshot)
        # v2.2.6.3: every batch with an unresolved attempt gets a read-only link evaluation. A
        # validated not_written decision releases the batch for one fresh approval; anything else
        # keeps it held with the failing checks named.
        all_records = _journal_records(journal)
        attempted_batches = {
            str(record.get("batch_id"))
            for record in all_records
            if str(record.get("state")) in ("started", "uncertain")
        }
        recovery_links = {
            str(item.get("batch_id")): evaluate_link(
                queue=queue,
                batch=item,
                records=all_records,
                cell_statuses=[
                    str(cell.get("status") or "")
                    for cell in (preconditions.get(str(item.get("batch_id"))) or {}).get("cells")
                    or []
                ],
                tab=tab,
            )
            for item in queue.get("batches") or []
            if str(item.get("batch_id")) in attempted_batches
        }
        target_batch = None
        if batch_id and not executions:
            target_batch = next(
                (b for b in queue["batches"] if str(b["batch_id"]) == str(batch_id)), None
            )
            if target_batch is None:
                _refuse_pre_write(
                    f"batch {batch_id!r} is not in this queue", approval_file=approval
                )
            if approved_batches.get(str(batch_id)) != str(target_batch.get("digest")):
                _refuse_pre_write(
                    f"batch {batch_id!r} is not approved with its exact digest; approve it first",
                    approval_file=approval,
                )
        if target_batch is None:
            target_batch = next_runnable_batch(
                queue,
                journal=journal,
                approval=approval,
                current_snapshot_fingerprint=current_fingerprint,
                batch_preconditions=preconditions,
                recovery_links=recovery_links,
            )
        if not target_batch:
            print("  No runnable batch remains for this approval.")
            break
        if target_batch.get("blocked_by"):
            print(
                f"  [!] Batch {target_batch['blocked_by']} needs reconciliation: "
                f"{target_batch.get('reason') or 'its outcome is not proven'}"
            )
            print("      Run the reconcile and recover actions first. Nothing is replayed automatically.")
            held.append(
                {
                    "batch_id": target_batch["blocked_by"],
                    "status": "needs_reconcile",
                    "reason": str(target_batch.get("reason") or ""),
                }
            )
            break
        batch_state = next(
            (
                item
                for item in classify_batches(
                    queue,
                    journal,
                    approval=approval,
                    batch_preconditions=preconditions,
                    recovery_links=recovery_links,
                )
                if str(item.get("batch_id")) == str(target_batch["batch_id"])
            ),
            {},
        )
        if str(batch_state.get("state")) in ("skipped_already_verified", "verified"):
            print(f"  {target_batch['batch_id']} is already verified; it is never replayed.")
            executions.append({"batch_id": target_batch["batch_id"], "status": "skipped_already_verified"})
            break
        if str(batch_state.get("state")) == STATE_RECOVERED:
            evaluation = recovery_links.get(str(target_batch["batch_id"])) or {}
            append_journal(
                journal,
                scoped_record(
                    queue,
                    link_record(queue, target_batch, evaluation),
                    batch=target_batch,
                ),
            )
            old_attempt = evaluation.get("old_attempt") or {}
            decision = evaluation.get("decision") or {}
            print(
                f"  {target_batch['batch_id']}: one retry is authorised by a validated not_written "
                f"recovery decision (old attempt {old_attempt.get('started_utc') or 'unknown'}, "
                f"decision {str(decision.get('decision_sha256'))[:16]}…)."
            )
            print("  The link is consumed by this attempt and can never authorise a second one.")
        if str(batch_state.get("state")) == "uncertain":
            print(
                f"  [!] Batch {target_batch['batch_id']} needs reconciliation: "
                f"{batch_state.get('reason') or 'its outcome is not proven'}"
            )
            print("      Use the recover action first. Nothing is replayed automatically.")
            held.append(
                {
                    "batch_id": target_batch["batch_id"],
                    "status": "needs_reconcile",
                    "reason": str(batch_state.get("reason") or ""),
                }
            )
            break
        precondition = preconditions.get(str(target_batch["batch_id"])) or {}
        if str(precondition.get("status")) != PRECONDITION_READY:
            print(
                f"  [!] Batch {target_batch['batch_id']} is held: "
                f"{PRECONDITION_HELD_REASONS.get(str(precondition.get('status')), 'preconditions do not hold')}"
            )
            for cell in precondition.get("cells") or []:
                if str(cell.get("status")) != CLASS_BEFORE:
                    print(
                        f"      {cell['range']} expected '{cell['expected_before']}' "
                        f"found '{cell['actual']}' [{cell['status']}]"
                    )
            held.append(
                {
                    "batch_id": target_batch["batch_id"],
                    "status": str(precondition.get("status")),
                    "reason": PRECONDITION_HELD_REASONS.get(str(precondition.get("status")), ""),
                }
            )
            break
        try:
            write_payload = batch_payload(queue, target_batch)
        except RuntimeError as exc:
            print(f"  [!] {exc}. Nothing was journaled and nothing was written.")
            held.append(
                {"batch_id": target_batch["batch_id"], "status": "payload_changed", "detail": str(exc)}
            )
            break
        append_journal(
            journal,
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
        )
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
        except Exception as exc:  # noqa: BLE001 - recorded as uncertain, never retried blindly
            # The remote write may or may not have happened: never downgrade it to a plain failure.
            append_journal(
                journal,
                scoped_record(
                    queue,
                    {
                        "state": "uncertain",
                        "approval_id": approval.get("approval_id"),
                        "detail": f"{type(exc).__name__}: {exc}"[:300],
                    },
                    batch=target_batch,
                ),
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
        append_journal(
            journal,
            scoped_record(
                queue,
                {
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
        )
        print(f"  Status: {execution.get('status')}  rows={execution.get('rows_updated')} cells={execution.get('cells_updated')}")
        print(f"  Read-back: {verification.get('status')} verified={verification.get('verified_cells')} mismatched={verification.get('mismatched_count')}")
        executions.append({"batch_id": target_batch["batch_id"], "status": execution.get("status"), "execution": execution})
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

    final_snapshot = read_sheet_snapshot(sheets, config.sheet_id, tab=tab)
    final_preconditions = (
        {
            str(batch.get("batch_id")): batch_precondition(
                batch, observations=observations_from_snapshot(final_snapshot), tab=tab
            )
            for batch in queue.get("batches") or []
        }
        if final_snapshot.status == "ok"
        else {}
    )
    resume = plan_resume(
        queue,
        journal,
        approval=approval,
        batch_preconditions=final_preconditions,
    )
    reconciled = reconcile_queue(
        queue,
        journal,
        approval=approval,
        batch_preconditions=final_preconditions,
    )
    print(f"\n  Queue totals: {resume['totals']}")
    print(f"  Queued rows: {reconciled['counts']['queued_rows']} (verified {reconciled['counts']['verified_rows']}, uncertain {reconciled['counts']['uncertain_rows']}, not attempted {reconciled['counts']['not_attempted_rows']})")
    print(f"  Totals reconcile: {reconciled['reconciled']}")
    if reconciled.get("held_legacy_records"):
        print(f"  [i] {reconciled['held_legacy_records']} journal record(s) are held (no provable queue ownership).")
    print(f"  Journal: {journal}")
    verified_count = sum(
        1 for item in executions if item.get("status") in ("applied_verified", "applied_verified_recovered", "already_applied_verified")
    )
    status = "executed" if verified_count else "held" if held else "nothing_to_do"
    last_batch = next(
        (
            item
            for item in queue.get("batches") or []
            if str(item.get("batch_id")) == str((executions or [{}])[-1].get("batch_id") or "")
        ),
        None,
    )
    _sheet_attempt_report(
        config,
        action=action,
        status=status,
        queue=queue,
        batch=last_batch,
        approval=approval,
        executor_called=bool(executions),
        transport_attempted=bool(executions),
        read_back={
            "status": str((executions or [{}])[-1].get("status") or ""),
            "batch_id": str((executions or [{}])[-1].get("batch_id") or ""),
        },
        next_action=(
            str(held[0].get("reason") or held[0].get("detail") or held[0].get("status") or "")
            if held
            else "Nothing else is runnable for this approval."
        ),
        error=str((held or [{}])[0].get("detail") or "") if held else "",
        extra={
            "resume_totals": resume.get("totals") or {},
            "reconciled": reconciled.get("counts") or {},
            "held": held,
            "statuses": [str(item.get("status")) for item in executions],
        },
    )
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
