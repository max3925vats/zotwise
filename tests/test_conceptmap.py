"""The concept map: the map file, grouping, placement, regroup, naming replies and the index notes."""

import json
from dataclasses import replace
from pathlib import Path, PurePosixPath

import pytest

from map_fakes import make_db
from zotwise.conceptmap import store
from zotwise.conceptmap.grouping import group_hubs, place_sparse
from zotwise.conceptmap.inputs import Hub, MapInputs, first_sentence, read_inputs
from zotwise.conceptmap.model import USER, ConceptMap, Group, MapError
from zotwise.conceptmap.naming import Named, apply_names, check_reply, due, write_inputs
from zotwise.conceptmap.note_files import write_notes
from zotwise.conceptmap.notes import all_notes, hub_map_lines, view
from zotwise.conceptmap.place import fold_in, follow_keys, place_new
from zotwise.conceptmap import regroup as rg
from zotwise.render.paths import DEFAULT_LAYOUT, LayoutError, check_map_dir

MAP_DIR = PurePosixPath("Literature/Connections/Map")


@pytest.fixture
def inputs(tmp_path):
    return read_inputs(make_db(tmp_path / "corpus.sqlite"), 3)


def _groups_by_member(cmap: ConceptMap):
    return {k: gid for gid, keys in cmap.members().items() for k in keys}


def test_grouping_finds_the_clusters_and_leaves_the_loner_unplaced(inputs):
    g = group_hubs(inputs)
    assert len(g.groups) == 3
    assert g.unplaced == ("lonely hub",)
    together = {frozenset(x) for x in g.groups}
    assert frozenset({"monoclonal antibody", "aggregation", "formulation", "viscosity", "developability"}) in together


def test_broader_links_put_the_narrower_hub_in_its_parents_group(inputs):
    g = group_hubs(inputs)
    home = {k: i for i, grp in enumerate(g.groups) for k in grp}
    assert home["free energy"] == home["resin"]
    assert g.moved_by_links == 1


def test_building_twice_writes_the_same_file(inputs, tmp_path):
    for name in ("a.yaml", "b.yaml"):
        cmap, _ = fold_in(None, group_hubs(inputs), inputs)
        store.save(tmp_path / name, cmap)
    assert (tmp_path / "a.yaml").read_bytes() == (tmp_path / "b.yaml").read_bytes()
    assert store.load(tmp_path / "a.yaml") == cmap


def test_bad_edit_stops_with_the_line_and_reason(inputs, tmp_path):
    path = tmp_path / "concept_map.yaml"
    store.save(path, fold_in(None, group_hubs(inputs), inputs)[0])
    text = path.read_text().replace("area: ''", "area: nowhere", 1)
    path.write_text(text)
    line = next(i for i, ln in enumerate(text.splitlines(), 1) if "area: nowhere" in ln)
    with pytest.raises(MapError, match=rf"concept_map.yaml line {line}: .*area 'nowhere' is not one of"):
        store.load(path)


def test_pinned_and_excluded_together_is_refused(inputs, tmp_path):
    path = tmp_path / "concept_map.yaml"
    store.save(path, fold_in(None, group_hubs(inputs), inputs)[0])
    path.write_text(path.read_text().replace("pinned: []", "pinned: [resin]", 1)
                    .replace("excluded: []", "excluded: [resin]", 1))
    with pytest.raises(MapError, match="both pinned and excluded"):
        store.load(path)


def test_a_hand_rename_makes_the_group_the_users(inputs, tmp_path):
    path = tmp_path / "concept_map.yaml"
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    gid = cmap.groups[0].id
    named = replace(cmap, groups=(replace(cmap.groups[0], name="Old name", area="other"), *cmap.groups[1:]))
    store.save(path, named)
    path.write_text(path.read_text().replace("name: Old name", "name: My own name"))
    loaded = store.load(path)
    assert loaded.group(gid).decided_by == USER
    # A naming run never sends it again.
    assert gid not in {g.id for g in due(loaded, rename_machine=True)}


