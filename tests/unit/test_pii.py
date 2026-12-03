"""PII scrubber (design §2.3 #3, §11.4 "Safety"). Synthetic values only."""

from __future__ import annotations

import httpx

from envirodata_mcp.safety.pii import REDACTED_EMAIL, PiiScrubber, redact_emails
from tests.conftest import ORIGIN


def test_drops_pii_keys_case_insensitively_at_any_depth():
    s = PiiScrubber(salt=b"fixed")
    data = {
        "id": 3,
        "Email": "a@example.invalid",
        "contact": {"phone_number": "555-0100", "FAX": "555-0101", "Address_Line1": "1 Synthetic Rd",
                    "zip_code": "00000", "First_Name": "Ann", "last_name": "Example", "note": "keep"},
        "people": [{"email_address": "x@example.invalid", "owner_email": "y@example.invalid", "role": "viewer"}],
        "title": "Synthetic project",
    }
    assert s.scrub(data) == {"id": 3, "contact": {"note": "keep"}, "people": [{"role": "viewer"}],
                             "title": "Synthetic project"}


def test_identity_keys_get_stable_placeholders():
    s = PiiScrubber(salt=b"fixed")
    out = s.scrub([{"owner": "alice"}, {"submitted_by": "bob"}, {"created_by": "ALICE "}, {"uploaded_by": "carol"},
                   {"username": "bob"}, {"organization": "Synthetic Org"}])
    assert [list(d.values())[0] for d in out] == ["[user-1]", "[user-2]", "[user-1]", "[user-3]", "[user-2]",
                                                  "[org-1]"]
    # Stable for the life of the process (the same scrubber instance).
    assert s.scrub({"owner": "carol"}) == {"owner": "[user-3]"}


def test_current_user_becomes_you():
    s = PiiScrubber()
    s.set_current_user(42, ["test-user"])
    assert s.scrub({"owner": "Test-User"}) == {"owner": "you"}
    assert s.scrub({"created_by": 42}) == {"created_by": "you"}
    assert s.scrub({"user": {"id": 42, "username": "other-name", "email": "someone@example.invalid"}}) == \
        {"user": "you"}
    assert s.scrub({"user": {"id": "42"}}) == {"user": "you"}
    assert s.scrub({"owner": "someone-else"}) == {"owner": "[user-1]"}
    # Organisations live in their own placeholder space and are never "you".
    assert s.scrub({"organization": {"id": 42, "name": "Synthetic Org"}}) == {"organization": "[org-1]"}
    assert s.scrub({"organization": "test-user"}) == {"organization": "[org-2]"}


def test_nested_identity_objects_are_replaced_whole_and_linked_by_id_and_name():
    s = PiiScrubber()
    s.set_current_user(1, ["test-user"])
    out = s.scrub({"project": {"id": 9, "user": {"id": 7, "username": "other-user", "email": "o@example.invalid",
                                                 "roles": ["user"]},
                               "revisions": [{"submitted_by": 7}, {"submitted_by": "other-user"},
                                             {"submitted_by": None}]}})
    assert out == {"project": {"id": 9, "user": "[user-1]",
                               "revisions": [{"submitted_by": "[user-1]"}, {"submitted_by": "[user-1]"},
                                             {"submitted_by": None}]}}


def test_identity_lists_and_odd_values():
    s = PiiScrubber()
    assert s.scrub({"owner": ["a-user", "b-user"]}) == {"owner": ["[user-1]", "[user-2]"]}
    assert s.scrub({"owner": 3.5}) == {"owner": "[user]"}
    assert s.scrub({"owner": {}}) == {"owner": "[user]"}
    assert s.scrub({"owner": ""}) == {"owner": ""}
    assert s.scrub({"owner": True}) == {"owner": True}


def test_non_identity_id_keys_are_kept():
    s = PiiScrubber()
    assert s.scrub({"user_id": 42, "owner_id": 7, "file_id": 3}) == {"user_id": 42, "owner_id": 7, "file_id": 3}


def test_email_shaped_substrings_are_redacted_everywhere():
    s = PiiScrubber()
    out = s.scrub({"description": "Contact jane.doe+x@example.invalid or BOB@Sub.Example.Invalid today",
                   "a@example.invalid": 1, "list": ["c@example.invalid"], "n": 5, "none": None})
    assert out == {"description": f"Contact {REDACTED_EMAIL} or {REDACTED_EMAIL} today",
                   REDACTED_EMAIL: 1, "list": [REDACTED_EMAIL], "n": 5, "none": None}
    assert redact_emails("no at sign here") == "no at sign here"
    assert redact_emails("50 @ 3 per unit") == "50 @ 3 per unit"


def test_username_is_never_stored_in_clear():
    s = PiiScrubber()
    s.set_current_user(5, ["test-user"])
    s.scrub({"owner": "other-user"})
    state = repr(vars(s))
    assert "test-user" not in state and "other-user" not in state


def test_salt_is_random_per_process_instance():
    assert PiiScrubber().hash_name("test-user") != PiiScrubber().hash_name("test-user")


async def test_public_attribute_rows_are_not_scrubbed(state, router):
    # Public rows are the data (design §2.3 #4): the anonymous client returns them unchanged.
    row = {"id": 1, "email": "facility@example.invalid", "owner": "Synthetic Owner LLC", "address": "1 Fake St"}
    router.get(f"{ORIGIN}/ogc/layers").mock(return_value=httpx.Response(200, json={"rows": [row]}))
    assert await state.client.get_json("/ogc/layers") == {"rows": [row]}
