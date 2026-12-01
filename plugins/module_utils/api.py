# -*- coding: utf-8 -*-
# The runtime every module and the inventory plugin of this collection share. It knows nothing of
# any one resource: paths, fields, envelopes, pagination, errors and waits all come from the
# generated spec.py next to it, which is rendered from the unified API's schema.
from __future__ import absolute_import, division, print_function

__metaclass__ = type

import json
import time

import os

from ansible.module_utils.basic import AnsibleFallbackNotFound, env_fallback
from ansible.module_utils.urls import open_url
from urllib.error import HTTPError
from urllib.parse import quote, urlencode

from ansible_collections.betterstack.betterstack.plugins.module_utils.spec import APIS, VERSION

USER_AGENT = "betterstack-ansible/%s (unified-api %s)" % (VERSION, VERSION)
RETRIES = 4


class ApiError(Exception):
    def __init__(self, status, message, code=None, details=None, method=None, url=None, hint=None):
        self.status, self.message, self.code, self.details = status, message, code, details
        self.method, self.url = method, url
        text = "%s %s answered %s" % (method, url, status)
        if code:
            text += " (%s)" % code
        if message:
            text += ": %s" % message
        if hint:
            text = "%s. %s." % (text.rstrip("."), hint)
        super(ApiError, self).__init__(text)


def dig(value, path):
    for key in path or []:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def env_token(api):
    """The API token in the first of the API's token variables that is set and not empty."""
    for name in api["token_envs"]:
        if os.environ.get(name):
            return os.environ[name]
    return None


def env_token_fallback(api):
    """env_token for an argument spec's fallback, so the modules read the same token as the inventory."""
    token = env_token(api)
    if token is None:
        raise AnsibleFallbackNotFound
    return token


def connection_argument_spec(api):
    spec = {
        "api_token": dict(type="str", no_log=True, fallback=(env_token_fallback, [api])),
        "endpoint": dict(type="str"),
    }
    for name, variable in api["variables"].items():
        spec[name] = dict(type="str", fallback=(env_fallback, [variable["env"]]))
    return spec


class Client:
    """Talks to one destination of one product's API (an entry of APIS): its base URL with every variable filled, or `endpoint`."""

    def __init__(self, api, token, variables=None, endpoint=None, timeout=60):
        self.api = api
        if not token:
            raise ValueError("No API token: set api_token or %s." % api["token_envs"][0])
        self.token, self.timeout = token, timeout
        if endpoint:
            self.base = endpoint.rstrip("/")
        else:
            base = api["base_url"]
            for name in api["variables"]:
                value = (variables or {}).get(name)
                if not value:
                    raise ValueError("Set %s, or %s, to pick where to send requests." % (name, api["variables"][name]["env"]))
                base = base.replace("{%s}" % name, value)
            self.base = base

    def request(self, method, path, query=None, body=None, base=None):
        url = (base or self.base) + path
        if query:
            url += "?" + urlencode(query, doseq=True)
        data = json.dumps(body) if body is not None else None
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json", "User-Agent": USER_AGENT}
        if data is not None:
            headers["Content-Type"] = "application/json"
        for attempt in range(RETRIES + 1):
            try:
                response = open_url(url, method=method, data=data, headers=headers, timeout=self.timeout,
                                    http_agent=USER_AGENT, follow_redirects="none")
                status, raw = response.getcode(), response.read()
            except HTTPError as error:
                status, raw = error.code, error.read()
                retry_after = error.headers.get("Retry-After") if error.headers else None
                # A read can always be sent again, a write only when it was refused before it ran.
                if attempt < RETRIES and (status == 429 or (status >= 500 and method == "GET")):
                    time.sleep(min(float(retry_after) if retry_after and retry_after.isdigit() else 2 ** attempt, 30))
                    continue
                raise self.error(status, raw, method, url)
            return status, (json.loads(raw) if raw else None)

    def error(self, status, raw, method, url):
        shape = self.api["errors"]
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        message = dig(payload, shape["message_path"]) if payload is not None else None
        if message is not None and not isinstance(message, str):
            message = json.dumps(message)
        details = {name: dig(payload, path) for name, path in shape.get("detail_paths", {}).items()} if payload is not None else {}
        hint = self.api.get("token_refused") if status == 401 else None
        return ApiError(status, message, details.pop("code", None), {k: v for k, v in details.items() if v is not None}, method, url, hint)

    def list(self, path, query=None, base=None, envelope=None, pagination=None):
        envelope = envelope or self.api["envelope"]
        pagination = self.api["pagination"] if pagination is None else pagination
        query = dict(query or {})
        if not pagination:
            _, body = self.request("GET", path, query, base=base)
            return dig(body, envelope["list_path"]) or []
        step = pagination["next_page"]
        size_param = step.get("size")
        page = next((p.get("default", 1) for p in pagination["request_params"] if p["name"] == step["param"]), 1)
        size = next((p.get("maximum") or p.get("default") for p in pagination["request_params"] if p["name"] == size_param), None)
        rows = []
        while True:
            query[step["param"]] = page
            if size_param and size:
                query[size_param] = size
            _, body = self.request("GET", path, query, base=base)
            batch = dig(body, envelope["list_path"]) or []
            rows.extend(batch)
            total = dig(body, step.get("total"))
            if not batch or (total is not None and len(rows) >= total) or (total is None and size and len(batch) < size):
                return rows
            page += step.get("by", 1)


