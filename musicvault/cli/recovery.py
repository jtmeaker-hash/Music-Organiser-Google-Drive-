"""CLI handler for the exact-ID operational metadata recovery pilot (v2.2.10)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from ..config import Config
from ..core.metadata_recovery import (
    DEFAULT_SELECTION_SHA256,
    export_metadata_recovery_report,
    run_metadata_recovery,
)


def run_recover_metadata(
    config: Config,
    db: Any,
    *,
    ids_file: Optional[Path | str] = None,
    file_ids: Optional[Sequence[str]] = None,
    selection_json: Optional[Path | str] = None,
    expected_selection_sha256: str = DEFAULT_SELECTION_SHA256,
    expected_count: int = 25,
    fields: str = "bpm-key",
    provider: str = "getsongbpm",
    dry_run: bool = True,
    allow_network: bool = False,
    max_initial: int = 25,
    max_refinements: int = 25,
    output_dir: Optional[Path | str] = None,
    copy_to_dirs: Sequence[Path | str] = (),
) -> Dict[str, Any]:
    report = run_metadata_recovery(
        config,
        db,
        ids_file=ids_file,
        file_ids=file_ids,
        selection_json=selection_json,
        expected_selection_sha256=expected_selection_sha256,
        expected_count=expected_count,
        fields=fields,
        provider=provider,
        dry_run=dry_run,
        allow_network=allow_network,
        max_initial=max_initial,
        max_refinements=max_refinements,
    )
    target_dir = Path(output_dir).expanduser() if output_dir else Path(config.config_dir) / "reports"
    delivery = export_metadata_recovery_report(
        report,
        config,
        target_dir,
        copy_to_dirs=list(copy_to_dirs or ()),
    )
    exit_code = int(report.get("exit_code") or 0)
    if delivery.get("copy_errors") or not delivery.get("readback_ok"):
        exit_code = 2
    metrics = report.get("metrics") or {}
    provider_info = report.get("provider") or {}
    print("\n=== OPERATIONAL METADATA RECOVERY (BPM/KEY, EXACT IDs) ===")
    print(f"  Status:                     {report.get('status')} (exit {exit_code})")
    print(f"  Mode:                       {'LIVE' if report.get('live_mode') else 'DRY-RUN (zero network)'}")
    print(f"  Exact selected IDs:         {len(report.get('selection', {}).get('ids') or [])}")
    print(
        f"  Requested fields:           {metrics.get('requested_fields_total', 0)} "
        f"(BPM {metrics.get('requested_bpm', 0)} + key {metrics.get('requested_key', 0)})"
    )
    print(
        f"  Attempted/success/abstain:  {metrics.get('attempted_fields', 0)}/"
        f"{metrics.get('success_fields', 0)}/{metrics.get('abstained_fields', 0)}"
    )
    print(
        f"  Newly usable MEDIUM/HIGH:   {metrics.get('newly_usable_medium', 0)}/"
        f"{metrics.get('newly_usable_high', 0)}"
    )
    print(
        f"  Corroborative / conflicts / terms holds: "
        f"{metrics.get('corroborative_fields', 0)}/{metrics.get('conflict_holds', 0)}/"
        f"{metrics.get('terms_holds', 0)}"
    )
    print(f"  Durable in snapshot:        {metrics.get('durable_in_snapshot', 0)}")
    print(
        f"  Sheet-ready baseline/post:  {metrics.get('sheet_ready_baseline_fields', 0)}/"
        f"{metrics.get('sheet_ready_post_fields', 0)} "
        f"(new {metrics.get('newly_sheet_ready_fields', 0)})"
    )
    print(
        f"  Parent-ready baseline/post: {metrics.get('parent_ready_tracks_baseline', 0)}/"
        f"{metrics.get('parent_ready_tracks_post', 0)}"
    )
    print(
        f"  GetSongBPM requests:        initial {provider_info.get('initial_requests', 0)}/"
        f"{provider_info.get('initial_request_cap', 0)}, refinement "
        f"{provider_info.get('refinement_requests', 0)}/"
        f"{provider_info.get('refinement_request_cap', 0)}"
    )
    print(
        f"  Serper calls / credits:     {(report.get('serper') or {}).get('calls', 0)} / "
        f"{(report.get('serper') or {}).get('credits_spent', 0)}"
    )
    print(
        f"  Terms / credential:         {provider_info.get('terms_cleared')} / "
        f"{provider_info.get('credential_configured')} (secret never printed)"
    )
    if report.get("stop_detail"):
        print(f"  Stop:                       {report.get('stop_reason')}: {report.get('stop_detail')}")
    print(f"  Report JSON:                {delivery.get('report_json')}")
    print(f"  Fields CSV:                 {delivery.get('fields_csv')}")
    print(f"  Manual review CSV:          {delivery.get('manual_review_csv')}")
    print(f"  Summary:                    {delivery.get('summary_md')}")
    print(f"  Manifest:                   {delivery.get('manifest_json')}")
    print(f"  Manifest SHA256:            {delivery.get('manifest_sha256')}")
    for copy in delivery.get("copies") or []:
        print(f"  Copied:                     {copy.get('target_path')} (readback={copy.get('readback_ok')})")
    for copy in delivery.get("manifest_copies") or []:
        print(f"  Copied manifest:            {copy.get('target_path')} (readback={copy.get('readback_ok')})")
    for err in delivery.get("copy_errors") or []:
        print(f"  Copy error:                 {err}")
    print("  Attribution:                BPM/key data from GetSongBPM (CC BY 4.0) — https://getsongbpm.com")
    print("  Production/Sheet/Drive writes: 0. Production remains HOLD.")
    return {
        "exit_code": exit_code,
        "report": report,
        "delivery": delivery,
    }
