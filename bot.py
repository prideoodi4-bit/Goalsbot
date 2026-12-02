import json
import os
import re
import time
from datetime import datetime
from queue import Queue, Empty
from threading import Thread
from urllib.parse import urlsplit
from pathlib import Path
from collections import deque
from contextlib import ExitStack
from tempfile import TemporaryFile

import requests
from bs4 import BeautifulSoup, NavigableString, Comment

token = os.environ["BOT_TOKEN"]
owner = int(os.environ["OWNER_ID"])
directory = Path(os.getenv("DATA_DIR", "data"))
directory.mkdir(parents=True, exist_ok=True)
path = directory / "state.json"
state = json.loads(path.read_text()) if path.exists() else {}


def save():
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(path)


# Both individual posts and album members count toward the group's send budget.
recent_sends = {}


def pace_group(chat_id, count):
    history = recent_sends.setdefault(chat_id, deque())
    while True:
        now = time.monotonic()
        while history and now - history[0] >= 60.1:
            history.popleft()
        delay = history[-1] + 1.1 - now if history else 0
        extra = len(history) + count - 20
        if extra > 0:
            delay = max(delay, history[extra - 1] + 60.1 - now)
        if delay <= 0:
            history.extend([now] * count)
            return
        time.sleep(delay)


def api(method, **params):
    # Never include the token-bearing request URL in logs.
    resp = requests.post(f"https://api.telegram.org/bot{token}/{method}",
                         json=params, timeout=35)
    body = resp.json()
    if not body.get("ok"):
        time.sleep(body.get("parameters", {}).get("retry_after", 0))
        raise ValueError(body.get("description", "Telegram API error"))
    return body["result"]


def bind():
    for update in api("getUpdates", offset=state.get("offset", 0),
                      allowed_updates=["message"]):
        msg = update.get("message", {})
        command = msg.get("text", "").strip().split("@", 1)
        if (command[0] == "/bind" and (len(command) == 1 or command[1].lower() == username)
                and msg.get("from", {}).get("id") == owner and msg.get("is_topic_message")):
            state["target"] = dict(chat_id=msg["chat"]["id"],
                                   message_thread_id=msg["message_thread_id"])
            api("sendMessage", **state["target"], text="تم ربط هذا القسم بأخبار GooalX.")
        state["offset"] = update["update_id"] + 1
        save()


def public_media(url):
    host = urlsplit(url).hostname or ""
    return url if url.startswith("https://") and (
        host == "t.me" or host.endswith((".telesco.pe", ".telegram-cdn.org", ".t.me"))
    ) else None


def media_items(node):
    items = []
    for element in node.select("video, .tgme_widget_message_photo_wrap"):
        if element.name == "video":
            source = element.select_one("source[src]")
            url = element.get("src") or (source.get("src") if source else "")
            kind = "video"
        else:
            match = re.search(r"""url\(\s*['"]?([^)'"]+)""", element.get("style", ""))
            url = match[1] if match else ""
            kind = "photo"
        if url and public_media(url) and (kind, url) not in items:
            items.append((kind, url))
    return items


def utf16_size(text):
    return len(text.encode("utf-16-le")) // 2


def read_caption(node):
    if not node:
        return "", []
    parts, entities = [], []
    offset = 0
    for leaf in node.descendants:
        if not isinstance(leaf, NavigableString) or isinstance(leaf, Comment):
            continue
        text = str(leaf)
        size = utf16_size(text)
        emoji = leaf.find_parent("tg-emoji")
        if emoji and size and emoji.get("emoji-id", "").isdigit():
            entities.append(dict(type="custom_emoji", offset=offset, length=size,
                                 custom_emoji_id=emoji["emoji-id"]))
        parts.append(text)
        offset += size
    raw = "".join(parts)
    skipped = utf16_size(raw[:len(raw) - len(raw.lstrip())])
    for entity in entities:
        entity["offset"] -= skipped
    return raw.strip(), entities


def caption_fields(text, entities, field):
    budget = len(text)
    if field == "caption" and budget > 1024:
        budget = 1023
    end = utf16_size(text[:budget])
    valid = [e for e in entities if 0 <= e["offset"] and e["offset"] + e["length"] <= end]
    payload = {field: text if budget == len(text) else text[:budget] + "…"}
    if valid:
        payload["entities" if field == "text" else "caption_entities"] = valid
    return payload


def with_emoji_fallback(send, entities):
    try:
        return send(entities)
    except ValueError as exc:
        detail = str(exc).lower().replace("_", " ")
        if not entities or not any(s in detail for s in ("emoji", "premium", "can't parse entities")):
            raise
        return send([])