def fill(templated_path, values):
    path = templated_path
    for name, value in values.items():
        path = path.replace("{%s}" % name, quote(str(value), safe=""))
    return path


def matches(obj, conditions):
    """Whether an object has every field value in `conditions` ({field: [values]} or {field: None})."""
    for name, wanted in (conditions or {}).items():
        value = obj.get(name)
        if wanted is None:
            if value is not None:
                return False
        elif value not in wanted:
            return False
    return True


def same(field, wanted, current):
    if field.get("unordered") and isinstance(wanted, list) and isinstance(current, list):
        return sorted(json.dumps(v, sort_keys=True) for v in wanted) == sorted(json.dumps(v, sort_keys=True) for v in current)
    if isinstance(wanted, dict) and isinstance(current, dict):
        return json.dumps(wanted, sort_keys=True) == json.dumps(current, sort_keys=True)
    if current is None and wanted in ({}, []):
        return True
    return wanted == current


class Waiter:
    """Evaluates an action's wait (its `success` and `failure` conditions) against the object read back."""

    def __init__(self, wait, request, result):
        self.wait, self.request, self.result = wait, request, result

    def value(self, expected):
        source = expected["source"]
        if source == "literal":
            return expected.get("value")
        if source == "request":
            return dig(self.request, expected["path"])
        if source == "result":
            return dig(self.result, expected["path"])
        raise ValueError("unknown wait source %s" % source)

    def holds(self, condition, obj):
        if "all" in condition:
            return all(self.holds(part, obj) for part in condition["all"])
        if "any" in condition:
            return any(self.holds(part, obj) for part in condition["any"])
        value = dig(obj, condition["path"])
        if "in" in condition:
            return value in condition["in"]
        return value == self.value(condition["expected"])

    def done(self, obj):
        if self.holds(self.wait["success"], obj):
            return True
        for failure in self.wait.get("failure", []):
            if self.holds(failure, obj):
                reasons = [str(obj.get(name)) for name in self.wait.get("messages", []) if obj.get(name)]
                raise RuntimeError("%s%s" % (self.wait.get("description", "The object stopped in a state the wait doesn't accept"),
                                             (": " + "; ".join(reasons)) if reasons else ""))
        return False


