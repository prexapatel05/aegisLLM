"""PII masking: a table of strings that should and should not match."""

from __future__ import annotations

import pytest

from aegis_gateway.pii import luhn_ok, mask_messages, mask_text

SHOULD_MASK = [
    # (input, expected output)
    ("mail me at john.doe@example.com please", "mail me at [EMAIL] please"),
    ("a.b+tag@sub.example.co.in", "[EMAIL]"),
    ("call +91 9876543210 now", "call [PHONE] now"),
    ("call +91-9876543210", "call [PHONE]"),
    ("call 9876543210", "call [PHONE]"),
    ("my PAN is ABCDE1234F.", "my PAN is [PAN]."),
    ("card 4111 1111 1111 1111 exp 12/29", "card [CARD] exp 12/29"),  # Visa test number
    ("card 4111-1111-1111-1111", "card [CARD]"),
    ("card 4111111111111111", "card [CARD]"),
    ("discover 6011 1111 1111 1117", "discover [CARD]"),  # starts 6: card wins over phone
    ("amex 378282246310005", "amex [CARD]"),  # 15 digits
    ("key sk-proj-abcdefghijklmnopqrstuvwx1234", "key [API_KEY]"),
    ("groq gsk_abcdefghijklmnopqrstuvwxyz12", "groq [API_KEY]"),
    ("google AIzaSyA1234567890abcdefghijklmnopqrstuv", "google [API_KEY]"),
    ("aws AKIAIOSFODNN7EXAMPLE", "aws [API_KEY]"),
    ("ours ak_live_" + "a" * 32, "ours [API_KEY]"),
    ("two: x@y.io and z@w.io", "two: [EMAIL] and [EMAIL]"),
]

SHOULD_NOT_MASK = [
    "card 4111 1111 1111 1112",  # fails Luhn
    "4111111111111112",  # fails Luhn, no separators
    "order 123456789012",  # 12 digits: too short for a card, starts with 1: not a phone
    "call 5876543210",  # Indian mobiles start with 6-9
    "98765432101",  # 11 digits: not a phone
    "abcde1234f",  # PAN is upper case
    "ABCDE12345",  # wrong PAN shape
    "sk-short",
    "task-force and risk-taking",
    "version 1.2.3, port 8080, year 2026",
    "user at example dot com",
    "AKIA123",  # too short
]


@pytest.mark.parametrize(("text", "expected"), SHOULD_MASK)
def test_masks(text: str, expected: str) -> None:
    assert mask_text(text) == expected


@pytest.mark.parametrize("text", SHOULD_NOT_MASK)
def test_leaves_alone(text: str) -> None:
    assert mask_text(text) == text


def test_luhn() -> None:
    assert luhn_ok("4111111111111111")
    assert luhn_ok("79927398713")
    assert not luhn_ok("4111111111111112")


def test_mask_messages_counts_and_does_not_mutate() -> None:
    messages = [
        {"role": "system", "content": "Support bot. Escalate to ops@corp.com."},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "I am 9876543210, card 4111 1111 1111 1111"},
                {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
            ],
        },
    ]
    original = repr(messages)
    masked, counts = mask_messages(messages)
    assert repr(messages) == original  # inputs untouched
    assert masked[0]["content"] == "Support bot. Escalate to [EMAIL]."
    assert masked[1]["content"][0]["text"] == "I am [PHONE], card [CARD]"
    assert masked[1]["content"][1] == messages[1]["content"][1]
    assert counts == {"email": 1, "phone": 1, "card": 1}


def test_two_prompts_differing_only_in_email_mask_identically() -> None:
    a = mask_text("Reset the password for alice@example.com")
    b = mask_text("Reset the password for bob@example.org")
    assert a == b  # documented side effect: they share a cache entry
