"""A keyword safety net that runs before the model, so an emergency gets the emergency number
even if the model is slow or down. The model has the same rule in its prompt; this is a backstop.

Matching is deliberately broad (English plus common romanised and native-script phrases).
A false alarm costs one extra line and a staff alert; a miss costs much more.
"""

import re

EMERGENCY_PATTERNS = [
    # English
    r"chest pain", r"heart attack", r"can'?t breathe", r"cannot breathe", r"not breathing",
    r"breathing (difficulty|problem|trouble)", r"difficulty (in )?breathing", r"unconscious",
    r"fainted", r"collapsed", r"stroke", r"seizure", r"heavy bleeding",
    r"bleeding (a lot|heavily)", r"accident", r"poison", r"overdose", r"snake ?bite",
    r"suicid", r"kill (my|him|her)self", r"end my life",
    # Hindi
    r"सीने में दर्द", r"सांस नहीं", r"बेहोश", r"दिल का दौरा", r"seene me dard", r"saans nahi",
    # Malayalam
    r"നെഞ്ചുവേദന", r"നെഞ്ച് വേദന", r"ശ്വാസം കിട്ടുന്നില്ല", r"ബോധം പോയി", r"nenju ?vedana",
    # Tamil
    r"நெஞ்சு வலி", r"மூச்சு விட முடியவில்லை", r"மயக்கம்",
    # Kannada
    r"ಎದೆ ನೋವು", r"ಉಸಿರಾಟದ ತೊಂದರೆ",
    # Telugu
    r"ఛాతీ నొప్పి", r"ఊపిరి ఆడటం లేదు",
]

SELF_HARM_PATTERNS = [r"suicid", r"kill (my|him|her)self", r"end my life", r"आत्महत्या", r"ആത്മഹത്യ"]

_EMERGENCY_RE = re.compile("|".join(EMERGENCY_PATTERNS), re.IGNORECASE)
_SELF_HARM_RE = re.compile("|".join(SELF_HARM_PATTERNS), re.IGNORECASE)


def is_emergency(text: str) -> bool:
    return bool(_EMERGENCY_RE.search(text))


def emergency_message(emergency_number: str, text: str) -> str:
    msg = (
        f"If this is an emergency, please call {emergency_number} now or go to the nearest "
        "emergency department. I have alerted our staff."
    )
    if _SELF_HARM_RE.search(text):
        msg += " You can also talk to someone right now at the Tele-MANAS helpline: 14416 (free, 24x7)."
    return msg
