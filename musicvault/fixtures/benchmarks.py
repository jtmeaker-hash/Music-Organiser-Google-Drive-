"""
Deterministic, isolated benchmark fixtures and runner for Music Vault Manager.
- Never imports into or mutates the user's live musicvault.db!
- Preserves exact 10-track v1.3 control routing regression (8 eligible, 2 held, 0 authorized).
- Honestly reports unavailable expected sheet rows on the 50-track v0.6 checkpoint rather than
  fabricating fake row 999 records or misleading classification accuracy percentages.
"""
import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..config import Config
from ..core.artist_rules import DEFAULT_PEYGAN_RULE
from ..core.organizer import build_move_plan
from ..core.rules import build_track_proposal, field_decision, planned_row
from ..db import Database
from ..models import Candidate, Track, TrackMetadata


# Verified 10-track v1.3 control fixture (from 02_Latest_Test_Report_v1.3.txt & v07_local_checkpoint.json)
BENCHMARK_10_FIXTURE: List[Dict[str, Any]] = [
    {
        "row_num": 2,
        "file_id": "1heVoqsB5HpgGHCNAU0liJDrhrIFCWytX",
        "filename": "Believe - Jesse Bloch, Coby Watts.wav",
        "checkpoint": {
            "version": "bc546f8c2d4576fa9dd83949cbeb88f5",
            "artist": "Believe",
            "title": "Jesse Bloch, Coby Watts",
            "duration": 173.07,
            "isrc": "",
            "embedded_bpm": "",
            "embedded_key": "",
            "embedded_genre": "",
            "identity_origin": "filename fallback",
        },
        "sheet_row": ["", "", "", "", "147.0", "", "", "", "", "", "", "", "", "", "1heVoqsB5HpgGHCNAU0liJDrhrIFCWytX"],
        "expected": {
            "destination": "",
            "reason": "UNKNOWN_OR_UNSUPPORTED_GENRE",
            "routing_confidence": "HOLD",
            "eligible": False,
            "move_authorized": False,
        },
    },
    {
        "row_num": 2169,
        "file_id": "1ehnUyjzwrwjeEeUv1nLymSk5LXUUDYmW",
        "filename": "Atmozfears & David Spekter - Release (10 Year Anniversary Remix).aiff",
        "checkpoint": {
            "version": "8d69c96dd1ce04d7713744163fe0d32d",
            "artist": "Atmozfears & David Spekter",
            "title": "Release (10 Year Anniversary Remix)",
            "duration": 246.0,
            "isrc": "",
            "embedded_bpm": "",
            "embedded_key": "",
            "embedded_genre": "",
            "identity_origin": "filename fallback",
        },
        "sheet_row": ["", "", "Hardstyle", "Euphoric", "", "", "", "", "", "", "", "", "", "", "1ehnUyjzwrwjeEeUv1nLymSk5LXUUDYmW"],
        "expected": {
            "destination": "Hardstyle",
            "reason": "PROVISIONAL_EXISTING_GENRE",
            "routing_confidence": "PROVISIONAL_REVIEW",
            "eligible": True,
            "move_authorized": False,
        },
    },
    {
        "row_num": 7,
        "file_id": "1v3jdlhhx3hqfY6ivYBut3DcJxKsu6gSL",
        "filename": "Act of Rage - Living Fast.flac",
        "checkpoint": {
            "version": "ec6ec53fa1eb062fd5d840d6d7efce63",
            "artist": "Act of Rage",
            "title": "Living Fast",
            "duration": 240.0,
            "isrc": "",
            "embedded_bpm": "157.9",
            "embedded_key": "11A",
            "embedded_genre": "Dance",
            "identity_origin": "embedded",
        },
        "sheet_row": ["", "", "Hardstyle", "Rawstyle", "158.0", "11A", "", "", "", "", "", "", "", "", "1v3jdlhhx3hqfY6ivYBut3DcJxKsu6gSL"],
        "expected": {
            "destination": "Hardstyle",
            "reason": "PROVISIONAL_EXISTING_GENRE",
            "routing_confidence": "PROVISIONAL_REVIEW",
            "eligible": True,
            "move_authorized": False,
        },
    },
    {
        "row_num": 23,
        "file_id": "1NJxM8N3WyJMS7-KEhDriERqlJYwk8YLf",
        "filename": "Big City Life - Luude, Mattafix.wav",
        "checkpoint": {
            "version": "9d9c0a5a49a2d269cf3c02d700fc8131",
            "artist": "Big City Life",
            "title": "Luude, Mattafix",
            "duration": 149.58,
            "isrc": "",
            "embedded_bpm": "",
            "embedded_key": "",
            "embedded_genre": "",
            "identity_origin": "filename fallback",
        },
        "sheet_row": ["", "", "Drum & Bass", "", "174.0", "5B", "", "", "", "", "", "", "", "", "1NJxM8N3WyJMS7-KEhDriERqlJYwk8YLf"],
        "expected": {
            "destination": "Drum & Bass",
            "reason": "PROVISIONAL_EXISTING_GENRE",
            "routing_confidence": "PROVISIONAL_REVIEW",
            "eligible": True,
            "move_authorized": False,
        },
    },
    {
        "row_num": 159,
        "file_id": "1N74Lus5IHsDXslNA3iB3eC9EbuoDt-zB",
        "filename": "Amen - Dexperia.flac",
        "checkpoint": {
            "version": "8e1e6f071eb4d8c083b4dc1186714bdc",
            "artist": "Dexperia",
            "title": "Amen",
            "duration": 169.45,
            "isrc": "QT6HK2614417",
            "embedded_bpm": "60",
            "embedded_key": "7B",
            "embedded_genre": "Trance",
            "identity_origin": "embedded",
        },
        "sheet_row": ["", "", "Drum & Bass", "", "180.0", "", "", "", "", "", "", "", "", "", "1N74Lus5IHsDXslNA3iB3eC9EbuoDt-zB"],
        "expected": {
            "destination": "Drum & Bass",
            "reason": "PROVISIONAL_EXISTING_GENRE",
            "routing_confidence": "PROVISIONAL_REVIEW",
            "eligible": True,
            "move_authorized": False,
        },
    },
    {
        "row_num": 355,
        "file_id": "1E50C7UI78bE6hwRpIDOuHciWqP-fYBiK",
        "filename": "Another High - Wasted Penguinz.wav",
        "checkpoint": {
            "version": "4728e82204bbd264734337b95c98ac2c",
            "artist": "Another High",
            "title": "Wasted Penguinz",
            "duration": 232.06,
            "isrc": "",
            "embedded_bpm": "",
            "embedded_key": "",
            "embedded_genre": "",
            "identity_origin": "filename fallback",
        },
        "sheet_row": ["", "", "Hardstyle", "Euphoric", "146.0", "5B", "", "", "", "", "", "", "", "", "1E50C7UI78bE6hwRpIDOuHciWqP-fYBiK"],
        "expected": {
            "destination": "Hardstyle",
            "reason": "PROVISIONAL_EXISTING_GENRE",
            "routing_confidence": "PROVISIONAL_REVIEW",
            "eligible": True,
            "move_authorized": False,
        },
    },
    {
        "row_num": 1914,
        "file_id": "1VpA4yDXwkykR7YzN9hWFZZS-TMK3ps18",
        "filename": "The Loudest City (Decibel outdoor 2026 Anthem) - Rebellion.flac",
        "checkpoint": {
            "version": "62aba7992af548e87a5766f9a557ffa4",
            "artist": "Rebelion; Micah Martin",
            "title": "The Loudest City (Decibel outdoor 2026 Anthem)",
            "duration": 292.65,
            "isrc": "NLH2L2600182",
            "embedded_bpm": "154",
            "embedded_key": "",
            "embedded_genre": "",
            "identity_origin": "embedded",
        },
        "sheet_row": ["", "", "Hardstyle", "Rawstyle", "154.0", "2A", "", "", "", "", "", "", "", "", "1VpA4yDXwkykR7YzN9hWFZZS-TMK3ps18"],
        "expected": {
            "destination": "Hardstyle",
            "reason": "PROVISIONAL_EXISTING_GENRE",
            "routing_confidence": "PROVISIONAL_REVIEW",
            "eligible": True,
            "move_authorized": False,
        },
    },
    {
        "row_num": 1040,
        "file_id": "1IikiHEWOKy_Su_9NHSx5EKdKQyoTOrt-",
        "filename": "Young, Wild & Free (feat. Bruno Mars) - Snoop Dogg, Wiz Khalifa, Bruno Mars.wav",
        "checkpoint": {
            "version": "026c7cddb12c55852ca5c105c46cc97c",
            "artist": "Young, Wild & Free (feat. Bruno Mars)",
            "title": "Snoop Dogg, Wiz Khalifa, Bruno Mars",
            "duration": 257.49,
            "isrc": "",
            "embedded_bpm": "",
            "embedded_key": "",
            "embedded_genre": "",
            "identity_origin": "filename fallback",
        },
        "sheet_row": ["", "", "", "", "", "", "", "", "", "", "", "", "", "", "1IikiHEWOKy_Su_9NHSx5EKdKQyoTOrt-"],
        "expected": {
            "destination": "",
            "reason": "UNKNOWN_OR_UNSUPPORTED_GENRE",
            "routing_confidence": "HOLD",
            "eligible": False,
            "move_authorized": False,
        },
    },
    {
        "row_num": 2181,
        "file_id": "1QuI-Y-pNGDxob7Ez_q4mN6aNtDCPOiks",
        "filename": "Hard Driver - You're Not Alone.flac",
        "checkpoint": {
            "version": "ba2e37584ebc89cdce604f1fbc3feafe",
            "artist": "Hard Driver",
            "title": "You're Not Alone",
            "duration": 199.02,
            "isrc": "BEB682600269",
            "embedded_bpm": "",
            "embedded_key": "",
            "embedded_genre": "Dance",
            "identity_origin": "embedded",
        },
        "sheet_row": ["", "", "Hardstyle", "", "", "", "", "", "", "", "", "", "", "", "1QuI-Y-pNGDxob7Ez_q4mN6aNtDCPOiks"],
        "expected": {
            "destination": "Hardstyle",
            "reason": "PROVISIONAL_EXISTING_GENRE",
            "routing_confidence": "PROVISIONAL_REVIEW",
            "eligible": True,
            "move_authorized": False,
        },
    },
    {
        "row_num": 1204,
        "file_id": "1GSmBaNJj9SR80Kw_9XtByPKyUKUg5F1C",
        "filename": "YoU'rE nOt OriGiNaL - Adjuzt.flac",
        "checkpoint": {
            "version": "47368fe801d57107c7b69ccda89d5690",
            "artist": "Adjuzt",
            "title": "You're Not Original",
            "duration": 146.99,
            "isrc": "GBLV62409764",
            "embedded_bpm": "80",
            "embedded_key": "8A",
            "embedded_genre": "Dance",
            "identity_origin": "embedded",
        },
        "sheet_row": ["", "", "Hardstyle", "Xtra Raw", "", "", "", "", "", "", "", "", "", "", "1GSmBaNJj9SR80Kw_9XtByPKyUKUg5F1C"],
        "expected": {
            "destination": "Hardstyle",
            "reason": "PROVISIONAL_EXISTING_GENRE",
            "routing_confidence": "PROVISIONAL_REVIEW",
            "eligible": True,
            "move_authorized": False,
        },
    },
]

