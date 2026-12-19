"""Streamarr Jellyfin client — read libraries/items, trigger scans,
check whether a .strm item can direct-play.

Auth is the Authorization: MediaBrowser header with a Jellyfin
API key (legacy X-Emby-Token is disabled by Jellyfin 12). The key is
never stored here: callers read it at runtime (e.g. from the ApiKeys
table in Jellyfin's jellyfin.db) and pass it in.

Stdlib only.
"""

import json
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 20


class JellyfinError(Exception):
    """Raised when Jellyfin answers with an HTTP error or is unreachable."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class JellyfinClient:
    """Minimal Jellyfin API client."""

    def __init__(self, base_url, api_key, timeout=TIMEOUT):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _request(self, method, path, params=None, json_body=None):
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None
        headers = {"Authorization": _token_auth_header(self.api_key)}
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers,
                                         method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise JellyfinError(
                f"{method} {path} failed: HTTP {exc.code}", status=exc.code
            ) from exc
        except urllib.error.URLError as exc:
            raise JellyfinError(
                f"{method} {path} failed: {exc.reason}"
            ) from exc
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))

    def list_libraries(self):
        """All Jellyfin libraries (GET /Library/VirtualFolders)."""
        return self._request("GET", "/Library/VirtualFolders")

    def refresh_library(self, library_id):
        """Trigger a rescan of one library (POST /Library/Refresh).

        Returns True on success (Jellyfin answers 204 No Content).
        """
        self._request("POST", "/Library/Refresh",
                      params={"LibraryId": library_id})
        return True

    def find_item_by_path(self, path, library_id=None):
        """Find a library item by its file path, or None.

        Searches recursively; pass library_id to scope the search to
        one library instead of the whole server. Within one library the
        file name alone also matches: Jellyfin often mounts the folder
        under another path than the one Streamarr writes to
        (/srv/media/Streamarr vs /media/Streamarr), and an exact match
        then never succeeds.
        """
        params = {"Recursive": "true", "Fields": "Path,ProviderIds"}
        if library_id:
            params["ParentId"] = library_id
        result = self._request("GET", "/Items", params=params)
        items = result.get("Items", []) if result else []
        for item in items:
            if item.get("Path") == path:
                return item
        # Different mounts: match the last two path components
        # (folder/file) when that is unambiguous. This finds a file
        # Jellyfin misidentified under another title, by where it
        # actually lives.
        parts = [x for x in path.replace("\\", "/").split("/") if x]
        if len(parts) >= 2:
            suffix = "/".join(parts[-2:])
            matches = [
                item for item in items
                if "/".join([x for x in (item.get("Path") or "")
                             .replace("\\", "/").split("/") if x][-2:])
                == suffix]
            if len(matches) == 1:
                return matches[0]
        if library_id:
            name = parts[-1] if parts else ""
            matches = [
                item for item in items
                if name and (item.get("Path") or "").replace("\\", "/")
                .rsplit("/", 1)[-1] == name]
            if len(matches) == 1:
                return matches[0]
        return None

    def playback_info(self, item_id):
        """Playback info for an item (POST /Items/{id}/PlaybackInfo).

        Returns a normalised dict: container, protocol, and whether the
        item supports direct play / direct stream / transcoding, plus
        the raw media source list.
        """
        result = self._request("POST", f"/Items/{item_id}/PlaybackInfo",
                               json_body={})
        sources = result.get("MediaSources", []) if result else []
        first = sources[0] if sources else {}
        return {
            "item_id": item_id,
            "container": first.get("Container"),
            "protocol": first.get("Protocol"),
            "supports_direct_play": bool(first.get("SupportsDirectPlay")),
            "supports_direct_stream": bool(first.get("SupportsDirectStream")),
            "supports_transcoding": bool(first.get("SupportsTranscoding")),
            "media_sources": sources,
        }


# -- Signing in with a user's Jellyfin session -----------------------------
#
# The TV apps are already signed in to Jellyfin, so Streamarr accepts the
# user's own Jellyfin access token instead of a separate secret: it asks
# Jellyfin who the token belongs to (GET /Users/Me).

CLIENT_AUTH = ('MediaBrowser Client="Streamarr", Device="Streamarr", '
               'DeviceId="streamarr", Version="1"')


def _token_auth_header(token):
    return f'{CLIENT_AUTH}, Token="{token}"'


def _call(base_url, path, headers, body=None, timeout=TIMEOUT):
    url = base_url.rstrip("/") + path
    data = None
    headers = dict(headers)
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        url, data=data, headers=headers,
        method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise JellyfinError(f"{path} failed: HTTP {exc.code}",
                            status=exc.code) from exc
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise JellyfinError(f"{path} failed: {reason}") from exc
    return json.loads(raw.decode("utf-8")) if raw else None


def user_for_token(base_url, token, timeout=10):
    """The Jellyfin user a session token belongs to, or None.

    None means Jellyfin rejected the token (401/403). Raises
    JellyfinError when Jellyfin can't be reached or answers otherwise,
    so callers can tell "bad token" from "Jellyfin is down".
    """
    if not token:
        return None
    # Quotes or commas would break out of the header value.
    if any(ch in token for ch in '",\r\n'):
        return None
    try:
        return _call(base_url, "/Users/Me",
                     {"Authorization": _token_auth_header(token)},
                     timeout=timeout)
    except JellyfinError as exc:
        if exc.status in (401, 403):
            return None
        raise


def sign_in(base_url, username, password, timeout=10):
    """Sign in with a Jellyfin username and password.

    Returns (access_token, user) or None when Jellyfin rejects the
    credentials. Used by the browser picker, which has no Jellyfin
    session of its own.
    """
    try:
        result = _call(base_url, "/Users/AuthenticateByName",
                       {"Authorization": CLIENT_AUTH},
                       body={"Username": username, "Pw": password or ""},
                       timeout=timeout)
    except JellyfinError as exc:
        if exc.status in (400, 401, 403):
            return None
        raise
    if not result or not result.get("AccessToken"):
        return None
    return result["AccessToken"], result.get("User") or {}
