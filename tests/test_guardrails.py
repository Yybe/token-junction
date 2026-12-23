"""Pure functions, no running stack needed."""
import pytest

from tomato.guardrails import check_json, redact, redact_messages


@pytest.mark.parametrize("text, expected", [
    ("call 9876543210 now", "call [PHONE] now"),
    ("call +91 98765 43210.", "call [PHONE]."),
    ("call +91-9876543210", "call [PHONE]"),
    ("call 098765-43210", "call [PHONE]"),
    ("call 919876543210", "call [PHONE]"),
    ("call 987-654-3210", "call [PHONE]"),
    ("phone:9876543210,", "phone:[PHONE],"),
    ("mail asha.rao+x@mail.example.co.in!", "mail [EMAIL]!"),
    ("aadhaar 2345 6789 0123", "aadhaar [AADHAAR]"),
    ("aadhaar 2345-6789-0123", "aadhaar [AADHAAR]"),
    ("aadhaar 234567890123", "aadhaar [AADHAAR]"),
    ("aadhaar 1234 5678 9012", "aadhaar [AADHAAR]"),
    ("pan ABCDE1234F", "pan [PAN]"),
    ("pan abcde1234f ok", "pan [PAN] ok"),
    ("मेरा फोन ९८७६५४३२१० है", "मेरा फोन [PHONE] है"),
    ("मेरा नंबर 9876543210है", "मेरा नंबर [PHONE]है"),
    ("आधार २३४५ ६७८९ ०१२३", "आधार [AADHAAR]"),
])
def test_redacts(text, expected):
    assert redact(text) == expected


@pytest.mark.parametrize("text", [
    "Order TOM-1001 cost 1299 rupees on 2026-12-23",
    "card 4111 1111 1111 1111",
    "timestamp 1766500000000",
    "version 3.12.4 and 50 concurrent streams",
])
def test_leaves_ordinary_numbers_alone(text):
    assert redact(text) == text


def test_redacts_every_place_text_can_hide_in_messages():
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "I am 9876543210"},
                                     {"type": "image_url", "image_url": {"url": "data:abc"}}]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "1", "type": "function", "function": {"name": "f", "arguments": '{"mail": "a@b.co"}'}}]},
        {"role": "tool", "tool_call_id": "1", "content": "PAN ABCDE1234F"},
    ]
    clean, found = redact_messages(messages)
    assert found
    assert "9876543210" not in str(clean) and "a@b.co" not in str(clean) and "ABCDE1234F" not in str(clean)
    assert clean[0]["content"][1] == messages[0]["content"][1]
    assert messages[0]["content"][0]["text"] == "I am 9876543210", "the caller's list must not be modified"


SCHEMA = {"type": "object", "properties": {"age": {"type": "integer"}}, "required": ["age"]}


def test_check_json_accepts_fenced_json():
    assert check_json('```json\n{"age": 3}\n```', SCHEMA) == ('{"age": 3}', None)


@pytest.mark.parametrize("text", ["not json", '{"age": "three"}', "{}", ""])
def test_check_json_reports_what_is_wrong(text):
    _, error = check_json(text, SCHEMA)
    assert error
