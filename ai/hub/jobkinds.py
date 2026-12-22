"""What each job type needs before the worker runs it, and what to do with the result.

The server talks to the services; the PC worker only talks to its own Ollama.
"""
import base64
import datetime
import re
from urllib.parse import quote

import requests

import engine as E

CAPTION_PROMPT = ("Write one concise, factual description of the visible photo. Do not guess "
                  "identities, locations, or events that are not clearly visible.")


def night_settings(account_id):
    saved = E.account_kv_get(account_id, "immich_night", {}) or {}
    return {"enabled": False, "days": 2, "max": 100, "since": None, **saved}


def save_night_settings(account_id, settings):
    E.account_kv_set(account_id, "immich_night", settings)


def _immich(payload):
    config = E.get_services(payload["account_id"]).get("immich") or {}
    if not config.get("api_key"):
        raise RuntimeError("Immich is not connected.")
    return (config["url"].rstrip("/") + "/api", {"x-api-key": config["api_key"]},
            quote(payload["asset_id"], safe=""))


def _checked(response, permission):
    if response.status_code in (401, 403):
        raise RuntimeError(f"Immich refused. The API key needs the {permission} permission.")
    return E.check_service_response(response)


def _description(base, headers, asset_id):
    response = requests.get(f"{base}/assets/{asset_id}", headers=headers, timeout=(5, 20),
                            allow_redirects=False)
    asset = _checked(response, "asset.read").json()
    return str((asset.get("exifInfo") or {}).get("description") or "").strip()


def new_photos(config, since):
    """Yield photos uploaded after `since` that have no description."""
    url = config["url"].rstrip("/") + "/api/search/metadata"
    start = datetime.datetime.fromtimestamp(since, datetime.timezone.utc).isoformat()
    body = {"createdAfter": start.replace("+00:00", "Z"), "type": "IMAGE", "withExif": True, "size": 250}
    page = {"page": 1}
    while page:
        response = requests.post(url, headers={"x-api-key": config["api_key"]}, json={**body, **page},
                                 timeout=(5, 60), allow_redirects=False)
        assets = _checked(response, "asset.read").json()["assets"]
        for asset in assets["items"]:
            if not str((asset.get("exifInfo") or {}).get("description") or "").strip():
                yield asset
        if assets.get("nextPage"):
            page = {"page": int(assets["nextPage"])}
        elif assets.get("nextCursor"):
            page = {"cursor": assets["nextCursor"]}
        else:
            page = None


def prepare(job_type, payload):
    """Return (worker job type, worker payload, result if there is nothing to do)."""
    if job_type == "dummy":
        return job_type, payload, None
    if job_type == "ask":
        return "ollama", {"model": E.TEXT_MODEL, "prompt": str(payload["prompt"]), "images": []}, None
    if job_type == "task":
        return "ollama", _task_request(payload), None
    if job_type == "linkding_tag":
        return _tag_request(payload)
    base, headers, asset_id = _immich(payload)
    if _description(base, headers, asset_id):
        return None, None, "Skipped: it already has a description."
    response = requests.get(f"{base}/assets/{asset_id}/thumbnail", headers=headers,
                            params={"size": "preview"}, timeout=(5, 20), allow_redirects=False)
    _checked(response, "asset.view")
    if not response.headers.get("Content-Type", "").startswith("image/"):
        raise RuntimeError("Immich did not return an image preview.")
    image = base64.b64encode(response.content).decode()
    return "ollama", {"model": E.VISION_MODEL, "prompt": CAPTION_PROMPT, "images": [image]}, None


def apply(job_type, payload, result):
    """Act on the worker's result and return what to show in the queue."""
    if job_type == "task":
        return _deliver(payload, str(result or "").strip())
    if job_type == "linkding_tag":
        return _save_tags(payload, str(result or ""))
    if job_type != "immich_describe":
        return result
    text = str(result or "").strip()[:2000]
    if not text:
        raise RuntimeError("The model returned an empty description.")
    base, headers, asset_id = _immich(payload)
    # The person may have written their own while the job waited.
    if _description(base, headers, asset_id):
        return "Skipped: it already has a description."
    response = requests.put(f"{base}/assets/{asset_id}", headers=headers, json={"description": text},
                            timeout=(5, 20), allow_redirects=False)
    _checked(response, "asset.update")
    return text


