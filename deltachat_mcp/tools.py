"""Tool operations against the ID-based Delta Chat core RPC."""

from deltachat2 import ChatlistFlag, Rpc, SpecialContactId


class ToolInputError(ValueError):
    """Tool argument error safe to return without its input values."""


def chat_id_from(params: dict) -> int:
    chat_id = params.get("chat_id")
    if type(chat_id) is not int or chat_id <= 0:
        raise ToolInputError("chat_id must be a positive integer")
    return chat_id


def contact_id_for_address(rpc: Rpc, account_id: int, address: str) -> int:
    # Match Core's address normalization, including mailto: and Unicode
    # lowercase. Case folding would also conflate addresses Core distinguishes.
    normalized = address.strip().lower().removeprefix("mailto:")
    if normalized.startswith("mailto:") or not rpc.check_email_validity(normalized):
        raise ToolInputError("Provide a valid email address")
    call = rpc.transport.call
    # Reserve self-address resolution for configured transports. The older
    # lookup-by-address RPC can pick one of several remote contact keys.
    if any(item["addr"].lower() == normalized for item in call("list_transports", account_id)):
        return SpecialContactId.SELF

    contacts = call("get_contacts", account_id, 0, normalized)
    contacts.extend(call("get_blocked_contacts", account_id))
    exact = {contact["id"]: contact for contact in contacts if contact["address"].lower() == normalized}
    if len(exact) > 1:
        raise ToolInputError("Multiple key contacts match this address. Choose a chat_id.")
    if exact:
        contact = next(iter(exact.values()))
        if contact["isBlocked"]:
            raise ToolInputError("The matching contact is blocked")
        return contact["id"]

    raise ToolInputError(
        "No encryption key is available for this address. "
        "Scan the contact's SecureJoin QR code in Delta Chat, then retry with the address or chat_id."
    )


def send_message(rpc: Rpc, account_id: int, params: dict) -> dict:
    text = params.get("text")
    if not isinstance(text, str) or not text:
        raise ToolInputError("text is required")
    address = params.get("addr")
    if params.get("chat_id") is not None:
        if address is not None:
            raise ToolInputError("Provide either addr or chat_id")
        chat_id = chat_id_from(params)
    elif isinstance(address, str) and address.strip():
        contact_id = contact_id_for_address(rpc, account_id, address)
        chat_id = rpc.create_chat_by_contact_id(account_id, contact_id)
    else:
        raise ToolInputError("Provide either addr or chat_id")
    message_id = rpc.misc_send_text_message(account_id, chat_id, text)
    return {"message_id": message_id, "chat_id": chat_id, "text": text}


def chat_ids(rpc: Rpc, account_id: int) -> list[int]:
    ids = rpc.get_chatlist_entries(
        account_id, ChatlistFlag.NO_SPECIALS, None, None
    ) + rpc.get_chatlist_entries(
        account_id, ChatlistFlag.NO_SPECIALS | ChatlistFlag.ARCHIVED_ONLY, None, None
    )
    return list(dict.fromkeys(ids))


def list_chats(rpc: Rpc, account_id: int, _: dict) -> dict:
    chats = []
    call = rpc.transport.call
    for chat_id in chat_ids(rpc, account_id):
        chat = call("get_full_chat_by_id", account_id, chat_id)
        if chat["isSelfTalk"] or chat["isDeviceChat"]:
            continue
        address = None
        if chat["chatType"] == "Single" and chat["contactIds"]:
            address = call("get_contact", account_id, chat["contactIds"][0])["address"]
        chats.append(
            {
                "id": chat["id"],
                "name": chat["name"] or address or "Unnamed",
                "addr": address,
                "is_group": chat["chatType"] == "Group",
                "unread_count": chat["freshMessageCounter"],
            }
        )
    return {"chats": chats}


def get_messages(rpc: Rpc, account_id: int, params: dict) -> dict:
    chat_id = chat_id_from(params)
    call = rpc.transport.call
    # Confirm the ID still names a chat before querying its message history.
    call("get_basic_chat_info", account_id, chat_id)
    ids = rpc.get_message_ids(account_id, chat_id, False, False)[-20:]
    messages = []
    for message_id in ids:
        message = call("get_message", account_id, message_id)
        messages.append(
            {
                "id": message["id"],
                "from": message["sender"]["address"],
                "text": message["text"],
                "timestamp": message["timestamp"],
                "is_outgoing": message["fromId"] == SpecialContactId.SELF,
                "is_encrypted": message.get("showPadlock"),
            }
        )
    return {"messages": messages}


def get_unread_count(rpc: Rpc, account_id: int, _: dict) -> dict:
    total = sum(rpc.get_fresh_msg_cnt(account_id, chat_id) for chat_id in chat_ids(rpc, account_id))
    return {"unread_count": total}
