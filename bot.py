import json
import os
import re
import time
from pathlib import Path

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


def preview(before=None):
    resp = requests.get("https://t.me/s/GooalX", params={"before": before},
                        timeout=25)
    resp.raise_for_status()
    posts = {}
    for node in BeautifulSoup(resp.text, "html.parser").select("[data-post]"):
        match = re.fullmatch(r"GooalX/(\d+)", node["data-post"], re.I)
        if match:
            post = int(match[1])
            ids = {post}
            for item in node.select(".tgme_widget_message_grouped_layer[href]"):
                media = re.search(r"/GooalX/(\d+)(?:[?#]|$)", item["href"], re.I)
                if media:
                    ids.add(int(media[1]))
            posts[post] = sorted(ids)
    if not posts:
        raise ValueError("Public preview has no readable posts")
    return posts


def relay():
    posts = preview()
    cursor = state.get("cursor")
    if cursor is None:
        state["cursor"] = max(posts)
        save()
        return
    while min(posts) > cursor + 1:
        earlier = preview(min(posts))
        if min(earlier) >= min(posts):
            break
        posts.update(earlier)
    for post in sorted(key for key in posts if key > cursor):
        result = api("copyMessages", **state["target"], from_chat_id="@GooalX",
                     message_ids=posts[post])
        if len(result) != len(posts[post]):
            print("Telegram skipped unavailable media in post", post, flush=True)
        state["cursor"] = post
        save()


if __name__ == "__main__":
    username = api("getMe")["username"].lower()
    while True:
        try:
            bind()
            if "target" in state:
                relay()
        except requests.RequestException:
            print("Network error; retrying.", flush=True)
        except ValueError as err:
            print(str(err), flush=True)
        time.sleep(15)