# ---------- scheduled tasks: Home Assistant, Nextcloud, Trilium ----------
def _task_request(payload):
    configured = E.get_services(payload["account_id"])
    note, sources = payload["note"], []
    for url in payload.get("urls", []):
        sources.append(E.source_from_url(url, lambda _message: None))
    for file in payload.get("files", []):
        try:
            content = base64.b64decode(file["data"], validate=True)
        except (KeyError, ValueError) as error:
            raise RuntimeError("A queued attachment could not be decoded.") from error
        sources.append(E.source_from_file(file.get("name", "attachment"), content))
    for service in payload.get("services", []):
        config = configured.get(service) or {}
        if not config.get("url"):
            raise RuntimeError(f"{E.service_label(service)} is not connected.")
        if service == "homeassistant":
            sources.append(E.source_from_homeassistant(config, note))
        elif service == "nextcloud":
            sources.extend(E.source_from_nextcloud(config, payload["nextcloud_path"]))
        elif service == "trilium":
            sources.extend(E.source_from_trilium(config, payload.get("trilium_query") or note))
        elif service == "immich":
            source = E.source_from_immich(config, note)
            sources.append(source)
    prompt = E.build_prompt({"instruction": payload["instruction"]}, note, sources)
    images = [image for source in sources for image in source.get("images", [])][:12]
    return {"model": E.VISION_MODEL if images else E.TEXT_MODEL,
            "prompt": prompt, "images": images, "num_ctx": 16384}


def _deliver(payload, text):
    if not text:
        raise RuntimeError("The model returned an empty result.")
    account_id, title = payload["account_id"], payload["title"]
    configured = E.get_services(account_id)
    senders = {"homeassistant": E.deliver_to_homeassistant, "nextcloud": E.deliver_to_nextcloud,
               "trilium": E.deliver_to_trilium}
    sent, errors = 0, []
    for name in payload["destinations"]:
        try:
            senders[name](configured[name], title, text)
            sent += 1
        except Exception as e:
            errors.append(f"{E.service_label(name)}: {e}")
    if payload["email"]:
        try:
            E.send_email(title, text, E.text_as_html(text), account_id=account_id)
            sent += 1
        except Exception as e:
            errors.append(f"Email: {e}")
    if errors and not sent:
        # Nothing arrived, so a retry cannot create duplicates.
        raise RuntimeError("Delivery failed: " + "; ".join(errors))
    return ("Delivery failed: " + "; ".join(errors) + "\n\n" if errors else "") + text


# ---------- Linkding bookmark tags ----------
def linkding_settings(account_id):
    saved = E.account_kv_get(account_id, "linkding", {}) or {}
    return {"url": "", "token": "", "enabled": False, **saved}


def _linkding(account_id, method, path, **kwargs):
    config = linkding_settings(account_id)
    if not config["url"] or not config["token"]:
        raise RuntimeError("Linkding is not connected.")
    response = requests.request(method, config["url"] + "/api/" + path,
                                headers={"Authorization": "Token " + config["token"]},
                                timeout=(5, 30), allow_redirects=False, **kwargs)
    return E.check_service_response(response).json()


def untagged_bookmarks(account_id):
    offset = 0
    while True:
        page = _linkding(account_id, "GET", "bookmarks/", params={"limit": 100, "offset": offset})
        for bookmark in page["results"]:
            if not bookmark["tag_names"]:
                yield bookmark
        offset += 100
        if not page.get("next"):
            return


def _tag_request(payload):
    account_id = payload["account_id"]
    bookmark = _linkding(account_id, "GET", f"bookmarks/{int(payload['bookmark_id'])}/")
    if bookmark["tag_names"]:
        return None, None, "Skipped: it already has tags."
    existing = [t["name"] for t in _linkding(account_id, "GET", "tags/", params={"limit": 200})["results"]]
    prompt = ("Choose 1 to 4 short tags for this bookmark. Reuse existing tags when they fit. "
              "Reply with only the tags, separated by commas.\n"
              f"Existing tags: {', '.join(existing) or '(none)'}\n"
              f"Title: {bookmark.get('title', '')}\nAddress: {bookmark['url']}\n"
              f"Description: {str(bookmark.get('description', ''))[:1000]}")
    return "ollama", {"model": E.TEXT_MODEL, "prompt": prompt, "images": []}, None


def _save_tags(payload, reply):
    tags = []
    for part in re.split(r"[,\n]", reply):
        tag = part.strip().strip("#.*`\"'- ").lower().replace(" ", "-")
        if re.fullmatch(r"[a-z0-9][a-z0-9+._-]{0,30}", tag) and tag not in tags:
            tags.append(tag)
    if not tags:
        raise RuntimeError("The model returned no usable tags.")
    path = f"bookmarks/{int(payload['bookmark_id'])}/"
    if _linkding(payload["account_id"], "GET", path)["tag_names"]:
        return "Skipped: it already has tags."
    _linkding(payload["account_id"], "PATCH", path, json={"tag_names": tags[:4]})
    return "Tagged: " + ", ".join(tags[:4])
