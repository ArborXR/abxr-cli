"""A fake ArborXR API for tests, checked against the v3 contract.

FakeApi stands in for the requests session every ApiService uses (`client`). It records each request, checks
requests to /api/v3 against tests/fixtures/v3_api_contract.json (built from the public OpenAPI spec by
scripts/update_api_contract.py) and answers the way the real API would: with the operation's documented success
status, a JSON body unless that status is 204, and any canned body a test registers for the operation.

Requests to other hosts (presigned storage uploads) get a 200 with an ETag. Requests to /api/internal, which the
public spec doesn't cover, are recorded but not checked.
"""

import json
import pathlib
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlsplit

import requests

CONTRACT = json.loads((pathlib.Path(__file__).parent / "fixtures" / "v3_api_contract.json").read_text())
API_ORIGIN = "https://api.xrdm.app"


def _compile(template):
    """A regex for an OpenAPI path template: each {param} segment matches one path segment."""
    segments = ("[^/]+" if part.startswith("{") else re.escape(part) for part in template.split("/"))
    return re.compile("^" + "/".join(segments) + "$")


# (method, compiled path pattern, number of literal segments, operation key), most specific first
_OPERATIONS = sorted(
    ((key.split(" ", 1)[0], _compile(key.split(" ", 1)[1]),
      sum(1 for part in key.split(" ", 1)[1].split("/") if part and not part.startswith("{")), key)
     for key in CONTRACT["operations"]),
    key=lambda op: -op[2],
)


def find_operation(method, path):
    """The contract operation key for a method and /api/v3-relative path, or None."""
    for op_method, pattern, _, key in _OPERATIONS:
        if op_method == method and pattern.match(path):
            return key
    return None


def contract_problems(method, path, query_names, body):
    """Why a request doesn't match the v3 contract, as a list of strings (empty when it does)."""
    key = find_operation(method, path)
    if key is None:
        templates = [k for k in CONTRACT["operations"] if _compile(k.split(" ", 1)[1]).match(path)]
        hint = f" (the path exists for {', '.join(templates)})" if templates else ""
        return [f"{method} {path} is not a v3 operation{hint}"]

    operation = CONTRACT["operations"][key]
    problems = []
    unknown_query = sorted(set(query_names) - set(operation["query"]))
    if unknown_query:
        problems.append(f"{key}: query parameter(s) not in the spec: {', '.join(unknown_query)}")
    if body is not None:
        if not isinstance(body, dict):
            problems.append(f"{key}: expected a JSON object body")
        elif operation["body"] is not None:
            unknown = sorted(set(body) - set(operation["body"]))
            if unknown:
                problems.append(f"{key}: body field(s) not in the spec: {', '.join(unknown)}")
            missing = sorted(set(operation["required"]) - set(body))
            if missing:
                problems.append(f"{key}: required body field(s) missing: {', '.join(missing)}")
    elif operation["required"]:
        problems.append(f"{key}: required body field(s) missing: {', '.join(operation['required'])}")
    return problems


class FakeResponse:
    def __init__(self, status_code, payload=None, headers=None, url=""):
        self.status_code = status_code
        self.headers = headers or {}
        self.url = url
        self._payload = payload
        self.content = b"" if payload is None else json.dumps(payload).encode()
        self.text = self.content.decode()
        self.ok = status_code < 400

    def json(self):
        if self._payload is None:
            # what requests raises for an empty body
            raise requests.exceptions.JSONDecodeError("Expecting value", "", 0)
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} for {self.url}", response=self)


@dataclass
class Request:
    method: str
    url: str
    path: str                # relative to /api/v3 or /api/internal; the full URL for other hosts
    kind: str                # "v3", "internal" or "external"
    query: list
    body: object
    operation: str = None    # the matching contract operation, for v3 requests
    problems: list = field(default_factory=list)


class FakeApi:
    """A recording stand-in for the requests session used by every ApiService."""

    def __init__(self):
        self.requests = []
        self.replies = {}    # operation key (or "GET /api/internal/..." path prefix) -> payload or callable(request)
        self.verify = True

    # --- what tests use ---

    def reply(self, operation, payload, status=None):
        """Answer an operation (e.g. "POST /files") with this payload, or with payload(request) if callable."""
        self.replies[operation] = (payload, status)

    @property
    def v3_operations(self):
        return [request.operation for request in self.requests if request.kind == "v3"]

    @property
    def problems(self):
        return [problem for request in self.requests for problem in request.problems]

    # --- the session interface ---

    def get(self, url, **kwargs):
        return self._request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._request("POST", url, **kwargs)

    def put(self, url, **kwargs):
        return self._request("PUT", url, **kwargs)

    def patch(self, url, **kwargs):
        return self._request("PATCH", url, **kwargs)

    def delete(self, url, **kwargs):
        return self._request("DELETE", url, **kwargs)

    def mount(self, *args, **kwargs):
        pass

    def _request(self, method, url, params=None, json=None, data=None, headers=None, **kwargs):
        parts = urlsplit(url)
        query = parse_qsl(parts.query, keep_blank_values=True) + list((params or {}).items())
        query_names = [name for name, _ in query]

        if url.startswith(f"{API_ORIGIN}/api/v3/") or url == f"{API_ORIGIN}/api/v3":
            path = parts.path[len("/api/v3"):] or "/"
            request = Request(method, url, path, "v3", query, json)
            request.operation = find_operation(method, path)
            request.problems = contract_problems(method, path, query_names, json)
            if headers is not None and "Authorization" not in headers:
                request.problems.append(f"{method} {path}: sent without an Authorization header")
        elif url.startswith(f"{API_ORIGIN}/api/internal/"):
            request = Request(method, url, parts.path[len("/api/internal"):], "internal", query, json)
        else:
            request = Request(method, url, url, "external", query, json if json is not None else data)
        self.requests.append(request)
        return self._answer(request)

    def _answer(self, request):
        if request.kind == "external":
            return FakeResponse(200, None, headers={"ETag": f'"etag-{len(self.requests)}"'}, url=request.url)

        key = request.operation if request.kind == "v3" else f"{request.method} {request.path}"
        if request.kind == "v3" and key is None:
            return FakeResponse(404, {"message": "Not a v3 operation"}, url=request.url)

        for reply_key, (payload, status) in self.replies.items():
            if reply_key == key:
                payload = payload(request) if callable(payload) else payload
                return FakeResponse(status or self._success_status(key, request), payload, url=request.url)

        status = self._success_status(key, request)
        if status == 204:
            return FakeResponse(204, None, url=request.url)
        if request.method == "GET":
            return FakeResponse(status, {"data": [], "links": {"next": None}}, url=request.url)
        return FakeResponse(status, {"id": "created-1"}, url=request.url)

    @staticmethod
    def _success_status(key, request):
        if request.kind != "v3":
            return 200
        success = CONTRACT["operations"][key]["success"]
        return success[0] if success else 200