REFERENCE_ROWS_BY_ID: Dict[str, Tuple[int, List[str], Dict[str, Any]]] = {
    item["file_id"]: (item["row_num"], item["sheet_row"], item["expected"])
    for item in BENCHMARK_10_FIXTURE
}


@dataclass
class BenchmarkTrackOutcome:
    row_num: Optional[int]
    file_id: str
    track_name: str
    expected_available: bool
    passed: Optional[bool]
    expected_destination: str
    actual_destination: str
    expected_reason: str
    actual_reason: str
    eligible: bool
    move_authorized: bool
    failure_detail: str = ""


@dataclass
class BenchmarkSuiteResult:
    sample_size: int
    status: str  # 'PASS', 'FAIL', 'INCOMPLETE_BENCHMARK'
    loaded_tracks: int = 0
    evaluated_with_ground_truth: int = 0
    missing_expected_rows: int = 0
    passed_count: int = 0
    failed_count: int = 0
    eligible_count: int = 0
    held_count: int = 0
    authorized_count: int = 0
    outcomes: List[BenchmarkTrackOutcome] = field(default_factory=list)
    notes: str = ""


def _load_external_expected_rows(path: Optional[Path]) -> Dict[str, Tuple[int, List[str], Dict[str, Any]]]:
    if not path or not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: Dict[str, Tuple[int, List[str], Dict[str, Any]]] = {}
    if isinstance(raw, dict):
        for fid, entry in raw.items():
            if isinstance(entry, dict) and "row_num" in entry and "sheet_row" in entry:
                out[str(fid)] = (
                    int(entry["row_num"]),
                    [str(x) for x in entry["sheet_row"]],
                    dict(entry.get("expected") or {}),
                )
    return out


