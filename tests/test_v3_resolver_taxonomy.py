"""Non-acoustic resolver and owner taxonomy tests."""
from __future__ import annotations

from musicvault.v3.migrate import migrate_legacy
from musicvault.v3.resolver import (
    SearchResult,
    SourcePermissions,
    StaticSearchProvider,
    direct_search_research,
    resolve_file,
    resolve_library,
)
from musicvault.v3.schema import V3Database, add_evidence, clear_manual_lock, set_manual_lock
from musicvault.v3.taxonomy import (
    classify,
    organisation_path,
    resolve_parent,
    resolve_subgenre,
    validate_taxonomy,
    validate_taxonomy_contract,
)
from v3_helpers import make_legacy_db


def test_owner_taxonomy_contract_and_ambiguous_review():
    assert validate_taxonomy()["valid"] is True
    assert validate_taxonomy_contract()["ok"] is True
    for sub in ("Euphoric", "Mainstream", "Rawstyle", "Party Hardstyle", "HappyHardcore"):
        assert resolve_subgenre(sub)["canonical"] == sub
        assert resolve_subgenre(sub)["parent"] == "Hardstyle"
    for sub in ("Slowtempo", "Frenchcore", "Uptempo"):
        assert resolve_subgenre(sub)["parent"] == "Hardcore"
    assert classify("Happy Hardcore", "")["folder_path"] == "Hardstyle/HappyHardcore"
    assert classify("UK Hardcore", "")["folder_path"] == "Hardstyle/HappyHardcore"
    legacy = classify("Hardcore", "HappyHardcore")
    assert legacy["folder_path"] == "Hardstyle/HappyHardcore"
    assert legacy["requires_review"] is False
    assert resolve_subgenre("Slowtempo")["canonical"] == "Slowtempo"
    assert resolve_subgenre("Frenchcore")["canonical"] == "Frenchcore"
    assert resolve_subgenre("Uptempo")["canonical"] == "Uptempo"
    assert resolve_parent("Hardstyle")["canonical"] == "Hardstyle"
    assert resolve_parent("Hardcore")["canonical"] == "Hardcore"
    for hybrid in ("Rawphoric", "Euphoric Party", "Euphoric Rawstyle"):
        r = resolve_subgenre(hybrid)
        assert r["status"] == "review", (hybrid, r)
        assert r["possible_subgenres"]
    # Explicit policy can resolve hybrids; without policy they stay review.
    assert classify("Hardstyle", "Rawphoric")["requires_review"] is True
    pol = classify("", "Rawphoric", explicit_policy={"parent": "Hardstyle", "subgenre": "Euphoric"})
    assert pol["subgenre"] == "Euphoric" and pol["requires_review"] is False
    assert organisation_path("Hardstyle", "Rawstyle").endswith("Hardstyle/Rawstyle")
    assert ".." not in organisation_path("Hardstyle", "Rawstyle")


