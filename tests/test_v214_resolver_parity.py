"""v2.1.4 resolver-parity regressions (offline fixtures; zero network, zero writes).

The production symptom was two read-only surfaces disagreeing about the *same* ten stable IDs and
content versions: preview accepted BPM 7/10, diagnose 10/10; SonoVault candidates were visible in
diagnose but absent from preview evidence; and preview reported a Discogs parent "resolved" while
its own rejected-evidence list rejected that Discogs entry on a duration conflict.

These tests pin the two root causes and the shared-decision contract:

1. a candidate whose recording identity is rejected (duration/ISRC conflict, mismatch, text-only)
   stays visible but can never cast an accepted parent-genre vote;
2. ``resolve-preview`` consumes the same decision object as ``diagnose`` (one candidate pipeline,
   no research-provider disable list applied to stored evidence), so every field, confidence,
   reason, parent resolution and evidence fingerprint is identical.
"""
from __future__ import annotations

from musicvault.cli.commands import run_diagnose, run_resolve_preview, run_resolver_parity
from musicvault.core import validation as V
from musicvault.core.rules import (
    GENRE_NO_RECORDING_EVIDENCE,
    GENRE_RESOLVED,
    build_track_proposal,
    canonical_evidence,
    candidate_identity_accepted,
    recording_specific_parents,
)
from musicvault.models import Candidate, Track, TrackMetadata

from tests.test_v212_acoustic_executor import _cfg, _db, _member, _rows
from tests.test_v213_metadata_quality import (
    ALAGUAN,
    COME_WITH_ME,
    ESCAPE,
    HIGHER,
    HIGH_UP,
    HOME,
    IGNITE,
    SELFIE,
    SLIDE_AWAY,
    _discogs,
    _hdrr,
    _meta,
    _sonovault,
)

VERSION = "f351eee70a40d420c1762104501675f1"


def _enrich(candidates, *, bpm, key):
    """Return candidates with a recording-supported BPM/key on the catalogue families."""
    from dataclasses import replace

    return [
        replace(c, bpm=bpm, key=key)
        if (c.source_family or "") not in ("hdrr", "wikidata")
        else c
        for c in candidates
    ]


TEN_FIXTURES = {
    "drop_that_low": (
        _meta("Dr. Rude", "Drop That Low", 150.0),
        [
            # Identity rejected upstream-visible candidate: duration conflict. It must stay visible
            # and must never resolve a parent or supply an accepted BPM.
            Candidate(
                provider="Discogs release",
                title="Drop That Low",
                artists=["Dr. Rude"],
                duration=161.0,
                bpm=150,
                genre=["Hardstyle"],
                verification="Duration conflict",
                match_confidence="exact",
                source_family="discogs",
                genre_evidence_kind="recording_specific",
            ),
            _hdrr("Drop That Low", ["Dr. Rude"], ["Hardstyle"]),
        ],
    ),
    "come_with_me": COME_WITH_ME,
    "selfie": SELFIE,
    "escape": (ESCAPE[0], _enrich(ESCAPE[1], bpm=150, key="4A")),
    "come_set_me_free": ALAGUAN,
    "higher": (HIGHER[0], _enrich(HIGHER[1], bpm=127, key="2B")),
    "ignite_the_sky": (IGNITE[0], _enrich(IGNITE[1], bpm=160, key="8A")),
    "high_up": (HIGH_UP[0], _enrich(HIGH_UP[1], bpm=165, key="9A")),
    "home": (HOME[0], _enrich(HOME[1], bpm=170, key="10B")),
    "slide_away": SLIDE_AWAY,
}


def _seed(db, fid: str, meta: TrackMetadata, candidates, *, version: str = VERSION) -> None:
    meta.version = version
    db.save_track(
        Track(
            fid,
            f"{meta.artist} - {meta.title} [{fid}].wav",
            is_live_source=True,
            metadata=meta,
        )
    )
    _member(db, fid, "source", "root_source")
    db.update_research_result(fid, "success", version, candidates=list(candidates), provider_calls={})


