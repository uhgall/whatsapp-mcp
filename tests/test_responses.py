"""Contract checks for the documented examples and the server-side text renderers."""

import copy
import json
from pathlib import Path

from whatsapp_mcp.renderers import RENDERERS, get_messages, list_chats, search_messages


def _samples():
    html = (Path(__file__).parents[1] / "docs/2026-12-20-response-preview.html").read_text()
    examples, _ = json.JSONDecoder().raw_decode(html.split("const samples=", 1)[1])
    return {case["name"]: case for case in examples}


def test_documented_outputs_are_exact_and_pure():
    examples = _samples()
    assert examples.keys() == RENDERERS.keys()
    for name, example in examples.items():
        source = copy.deepcopy(example["source"])
        assert RENDERERS[name](source) == example["agent"]
        assert source == example["source"]


def test_directory_disambiguates_senders_and_omits_missing_ids():
    data = _samples()["list_chats"]["source"]
    columns = data["columns"]
    chat = data["rows"][0]
    chat[columns.index("name")] = 'Weekend "Trip"\n🚗'
    chat[columns.index("members")] = ["Alex", "Unknown", "Alex"]
    chat[columns.index("member_jids")] = ["1001@lid", None, "1003@lid"]
    chat[columns.index("more_members")] = 12
    text = list_chats(data)
    assert 'Group chat name: "Weekend \\"Trip\\" 🚗" · chat_id=7' in text
    assert "Alex (1001@lid), Unknown, Alex (1003@lid) (+12 more)" in text
    assert "#81 Alex (1001@lid)" in text
    assert "#83 Sam (1003@lid):" in text
    assert "None" not in text


def test_full_transcript_preserves_context_and_missing_file_status():
    data = _samples()["get_messages"]["source"]
    first, reply, image, last = data["messages"]
    first["text"] = "Full " + ("字" * 800) + "\n<pre>🙂</pre>"
    image["starred"] = True
    image["sender_name"] = "Alex"
    image["media"]["downloaded"] = False
    last.update(message_type="document", media={"downloaded": False, "title": "Bill.pdf"})
    data["has_more"] = True
    data["offset"] = 4
    text = get_messages(data)
    assert "字" * 800 + "\n  <pre>🙂</pre>" in text
    assert "#82 Me: Yes  [reply to #81]" in text
    assert "#83 Alex (1003@lid): Here’s the map.  [★]" in text
    assert 'Attached: Photo of: "A map of Willow Park' in text
    assert "(short digest) · thumbnail only" in text
    assert "#84 Alex (1001@lid):" in text
    assert "Bill.pdf\n  Attached: Document · not downloaded" in text
    assert text.count("WhatsApp Desktop") == 1
    assert "next_offset=8" in text


def test_search_keeps_noncontiguous_hits_in_ranked_order_and_archive_evidence():
    data = _samples()["search_messages"]["source"]
    data["sort"] = "relevance"
    data["messages"].insert(1, {
        **data["messages"][0], "message_id": 90, "chat_name": "Other", "chat_id": 9,
        "chat_jid": "900@g.us", "message_type": "document", "text": "documents.zip",
        "media": {"zip_members": [{"path": "photos/menu.jpg", "digest": "Lunch", "digest_detail": "Cafe by lake"}]},
    })
    text = search_messages(data)
    assert text.index("#84") < text.index("#90") < text.index("#83")
    assert "relevance" in text and text.count("chat_id=7") == 2
    assert "ZIP photos/menu.jpg — Lunch — Cafe by lake" in text
    assert "Follow the north path to the lake" in text
    assert "1000007@g.us" in text and "900@g.us" in text
