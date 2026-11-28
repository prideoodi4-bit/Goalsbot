import json
import os
import re
import time
from urllib.parse import urlsplit
from pathlib import Path
from collections import deque
from contextlib import ExitStack
from tempfile import TemporaryFile

import requests
from bs4 import BeautifulSoup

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


def preview():
    resp = requests.get("https://t.me/s/GooalX", timeout=25)
    if resp.status_code == 429:
        wait = resp.headers.get("Retry-After", "")
        time.sleep(int(wait) if wait.isdigit() else 60)
    resp.raise_for_status()
    posts = {}
    for node in BeautifulSoup(resp.text, "html.parser").select("[data-post]"):
        match = re.fullmatch(r"GooalX/(\d+)", node["data-post"], re.I)
        if not match:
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
        caption = text_node.get_text().strip() if text_node else ""
        posts[int(match[1])] = caption, media_items(node), parent_id
    if not posts:
        raise ValueError("Public preview has no readable posts")
    return posts


def send_media(method, target, media):
    def parameters(parts):
        if method == "sendMediaGroup":
            return dict(target, media=parts)
        part = parts[0]
        return dict(target, **{part["type"]: part["media"]}, caption=part["caption"])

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


def publish(caption, items, target):
    if not items:
        result = api("sendMessage", **target, text=caption)
        return result["message_id"], "text"
    media = [{"type": kind, "media": url} for kind, url in items]
    # Telegram limits media captions to 1024 characters.
    media[0]["caption"] = caption if len(caption) <= 1024 else caption[:1023] + "…"
    if len(media) > 1:
        result = send_media("sendMediaGroup", target, media)
        return result[0]["message_id"], "caption"
    kind, url = items[0]
    result = send_media("send" + kind.title(), target, media)
    return result["message_id"], "caption"


def relay():
    posts = preview()
    copies = state.setdefault("copies", {})
    if not state.get("preview_started"):
        state.update(cursor=max(posts), preview_started=True)
        save()
    target = state["target"]
    destination = f"{target['chat_id']}/{target['message_thread_id']}"
    # Keep parent IDs after posts leave the preview, separately for each topic.
    parents = state.setdefault("reply_index", {}).setdefault(destination, {})
    for post, (caption, items, parent_id) in sorted(posts.items()):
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
            pace_group(target["chat_id"], max(1, len(items)))
            mid, kind = publish(caption, items, delivery)
            parents[key] = mid
            copies[key] = [state["target"]["chat_id"], mid, kind, caption]
            state["cursor"] = post
            save()
        elif key in copies and copies[key][3] != caption:
            chat, mid, kind, old = copies[key]
            if kind == "text" and not caption:
                continue
            try:
                if kind == "text":
                    api("editMessageText", chat_id=chat, message_id=mid,
                        text=caption)
                else:
                    api("editMessageCaption", chat_id=chat, message_id=mid,
                        caption=caption if len(caption) <= 1024 else caption[:1023] + "…")
            except ValueError as exc:
                if "message is not modified" not in str(exc):
                    print("Edit failed for", post, str(exc), flush=True)
                    continue
            copies[key][3] = caption
            save()
    for key in set(copies) - {str(post) for post in posts}:
        del copies[key]
    save()


if __name__ == "__main__":
    username = api("getMe")["username"].lower()
    state["preview_started"] = False
    while True:
        try:
            bind()
            if "target" in state:
                relay()
        except requests.RequestException:
            print("Network error; retrying.", flush=True)
        except ValueError as err:
            print(str(err), flush=True)
        time.sleep(5)
