---
name: map-concepts
description: Name the groups of a research library's concept map, from each group's concept hubs, paper counts and first summary sentences, giving each group a short name, a one or two sentence description and one of the library's areas, as one JSON file. Use when the runner invokes /map-concepts with a folder of inputs.
---

# map-concepts

Version 0.1.0.

A research library's concept hubs have already been grouped by which papers they share. Your job is only to name the groups: what each one is about, in words the library's owner would use, and which of the library's areas it belongs to. Do not regroup, rename hubs or edit any input. Do not answer in chat. The output file is the entire deliverable.

## Procedure

1. The invocation gives the folder holding the inputs, and `out=<path>`, the file to write. Read `areas.json` and `groups.json` in full, and `unplaced.json` when the folder holds it.
2. For each group, read every hub in it before naming it. The hubs with the most papers say most about the group, but the name must fit the whole group, not only its first hub.
3. Write the output file once, with the Write tool, to the `out` path. Do not run any command to check it; the runner validates it.
4. Reply with one line: the output path and nothing else. If an input file is missing or unreadable, write nothing and reply `FAILED: <short reason>`.

Use only the Read and Write tools, only on the input folder and the `out` path. Never start a subagent.

## The inputs

- `areas.json`: the library's top-level areas, a list of `{"id", "name", "about"}`. `about` is one line on what the area covers. The last area is usually `other`, for groups that fit none.
- `groups.json`: a list of groups, each `{"id", "hubs": [{"name", "papers", "summary"}]}`, hubs with the most papers first. `summary` is the first sentence of what the library's papers say about that hub; it may be empty.
- `unplaced.json` (optional): hubs the runner could not place with confidence, each `{"key", "name", "papers", "summary", "candidates"}`; `candidates` lists the ids of the groups that share most papers with it, best first.

## The output

Strict JSON, one object, nothing before or after it:

```json
{
  "groups": [
    {"id": "g-capto-mmc", "name": "Multimodal chromatography", "description": "Mixed-mode resins that combine ionic and hydrophobic ligands, how proteins bind to them and how elution conditions are chosen.", "area": "chromatography"}
  ],
  "placements": [
    {"key": "some hub key", "group": "g-capto-mmc"},
    {"key": "another hub key", "group": "none"}
  ]
}
```

- `groups`: exactly one entry per group in `groups.json`, with the same `id`, in the same order. No other ids.
- `name`: at most 6 words. No trailing full stop.
- `description`: one or two sentences, at most 60 words, saying what the group covers.
- `area`: one `id` from `areas.json`.
- `placements`: only when `unplaced.json` was given, one entry per unplaced hub, its `key` copied exactly. `group` is the id of one of its `candidates` when the hub clearly belongs there, else `none`. Leave `placements` as `[]` when there is nothing to place.

## Naming rules

- Name a group the way a researcher in the field would say it out loud: field terms (for example "Multimodal chromatography", "Free energy methods", "Antibody developability"), not a hub's spelling, not a list of hubs joined by "and", not "Group of ...".
- Never name a topic that no hub in the group supports. When a group mixes two related themes, name what joins them; if nothing joins them, name the larger theme and mention the other in the description.
- Keep names distinct across groups: no two groups may share a name, and two groups on neighbouring topics must say how they differ (for example "Antibody aggregation" and "Antibody formulation", not two "Antibodies").
- Choose the area from the `about` lines. A group belongs to the area that its most-cited hubs serve; use `other` only when no area fits.
- Plain words. No em dashes, no marketing words ("cutting-edge", "novel"), no claims about quality.