def execute_isolated_benchmark(
    config: Config,
    sample_size: int = 10,
    checkpoint_path: Optional[Path] = None,
    expected_rows_path: Optional[Path] = None,
) -> BenchmarkSuiteResult:
    """
    Run offline fixture regression inside a temporary isolated SQLite DB.
    Never imports into or modifies `config.db_path`.
    """
    with tempfile.TemporaryDirectory(prefix="musicvault_bm_") as tmp_dir:
        bm_db = Database(Path(tmp_dir) / "benchmark_isolated.db")
        expected_map = dict(REFERENCE_ROWS_BY_ID)
        expected_map.update(_load_external_expected_rows(expected_rows_path))

        if sample_size == 10 and checkpoint_path is None:
            tracks_to_run: List[Track] = []
            for item in BENCHMARK_10_FIXTURE:
                cp = item["checkpoint"]
                t = Track(
                    file_id=item["file_id"],
                    name=item["filename"],
                    metadata=TrackMetadata(
                        version=cp["version"],
                        artist=cp["artist"],
                        title=cp["title"],
                        duration=float(cp["duration"]),
                        isrc=cp["isrc"],
                        embedded_bpm=cp["embedded_bpm"],
                        embedded_key=cp["embedded_key"],
                        embedded_genre=cp["embedded_genre"],
                        identity_origin=cp["identity_origin"],
                    ),
                )
                bm_db.save_track(t)
                tracks_to_run.append(t)
        else:
            # Resolve checkpoint file for >=50 or custom benchmark without mutating live DB
            resolved_cp = checkpoint_path
            if resolved_cp is None:
                for cand in (
                    Path("/storage/emulated/0/Download/v06_local_checkpoint.json"),
                    Path("/mnt/sdcard/Download/v06_local_checkpoint.json"),
                    Path("reference/v06_local_checkpoint.json"),
                ):
                    if cand.exists():
                        resolved_cp = cand
                        break

            if resolved_cp and resolved_cp.exists():
                bm_db.import_json_checkpoint(resolved_cp)
                tracks_to_run = bm_db.get_all_tracks()[:sample_size]
            else:
                # Seed the 10 bundled control tracks and report missing remaining checkpoint/expected rows honestly
                tracks_to_run = []
                for item in BENCHMARK_10_FIXTURE[:sample_size]:
                    cp = item["checkpoint"]
                    tracks_to_run.append(
                        Track(
                            file_id=item["file_id"],
                            name=item["filename"],
                            metadata=TrackMetadata(
                                version=cp["version"],
                                artist=cp["artist"],
                                title=cp["title"],
                                duration=float(cp["duration"]),
                            ),
                        )
                    )

        res = BenchmarkSuiteResult(sample_size=sample_size, status="PASS", loaded_tracks=len(tracks_to_run))
        if not tracks_to_run:
            res.status = "INCOMPLETE_BENCHMARK"
            res.notes = "No benchmark checkpoint fixture available."
            return res

        for t in tracks_to_run:
            if t.file_id not in expected_map:
                # NEVER fabricate fake row 999! Report unavailable expected row honestly.
                res.missing_expected_rows += 1
                res.outcomes.append(
                    BenchmarkTrackOutcome(
                        row_num=None,
                        file_id=t.file_id,
                        track_name=t.name,
                        expected_available=False,
                        passed=None,
                        expected_destination="<UNAVAILABLE_IN_FIXTURE>",
                        actual_destination="",
                        expected_reason="<UNAVAILABLE_IN_FIXTURE>",
                        actual_reason="UNAVAILABLE_EXPECTED_SHEET_ROW",
                        eligible=False,
                        move_authorized=False,
                        failure_detail="No ground-truth sheet row in supplied reference fixtures (mock row 999 disabled)",
                    )
                )
                continue

            res.evaluated_with_ground_truth += 1
            row_num, sheet_row, exp = expected_map[t.file_id]
            cands = bm_db.get_candidates(t.file_id)
            prop = build_track_proposal(t.metadata, cands)
            planned_row(
                candidates=cands,
                proposal_row=prop,
                old_row=sheet_row,
                save_medium=True,
                provider_terms_cleared=False,
            )
            plan = build_move_plan(
                file_id=t.file_id,
                track_name=t.name,
                row_num=row_num,
                sheet_row=sheet_row,
                allow_provisional=False,
                dry_run=True,
                read_only_build=True,
            )

            if plan.eligible:
                res.eligible_count += 1
            else:
                res.held_count += 1
            if plan.move_authorized:
                res.authorized_count += 1

            mismatches: List[str] = []
            if "eligible" in exp and plan.eligible != exp["eligible"]:
                mismatches.append(f"eligible expected {exp['eligible']} got {plan.eligible}")
            if "destination" in exp and plan.destination != exp["destination"]:
                mismatches.append(f"destination expected '{exp['destination']}' got '{plan.destination}'")
            if "reason" in exp and plan.reason != exp["reason"]:
                mismatches.append(f"reason expected '{exp['reason']}' got '{plan.reason}'")
            if "routing_confidence" in exp and plan.routing_confidence.value != exp["routing_confidence"]:
                mismatches.append(f"confidence expected '{exp['routing_confidence']}' got '{plan.routing_confidence.value}'")
            if plan.move_authorized is not False:
                mismatches.append("move_authorized must be False in dry-run benchmark")

            ok = len(mismatches) == 0
            if ok:
                res.passed_count += 1
            else:
                res.failed_count += 1

            res.outcomes.append(
                BenchmarkTrackOutcome(
                    row_num=row_num,
                    file_id=t.file_id,
                    track_name=t.name,
                    expected_available=True,
                    passed=ok,
                    expected_destination=str(exp.get("destination", "")),
                    actual_destination=plan.destination,
                    expected_reason=str(exp.get("reason", "")),
                    actual_reason=plan.reason,
                    eligible=plan.eligible,
                    move_authorized=plan.move_authorized,
                    failure_detail="; ".join(mismatches),
                )
            )

        if res.failed_count > 0:
            res.status = "FAIL"
        elif res.missing_expected_rows > 0 or res.loaded_tracks < sample_size:
            res.status = "INCOMPLETE_BENCHMARK"
            res.notes = (
                f"Fixture coverage incomplete: {res.evaluated_with_ground_truth}/{sample_size} tracks have supplied "
                f"expected sheet rows ({res.missing_expected_rows} lack expected rows; mock row 999 fallback disabled)."
            )
        else:
            res.status = "PASS"
            res.notes = f"Exact fixture regression match ({res.passed_count}/{sample_size}; {res.eligible_count} eligible, {res.held_count} held, 0 authorized)."

        return res


