"""C1 multimodal input intake package (PDF drawings / multi-view / sketch / voice contract).

Public facade lives in :mod:`ais.intake.multimodal`; HTTP routes in
:mod:`ais.api_multimodal`.  Everything here is local, in-memory and zero-outbound.
"""

from ais.intake.errors import IntakeError
from ais.intake.multiview import MultiViewBundle, build_multi_view_bundle, normalize_view_role
from ais.intake.multimodal import CONTRACT_VERSION, intake_capabilities
from ais.intake.pdf_intake import (
    intake_pdf,
    parse_page_selection,
    probe_pdf_capabilities,
)
from ais.intake.sketch import SKETCH_NOTICE, preflight_sketch
from ais.intake.voice import VOICE_EVAL_DOC_REL_PATH, voice_capability_contract

__all__ = [
    "CONTRACT_VERSION",
    "IntakeError",
    "MultiViewBundle",
    "SKETCH_NOTICE",
    "VOICE_EVAL_DOC_REL_PATH",
    "build_multi_view_bundle",
    "intake_capabilities",
    "intake_pdf",
    "normalize_view_role",
    "parse_page_selection",
    "preflight_sketch",
    "probe_pdf_capabilities",
    "voice_capability_contract",
]
