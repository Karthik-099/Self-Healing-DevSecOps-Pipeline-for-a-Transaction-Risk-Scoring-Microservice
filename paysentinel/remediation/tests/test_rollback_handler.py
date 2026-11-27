import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

import rollback_handler as rh

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def make_rs(rev, version, age_min=600, uid="dep-uid"):
    template = {"metadata": {"labels": {"app": "paysentinel", "pod-template-hash": f"h{rev}"}},
                "spec": {"containers": [{"name": "paysentinel", "image": f"repo:{version}"}]}}
    return NS(
        metadata=NS(annotations={rh.REVISION_KEY: str(rev)}, owner_references=[NS(uid=uid)],
                    creation_timestamp=NOW - timedelta(minutes=age_min)),
        spec=NS(template=template),
    )


def make_dep(rev, version, extra_annotations=None):
    container = NS(image=f"repo:{version}", env=[NS(name="APP_VERSION", value=version)])
    return NS(
        metadata=NS(uid="dep-uid", annotations={rh.REVISION_KEY: str(rev), **(extra_annotations or {})}),
        spec=NS(selector=NS(match_labels={"app": "paysentinel"}), template=NS(spec=NS(containers=[container]))),
    )


class FakeApps:
    def __init__(self, dep, rss):
        self.dep, self.rss, self.patches = dep, rss, []
        self.api_client = NS(sanitize_for_serialization=lambda t: json.loads(json.dumps(t)))

    def read_namespaced_deployment(self, name, ns):
        return self.dep

    def list_namespaced_replica_set(self, ns, label_selector):
        assert label_selector == "app=paysentinel"
        return NS(items=self.rss)

    def patch_namespaced_deployment(self, name, ns, body):
        self.patches.append(body)


def test_rolls_back_fresh_bad_release():
    action, reason, target = rh.decide(make_dep(3, "abc123"), [make_rs(2, "good"), make_rs(3, "abc123", 5)],
                                       {"version": "abc123"}, NOW)
    assert action == "rollback" and rh._revision(target) == 2


def test_skips_when_release_is_old():
    action, reason, _ = rh.decide(make_dep(3, "v3"), [make_rs(2, "v2"), make_rs(3, "v3", 90)], {}, NOW)
    assert action == "skip" and "window" in reason


def test_skips_when_alert_names_a_different_version():
    action, reason, _ = rh.decide(make_dep(3, "v3"), [make_rs(2, "v2"), make_rs(3, "v3", 5)], {"version": "v9"}, NOW)
    assert action == "skip" and "v9" in reason


def test_skips_during_cooldown():
    dep = make_dep(3, "v3", {rh.LAST_ROLLBACK_KEY: (NOW - timedelta(minutes=2)).isoformat()})
    action, reason, _ = rh.decide(dep, [make_rs(2, "v2"), make_rs(3, "v3", 5)], {}, NOW)
    assert action == "skip" and "cooldown" in reason


def test_skips_with_no_history():
    action, _, _ = rh.decide(make_dep(1, "v1"), [make_rs(1, "v1", 5)], {}, NOW)
    assert action == "skip"


def test_ignores_replicasets_owned_by_other_deployments():
    apps = FakeApps(make_dep(3, "v3"), [make_rs(2, "v2", uid="someone-else"), make_rs(3, "v3", 5)])
    assert len(rh._owned_replicasets(apps, apps.dep)) == 1


def test_live_patch_restores_previous_template(monkeypatch):
    monkeypatch.setattr(rh, "DRY_RUN", False)
    rss = [make_rs(1, "v1"), make_rs(2, "v2"), make_rs(3, "v3", 0)]
    apps = FakeApps(make_dep(3, "v3"), rss)
    # The real handler uses wall-clock time; make the live RS "just created".
    rss[2].metadata.creation_timestamp = datetime.now(timezone.utc)
    out = rh.handle({"search_name": "x", "result": {"version": "v3"}}, apps=apps)
    assert out["action"] == "rollback"
    template_op, annotation_op = apps.patches[0]
    assert template_op["value"]["spec"]["containers"][0]["image"] == "repo:v2"
    assert "pod-template-hash" not in template_op["value"]["metadata"]["labels"]
    assert annotation_op["path"] == "/metadata/annotations/paysentinel.io~1last-auto-rollback"


def test_dry_run_never_patches():
    rss = [make_rs(2, "v2"), make_rs(3, "v3", 0)]
    rss[1].metadata.creation_timestamp = datetime.now(timezone.utc)
    apps = FakeApps(make_dep(3, "v3"), rss)
    out = rh.handle({"search_name": "x"}, apps=apps)
    assert out["action"] == "dry_run_rollback" and apps.patches == []


@pytest.mark.parametrize("event", [
    {"search_name": "s", "result": {"version": "v7"}},
    {"body": json.dumps({"search_name": "s", "result": {"version": "v7"}})},
])
def test_parse_alert_shapes(event):
    assert rh.parse_alert(event) == {"alert": "s", "version": "v7", "results_link": None}


def test_parse_legacy_replay_payload():
    assert rh.parse_alert({"result": {"savedsearch_name": "old"}})["alert"] == "old"
