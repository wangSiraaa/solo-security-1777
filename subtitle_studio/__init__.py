"""Restricted declarative grid-font importer and safe subtitle compositor."""

from .errors import (
    BudgetExceeded,
    CanvasOverflow,
    CycleDetected,
    InspectionMismatchError,
    MaterialUnavailableError,
    MountingError,
    MountingSearchError,
    PackageFormatError,
    PackageQuotaError,
    StaleAdmissionError,
    StudioError,
)
from .studio import FontStudio
from .mounting import MountingWorkbench, Piece, Placement, Seams, explain_candidate

# Descriptive aliases for integrators looking for an importer/compositor.
FontImporter = FontStudio
SubtitleCompositor = FontStudio
from .profiles import LayoutProfile, MachinePolicy

__all__ = [
    "FontStudio",
    "FontImporter",
    "SubtitleCompositor",
    "LayoutProfile",
    "MachinePolicy",
    "StudioError",
    "PackageFormatError",
    "PackageQuotaError",
    "StaleAdmissionError",
    "BudgetExceeded",
    "CanvasOverflow",
    "CycleDetected",
    "MountingWorkbench",
    "MountingError",
    "InspectionMismatchError",
    "MaterialUnavailableError",
    "MountingSearchError",
    "Piece",
    "Placement",
    "Seams",
    "explain_candidate",
]

__version__ = "1.0.0"
