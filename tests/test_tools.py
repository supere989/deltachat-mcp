from unittest.mock import Mock, call

import pytest
from deltachat2 import SpecialContactId

from deltachat_mcp.tools import ToolInputError, get_messages, send_message


def send_rpc(**responses):
    rpc = Mock()
    rpc.check_email_validity.return_value = True
    rpc.create_chat_by_contact_id.return_value = 7
    rpc.misc_send_text_message.return_value = 17
    values = {
        "get_contacts": [],
        "get_blocked_contacts": [],
        "list_transports": [],
        **responses,
    }
    rpc.transport.call.side_effect = lambda method, *args: values[method].copy()
    return rpc


def contact(contact_id, address="test@example.com", *, blocked=False):
    return {"id": contact_id, "address": address, "isBlocked": blocked}


def test_send_message_validation():
    rpc = Mock()
    with pytest.raises(ToolInputError, match="text is required"):
        send_message(rpc, 2, {"text": ""})
    assert not rpc.mock_calls


@pytest.mark.parametrize("params", [{"chat_id": 7}, {"addr": "  Mailto:TEST@example.com  "}])
def test_send_operation_uses_account_and_chat_ids(params):
    rpc = send_rpc(get_contacts=[contact(4), contact(8, "not-test@example.com")])

    result = send_message(rpc, 2, {**params, "text": "test message"})

    if "addr" in params:
        assert call("get_contacts", 2, 0, "test@example.com") in rpc.transport.call.call_args_list
        rpc.create_chat_by_contact_id.assert_called_once_with(2, 4)
    else:
        rpc.transport.call.assert_not_called()
        rpc.create_chat_by_contact_id.assert_not_called()
    rpc.misc_send_text_message.assert_called_once_with(2, 7, "test message")
    assert result == {"message_id": 17, "chat_id": 7, "text": "test message"}


def test_own_address_uses_saved_messages_under_encryption_policy():
    rpc = send_rpc(list_transports=[{"addr": "alias@example.com"}])

    send_message(rpc, 2, {"addr": "  Alias@example.com  ", "text": "private note"})

    rpc.transport.call.assert_called_once_with("list_transports", 2)
    rpc.create_chat_by_contact_id.assert_called_once_with(2, SpecialContactId.SELF)
    rpc.misc_send_text_message.assert_called_once_with(2, 7, "private note")


@pytest.mark.parametrize("addr", ["not-an-address", "mailto:mailto:test@example.com"])
def test_invalid_address_is_rejected_before_contact_lookup(addr):
    rpc = send_rpc()
    rpc.check_email_validity.return_value = False
    with pytest.raises(ToolInputError, match="valid email address"):
        send_message(rpc, 2, {"addr": addr, "text": "test"})
    rpc.transport.call.assert_not_called()
    rpc.misc_send_text_message.assert_not_called()


@pytest.mark.parametrize(
    ("contacts", "blocked", "error"),
    [
        ([contact(11), contact(12)], [], "Multiple key contacts"),
        ([contact(11)], [contact(12, blocked=True)], "Multiple key contacts"),
        ([], [contact(11, blocked=True)], "is blocked"),
        ([], [], "Scan the contact's SecureJoin QR code"),
    ],
)
def test_unsafe_contact_selection_does_not_send(contacts, blocked, error):
    rpc = send_rpc(get_contacts=contacts, get_blocked_contacts=blocked)
    with pytest.raises(ToolInputError, match=error):
        send_message(rpc, 2, {"addr": "test@example.com", "text": "test"})
    rpc.create_chat_by_contact_id.assert_not_called()
    rpc.misc_send_text_message.assert_not_called()


def test_historical_message_does_not_infer_encryption():
    rpc = Mock()
    rpc.get_message_ids.return_value = [41]
    rpc.transport.call.side_effect = [
        {},
        {"id": 41, "text": "history", "timestamp": 123, "fromId": 17,
         "sender": {"address": "test@example.com"}},
    ]

    assert get_messages(rpc, 2, {"chat_id": 7}) == {"messages": [{
        "id": 41, "from": "test@example.com", "text": "history", "timestamp": 123,
        "is_outgoing": False, "is_encrypted": None,
    }]}
