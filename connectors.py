"""Connector layer for Bounty Radar.

On Fly Sprites, credentials live in the organization and calls go through the
Sprites gateway (no Authorization header; the gateway identifies the Sprite
and attaches the stored credential):

  Sprites 2: http://sprite.internal/v1/gateway/<provider>/<connection_id>/<path>
  Sprites 1: https://api.sprites.dev/v1/gateway/<provider>/<connection_id>/<path>

Docs: https://docs.fly.io/sprites/concepts/connectors
      https://docs.fly.io/sprites/sprites-2/connectors
Inside a Sprites 2 Sprite, `sprite-env connectors find <provider>` returns
the gateway_base_url for that Sprite.

Configuration (env vars), per provider, gateway first, direct key fallback:
  TAVILY_GATEWAY_BASE   e.g. http://sprite.internal/v1/gateway/tavily/conn_xxx
  TAVILY_API_KEY        local-dev fallback, calls https://api.tavily.com
  PINECONE_GATEWAY_BASE e.g. http://sprite.internal/v1/gateway/pinecone/conn_xxx
  PINECONE_API_KEY + PINECONE_INDEX_HOST   local-dev fallback
  GITHUB_GATEWAY_BASE   e.g. http://sprite.internal/v1/gateway/github/conn_xxx
  GITHUB_TOKEN + GITHUB_REPO (owner/repo)  local-dev fallback / issue-link mode
  BOX_GATEWAY_BASE      e.g. http://sprite.internal/v1/gateway/box/conn_xxx
                        (Box is an OAuth connector in the Fly catalog:
                        upstream api.box.com, scope root_readwrite)
  BOX_ACCESS_TOKEN      local-dev fallback; BOX_FOLDER_ID defaults to "0" (root)

Unknowns (verify after registration): exact provider slug + path mapping for
Tavily/Pinecone in the connector catalog, and whether Pinecone's per-index
host is reachable through the gateway or needs a Custom API connector pointed
at the index host. The base URLs are env-configurable for that reason.
"""
import json
import os
import urllib.request
import urllib.error


def _post_json(url, payload, headers=None, timeout=30):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "{}")


class Tavily:
    """Web search for opportunities. Gateway mode needs no key in the Sprite."""

    def __init__(self):
        self.gateway = os.environ.get("TAVILY_GATEWAY_BASE", "").rstrip("/")
        self.key = os.environ.get("TAVILY_API_KEY", "")

    @property
    def mode(self):
        return "gateway" if self.gateway else ("direct-key" if self.key else "off")

    def search(self, query, max_results=8):
        payload = {
            "query": query,
            "search_depth": "basic",
            "max_results": max_results,
            "include_answer": False,
        }
        if self.gateway:
            # Path after connection_id is forwarded to the provider.
            return _post_json(f"{self.gateway}/search", payload)
        if self.key:
            return _post_json(
                "https://api.tavily.com/search",
                payload,
                {"Authorization": f"Bearer {self.key}"},
            )
        raise RuntimeError("Tavily not configured")


class Pinecone:
    """Semantic memory: dedupe + 'seen before' history.

    Uses an index with integrated embedding (records API) so no separate
    embedding model / LLM is needed:
      POST {base}/records/namespaces/{ns}/upsert   (NDJSON)
      POST {base}/records/namespaces/{ns}/search   {"query": {"inputs": {"text": ...}, "top_k": n}}
    If the index was created without integrated embedding these calls fail
    and the app falls back to local TF-cosine dedupe (see app.py).
    """

    NAMESPACE = "opportunities"

    def __init__(self):
        self.gateway = os.environ.get("PINECONE_GATEWAY_BASE", "").rstrip("/")
        self.key = os.environ.get("PINECONE_API_KEY", "")
        self.host = os.environ.get("PINECONE_INDEX_HOST", "").rstrip("/")

    @property
    def mode(self):
        return "gateway" if self.gateway else ("direct-key" if self.key and self.host else "off")

    @property
    def _base(self):
        return self.gateway or self.host

    @property
    def _headers(self):
        # Gateway attaches the credential; only direct mode sends the key.
        return {} if self.gateway else {"Api-Key": self.key, "X-Pinecone-API-Version": "2025-04"}

    def search_similar(self, text, top_k=3):
        url = f"{self._base}/records/namespaces/{self.NAMESPACE}/search"
        data = _post_json(
            url,
            {"query": {"inputs": {"text": text}, "top_k": top_k}, "fields": ["title", "url"]},
            self._headers,
        )
        hits = (data.get("result") or {}).get("hits") or []
        return [
            {"score": h.get("_score", 0), "id": h.get("_id"),
             "title": (h.get("fields") or {}).get("title", ""),
             "url": (h.get("fields") or {}).get("url", "")}
            for h in hits
        ]

    def remember(self, record_id, text, title, url):
        endpoint = f"{self._base}/records/namespaces/{self.NAMESPACE}/upsert"
        body = json.dumps(
            {"_id": record_id, "text": text, "title": title, "url": url}
        ).encode()
        req = urllib.request.Request(
            endpoint, data=body, method="POST",
            headers={"Content-Type": "application/x-ndjson", **self._headers},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode() or "{}")


