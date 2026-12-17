# The concept map

A library of a few hundred papers grows thousands of concept hubs. The concept map puts the main ones in a
three-level tree you can browse in Obsidian: a handful of **areas** on top, a few dozen **groups** in the middle,
and the hubs themselves as the leaves. It is a set of index notes beside the hub folder; the hub notes never
move.

```mermaid
flowchart LR
    M[Map.md] --> A1[Area note] & A2[Area note]
    A1 --> G1[Group note] & G2[Group note]
    G1 --> H1[Hub] & H2[Hub] & H3[Hub]
```

## How the groups are found

`zotwise map build` groups the hubs with code, not a model:

1. Every hub with at least `summary_min_papers` papers is a node (the same number sets which hubs get a summary and the main folder, so there is no separate map key; when no group reaches four hubs, the build warns and leaves every hub unplaced). Two hubs are linked when papers mention both,
   weighted by the papers they share over the smaller hub's papers.
2. A community search (Louvain, with a fixed seed, so the same library gives the same groups) splits the graph
   into groups. A group of more than about 120 hubs is split once more.
3. A hub with a **broader** concept (from the merges) follows that concept into its group, so a narrow concept
   never sits apart from the one it is a kind of.
4. Groups of fewer than 4 hubs, and hubs the search left out, join the group they share the most papers with;
   a hub that shares nothing waits as **unplaced**.
5. Smaller hubs (below `summary_min_papers`) are placed the same way at each render, without being stored: they
   show in a folded "Smaller hubs" list on their group's note.

A model then names the groups: one session of the pinned `map-concepts` skill reads each group's top hubs and
their summaries' first sentences, and writes a name (six words at most), a one-sentence description and an area
for each group. Its reply is checked before anything is saved; a bad reply saves nothing. Each named group
records the skill version that named it (`named_by`).

## The map file

Everything lives in `data/concept_map.yaml`, which you can edit:

```yaml
areas:
- {id: separations, name: Separations}
- {id: other, name: Other}
groups:
- id: g-ion-exchange
  name: Ion exchange chromatography
  area: separations
  description: Retention and elution of charged proteins on ion exchange resins.
  decided_by: user
  pinned: [salt gradient elution]
  excluded: [resin fouling]
hubs:
  ion exchange chromatography: [g-ion-exchange]
  salt gradient elution: [g-ion-exchange]
unplaced: [lonely concept]
```

- **Your edits win.** Rename a group, move it to another area or change its description and it becomes
  `decided_by: user`: no build, regroup or naming run changes it again.
- `pinned` hubs always stay in the group; `excluded` hubs are never put back in it.
- `merge_into: <group id>` folds one group into another at the next load. The old id is retired and never reused.
- `hubs` and `unplaced` are zotwise's; edit groups through the keys above.
- The file is checked each time it is read. A bad edit stops the command with the line and the reason, and
  nothing is written. Comments are not kept: zotwise rewrites the file when it places hubs or names groups.

## The notes

In `map_dir` (default `Literature/Connections/Map`):

- `Map.md`: the areas, each with its groups and their sizes.
- One note per area: its groups, with descriptions.
- One note per group: its description, its hubs largest first with their paper counts and the first sentence
  of each hub's summary, the smaller hubs in a folded callout, and up to five related groups (those sharing
  the most papers).

Each note has `type: concept-map` and a machine block; text you write outside the block is kept. A group that
goes away has its note removed, or moved to `_orphaned` when you wrote in it. Every hub note gains a line
`Map: [[Area]] › [[Group]]` under its labels.

## How it stays current

- **Every render** (the weekly run, `zotwise all`, `zotwise map place`) places new hubs in the group they share
  the most with, once that share reaches `map_place_min_share` (default 0.4). It never regroups. Hubs renamed by
  a merge keep their place under the new name.
- **A second pass by meaning** takes each hub that rule leaves unplaced. The hub's vector is the mean of its
  papers' cached Related vectors, a group's the mean of its placed hubs' vectors. The hub joins its most similar
  group when the cosine similarity reaches `map_place_min_similarity` and beats the next group by 0.02; otherwise
  it stays unplaced. Groups that exclude the hub are skipped, your groups are valid targets, and no group is made,
  renamed or redescribed. The pass reads only the embeddings cache: without `embedding_model`, or for a hub none of
  whose papers is embedded yet, it is skipped with one line, and no model is ever loaded during a render.
  `data/concept_map.yaml` records `placed_by: papers` or `meaning` for hubs placed this way; `zotwise map place
  --dry-run` lists each meaning placement with its group, similarity and the runner-up; `zotwise map status`
  counts them. The weekly note says `Map: N new hubs placed (M by meaning), K unplaced.`
- **A regroup** is your call. `zotwise map regroup` runs the grouping again and writes a proposal
  (`data/concept_map_proposal.md`): the groups kept, the new ones, those retired and the hubs that move. Your
  groups, pins and exclusions are carried over. `--accept` folds it in; `--reject` drops it. New groups from an
  accepted regroup are named by the next `zotwise map name`.
- **Naming** runs again only for unnamed groups. `zotwise map name --machine` renames every machine group,
  for example after a new skill version; your groups are never renamed.

## Commands

| Command | What it does | |
|---|---|---|
| `zotwise map build` | Group the hubs, name the groups, write the notes; on an existing map, fold the new grouping in | **model** |
| `zotwise map build --no-name`, `--dry-run` | The same without naming, or only the counts | |
| `zotwise map name` | Name the unnamed groups (`--machine`: every machine group) | **model** |
| `zotwise map name -n` | List the groups a naming run would send, the unplaced hubs offered and the model; starts no model and writes nothing | |
| `zotwise map name --try N` | Name the first N groups into a check file under `data/logs/map/`; the map is unchanged | **model** |
| `zotwise map place [--dry-run]` | Place new hubs and write the notes | |
| `zotwise map regroup` | Write a regroup proposal; `--accept` or `--reject` it | |
| `zotwise map status` | The map's counts | |

In the app, Concepts and hubs gives the hubs placed by meaning beside the unplaced count, and has Place new hubs
and Propose regroup, and History shows a waiting proposal with
Accept and Reject. Accept asks first and lists what changes.

## Settings

`map_dir`, `map_place_min_share`, `map_place_min_similarity`, `map_model`, `map_effort`, `map_refusal_models` and `[usage.map]`; see
[Configuration](../configuration.md).