def is_pin_notice(node):
    # Telegram service bubbles may include a thumbnail of the pinned post.
    wrapper = node.find_parent(class_="tgme_widget_message_wrap") or node
    classes = set(wrapper.get("class", [])) | set(node.get("class", []))
    if classes.intersection({"service", "tgme_widget_message_service", "service_message"}):
        return True
    return wrapper.select_one(".tgme_widget_message_service, .tgme_widget_message_service_text, .tgme_widget_message_action") is not None


def preview(session):
    resp = session.get("https://t.me/s/GooalX", timeout=(5, 12),
                       headers={"Cache-Control": "no-cache"})
    if resp.status_code == 429:
        wait = resp.headers.get("Retry-After", "")
        time.sleep(int(wait) if wait.isdigit() else 60)
    resp.raise_for_status()
    posts = {}
    for node in BeautifulSoup(resp.text, "html.parser").select("[data-post]"):
        match = re.fullmatch(r"GooalX/(\d+)", node["data-post"], re.I)
        if not match:
            continue
        stamp = node.select_one("a.tgme_widget_message_date time[datetime]")
        try:
            published_at = datetime.fromisoformat(stamp["datetime"].replace("Z", "+00:00")).timestamp() if stamp else None
        except ValueError:
            published_at = None
        if is_pin_notice(node):
            posts[int(match[1])] = "", [], None, [], published_at
            continue
        parent_id = None
        for quote in node.select(".tgme_widget_message_reply"):
            href = quote.get("href", "")
            parent = re.fullmatch(r"(?:https?://(?:t\.me|telegram\.me))?/(?:s/)?GooalX/(\d+)/?(?:[?#].*)?", href, re.I)
            if parent:
                parent_id = parent[1]
            quote.decompose()
        text_node = node.select_one(".tgme_widget_message_text")
        if text_node:
            for br in text_node.select("br"):
                br.replace_with("\n")
        caption, entities = read_caption(text_node)
        # Some preview variants render service actions as a plain sentence.
        notice = re.sub(r"[\u064b-\u065f]", "", " ".join(caption.split()))
        actor = r"(?:@?GooalX|عالم كرة القدم[^\n]{0,50}?|قناة كرة القدم|the channel)"
        if re.fullmatch(rf"(?:{actor} pinned (?:a |the )?(?:photo|video|message)|(?:قام(?:ت)? )?{actor} بتثبيت (?:صورة|فيديو|رسالة)|ثبت(?:ت)? {actor} (?:صورة|فيديو|رسالة))[.!]?", notice, re.I):
            posts[int(match[1])] = "", [], None, [], published_at
            continue
        posts[int(match[1])] = caption, media_items(node), parent_id, entities, published_at
    if not posts:
        raise ValueError("Public preview has no readable posts")
    return posts


def send_media(method, target, media):
    def parameters(parts):
        if method == "sendMediaGroup":
            return dict(target, media=parts)
        part = parts[0]
        params = dict(target, **{part["type"]: part["media"]}, caption=part["caption"])
        if "caption_entities" in part:
            params["caption_entities"] = part["caption_entities"]
        return params

    try:
        return api(method, **parameters(media))
    except ValueError as exc:
        if not any(term in str(exc).lower() for term in (
                "http url", "http content", "file identifier", "wrong type", "webpage", "failed to get")):
            raise
    # Some public CDN links work on Railway but Telegram cannot fetch them by URL.
    with ExitStack() as stack:
        files = {}
        parts = []
        for index, part in enumerate(media):
            key = f"file{index}"
            kind = part["type"]
            stream = stack.enter_context(TemporaryFile())
            with requests.get(part["media"], stream=True, timeout=45) as download:
                download.raise_for_status()
                for chunk in download.iter_content(262144):
                    stream.write(chunk)
                    if stream.tell() > 50_000_000:
                        raise ValueError("Media exceeds upload limit")
            stream.seek(0)
            ext, mime = ("mp4", "video/mp4") if kind == "video" else ("jpg", "image/jpeg")
            files[key] = (f"{key}.{ext}", stream, mime)
            parts.append(dict(part, media=f"attach://{key}"))
        params = parameters(parts)
        if "caption_entities" in params:
            params["caption_entities"] = json.dumps(params["caption_entities"])
        if "reply_parameters" in params:
            params["reply_parameters"] = json.dumps(params["reply_parameters"])
        if "media" in params:
            params["media"] = json.dumps(params["media"])
        response = requests.post(f"https://api.telegram.org/bot{token}/{method}",
                                 data=params, files=files, timeout=120).json()
        if not response.get("ok"):
            time.sleep(response.get("parameters", {}).get("retry_after", 0))
            raise ValueError(response.get("description", "Upload failed"))
        return response["result"]