def test_a_hand_redescription_makes_the_group_the_users(inputs, tmp_path):
    path = tmp_path / "concept_map.yaml"
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    gid = cmap.groups[0].id
    named = replace(cmap, groups=(replace(cmap.groups[0], name="Old name", area="other",
                                          description="Old words."), *cmap.groups[1:]))
    store.save(path, named)
    path.write_text(path.read_text().replace("description: Old words.", "description: My own words."))
    loaded = store.load(path)
    assert loaded.group(gid).decided_by == USER
    assert gid not in {g.id for g in due(loaded, rename_machine=True)}


def test_a_sidecar_without_descriptions_does_not_flip_on_the_description(inputs, tmp_path):
    path = tmp_path / "concept_map.yaml"
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    gid = cmap.groups[0].id
    named = replace(cmap, groups=(replace(cmap.groups[0], name="Old name", area="other",
                                          description="Some words."), *cmap.groups[1:]))
    store.save(path, named)
    side = store.sidecar(path)
    side.write_text(json.dumps({k: v[:2] for k, v in json.loads(side.read_text()).items()}))
    assert store.load(path).group(gid).decided_by != USER


def test_merge_into_folds_a_group_and_retires_its_id(inputs, tmp_path):
    path = tmp_path / "concept_map.yaml"
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    a, b = cmap.groups[0].id, cmap.groups[1].id
    store.save(path, cmap)
    text = path.read_text().replace(f"- id: {a}\n", f"- id: {a}\n  merge_into: {b}\n")
    path.write_text(text)
    loaded = store.load(path)
    assert loaded.group(a) is None and a in loaded.retired
    assert set(cmap.members()[a]) <= set(loaded.members()[b])


def test_merge_takes_the_moved_hubs_off_the_targets_exclusions_so_the_file_still_loads(inputs, tmp_path):
    path = tmp_path / "concept_map.yaml"
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    a, b, c = cmap.groups[0], cmap.groups[1], cmap.groups[2]
    machine = cmap.members()[a.id][0]  # placed in a by the machine
    pin = cmap.members()[c.id][0]  # placed elsewhere, pinned into a by hand
    kept_out = cmap.members()[b.id][0]  # excluded from b, and a does not bring it
    edited = replace(cmap, groups=(replace(a, pinned=(pin,)), replace(b, excluded=(machine, pin, kept_out)),
                                   *cmap.groups[2:]))
    store.save(path, edited)
    path.write_text(path.read_text().replace(f"- id: {a.id}\n", f"- id: {a.id}\n  merge_into: {b.id}\n"))
    merged = store.load(path)
    target = merged.group(b.id)
    # A hub cannot be both pinned into a group and excluded from it, so what a brings leaves b's exclusions.
    assert pin in target.pinned and target.excluded == (kept_out,)
    assert {machine, pin} <= set(merged.members()[b.id]) and kept_out not in merged.members()[b.id]
    store.save(path, merged)
    assert store.load(path) == merged


def test_regroup_keeps_user_groups_pins_and_exclusions(inputs):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    home = _groups_by_member(cmap)
    mab = home["aggregation"]
    md = home["molecular dynamics"]
    chrom = home["resin"]
    groups = []
    for g in cmap.groups:
        if g.id == mab:
            g = replace(g, name="Antibodies", area="methods", decided_by=USER)
        if g.id == md:
            g = replace(g, pinned=("lonely hub",), excluded=("water model",))
        groups.append(g)
    # The user moved "viscosity" out of the machine placement into their own group only.
    hubs = dict(cmap.hubs)
    edited = replace(cmap, groups=tuple(groups), hubs=hubs)
    new, changes = fold_in(edited, group_hubs(inputs), inputs)
    assert new.group(mab) == edited.group(mab)
    members = new.members()
    assert "lonely hub" in members[md]
    assert "water model" not in members[md]
    assert new.group(chrom) is not None and not changes.gone


