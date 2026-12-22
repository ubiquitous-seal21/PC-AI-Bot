"""What each job type needs before the worker runs it, and what to do with the result.

The server talks to the services; the PC worker only talks to its own Ollama.
"""
import base64
import datetime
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