def publish(caption, items, target, entities):
    if not items:
        result = api("sendMessage", **target, **caption_fields(caption, entities, "text"))
        return result["message_id"], "text"
    media = [{"type": kind, "media": url} for kind, url in items]
    # Telegram limits media captions to 1024 characters.
    media[0].update(caption_fields(caption, entities, "caption"))
    if len(media) > 1:
        result = send_media("sendMediaGroup", target, media)
        return result[0]["message_id"], "caption"
    kind, url = items[0]
    result = send_media("send" + kind.title(), target, media)
    return result["message_id"], "caption"


def relay(posts):
    copies = state.setdefault("copies", {})
    if not state.get("preview_started"):
        state.update(cursor=max(posts), preview_started=True)
        save()
    target = state["target"]
    destination = f"{target['chat_id']}/{target['message_thread_id']}"
    # Keep parent IDs after posts leave the preview, separately for each topic.
    parents = state.setdefault("reply_index", {}).setdefault(destination, {})
    initial_cursor = state["cursor"]
    for post, (caption, items, parent_id, entities, published_at) in sorted(posts.items(), key=lambda pair: (pair[0] <= initial_cursor, pair[0])):
        key = str(post)
        if post > state["cursor"]:
            if not caption and not items:
                state["cursor"] = post
                save()
                continue
            delivery = target.copy()
            if parent_id in parents:
                delivery["reply_parameters"] = {
                    "message_id": parents[parent_id],
                    "allow_sending_without_reply": True,
                }
            started = time.monotonic()
            pace_group(target["chat_id"], max(1, len(items)))
            mid, kind = with_emoji_fallback(lambda es: publish(caption, items, delivery, es), entities)
            print(f"post={post} publish_seconds={time.monotonic()-started:.1f}", flush=True)
            parents[key] = mid
            copies[key] = [state["target"]["chat_id"], mid, kind, caption, entities]
            state["cursor"] = post
            save()
        elif key in copies and (copies[key][3] != caption or (copies[key][4:] or [[]])[0] != entities):
            chat, mid, kind = copies[key][:3]
            if kind == "text" and not caption:
                continue
            try:
                method = "editMessageText" if kind == "text" else "editMessageCaption"
                with_emoji_fallback(lambda es: api(method, chat_id=chat, message_id=mid,
                                                   **caption_fields(caption, es, kind)), entities)
            except ValueError as exc:
                if "message is not modified" not in str(exc):
                    print("Edit failed for", post, str(exc), flush=True)
                    continue
            copies[key][3:] = [caption, entities]
            save()
    for key in set(copies) - {str(post) for post in posts}:
        del copies[key]
    save()


def collect(pages):
    last_seen = None
    with requests.Session() as session:
        while True:
            start = time.monotonic()
            try:
                posts = preview(session)
                for post, (_, _, _, _, timestamp) in posts.items():
                    if last_seen is not None and post > last_seen and timestamp:
                        print(f"post={post} source_to_preview_seconds={time.time()-timestamp:.1f}", flush=True)
                last_seen = max(posts)
                pages.put(posts)
            except (ValueError, requests.RequestException) as exc:
                print("Preview fetch failed:", type(exc).__name__, flush=True)
                time.sleep(4)
            time.sleep(max(0.2, 3 - (time.monotonic() - start)))


if __name__ == "__main__":
    username = api("getMe")["username"].lower()
    state["preview_started"] = False
    pages = Queue(maxsize=16)
    Thread(target=collect, args=(pages,), daemon=True).start()
    next_commands = 0
    pending = {}
    while True:
        if time.monotonic() >= next_commands:
            try:
                bind()
            except (ValueError, requests.RequestException) as exc:
                print("Command poll failed:", type(exc).__name__, flush=True)
            next_commands = time.monotonic() + 15
        try:
            pending.update(pages.get(timeout=1))
            while not pages.empty():
                pending.update(pages.get_nowait())
        except Empty:
            pass
        if not pending:
            continue
        try:
            if "target" in state:
                relay(pending)
            pending.clear()
        except (requests.RequestException, ValueError) as exc:
            print("Delivery failed:", type(exc).__name__, str(exc) if isinstance(exc, ValueError) else "", flush=True)
            time.sleep(3)
