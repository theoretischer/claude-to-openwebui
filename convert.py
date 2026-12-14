#!/usr/bin/env python3
"""
Konvertiert einen Claude-Conversations-Export (conversations.json)
in einzelne OpenWebUI-Chat-Dateien (eine Datei pro Conversation),
benannt nach dem Chat-Titel.

Nutzung:  python3 convert.py [eingang.json] [output_ordner]
"""

import json
import re
import sys
import uuid as uuidlib
from datetime import datetime
from pathlib import Path

SRC = Path(sys.argv[1] if len(sys.argv) > 1 else "conversations.json")
OUT = Path(sys.argv[2] if len(sys.argv) > 2 else "openwebui_imports")

# Platzhalter – OpenWebUI schreibt beim Import die eigene User-ID rein
USER_ID = "b9e2f562-c27f-48d4-b68f-a86b84ef6b10"
ROOT_PARENTS = (None, "", "00000000-0000-4000-8000-000000000000")


def epoch_ms(iso: str) -> int:
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return int(dt.timestamp() * 1000)


def epoch_s(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def sanitize(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]+', "_", name).strip(" .")
    return name or "unbenannt"


def extract_content(msg) -> str | None:
    """Liefert den anzuzeigenden Text einer Nachricht (oder None, wenn leer)."""
    parts = []
    for block in msg.get("content", []):
        btype = block.get("type")
        if btype == "text":
            t = block.get("text", "")
            if t:
                parts.append(t)
        elif btype == "injected_prompt_block" and block.get("prompt"):
            parts.append(block["prompt"])
        # thinking / tool_use / tool_result -> ignorieren

    text = "\n\n".join(p for p in parts if p).strip()

    # Anhänge (z.B. eingefügte .txt-Dateien) mitnehmen
    for att in msg.get("attachments", []):
        content = att.get("extracted_content")
        if content and content.strip():
            fname = att.get("file_name") or "anhang"
            text += f"\n\n--- {fname} ---\n{content.strip()}"

    # Bilder, auf die sich die Nachricht bezieht (im Claude-Export nur als
    # Referenz vorhanden) als Hinweis erwähnen
    for f in msg.get("files", []):
        if f.get("file_name") and not f.get("file_name") in (p for p in parts):
            text += f"\n\n[Anhang: {f['file_name']}]"

    return text or None


def build_chat(conv, used_titles: dict) -> dict:
    raw_msgs = conv["chat_messages"]
    by_id = {m["uuid"]: m for m in raw_msgs}

    # ---- 1) Nachrichten mit Inhalt auswählen -------------------------------
    included = {}  # uuid -> {role, content, ts}
    for m in raw_msgs:
        content = extract_content(m)
        if content is None:
            continue
        role = "user" if m["sender"] == "human" else "assistant"
        included[m["uuid"]] = {
            "role": role,
            "content": content,
            "ts": m.get("updated_at") or m["created_at"],
            "uuid": m["uuid"],
        }

    if not included:
        return None  # komplett leerer Chat

    # ---- 2) Parent-Bezieungen über übersprungene Nachrichten hinweg neu setzen
    def resolve_parent(m):
        parent = m.get("parent_message_uuid")
        seen = set()
        while parent not in ROOT_PARENTS:
            if parent in included or parent in seen or parent not in by_id:
                break
            seen.add(parent)
            parent = by_id[parent].get("parent_message_uuid")
        return parent if parent in included else None

    children = {}  # parent-uuid (oder None) -> [child-uuids]
    for m in included.values():
        p = resolve_parent(by_id[m["uuid"]])
        m["parent"] = p
        children.setdefault(p, []).append(m["uuid"])

    # Kinder in chronologischer Reihenfolge
    for kids in children.values():
        kids.sort(key=lambda u: included[u]["ts"])

    # Falls durch übersprungene Nachrichten ein Assistant-Text am Root
    # hängt (z.B. Bild-Upload ohne Begleittext), bleibt er als Start-Nachricht
    # stehen – OpenWebUI akzeptiert das.

    # ---- 3) currentId: Ende des "längsten/neuesten" Pfades -----------------
    current = None
    node = None
    while True:
        kids = children.get(node)
        if not kids:
            break
        # Ast mit der neuesten Gesamtzeit wählen
        node = max(kids, key=lambda u: included[u]["ts"])
        current = node

    # ---- 4) OpenWebUI-Struktur bauen ---------------------------------------
    messages = {}
    for u, m in included.items():
        entry = {
            "id": u,
            "user_id": USER_ID,
            "role": m["role"],
            "content": m["content"],
            "parentId": m["parent"],
            "childrenIds": [c for c in children.get(u, [])],
            "timestamp": epoch_s(m["ts"]),
        }
        if m["role"] == "user":
            entry["user"] = {"id": USER_ID, "name": "Chris"}
            entry["models"] = ["claude-import"]
        messages[u] = entry

    title = conv.get("name") or ""
    if not title:
        first_user = next(
            (m for m in included.values() if m["role"] == "user"), None
        )
        title = (first_user["content"][:60].strip() if first_user else "Unbenannt")
    title = re.sub(r"\s+", " ", title)

    created = conv["created_at"]
    updated = conv["updated_at"]
    chat_id = conv["uuid"]

    chat = {
        "id": chat_id,
        "title": title,
        "models": ["claude-import"],
        "timestamp": epoch_ms(created),
        "history": {"messages": messages, "currentId": current},
    }

    return {
        "id": chat_id,
        "user_id": USER_ID,
        "title": title,
        "chat": chat,
        "updated_at": epoch_s(updated),
        "created_at": epoch_s(created),
        "share_id": None,
        "archived": False,
        "pinned": False,
        "meta": {"tags": []},
        "folder_id": None,
    }


def main():
    data = json.loads(SRC.read_text(encoding="utf-8"))
    if isinstance(data, dict):  # anderes Export-Layout? Falls doch, auf listenwert prüfen
        data = [data]

    OUT.mkdir(parents=True, exist_ok=True)
    used_titles = {}

    for conv in data:
        chat = build_chat(conv, used_titles)
        if chat is None:
            print(f"SKIP (leer): {conv.get('name') or conv['uuid']}")
            continue

        base = sanitize(chat["title"])
        used_titles[base] = used_titles.get(base, 0) + 1
        if used_titles[base] > 1:
            base = f"{base} ({used_titles[base]})"

        out_path = OUT / f"{base}.json"
        out_path.write_text(
            json.dumps([chat], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        n = len(chat["chat"]["history"]["messages"])
        print(f"OK  {out_path}  ({n} Nachrichten)")

    print(f"\nFertig -> {OUT.resolve()}")


if __name__ == "__main__":
    main()