EVIDENCE_CLASSIFICATION_BENCHMARK_FIXTURES: List[Dict[str, Any]] = [
    {
        "id": "bm_hd_01_famous_peygan_hdrr_only",
        "category": "artist_derived_negative_control",
        "meta": TrackMetadata(artist="Peygan & Firelite", title="Famous", duration=168.0, isrc="BEB682600029", embedded_bpm="155"),
        "candidates": [
            Candidate("HDRR", "Famous", ["Firelite", "PEYGAN"], isrc="BEB682600029", genre=["Hardstyle", "Euphoric"],
                      raw_source_genre=["Euphoric Hardstyle"], verification="ISRC supported", match_confidence="exact",
                      source_family="hdrr", genre_evidence_kind="artist_derived"),
        ],
        "expected": {"genre": "", "genre_conf": "LOW", "subgenre": "", "subgenre_conf": "LOW", "accept_genre": False, "accept_subgenre": False},
    },
    {
        "id": "bm_hd_02_living_fast_indep_high",
        "category": "hard_dance_positive",
        "meta": TrackMetadata(artist="Act of Rage", title="Living Fast", duration=240.0, isrc="NLFL72401034"),
        "candidates": [
            Candidate("MusicBrainz", "Living Fast", ["Act of Rage"], duration=240.0, isrc="NLFL72401034", genre=["Hardstyle", "Rawstyle"],
                      verification="ISRC supported", match_confidence="exact", source_family="musicbrainz", genre_evidence_kind="recording_specific"),
            Candidate("Discogs release", "Living Fast", ["Act of Rage"], duration=240.0, genre=["Hardstyle", "Rawstyle"],
                      verification="Duration supported", match_confidence="exact", source_family="discogs", genre_evidence_kind="recording_specific"),
        ],
        "expected": {"genre": "Hardstyle", "genre_conf": "HIGH", "subgenre": "Rawstyle", "subgenre_conf": "HIGH", "accept_genre": True, "accept_subgenre": True},
    },
    {
        "id": "bm_hd_03_sefa_single_rec_medium",
        "category": "hard_dance_positive",
        "meta": TrackMetadata(artist="Sefa", title="Lovely Day to Die", duration=210.0, isrc="NLS242300111"),
        "candidates": [
            Candidate("MusicBrainz", "Lovely Day to Die", ["Sefa"], duration=210.0, isrc="NLS242300111", genre=["Hardcore", "Frenchcore"],
                      verification="ISRC supported", match_confidence="exact", source_family="musicbrainz", genre_evidence_kind="recording_specific"),
        ],
        "expected": {"genre": "Hardcore", "genre_conf": "MEDIUM", "subgenre": "Frenchcore", "subgenre_conf": "MEDIUM", "accept_genre": True, "accept_subgenre": True},
    },
    {
        "id": "bm_hd_04_correlated_spotify_not_high",
        "category": "correlation_control",
        "meta": TrackMetadata(artist="Rooler", title="MOVE 2 DA BEAT", duration=190.0),
        "candidates": [
            Candidate("SonoVault", "MOVE 2 DA BEAT", ["Rooler"], duration=190.0, genre=["Hardstyle", "Rawstyle"],
                      verification="Duration supported", match_confidence="exact", source_family="sonovault", genre_evidence_kind="recording_specific"),
            Candidate("HDRR", "MOVE 2 DA BEAT", ["Rooler"], genre=["Hardstyle", "Rawstyle"],
                      raw_source_genre=["Rawstyle"], verification="Text only", match_confidence="exact",
                      source_family="hdrr", genre_evidence_kind="artist_derived"),
        ],
        "expected": {"genre": "Hardstyle", "genre_conf": "MEDIUM", "subgenre": "Rawstyle", "subgenre_conf": "MEDIUM", "accept_genre": True, "accept_subgenre": True},
    },
    {
        "id": "bm_hd_05_fuzzy_match_low",
        "category": "fuzzy_negative_control",
        "meta": TrackMetadata(artist="Rebelion", title="The Loudest City", duration=292.65),
        "candidates": [
            Candidate("MusicBrainz", "The Loudest City (Anthem)", ["Rebelion"], duration=292.65, genre=["Hardstyle", "Rawstyle"],
                      verification="Duration supported", match_confidence="fuzzy_conservative", source_family="musicbrainz", genre_evidence_kind="recording_specific"),
        ],
        "expected": {"genre": "Hardstyle", "genre_conf": "LOW", "subgenre": "", "subgenre_conf": "LOW", "accept_genre": False, "accept_subgenre": False},
    },
    {
        "id": "bm_hd_06_unknown_provenance_low",
        "category": "unknown_provenance_negative_control",
        "meta": TrackMetadata(artist="Adjuzt", title="You're Not Original", duration=147.0),
        "candidates": [
            Candidate("ExternalScraper", "You're Not Original", ["Adjuzt"], duration=147.0, genre=["Hardstyle", "Xtra Raw"],
                      verification="Duration supported", match_confidence="exact", source_family="unknown_blog", genre_evidence_kind="unknown_provenance"),
        ],
        "expected": {"genre": "Hardstyle", "genre_conf": "LOW", "subgenre": "", "subgenre_conf": "LOW", "accept_genre": False, "accept_subgenre": False},
    },
    {
        "id": "bm_hd_07_version_mismatch_remix_vs_original",
        "category": "version_negative_control",
        "meta": TrackMetadata(artist="Headhunterz", title="Reignite (Original Mix)", duration=250.0),
        "candidates": [
            Candidate("MusicBrainz", "Reignite (D-Block & S-te-Fan Remix)", ["Headhunterz"], duration=250.0, genre=["Hardstyle", "Rawstyle"],
                      verification="Duration supported", match_confidence="exact", source_family="musicbrainz", genre_evidence_kind="recording_specific"),
        ],
        "expected": {"genre": "Hardstyle", "genre_conf": "LOW", "subgenre": "", "subgenre_conf": "LOW", "accept_genre": False, "accept_subgenre": False},
    },
    {
        "id": "bm_hd_08_slowtempo_preserved",
        "category": "slowtempo_positive",
        "meta": TrackMetadata(artist="Atmozfears", title="Slow Hardstyle Interlude", duration=180.0, embedded_bpm="105"),
        "candidates": [
            Candidate("MusicBrainz", "Slow Hardstyle Interlude", ["Atmozfears"], duration=180.0, bpm=105.0, genre=["Hardstyle", "Slowtempo"],
                      verification="Duration supported", match_confidence="exact", source_family="musicbrainz", genre_evidence_kind="recording_specific"),
            Candidate("Discogs release", "Slow Hardstyle Interlude", ["Atmozfears"], duration=180.0, bpm=105.0, genre=["Hardstyle", "Slowtempo"],
                      verification="Duration supported", match_confidence="exact", source_family="discogs", genre_evidence_kind="recording_specific"),
        ],
        "expected": {"genre": "Hardstyle", "genre_conf": "HIGH", "subgenre": "Slowtempo", "subgenre_conf": "HIGH", "accept_genre": True, "accept_subgenre": True, "bpm": 105},
    },
    {
        "id": "bm_neg_09_house_124bpm_not_hardstyle",
        "category": "non_hard_dance_control",
        "meta": TrackMetadata(artist="Wasback", title="Blank Space", duration=150.0, embedded_bpm="124"),
        "candidates": [
            Candidate("MusicBrainz", "Blank Space", ["Wasback"], duration=150.0, genre=["House", "Slap House"],
                      verification="Duration supported", match_confidence="exact", source_family="musicbrainz", genre_evidence_kind="recording_specific"),
        ],
        "expected": {"genre": "House", "genre_conf": "MEDIUM", "subgenre": "Slap House", "subgenre_conf": "MEDIUM", "accept_genre": True, "accept_subgenre": True},
    },
    {
        "id": "bm_neg_10_conflicting_subgenres_held",
        "category": "conflict_negative_control",
        "meta": TrackMetadata(artist="Sub Zero Project", title="Maze of Memories", duration=245.0),
        "candidates": [
            Candidate("MusicBrainz", "Maze of Memories", ["Sub Zero Project"], duration=245.0, genre=["Hardstyle", "Euphoric"],
                      verification="Duration supported", match_confidence="exact", source_family="musicbrainz", genre_evidence_kind="recording_specific"),
            Candidate("Discogs release", "Maze of Memories", ["Sub Zero Project"], duration=245.0, genre=["Hardstyle", "Rawstyle"],
                      verification="Duration supported", match_confidence="exact", source_family="discogs", genre_evidence_kind="recording_specific"),
        ],
        "expected": {"genre": "Hardstyle", "genre_conf": "HIGH", "subgenre": "CONFLICT", "subgenre_conf": "LOW", "accept_genre": True, "accept_subgenre": False},
    },
]


