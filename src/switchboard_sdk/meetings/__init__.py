"""Agents attending Google Meet as silent notetakers, summoned from a call or by calendar invitation.

Experimental: exercised with fakes only (see the README and docs/meetings.md).
"""
from switchboard_sdk.meetings.bot import AttendeeClient, BotClient, BotError, BotInfo, sign, verified_payload
from switchboard_sdk.meetings.http import add_meet_routes
from switchboard_sdk.meetings.inviteallow import InviteAllow, address_key, domain_key
from switchboard_sdk.meetings.inviteauth import NotAuthorised, TrustHeader, authorise, parse_authentication_results
from switchboard_sdk.meetings.intake import InviteGate, InviteIntake
from switchboard_sdk.meetings.invites import Invite, InviteError, parse_calendar, read_invite, read_message
from switchboard_sdk.meetings.mailbox import MailboxError, MailboxPoller, imap_connector
from switchboard_sdk.meetings.manager import MeetError, MeetingManager, Persona, persona_files
from switchboard_sdk.meetings.meetcode import MeetCodeError, meeting_url, parse_meeting_code
from switchboard_sdk.meetings.schedule import MeetScheduler, Planned

__all__ = [
    "AttendeeClient", "BotClient", "BotError", "BotInfo", "Invite", "InviteAllow", "InviteError", "InviteGate",
    "InviteIntake", "MailboxError", "MailboxPoller", "MeetCodeError", "MeetError", "MeetScheduler", "MeetingManager",
    "NotAuthorised", "Persona", "Planned", "TrustHeader", "add_meet_routes", "address_key", "authorise",
    "domain_key", "imap_connector", "meeting_url", "parse_authentication_results", "parse_calendar",
    "parse_meeting_code", "persona_files", "read_invite", "read_message", "sign", "verified_payload",
]