def test_resolver_bpm_half_double_quantization_and_keys(tmp_path):
    legacy = make_legacy_db(tmp_path / "legacy.db")
    target = tmp_path / "v3.db"
    migrate_legacy(legacy, target, archive_dir=tmp_path / "archive")
    db = V3Database(target, initialize=False)

    def add_file(fid, **kw):
        with db.writer() as c:
            c.execute("INSERT INTO files(file_id,file_name,md5,embedded_artist,embedded_title,embedded_version,embedded_bpm_raw,embedded_key_raw) VALUES (?,?,?,?,?,?,?,?)",
                      (fid, fid + ".flac", kw.get("md5", ""), "Artist", kw.get("title", "Song"), "v1", "", ""))

    add_file("half1")
    add_file("emb1")
    add_file("relkey")
    add_file("none1")
    perms = SourcePermissions.from_policy(terms_cleared=True, cleared_families=("getsongbpm", "songbpm"))
    with db.writer() as c:
        # Exact 2x disagreement between two corroborated independent families -> explicit ambiguity, never guessed.
        add_evidence(c, file_id="half1", field_name="bpm", value=174, source_kind="catalogue", provider="MusicBrainz", source_family="musicbrainz",
                     source_reference="a", confidence="HIGH", identity_scope="recording_exact", verification="ISRC supported", provenance={})
        add_evidence(c, file_id="half1", field_name="bpm", value=87, source_kind="catalogue", provider="GetSongBPM", source_family="getsongbpm",
                     source_reference="b", confidence="HIGH", identity_scope="recording_exact", verification="ISRC supported", provenance={})
        # Embedded-only 153.8 quantizes to 155ms bucket and is compatible, not a conflict.
        add_evidence(c, file_id="emb1", field_name="bpm", value=153.8, source_kind="embedded_tag", provider="embedded", source_family="embedded_tag",
                     source_reference="emb", confidence="MEDIUM", identity_scope="recording_exact", provenance={})
        add_evidence(c, file_id="emb1", field_name="bpm", value=155, source_kind="catalogue", provider="GetSongBPM", source_family="getsongbpm",
                     source_reference="cat", confidence="HIGH", identity_scope="recording_exact", verification="ISRC supported", provenance={})
        # Relative major/minor key conflict is named and not guessed.
        add_evidence(c, file_id="relkey", field_name="key", value="8A", source_kind="catalogue", provider="MusicBrainz", source_family="musicbrainz",
                     source_reference="k1", confidence="HIGH", identity_scope="recording_exact", verification="ISRC supported", provenance={})
        add_evidence(c, file_id="relkey", field_name="key", value="8B", source_kind="catalogue", provider="GetSongBPM", source_family="getsongbpm",
                     source_reference="k2", confidence="HIGH", identity_scope="recording_exact", verification="ISRC supported", provenance={})
    resolve_library(db, permissions=perms)
    with db.reader() as c:
        def dec(fid, f):
            return dict(c.execute("SELECT * FROM field_decisions WHERE file_id=? AND field_name=?", (fid, f)).fetchone())
        hb = dec("half1", "bpm")
        assert hb["state"] == "conflict" and hb["value"] == "" and "half_double" in hb["reason"]
        eb = dec("emb1", "bpm")
        assert eb["value"] == "155" and eb["state"] in ("accepted", "verified")
        rk = dec("relkey", "key")
        assert rk["state"] == "conflict" and "relative_major_minor" in rk["reason"]
        nb = dec("none1", "bpm")
        assert nb["state"] == "missing" and nb["value"] == ""


def test_manual_lock_dominates_conflict_and_clear_restores_resolver(tmp_path):
    legacy = make_legacy_db(tmp_path / "legacy.db")
    target = tmp_path / "v3.db"
    migrate_legacy(legacy, target, archive_dir=tmp_path / "archive")
    db = V3Database(target, initialize=False)
    with db.writer() as c:
        # f5 has manual bpm=160 genre=Hardstyle while catalogue says 160/Techno (bpm agrees, genre conflicts).
        d = {r["field_name"]: dict(r) for r in c.execute("SELECT * FROM field_decisions WHERE file_id='f5'")}
        assert d["bpm"]["state"] == "manual" and d["bpm"]["value"] == "160"
        assert d["genre"]["state"] == "manual" and d["genre"]["value"] == "Hardstyle"
        conflicts = [dict(r) for r in c.execute("SELECT * FROM metadata_conflicts WHERE file_id='f5' AND resolved=0")]
        assert conflicts and any(x["field_name"] == "genre" for x in conflicts)
    with db.writer() as c:
        clear_manual_lock(c, "f5", "genre")
    with db.writer() as c:
        from musicvault.v3.resolver import resolve_file as rf
        rf(c, "f5", persist=True)
        g = dict(c.execute("SELECT * FROM field_decisions WHERE file_id='f5' AND field_name='genre'").fetchone())
        assert g["state"] != "manual"
        assert g["value"] in ("Techno", "")  # resolver, not manual
        # Re-lock with a different value overrides resolver output and is revisioned.
        set_manual_lock(c, "f5", "genre", "Hardcore", note="owner")
        rf(c, "f5", persist=True)
        g2 = dict(c.execute("SELECT * FROM field_decisions WHERE file_id='f5' AND field_name='genre'").fetchone())
        assert g2["state"] == "manual" and g2["value"] == "Hardcore"