class GitHub:
    """One-click tracking issue. Falls back to a prefilled issue URL."""

    def __init__(self):
        self.gateway = os.environ.get("GITHUB_GATEWAY_BASE", "").rstrip("/")
        self.token = os.environ.get("GITHUB_TOKEN", "")
        self.repo = os.environ.get("GITHUB_REPO", "")  # owner/repo

    @property
    def mode(self):
        if self.gateway and self.repo:
            return "gateway"
        if self.token and self.repo:
            return "direct-key"
        return "issue-link" if self.repo else "off"

    def create_issue(self, title, body):
        if self.mode in ("gateway", "direct-key"):
            base = self.gateway or "https://api.github.com"
            headers = {"Accept": "application/vnd.github+json"}
            if self.mode == "direct-key":
                headers["Authorization"] = f"Bearer {self.token}"
            data = _post_json(f"{base}/repos/{self.repo}/issues",
                              {"title": title, "body": body}, headers)
            return {"created": True, "url": data.get("html_url", "")}
        if self.repo:
            from urllib.parse import quote
            url = (f"https://github.com/{self.repo}/issues/new"
                   f"?title={quote(title)}&body={quote(body)}")
            return {"created": False, "url": url}
        return {"created": False, "url": "", "error": "GITHUB_REPO not configured"}


class Box:
    """Export the daily brief to Box as a Markdown file.

    Box upload API (multipart: attributes JSON + file part). Through the
    Sprites gateway the OAuth credential is attached by Fly and uploads go
    to /upload/files/content (per the connector usage snippet; upstream is
    api.box.com). Direct mode posts to upload.box.com/api/2.0/files/content
    with a bearer token. If a file with the same name already exists Box
    returns 409 with the existing file id in the error body -- we then
    upload a new version so the daily brief is idempotent per day.
    """

    def __init__(self):
        self.gateway = os.environ.get("BOX_GATEWAY_BASE", "").rstrip("/")
        self.token = os.environ.get("BOX_ACCESS_TOKEN", "")
        self.folder_id = os.environ.get("BOX_FOLDER_ID", "0")

    @property
    def mode(self):
        return "gateway" if self.gateway else ("direct-key" if self.token else "off")

    @property
    def _base(self):
        return self.gateway or "https://upload.box.com"

    @property
    def _headers(self):
        return {} if self.gateway else {"Authorization": f"Bearer {self.token}"}

    def _upload(self, url, filename, content):
        boundary = "----bounty-radar-7f3a9c"
        attributes = json.dumps(
            {"name": filename, "parent": {"id": str(self.folder_id)}})
        body = b"".join([
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="attributes"\r\n\r\n',
            attributes.encode(), b"\r\n",
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(),
            b"Content-Type: text/markdown\r\n\r\n",
            content.encode(), b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ])
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                     **self._headers})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            try:
                return e.code, json.loads(raw or "{}")
            except json.JSONDecodeError:
                return e.code, {"raw": raw[:300]}

    def upload_markdown(self, filename, content):
        if self.mode == "off":
            return {"uploaded": False, "error": "Box not configured"}
        prefix = "/upload" if self.gateway else "/api/2.0"
        status, data = self._upload(
            f"{self._base}{prefix}/files/content", filename, content)
        if status == 409:  # same name exists -> upload new version
            conflicts = ((data.get("context_info") or {}).get("conflicts") or {})
            file_id = conflicts.get("id")
            if file_id:
                status, data = self._upload(
                    f"{self._base}{prefix}/files/{file_id}/content",
                    filename, content)
        entries = data.get("entries") or []
        if status in (200, 201) and entries:
            entry = entries[0]
            return {"uploaded": True, "file_id": entry.get("id"),
                    "name": entry.get("name"),
                    "url": f"https://app.box.com/file/{entry.get('id')}"}
        return {"uploaded": False, "error": f"Box upload HTTP {status}",
                "detail": json.dumps(data)[:300]}


def status():
    return {
        "tavily": Tavily().mode,
        "pinecone": Pinecone().mode,
        "github": GitHub().mode,
        "box": Box().mode,
    }
