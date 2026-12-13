"""The concept map: areas on top, groups in the middle, concept hubs as leaves, kept in data/concept_map.yaml
and rendered as index notes in the vault's map folder. Hub notes never move; the map only links to them."""

from .model import Area, ConceptMap, Group, MapError

__all__ = ["Area", "ConceptMap", "Group", "MapError"]