def test_direct_search_exact_version_offline_permissions_cache_no_fabrication(tmp_path):
    legacy = make_legacy_db(tmp_path / "legacy.db")
    target = tmp_path / "v3.db"
    migrate_legacy(legacy, target, archive_dir=tmp_path / "archive")
    db = V3Database(target, initialize=False)
    perms = SourcePermissions.from_policy(terms_cleared=True, cleared_families=("getsongbpm",))
    good = SearchResult(provider="StaticCat", source_family="getsongbpm", source_url="https://example.invalid/good",
                        source_reference="r1", artist="Act of Rage", title="Living Fast", version="v1",
                        bpm=158, key="11A", genres=["Hardstyle"], confidence="HIGH", verification="ISRC supported")
    wrong_version = SearchResult(provider="StaticCat", source_family="getsongbpm", source_url="https://example.invalid/wv",
                                 source_reference="r2", artist="Act of Rage", title="Living Fast (Radio Edit)", version="radio",
                                 bpm=170, key="1A", confidence="HIGH")
    net = StaticSearchProvider("NetCat", [good], requires_network=True)
    unavail = StaticSearchProvider("UnavailableCat", [good], available_reason="missing_credentials")
    offline = direct_search_research(db, "f2", [net, unavail], permissions=perms, allow_network=False, dry_run=True)
    assert offline["status"] == "held"
    reasons = " ".join(a.get("terminal_reason", "") for a in offline["attempts"])
    assert "network_not_enabled" in reasons and "missing_credentials" in reasons

    # Dry-run with explicit network enabled does not write evidence.
    with db.reader() as c:
        before = c.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
    dry = direct_search_research(db, "f2", [StaticSearchProvider("OfflineCat", [wrong_version, good])], permissions=perms, dry_run=True)
    with db.reader() as c:
        after = c.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
    assert before == after
    assert any(d.get("reason") == "version_conflict" for d in dry["dispositions"])
    assert dry["exact_match_scope"]["require_version"] is True

    # Real (non-dry) run records evidence, resolves fields, and second run uses cache.
    provider = StaticSearchProvider("OfflineCat", [good])
    res = direct_search_research(db, "f2", [provider], permissions=perms, dry_run=False)
    assert res["status"] == "resolved"
    with db.reader() as c:
        bpm = dict(c.execute("SELECT * FROM field_decisions WHERE file_id='f2' AND field_name='bpm'").fetchone())
        assert bpm["value"] == "158"
        assert c.execute("SELECT COUNT(*) FROM provider_cache WHERE provider='OfflineCat'").fetchone()[0] == 1
    res2 = direct_search_research(db, "f2", [provider], permissions=perms, dry_run=False)
    assert any(d.get("cache_hit") for d in res2["dispositions"])

    # Fabricated/empty-URL result is not accepted as evidence.
    fake = SearchResult(provider="BadCat", source_family="getsongbpm", source_url="", source_reference="", artist="Act of Rage", title="Living Fast", version="v1", bpm=999, key="13Z", confidence="HIGH")
    bad = direct_search_research(db, "f2", [StaticSearchProvider("BadCat", [fake])], permissions=perms, dry_run=False)
    with db.reader() as c:
        assert c.execute("SELECT COUNT(*) FROM evidence WHERE file_id='f2' AND value_text='999'").fetchone()[0] == 0
    assert bad["status"] in ("held", "resolved")  # never fabricated accepted 999
