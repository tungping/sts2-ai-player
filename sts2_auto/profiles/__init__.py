"""
Character profile dispatcher for Slay the Spire 2.
"""

from typing import Optional, Dict
from .base_profile import CharacterProfile
from .ironclad import IroncladProfile
from .silent import SilentProfile
from .defect import DefectProfile
from .necrobinder import NecrobinderProfile
from .regent import RegentProfile
from .fool import FoolProfile

_PROFILES: Dict[str, CharacterProfile] = {
    "IRONCLAD": IroncladProfile(),
    "SILENT": SilentProfile(),
    "DEFECT": DefectProfile(),
    "NECROBINDER": NecrobinderProfile(),
    "REGENT": RegentProfile(),
    "FOOL": FoolProfile(),
}

_DEFAULT_PROFILE = CharacterProfile()


def get_profile(character: Optional[str] = None) -> CharacterProfile:
    if not character:
        return _DEFAULT_PROFILE
    from ..adaptive import normalize_char_key
    key = normalize_char_key(character)
    return _PROFILES.get(key, _DEFAULT_PROFILE)


__all__ = [
    "CharacterProfile",
    "IroncladProfile",
    "SilentProfile",
    "DefectProfile",
    "NecrobinderProfile",
    "RegentProfile",
    "FoolProfile",
    "get_profile",
]