def evaluate_evidence_classification_benchmark(save_medium: bool = True) -> Dict[str, Any]:
    """
    Evaluate precision and coverage of the v2.0.5 field-specific evidence model across
    representative hard-dance positive fixtures and negative/adversarial controls.
    """
    accepted_levels = {"HIGH", "MEDIUM"} if save_medium else {"HIGH"}
    results: List[Dict[str, Any]] = []
    genre_tp = genre_fp = genre_pos_total = 0
    sub_tp = sub_fp = sub_pos_total = 0
    exact_passes = 0

    for item in EVIDENCE_CLASSIFICATION_BENCHMARK_FIXTURES:
        cands = list(item["candidates"])
        exp = item["expected"]
        prop = build_track_proposal(item["meta"], cands, artist_rules=[DEFAULT_PEYGAN_RULE], file_id=item["id"])
        g_lvl, g_rsn = field_decision(cands, "genre", prop)
        s_lvl, s_rsn = field_decision(cands, "subgenre", prop)

        g_acc = g_lvl in accepted_levels and prop["genre"] not in ("", "CONFLICT")
        s_acc = s_lvl in accepted_levels and prop["subgenre"] not in ("", "CONFLICT")

        if exp["accept_genre"]:
            genre_pos_total += 1
        if g_acc:
            if exp["accept_genre"] and prop["genre"] == exp["genre"]:
                genre_tp += 1
            else:
                genre_fp += 1

        if exp["accept_subgenre"]:
            sub_pos_total += 1
        if s_acc:
            if exp["accept_subgenre"] and prop["subgenre"] == exp["subgenre"]:
                sub_tp += 1
            else:
                sub_fp += 1

        bpm_ok = ("bpm" not in exp) or (prop["bpm"] == exp["bpm"])
        passed = (
            g_lvl == exp["genre_conf"]
            and s_lvl == exp["subgenre_conf"]
            and g_acc == exp["accept_genre"]
            and s_acc == exp["accept_subgenre"]
            and (not exp["accept_genre"] or prop["genre"] == exp["genre"])
            and (not exp["accept_subgenre"] or prop["subgenre"] == exp["subgenre"])
            and bpm_ok
        )
        if passed:
            exact_passes += 1
        results.append({
            "id": item["id"],
            "category": item["category"],
            "passed": passed,
            "genre": prop["genre"],
            "genre_confidence": g_lvl,
            "genre_reason": g_rsn,
            "subgenre": prop["subgenre"],
            "subgenre_confidence": s_lvl,
            "subgenre_reason": s_rsn,
            "bpm": prop["bpm"],
        })

    g_prec = genre_tp / (genre_tp + genre_fp) if (genre_tp + genre_fp) else 1.0
    g_cov = genre_tp / genre_pos_total if genre_pos_total else 0.0
    s_prec = sub_tp / (sub_tp + sub_fp) if (sub_tp + sub_fp) else 1.0
    s_cov = sub_tp / sub_pos_total if sub_pos_total else 0.0

    return {
        "total_fixtures": len(EVIDENCE_CLASSIFICATION_BENCHMARK_FIXTURES),
        "passed_count": exact_passes,
        "failed_count": len(EVIDENCE_CLASSIFICATION_BENCHMARK_FIXTURES) - exact_passes,
        "genre_precision": round(g_prec, 4),
        "genre_coverage_on_eligible": round(g_cov, 4),
        "genre_false_positives": genre_fp,
        "subgenre_precision": round(s_prec, 4),
        "subgenre_coverage_on_eligible": round(s_cov, 4),
        "subgenre_false_positives": sub_fp,
        "outcomes": results,
    }
