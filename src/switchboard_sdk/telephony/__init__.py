"""Twilio: webhook signatures, TwiML helpers, call state, placing calls, and the turn-based flow.

The front door itself (``create_front_door``) is in ``switchboard_sdk.telephony.frontdoor``; it
is not imported here because it pulls in the voice-agent hand-off.
"""
from switchboard_sdk.telephony.calls import CallPlacer, CallRegistry, CallState, TwilioCallPlacer
from switchboard_sdk.telephony.signature import compute_signature, valid_signature
from switchboard_sdk.telephony.spoken import digits_from_speech, only_digits
from switchboard_sdk.telephony.turns import (
    add_turn_routes, clean_for_speech, redirect, say, speakable, spoken_name, twiml_response,
)

__all__ = [
    "CallPlacer", "CallRegistry", "CallState", "TwilioCallPlacer", "add_turn_routes", "clean_for_speech",
    "compute_signature", "digits_from_speech", "only_digits", "redirect", "say", "speakable", "spoken_name",
    "twiml_response", "valid_signature",
]