def test_place_new_uses_the_share_and_never_regroups(inputs):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    home = _groups_by_member(cmap)
    # Forget one hub's placement: it is placed back into its cluster.
    hubs = {k: v for k, v in cmap.hubs.items() if k != "viscosity"}
    res = place_new(replace(cmap, hubs=hubs), inputs, 0.4)
    assert res.placed == ("viscosity",)
    assert _groups_by_member(res.cmap)["viscosity"] == home["viscosity"]
    assert [g.id for g in res.cmap.groups] == [g.id for g in cmap.groups]
    # The loner shares no papers with any group: unplaced, whatever the share.
    assert "lonely hub" in res.unplaced
    # A share above 1 places nothing.
    assert place_new(replace(cmap, hubs=hubs), inputs, 1.01).placed == ()


def test_place_new_never_puts_back_an_excluded_hub(inputs):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    gid = _groups_by_member(cmap)["viscosity"]
    groups = tuple(replace(g, excluded=("viscosity",)) if g.id == gid else g for g in cmap.groups)
    hubs = {k: v for k, v in cmap.hubs.items() if k != "viscosity"}
    res = place_new(replace(cmap, groups=groups, hubs=hubs), inputs, 0.0)
    assert "viscosity" not in res.cmap.members()[gid]


def test_keys_follow_a_merge(inputs):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    hubs = dict(cmap.hubs)
    hubs["old resin name"] = hubs.pop("resin")
    groups = tuple(replace(g, pinned=("old resin name",)) if i == 0 else g for i, g in enumerate(cmap.groups))
    followed = follow_keys(replace(cmap, hubs=hubs, groups=groups), inputs, {"old resin name": "resin"})
    assert "resin" in followed.hubs and "old resin name" not in followed.hubs
    assert followed.groups[0].pinned == ("resin",)


def test_regroup_proposal_then_accept(inputs, tmp_path):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    md = tmp_path / "concept_map_proposal.md"
    _, changes = rg.propose(cmap, inputs, md)
    assert md.exists() and rg.grouping_path(md).exists()
    assert "No change" in md.read_text()
    new, _ = rg.accept(cmap, inputs, md)
    assert new == cmap
    assert rg.clear(md) == ["concept_map_proposal.md", "concept_map_proposal.json"]
    with pytest.raises(MapError, match="no regroup proposal"):
        rg.accept(cmap, inputs, md)


def test_sparse_hubs_go_to_the_group_sharing_most_papers(inputs):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    placed = place_sparse(inputs, cmap.members())
    home = _groups_by_member(cmap)
    assert "sparse resin thing" in placed[home["resin"]]
    assert "sparse water thing" in placed[home["water model"]]


def test_a_pinned_sparse_hub_is_shown_in_its_group_only(inputs):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    water = _groups_by_member(cmap)["water model"]
    resin = _groups_by_member(cmap)["resin"]
    pinned = replace(cmap, groups=tuple(replace(g, pinned=("sparse resin thing",)) if g.id == water else g
                                        for g in cmap.groups))
    v = view(pinned, inputs, MAP_DIR)
    assert "sparse resin thing" in v.members[water]
    # Pinned, it is not placed again where its shared papers would put it.
    assert "sparse resin thing" not in v.sparse[resin]
    assert hub_map_lines(v)["sparse resin thing"].count("[[Literature/Connections/Map/") == 2


def _reply(groups, **over):
    rows = [{"id": g.id, "name": f"Group {i}", "description": "What it covers.", "area": "other"}
            for i, g in enumerate(groups)]
    data = {"groups": rows, "placements": []}
    data.update(over)
    return json.dumps(data)


def test_a_good_reply_is_saved_on_machine_groups_only(inputs):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    areas = {a.id for a in cmap.areas}
    named = check_reply(_reply(cmap.groups), cmap.groups, areas, (), {g.id for g in cmap.groups})
    user = replace(cmap.groups[0], decided_by=USER, name="Mine", area="other")
    out = apply_names(replace(cmap, groups=(user, *cmap.groups[1:])), named, "map-concepts-v0.1.0")
    assert out.groups[0].name == "Mine"
    assert out.groups[1].name == "Group 1" and out.groups[1].named_by == "map-concepts-v0.1.0"