class Resource:
    """Brings one object to the state a task asks for, found by its unique field."""

    def __init__(self, module, definition):
        self.module, self.d = module, definition
        p = module.params
        try:
            self.api = APIS[definition["api"]]
            variables = {name: p.get(name) for name in self.api["variables"]}
            self.client = Client(self.api, p.get("api_token"), variables, p.get("endpoint"))
        except ValueError as error:
            module.fail_json(msg=str(error))
        self.key = definition["find_by"]

    # The object's ID, from the field the item path names.
    def object_id(self, obj):
        return dig(obj, self.d["id_path"])

    def action(self, name):
        return self.d["actions"][name]

    def call(self, name, obj=None, body=None, query=None):
        action = self.action(name)
        path = fill(action["path"], {action["id_param"]: self.object_id(obj)} if obj is not None and action.get("id_param") else {})
        status, payload = self.client.request(action["verb"], path, query, body)
        return dig(payload, self.api["envelope"]["item_path"]) if payload is not None else None

    def get(self, obj):
        try:
            return self.call("get", obj)
        except ApiError as error:
            if error.status == 404:
                return None
            raise

    def scope(self):
        team = self.module.params.get("team_id") if "team_id" in self.d["options"] else None
        return team

    def find(self):
        want = self.module.params[self.key]
        listing = self.action("list")
        query = {}
        if self.key in listing["filters"]:
            query[self.key] = want
        elif "query" in listing["filters"]:
            query["query"] = want
        team = self.scope()
        found = [row for row in self.client.list(listing["path"], query)
                 if row.get(self.key) == want and not matches_any(row, self.d.get("gone_when"))
                 and (team is None or "team_id" not in row or same_team(row.get("team_id"), team))]
        if len(found) > 1:
            self.module.fail_json(msg="%d objects have the %s %r. Name the team with team_id to pick one." % (len(found), self.key, want),
                                  ids=[self.object_id(row) for row in found])
        if not found:
            return None
        # A list can leave out what a get returns, so compare against the object itself.
        return self.get(found[0]) or found[0]

    def wait_for(self, wait, obj, request):
        if not self.module.params.get("wait") or wait is None or obj is None:
            return obj
        waiter = Waiter(wait, request, obj)
        deadline = time.time() + self.module.params["wait_timeout"]
        current = obj
        while True:
            try:
                if waiter.done(current):
                    return current
            except RuntimeError as error:
                self.module.fail_json(msg=str(error), **{self.d["name"]: current})
            if time.time() > deadline:
                self.module.fail_json(msg="Timed out after %ss waiting: %s" % (self.module.params["wait_timeout"], wait.get("description", "")),
                                      **{self.d["name"]: current})
            time.sleep(self.module.params["poll_interval"])
            current = self.get(obj)
            if current is None:
                self.module.fail_json(msg="The %s is gone while we waited for it." % self.d["title"])

    def wait_gone(self, obj):
        if not self.module.params.get("wait"):
            return
        deadline = time.time() + self.module.params["wait_timeout"]
        while True:
            current = self.get(obj)
            if current is None or matches_any(current, self.d.get("gone_when")):
                return
            if time.time() > deadline:
                self.module.fail_json(msg="Timed out after %ss waiting for the %s to be deleted." % (self.module.params["wait_timeout"], self.d["title"]))
            time.sleep(self.module.params["poll_interval"])

    def wanted(self, names):
        return {name: self.module.params[name] for name in names if self.module.params.get(name) is not None}

    def run(self):
        try:
            current = self.find()
            if self.module.params["state"] == "absent":
                self.absent(current)
            self.present(current)
        except ApiError as error:
            self.module.fail_json(msg=str(error), status=error.status, code=error.code, details=error.details)

    def present(self, current):
        name = self.d["name"]
        if current is None:
            missing = [option for option in self.d["create_required"] if self.module.params.get(option) is None]
            if missing:
                self.module.fail_json(msg="No %s has the %s %r, and creating one needs %s." % (self.d["title"], self.key, self.module.params[self.key], ", ".join(missing)))
            body = self.wanted(self.d["create_inputs"])
            if self.module.check_mode:
                after = dict(body)
                after.update(dict((option, self.given_items(items)) for option, items in self.wanted(self.d.get("children", {})).items()))
                self.module.exit_json(changed=True, diff={"before": {}, "after": after}, **{name: after})
            created = self.call("create", body=body)
            created = self.wait_for(self.action("create").get("wait"), created, body)
            result, before_children, after_children = self.sync_children(self.get(created) or created) if self.d.get("children") else (created, {}, {})
            self.module.exit_json(changed=True, diff={"before": {}, "after": dict(result, **after_children)}, **{name: result})
        changes, before, kept = {}, {}, []
        for option, field in self.d["fields"].items():
            wanted = self.module.params.get(option)
            if wanted is None or field.get("writeonly") or option == self.key:
                continue
            if same(field, wanted, current.get(option)):
                continue
            if option in self.d["update_inputs"]:
                changes[option], before[option] = wanted, current.get(option)
            else:
                kept.append(option)
        for option in kept:
            self.module.warn("%s can't be changed after the %s is created, so it stays %s. The task asks for %s." % (
                option, self.d["title"], json.dumps(current.get(option)), json.dumps(self.module.params[option])))
        result = current
        if changes and not self.module.check_mode:
            result = self.call("update", current, body=changes) or self.get(current)
            result = self.wait_for(self.action("update").get("wait"), result, changes)
        elif changes:
            result = dict(current)
            result.update(changes)
        before_children, after_children = {}, {}
        if self.d.get("children"):
            result, before_children, after_children = self.sync_children(result)
        if not changes and not after_children:
            self.module.exit_json(changed=False, **{name: result})
        before.update(before_children)
        changes.update(after_children)
        self.module.exit_json(changed=True, diff={"before": before, "after": changes}, **{name: result})

    def item_key(self, child, item):
        """An item has no name: it is the values a create sends, with a left-out value read as the one it defaults to."""
        key = []
        for field in child["keys"]:
            value = item.get(field)
            if value is None and field in child["same_as"]:
                value = item.get(child["same_as"][field])
            if isinstance(value, list):
                value = tuple(sorted(json.dumps(v, sort_keys=True) for v in value))
            key.append(json.dumps(value, sort_keys=True) if not isinstance(value, tuple) else value)
        return tuple(key)

    def sync_children(self, obj):
        """Adds the items a list option has and the object lacks, and deletes the ones it leaves out, extra copies of
        a listed item included. Returns the object as it is after, and the lists before and after for the diff of each
        option that changed."""
        before, after = {}, {}
        for option, child in self.d["children"].items():
            wanted = self.module.params.get(option)
            if wanted is None:
                continue
            wanted = self.given_items(wanted)
            current = obj.get(option) or []
            want = {}
            for item in wanted:
                want.setdefault(self.item_key(child, item), item)
            seen, remove = set(), []
            for item in current:
                key = self.item_key(child, item)
                if key in want and key not in seen:
                    seen.add(key)
                else:
                    remove.append(item)
            add = [item for key, item in want.items() if key not in seen]
            if not add and not remove:
                continue
            before[option] = [dict((k, item.get(k)) for k in child["keys"]) for item in current]
            after[option] = list(want.values())
            if not self.module.check_mode:
                self.apply_children(child, self.object_id(obj), add, remove)
        if after and not self.module.check_mode:
            obj = self.get(obj) or obj
        elif after:
            obj = dict(obj)
            obj.update(after)
        return obj, before, after

    @staticmethod
    def given_items(items):
        """The items as a task lists them, without the suboptions Ansible fills in with None."""
        return [dict((k, v) for k, v in item.items() if v is not None) for item in items]

    def apply_children(self, child, parent_id, add, remove):
        parent = {child["parent"]: parent_id}

        def create(item):
            # Cloud refuses a second create under the same object while one is still being applied, and asks to retry.
            for attempt in range(8):
                try:
                    return self.client.request(child["create"]["verb"], fill(child["create"]["path"], parent), body=item)
                except ApiError as error:
                    if error.status != 503 or attempt == 7:
                        raise
                    time.sleep(2 + attempt * 2)

        def delete(item):
            values = dict(parent)
            values[child["delete"]["id_param"]] = dig(item, child["id_path"])
            try:
                self.client.request(child["delete"]["verb"], fill(child["delete"]["path"], values))
            except ApiError as error:
                if error.status != 404:  # already gone: what the task asks for
                    raise

        # Adds first, so a run that swaps one item for another never leaves the object without either. An object at its
        # quota has no room for that, so then the deletes go first.
        pending = list(add)
        try:
            while pending:
                create(pending[0])
                pending.pop(0)
        except ApiError as error:
            if error.status != 403 or not remove:
                raise
            for item in remove:
                delete(item)
            for item in pending:
                create(item)
            return
        for item in remove:
            delete(item)

    def absent(self, current):
        name = self.d["name"]
        if current is None:
            self.module.exit_json(changed=False)
        if self.module.check_mode:
            self.module.exit_json(changed=True, diff={"before": current, "after": {}}, **{name: current})
        before = self.d.get("before_delete")
        if before and matches(current, before["when"]):
            result = self.call(before["action"], current)
            self.wait_for(self.action(before["action"]).get("wait"), result or current, {})
        self.call("delete", current)
        self.wait_gone(current)
        self.module.exit_json(changed=True, diff={"before": current, "after": {}}, **{name: current})


def same_team(a, b):
    """Whether two values name one team: t123 and the bare 123 are the same team."""
    def number(value):
        text = str(value)
        return text[1:] if text.startswith("t") else text
    return a is not None and b is not None and number(a) == number(b)


def matches_any(obj, conditions):
    """gone_when: an object is gone when any one of its fields has one of the listed values."""
    return any(obj.get(field) in values for field, values in (conditions or {}).items())


def module_argument_spec(definition):
    spec = connection_argument_spec(APIS[definition["api"]])
    spec.update(
        state=dict(type="str", default="present", choices=["present", "absent"]),
        wait=dict(type="bool", default=True),
        wait_timeout=dict(type="int", default=900),
        poll_interval=dict(type="int", default=5),
    )
    spec.update(definition["argument_spec"])
    return spec
