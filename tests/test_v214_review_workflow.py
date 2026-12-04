"""v2.1.4 labelled review export/scoring (offline; no sheet or Drive write)."""
from __future__ import annotations

import csv

from musicvault.cli.commands import run_review_export, run_review_score
from musicvault.core.review import REVIEW_COLUMNS

from tests.test_v212_acoustic_executor import _cfg, _db
from tests.test_v213_metadata_quality import _hdrr, _meta, _sonovault
from tests.test_v214_resolver_parity import _seed


def _seed_escape(db, fid: str = "1M_v214review000000000000000001") -> str:
    meta = _meta("Da Tweekaz", "Escape", 182.35)
    candidates = [
        _sonovault("Escape", ["Da Tweekaz"], 182.0, ["Hardstyle"]),
        _hdrr(
            "Escape",
            ["Da Tweekaz"],
            ["Euphoric"],
            verification="Text only",
            match_confidence="exact",
            provenance_status="artist_level_genre_only",
        ),
    ]
    _seed(db, fid, meta, candidates)
    return fid


def test_review_export_is_blank_label_and_reports_provenance(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = _seed_escape(db)
    out = tmp_path / "review.csv"

    payload = run_review_export(cfg, db, export_csv=out, quiet=True)

    assert payload["rows"] == 1
    assert payload["db_mutations"] == 0 and payload["network_requests"] == 0
    with out.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["file_id"] == fid
    assert rows[0]["predicted_parent_genre"] == "Hardstyle"
    assert rows[0]["predicted_subgenre"] == "Euphoric"
    assert rows[0]["identity_provenance"] == "exact_track_page"
    assert rows[0]["genre_provenance"] == "artist_derived"
    assert rows[0]["user_confirmed_subgenre"] == ""
    assert rows[0]["user_confirmed_parent_genre"] == ""
    assert rows[0]["review_state"] == "pending_user_review"
    assert list(rows[0].keys()) == REVIEW_COLUMNS


def test_review_score_separates_exact_and_parent_agreement_and_never_imputes(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = _seed_escape(db)
    out = tmp_path / "review.csv"
    run_review_export(cfg, db, export_csv=out, quiet=True)

    with out.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    # Owner labels the exact subgenre correctly.
    rows[0]["user_confirmed_subgenre"] = "Euphoric"
    rows[0]["user_confirmed_parent_genre"] = "Hardstyle"
    with out.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=REVIEW_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    report = run_review_score(cfg, labels_path=out, quiet=True)
    assert report["rows"] == 1 and report["labelled_rows"] == 1
    assert report["overall"]["exact_correct"] == 1
    assert report["overall"]["exact_errors"] == 0
    assert report["overall"]["parent_correct"] == 1
    assert report["by_stratum"]["exact_track_artist_derived"]["exact_correct"] == 1

    # A disagreement is an error at subgenre level but can still agree at parent level.
    rows[0]["user_confirmed_subgenre"] = "Rawstyle"
    with out.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=REVIEW_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    report = run_review_score(cfg, labels_path=out, quiet=True)
    assert report["overall"]["exact_errors"] == 1
    assert report["overall"]["parent_correct"] == 1
    assert report["overall"]["parent_errors"] == 0

    # Blank labels are coverage, not correctness.
    rows[0]["user_confirmed_subgenre"] = ""
    rows[0]["user_confirmed_parent_genre"] = ""
    with out.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=REVIEW_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    report = run_review_score(cfg, labels_path=out, quiet=True)
    assert report["labelled_rows"] == 0
    assert report["coverage"] == 0.0
    assert report["overall"]["exact_correct"] == 0