@pytest.mark.parametrize("bad, why", [
    ("not json", "not JSON"),
    (json.dumps({"groups": []}), "not named"),
    ("same-names", "share the name"),
    ("long-name", "must be 1 to 6 words"),
    ("bad-area", "is not one of"),
])
def test_a_bad_reply_stops_with_the_reason(inputs, bad, why):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    groups = cmap.groups
    if bad == "same-names":
        bad = json.dumps({"groups": [{"id": g.id, "name": "Same", "description": "d.", "area": "other"}
                                     for g in groups]})
    elif bad == "long-name":
        bad = _reply(groups).replace("Group 0", "one two three four five six seven")
    elif bad == "bad-area":
        bad = _reply(groups).replace('"other"', '"nowhere"', 1)
    with pytest.raises(MapError, match=why):
        check_reply(bad, groups, {a.id for a in cmap.areas}, (), {g.id for g in groups})


def test_naming_inputs_carry_hubs_and_unplaced_candidates(inputs, tmp_path):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    sizes = write_inputs(tmp_path / "in", cmap, cmap.groups, inputs, ["lonely hub"])
    assert set(sizes) == {"areas.json", "groups.json", "unplaced.json"}
    groups = json.loads((tmp_path / "in" / "groups.json").read_text())
    assert groups[0]["hubs"][0]["summary"] == "These papers use " + groups[0]["hubs"][0]["name"].lower() + " a lot."


def test_first_sentence_drops_citations():
    assert first_sentence("A thing [@ABC] and more [@X; @Y]. Then another.") == "A thing and more."


def test_notes_render_keep_user_text_and_handle_orphans(inputs, tmp_path):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    cmap = apply_names(cmap, Named({g.id: (f"Group {i}", "Covers things.", "other")
                                    for i, g in enumerate(cmap.groups)}, {}), "t")
    folder = tmp_path / "Map"
    report = write_notes(folder, all_notes(view(cmap, inputs, MAP_DIR)))
    assert not report.failed and (folder / "Map.md").exists() and (folder / "Group 0.md").exists()
    text = (folder / "Group 0.md").read_text()
    assert "type: concept-map" in text and "## Hubs" in text and "Area: [[" in text
    # User text outside the block survives a rename of the group.
    (folder / "Group 0.md").write_text(text.replace("## Notes\n", "## Notes\nMy thoughts.\n"))
    renamed = replace(cmap, groups=(replace(cmap.groups[0], name="Renamed"), *cmap.groups[1:]))
    report = write_notes(folder, all_notes(view(renamed, inputs, MAP_DIR)))
    assert report.renamed == ["Group 0.md -> Renamed.md"]
    assert "My thoughts." in (folder / "Renamed.md").read_text()
    # A group that goes: touched note parked, untouched note deleted.
    fewer = replace(renamed, groups=renamed.groups[:1])
    report = write_notes(folder, all_notes(view(fewer, inputs, MAP_DIR)))
    assert sorted(report.deleted) == ["Group 1.md", "Group 2.md"]
    # A hand-made note in the folder is never touched.
    (folder / "Mine.md").write_text("my own note\n")
    write_notes(folder, all_notes(view(replace(fewer, groups=()), inputs, MAP_DIR)))
    assert (folder / "_orphaned" / "Renamed.md").exists()
    assert (folder / "Mine.md").read_text() == "my own note\n"


def test_hub_map_line(inputs):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    cmap = replace(cmap, groups=tuple(replace(g, name=f"G{i}", area="methods") for i, g in enumerate(cmap.groups)))
    lines = hub_map_lines(view(cmap, inputs, MAP_DIR))
    assert lines["resin"].startswith("**Map:** [[Literature/Connections/Map/Methods used as tools|Methods used as "
                                     "tools]] › [[Literature/Connections/Map/G")
    assert "sparse resin thing" in lines


def test_layout_guard_refuses_a_map_dir_inside_the_hub_folder():
    with pytest.raises(LayoutError, match="overlap"):
        check_map_dir("Literature/Connections/Concepts/Map", DEFAULT_LAYOUT)
    assert check_map_dir("Literature/Connections/Map", DEFAULT_LAYOUT) == MAP_DIR


