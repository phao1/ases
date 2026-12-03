"""Knowledge source adapters and the virtual context address space."""

from .address import Address, IndexProfile, PROFILES
from .graph import KnowledgeGraph
from .resolve import resolve
from .sources import Source, Unit

__all__ = ["Address", "IndexProfile", "KnowledgeGraph", "PROFILES", "Source", "Unit", "resolve"]