def _seed_ten(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    ids = []
    for key, (meta, candidates) in TEN_FIXTURES.items():
        fid = f"1M_v214{key:0<24}"[:33]
        _seed(db, fid, meta, candidates)
        ids.append(fid)
    return cfg, db, ids


# ---------------------------------------------------------------------------------------------
# Root cause 1: identity-rejected candidates stay visible but cannot vote
# ---------------------------------------------------------------------------------------------

def test_duration_conflicted_discogs_cannot_resolve_parent_genre():
    meta, candidates = TEN_FIXTURES["drop_that_low"]
    proposal = build_track_proposal(meta, candidates)
    assert proposal["genre"] == ""
    assert proposal["genre_resolution"]["state"] == GENRE_NO_RECORDING_EVIDENCE
    assert recording_specific_parents(candidates) == {}

    bundle = canonical_evidence(candidates, proposal)
    assert bundle["used"] == []
    reasons = {(row["source_family"], row["reason"]) for row in bundle["rejected"]}
    assert ("discogs", "identity_rejected") in reasons
    # Raw tag remains visible; it is simply not an accepted vote.
    discogs_row = next(r for r in bundle["rejected"] if r["source_family"] == "discogs")
    assert discogs_row["raw_labels"] == ["Hardstyle"]
    assert discogs_row["identity_accepted"] is False


def test_identity_gate_accepts_verified_and_hdrr_exact_track_page_only():
    verified = _discogs("Escape", ["Da Tweekaz"], 182.0, ["Hardstyle"])[0]
    assert candidate_identity_accepted(verified) is True

    rejected = Candidate(
        provider="Discogs release",
        title="Escape",
        artists=["Da Tweekaz"],
        verification="ISRC conflict",
        genre=["Hardstyle"],
        source_family="discogs",
    )
    assert candidate_identity_accepted(rejected) is False

    artist_only_hdrr = _hdrr("Escape", ["Da Tweekaz"], ["Hardstyle"])
    assert candidate_identity_accepted(artist_only_hdrr) is False

    from musicvault.providers.hdrr import HDRRProvider

    hdrr = HDRRProvider(db=None, offline_only=True, fetch_track_details_for_isrc=False)
    exact_page = hdrr._build_candidate(
        {
            "track_slug": "escape-1",
            "title": "Escape",
            "artists": ["Da Tweekaz"],
            "raw_genre_slug": "hardstyle",
            "raw_genre_label": "Hardstyle",
            "release_year": 2026,
        },
        "exact",
    )
    assert candidate_identity_accepted(exact_page) is True


def test_resolved_parent_reports_non_empty_accepted_evidence():
    meta, candidates = ESCAPE
    proposal = build_track_proposal(meta, candidates)
    assert proposal["genre_resolution"]["state"] == GENRE_RESOLVED
    bundle = canonical_evidence(candidates, proposal)
    used = [row for row in bundle["used"] if row["source_family"] == "sonovault"]
    assert len(used) == 1
    assert used[0]["contributed_parent"] is True
    assert used[0]["resolved_parent"] == proposal["genre"]


# ---------------------------------------------------------------------------------------------
# Root cause 2: one candidate pipeline / one decision object
# ---------------------------------------------------------------------------------------------

def test_resolver_parity_across_all_ten_fixtures_and_forty_fields(tmp_path):
    cfg, db, ids = _seed_ten(tmp_path)
    candidates_before = _rows(db, "SELECT * FROM candidates ORDER BY id")
    analyses_before = _rows(db, "SELECT * FROM acoustic_analyses ORDER BY file_id")
    tracks_before = _rows(db, "SELECT * FROM tracks ORDER BY file_id")

    report = run_resolver_parity(cfg, db, file_ids=ids, quiet=True)

    assert report["mode"] == "read_only"
    assert report["parity"] is True, [c for c in report["comparisons"] if not c.get("match")]
    assert report["differences"] == 0
    assert report["fields_compared"] == 40
    # The comparison must not be vacuous: at least one BPM and one key are actually accepted.
    bpm_levels = {c["preview_confidence"] for c in report["comparisons"] if c.get("field") == "bpm"}
    key_levels = {c["preview_confidence"] for c in report["comparisons"] if c.get("field") == "key"}
    assert bpm_levels & {"MEDIUM", "HIGH"}
    assert key_levels & {"MEDIUM", "HIGH"}
    assert report["network_requests"] == 0
    assert report["db_mutations"] == 0
    assert report["audio_bytes_downloaded"] == 0

    assert _rows(db, "SELECT * FROM candidates ORDER BY id") == candidates_before
    assert _rows(db, "SELECT * FROM acoustic_analyses ORDER BY file_id") == analyses_before
    assert _rows(db, "SELECT * FROM tracks ORDER BY file_id") == tracks_before


def test_preview_after_values_match_diagnose_records_exactly(tmp_path):
    cfg, db, ids = _seed_ten(tmp_path)
    preview = run_resolve_preview(cfg, db, file_ids=ids, quiet=True)
    diagnose = run_diagnose(cfg, db, file_ids=ids, quiet=True)
    diag = {r["file_id"]: r for r in diagnose["records"]}
    assert set(diag) == set(ids)
    for record in preview["records"]:
        mirror = diag[record["file_id"]]
        after = V.normalized_decisions(mirror["fields"])
        for name in ("bpm", "key", "genre", "subgenre"):
            assert record["fields"][name]["after_value"] == after[name]["value"]
            assert record["fields"][name]["after_confidence"] == after[name]["confidence"]
            assert record["fields"][name]["after_reason"] == after[name]["reason"]
        assert record["genre_resolution"] == mirror["genre_resolution"]
        assert record["evidence_used"] == mirror["evidence_used"]
        assert record["evidence_rejected"] == mirror["evidence_rejected"]


def test_research_provider_disable_list_does_not_hide_stored_sonovault_evidence(tmp_path):
    """A research switch governs new calls, never already-stored evidence."""
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "1M_v214sonovaultdisabled00001"[:33]
    meta, candidates = ESCAPE
    _seed(db, fid, meta, candidates)

    baseline = run_resolve_preview(cfg, db, file_ids=[fid], quiet=True)["records"][0]
    assert baseline["fields"]["genre"]["after_value"] == "Hardstyle"

    cfg.set("DISABLED_RESEARCH_PROVIDERS", "sonovault")
    disabled = run_resolve_preview(cfg, db, file_ids=[fid], quiet=True)["records"][0]
    assert disabled["fields"]["genre"]["after_value"] == "Hardstyle"
    assert disabled["fields"]["genre"]["after_confidence"] == baseline["fields"]["genre"]["after_confidence"]
    assert disabled["evidence_used"] == baseline["evidence_used"]
    assert any(row["source_family"] == "sonovault" for row in disabled["evidence_used"])


def test_preview_reports_operational_gates_separately_from_metadata(tmp_path):
    cfg, db, ids = _seed_ten(tmp_path)
    payload = run_resolve_preview(cfg, db, file_ids=ids, quiet=True)
    for record in payload["records"]:
        assert "operational_gate" in record
        assert set(record["operational_gate"]) >= {"verdict", "verdict_reason", "scope_state"}
        # Operational state never rewrites a metadata value.
        for name in ("bpm", "key", "genre", "subgenre"):
            assert "after_value" in record["fields"][name]


def test_legacy_before_is_explicitly_a_simulation(tmp_path):
    cfg, db, ids = _seed_ten(tmp_path)
    payload = run_resolve_preview(cfg, db, file_ids=ids, quiet=True)
    assert payload["policy_before"] == "legacy_v212"
    assert payload["policy_after"] == "v2.1.3"
    assert any(
        "re-run" in limitation and "stored candidates" in limitation
        for limitation in payload["limitations"]
    )