def test_group_ids_are_never_reused(inputs):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    gone = cmap.groups[0].id
    retired = replace(cmap, groups=cmap.groups[1:], retired=(gone,),
                      hubs={k: v for k, v in cmap.hubs.items() if gone not in v})
    new, changes = fold_in(retired, group_hubs(inputs), inputs)
    assert gone not in {g.id for g in new.groups}
    assert changes.appear and all(gid != gone for gid in changes.appear)


def test_status_needs_no_database(tmp_path, monkeypatch, inputs):
    from zotwise.conceptmap.status import counts
    from zotwise.config import Config
    cfg = Config(vault_root=tmp_path / "v", data_dir=tmp_path)
    assert counts(cfg) == {"exists": False, "proposal": False}
    store.save(cfg.map_path, fold_in(None, group_hubs(inputs), inputs)[0])
    c = counts(cfg)
    assert c["groups"] == 3 and c["unplaced"] == 1 and c["named"] == 0


def test_a_group_without_name_shows_its_top_hub(inputs):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    v = view(cmap, inputs, MAP_DIR)
    assert all(stem.startswith("Unnamed group (") for nid, stem in v.stems.items() if nid.startswith("group/"))


def test_groups_of_lists_every_group(inputs):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    g0 = cmap.groups[0]
    cmap = replace(cmap, groups=(replace(g0, pinned=("lonely hub",)), *cmap.groups[1:]))
    assert cmap.groups_of()["lonely hub"] == [g0.id]
    assert isinstance(Group("g-x").named, bool)


def test_a_warning_when_no_community_is_big_enough_to_be_a_group(caplog):
    # Three main hubs that share papers make one community, too small to be a group, so every hub is unplaced.
    hubs = {k: Hub(k, k, 3, f"{k}.md") for k in ("a", "b", "c")}
    few = MapInputs(hubs, {("a", "b"): 2, ("a", "c"): 2, ("b", "c"): 2}, [], {}, 3)
    with caplog.at_level("WARNING", logger="zotwise.conceptmap.grouping"):
        g = group_hubs(few)
    assert g.groups == ()
    assert g.unplaced == ("a", "b", "c")
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("3 main hubs" in m and "unplaced" in m for m in warned)


def test_the_config_comment_says_summary_min_papers_also_sets_the_maps_main_hubs():
    # The map has no threshold of its own, so the one key that sets it has to say so where it is set.
    text = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text(encoding="utf-8")
    block = text[:text.index("summary_min_papers =")].rsplit("\n\n", 1)[-1]
    assert "map" in block.lower()


def _named(inputs):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    return apply_names(cmap, Named({g.id: (f"Group {i}", "Covers things.", "other")
                                    for i, g in enumerate(cmap.groups)}, {}), "t")


def test_an_unreadable_map_note_is_named_in_a_warning(inputs, tmp_path, caplog):
    folder = tmp_path / "Map"
    folder.mkdir()
    # Frontmatter that is not YAML: the note cannot be told apart from the user's own, so it is kept, and the
    # warning says why the new note of that name cannot be written.
    (folder / "Map.md").write_text("---\ntype: concept-map\nmap_id: [unclosed\n---\n\nbody\n")
    with caplog.at_level("WARNING", logger="zotwise.conceptmap.note_files"):
        report = write_notes(folder, all_notes(view(_named(inputs), inputs, MAP_DIR)))
    assert "Map" in report.failed
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("Map.md" in m and "frontmatter" in m for m in warned)


def test_two_notes_with_one_map_id_are_reported(inputs, tmp_path):
    cmap = _named(inputs)
    folder = tmp_path / "Map"
    write_notes(folder, all_notes(view(cmap, inputs, MAP_DIR)))
    (folder / "Copy of Group 0.md").write_text((folder / "Group 0.md").read_text())
    report = write_notes(folder, all_notes(view(cmap, inputs, MAP_DIR)))
    assert any("Copy of Group 0.md" in f and "map_id" in f and "Group 0.md" in f for f in report.failed)
    # Neither copy is deleted or parked: which one the user means is theirs to say.
    assert (folder / "Copy of Group 0.md").exists() and (folder / "Group 0.md").exists()
    assert not report.deleted and not report.parked
