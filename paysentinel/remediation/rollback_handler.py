"""Self-healing rollback for PaySentinel.

Splunk fires an alert -> this receives the webhook -> if the alert is about a release we
shipped recently, put the previous ReplicaSet's pod template back (what `kubectl rollout undo`
does). Every decision, including "do nothing", is logged as one JSON line so Splunk can show
the remediation next to the incident.

Run modes:
  python rollback_handler.py serve   # HTTP webhook on $PORT (in-cluster Deployment)
  python rollback_handler.py         # one-off run with a sample alert (local smoke test)
  handle(event, context)             # AWS Lambda entry point
"""
import base64
import hmac
import json
import logging
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("rollback_handler")

DEPLOYMENT_NAME = os.getenv("DEPLOYMENT_NAME", "paysentinel")
NAMESPACE = os.getenv("NAMESPACE", "paysentinel")
DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"
RECENT_DEPLOY_WINDOW_MINUTES = int(os.getenv("RECENT_DEPLOY_WINDOW_MINUTES", "30"))
COOLDOWN_MINUTES = int(os.getenv("COOLDOWN_MINUTES", "15"))
WEBHOOK_TOKEN = os.getenv("WEBHOOK_TOKEN", "")
SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", "")
PORT = int(os.getenv("PORT", "8081"))
MAX_BODY_BYTES = 64 * 1024

REVISION_KEY = "deployment.kubernetes.io/revision"
LAST_ROLLBACK_KEY = "paysentinel.io/last-auto-rollback"


def audit(**fields) -> dict:
    record = {"event": "remediation_decision", "deployment": DEPLOYMENT_NAME, "namespace": NAMESPACE,
              "dry_run": DRY_RUN, "at": datetime.now(timezone.utc).isoformat(), **fields}
    log.info(json.dumps(record, default=str))
    return record


def notify(text: str) -> None:
    if not SLACK_WEBHOOK_URL.startswith("https://"):
        return
    req = urllib.request.Request(SLACK_WEBHOOK_URL, data=json.dumps({"text": text}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        # Scheme is pinned to https above, so file:// and friends can't sneak in.
        urllib.request.urlopen(req, timeout=5)  # nosec B310
    except OSError as e:
        log.warning(json.dumps({"event": "notify_failed", "error": str(e)}))


def parse_alert(event: dict) -> dict:
    """Accept a raw Splunk webhook, a Lambda function-URL envelope, or the old replay payload."""
    if isinstance(event.get("body"), str):
        body = event["body"]
        if event.get("isBase64Encoded"):
            body = base64.b64decode(body).decode()
        event = json.loads(body or "{}")
    result = event.get("result") or {}
    return {
        "alert": event.get("search_name") or result.get("savedsearch_name") or "unknown",
        "version": result.get("version"),
        "results_link": event.get("results_link"),
    }


def _revision(obj) -> int:
    return int((obj.metadata.annotations or {}).get(REVISION_KEY, "0"))


def live_version(dep) -> str:
    container = dep.spec.template.spec.containers[0]
    for env in container.env or []:
        if env.name == "APP_VERSION":
            return env.value
    return container.image.rsplit(":", 1)[-1]


def decide(dep, replicasets: list, alert: dict, now: datetime) -> tuple[str, str, object]:
    """Pure decision logic: returns (action, reason, target_replicaset)."""
    last = (dep.metadata.annotations or {}).get(LAST_ROLLBACK_KEY)
    if last and now - datetime.fromisoformat(last) < timedelta(minutes=COOLDOWN_MINUTES):
        return "skip", f"cooldown: last auto-rollback at {last}", None

    current_rev = _revision(dep)
    current = next((rs for rs in replicasets if _revision(rs) == current_rev), None)
    older = sorted((rs for rs in replicasets if _revision(rs) < current_rev), key=_revision)
    if current is None or not older:
        return "skip", "no previous revision to roll back to", None

    age = now - current.metadata.creation_timestamp
    if age > timedelta(minutes=RECENT_DEPLOY_WINDOW_MINUTES):
        return "skip", f"live release is {int(age.total_seconds() // 60)} min old, outside the "\
                       f"{RECENT_DEPLOY_WINDOW_MINUTES} min window; this needs a human", None

    version = live_version(dep)
    if alert.get("version") and alert["version"] != version:
        return "skip", f"alert is about {alert['version']} but {version} is live", None

    return "rollback", f"revision {current_rev} ({version}) is failing; restoring revision {_revision(older[-1])}", older[-1]


def _load_apps_api():
    from kubernetes import client, config
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    return client.AppsV1Api()


def _owned_replicasets(apps, dep) -> list:
    selector = ",".join(f"{k}={v}" for k, v in dep.spec.selector.match_labels.items())
    rss = apps.list_namespaced_replica_set(NAMESPACE, label_selector=selector).items
    return [rs for rs in rss if any(o.uid == dep.metadata.uid for o in rs.metadata.owner_references or [])]


def _apply_rollback(apps, target_rs, now: datetime) -> None:
    template = apps.api_client.sanitize_for_serialization(target_rs.spec.template)
    template.get("metadata", {}).get("labels", {}).pop("pod-template-hash", None)
    patch = [
        {"op": "replace", "path": "/spec/template", "value": template},
        {"op": "add", "path": "/metadata/annotations/" + LAST_ROLLBACK_KEY.replace("/", "~1"),
         "value": now.isoformat()},
    ]
    apps.patch_namespaced_deployment(DEPLOYMENT_NAME, NAMESPACE, patch)


def handle(event: dict, context=None, apps=None) -> dict:
    alert = parse_alert(event)
    now = datetime.now(timezone.utc)
    apps = apps or _load_apps_api()
    dep = apps.read_namespaced_deployment(DEPLOYMENT_NAME, NAMESPACE)
    action, reason, target = decide(dep, _owned_replicasets(apps, dep), alert, now)

    if action == "rollback" and not DRY_RUN:
        _apply_rollback(apps, target, now)
        notify(f":rewind: PaySentinel auto-rollback: {reason} (alert: {alert['alert']})")
    elif action == "rollback":
        action = "dry_run_rollback"

    return {"status": "ok", **audit(action=action, reason=reason, alert=alert["alert"],
                                    alert_version=alert["version"])}


class WebhookHandler(BaseHTTPRequestHandler):
    def _reply(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if urlparse(self.path).path == "/healthz":
            return self._reply(200, {"status": "ok", "dry_run": DRY_RUN})
        self._reply(404, {"error": "not found"})

    def do_POST(self):
        url = urlparse(self.path)
        if url.path != "/webhook":
            return self._reply(404, {"error": "not found"})
        # Splunk's webhook action cannot set headers, so the token may also ride in ?token=.
        token = self.headers.get("X-PaySentinel-Token") or parse_qs(url.query).get("token", [""])[0]
        if not hmac.compare_digest(token.encode(), WEBHOOK_TOKEN.encode()):
            return self._reply(401, {"error": "bad token"})
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            return self._reply(413, {"error": "payload too large"})
        try:
            event = json.loads(self.rfile.read(length) or b"{}")
            self._reply(200, handle(event))
        except json.JSONDecodeError:
            self._reply(400, {"error": "body must be JSON"})
        except Exception as e:  # keep the server alive; the failure is in the audit log
            audit(action="error", reason=str(e))
            self._reply(500, {"error": "remediation failed"})

    def log_message(self, *args):  # silence default access log; audit() covers what matters
        pass


def serve() -> None:
    if not WEBHOOK_TOKEN:
        sys.exit("WEBHOOK_TOKEN must be set before exposing the webhook")
    log.info(json.dumps({"event": "listening", "port": PORT, "dry_run": DRY_RUN}))
    # 0.0.0.0 is the pod's own network namespace; the ClusterIP Service decides who can reach it.
    ThreadingHTTPServer(("0.0.0.0", PORT), WebhookHandler).serve_forever()  # nosec B104


if __name__ == "__main__":
    if sys.argv[1:] == ["serve"]:
        serve()
    else:
        sample = {"search_name": "paysentinel_release_unhealthy", "result": {"version": None}}
        print(json.dumps(handle(sample), indent=2))
