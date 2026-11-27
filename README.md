# PaySentinel

**A transaction risk-scoring service whose pipeline won't ship insecure code, and undoes a bad release by itself.**

[![security-gates](https://github.com/Karthik-099/Self-Healing-DevSecOps-Pipeline-for-a-Transaction-Risk-Scoring-Microservice/actions/workflows/security-gates.yml/badge.svg)](https://github.com/Karthik-099/Self-Healing-DevSecOps-Pipeline-for-a-Transaction-Risk-Scoring-Microservice/actions/workflows/security-gates.yml)

**Live page:** <https://karthik-099.github.io/Self-Healing-DevSecOps-Pipeline-for-a-Transaction-Risk-Scoring-Microservice/>
On the page you can break a release and watch it heal, score a transaction, or generate the setup commands for your own AWS and Splunk.

---

## The problem

Most rollback setups only catch a release that **never starts**: the pods crash, readiness fails, the rollout stalls.
The expensive failures are different. A release passes every health check, then quietly fails one payment in ten.
`/health` says `ok`, Kubernetes is happy, and the error budget is gone by the time someone looks.

PaySentinel handles both cases, in two separate places:

| | Catches | Where | How |
|---|---|---|---|
| **Layer 1** | releases that never get healthy | Jenkins, at deploy time | `rollout status` with a 120s progress deadline → `rollout undo` → build fails |
| **Layer 2** | releases that go bad *after* looking healthy | Splunk + rollback handler, at runtime | per-version error rate / p95 alert → webhook → restore previous ReplicaSet |

Before any of that, every commit has to clear **six security gates**.

---

## Architecture

```mermaid
flowchart LR
    dev([git push]) --> gates

    subgraph gates[Security gates · Jenkins + GitHub Actions]
        direction TB
        g1[gitleaks<br/>secrets] --> g2[pytest] --> g3[bandit + SonarQube<br/>SAST]
        g3 --> g4[pip-audit<br/>dependency CVEs] --> g5[trivy config<br/>Terraform + K8s] --> g6[trivy image<br/>container CVEs]
    end

    gates -->|main / release/*| hub[(Docker Hub<br/>tag = git SHA)]
    hub --> eks

    subgraph aws[AWS · provisioned by Terraform]
        subgraph eks[EKS · namespace paysentinel · restricted PSA]
            app[PaySentinel pods<br/>FastAPI · HPA 2-8 · PDB]
            rh[rollback-handler<br/>least-privilege RBAC]
        end
        fb[Fluent Bit DaemonSet<br/>namespace logging]
    end

    app -- JSON logs with version --> fb -- HEC over TLS --> splunk[(Splunk<br/>per-version error rate + p95)]
    splunk -- alert webhook + token --> rh
    rh -- patch template to<br/>previous ReplicaSet --> app
    rh -. audit event .-> fb
    gates -. rollout never healthy:<br/>rollout undo .-> app
```

### What happens when a bad release goes out

```mermaid
sequenceDiagram
    autonumber
    participant J as Jenkins
    participant K as EKS
    participant S as Splunk
    participant H as Rollback handler

    J->>K: apply deployment (image abc1234, APP_VERSION=abc1234)
    K-->>J: rollout complete, readiness green
    Note over K: release passes health checks<br/>but 10% of /score calls fail
    K->>S: ERROR logs, each tagged version=abc1234
    S->>S: every minute: error_rate_pct by version over 5 min
    S->>H: POST /webhook?token=… {search_name, result: {version: abc1234}}
    H->>K: read deployment + its ReplicaSets
    H->>H: guardrails: cooldown · history · window · version match
    H->>K: JSON-patch spec.template ← previous ReplicaSet
    H->>S: remediation_decision event (audit trail)
    K-->>S: error rate back to baseline
```

### Guardrails: when the handler refuses to act

An auto-rollback that fires at the wrong moment causes its own outage, so the handler is mostly a list of reasons **not** to act:

1. **Bad token** → `401`. The token is compared in constant time.
2. **Cooldown.** It already rolled back in the last 15 min (stored as an annotation on the Deployment, so it survives restarts). It won't flap.
3. **No history.** There's no earlier revision to go back to.
4. **Outside the window.** The live release is older than 30 min, so this isn't a bad deploy. It's something a human needs to look at.
5. **Version mismatch.** The alert names a version that isn't live (someone already fixed it, or the alert is stale).

Every decision, including "do nothing", goes out as one JSON line (`event=remediation_decision`) and ends up in Splunk next to the incident.
`DRY_RUN=true` is the default, so you can watch it make the right calls before you let it act.

---

## What's in the repo

```
.github/workflows/security-gates.yml   the six gates on every push / PR (never deploys)
docs/index.html                        GitHub Pages site: simulator, scorer, setup runbook generator
Makefile                               make test | security | run | run-faulty | replay | site
docker-compose.yml                     local Jenkins + SonarQube + Splunk + app
Dockerfile.jenkins                     Jenkins with kubectl, aws, trivy, gitleaks (pinned)

paysentinel/
  app/
    main.py                 FastAPI: POST /score, GET /health, /metrics, / (dashboard)
    risk_model.py           rule-based scorer with per-account velocity tracking
    logging_config.py       JSON logs: the contract Splunk relies on
    tests/
  remediation/
    rollback_handler.py     webhook server + Lambda entry + decision logic
    Dockerfile
    tests/                  every guardrail has a test, using fake K8s objects
  k8s/
    namespace.yaml          namespace (restricted Pod Security) + service account
    deployment.yaml         hardened pod spec, revisionHistoryLimit, progressDeadlineSeconds
    service.yaml  hpa.yaml  pdb.yaml
    fluent-bit.yaml         DaemonSet + config → Splunk HEC (own namespace: needs hostPath)
    remediation/rollback-handler.yaml   SA + Role (get/patch 1 deployment) + Deployment + Service
  splunk/
    searches.spl            dashboards + the alert + remediation audit search
    savedsearches.conf      the alert, ready to drop into Splunk
  splunk_simulator/         replay traffic and produce Splunk-shaped results without Splunk
  infra/terraform/          VPC + EKS (spot nodes) + ECR + IRSA
  ui/index.html             in-app dashboard served at /
  Jenkinsfile
```

---

## Run it locally (no cloud needed)

```bash
make install        # venv with app, handler and scanner deps
make test           # 32 tests: scoring, API, every rollback guardrail
make security       # bandit + pip-audit (+ gitleaks/trivy if you have them)
make run            # http://localhost:8000 (dashboard) and http://localhost:8000/docs (OpenAPI)
```

Score something:

```bash
curl -s localhost:8000/score -H 'Content-Type: application/json' -d '{
  "transaction_id": "tx-001", "amount": 9000, "merchant_category": "grocery",
  "country": "NG", "timestamp": "2026-01-01T00:00:00Z", "account_age_days": 10
}'
# {"transaction_id":"tx-001","risk_score":75,"flagged":true,
#  "reasons":["amount 9000.0 exceeds typical grocery threshold of 500", ...],"version":"local"}
```

### Simulate a bad release

```bash
make run-faulty     # APP_VERSION=bad-build, 20% of scoring calls throw
make replay         # in another terminal: traffic → Splunk-shaped logs + alert + webhook payload
cat splunk_simulator_output/alert_webhook_payload.json
# {"search_name": "paysentinel_release_unhealthy", "result": {"version": "bad-build", ...}}
```

That payload has the same shape Splunk's webhook action sends, so you can POST it at the handler (`make handler`).

### Preview the website

```bash
make site           # http://localhost:4000
```

Click **Connect your stack**, enter `http://localhost:8000`, and the scorer on the page talks to your running API.

---

## Deploying for real

The website's **Connect your stack** section generates these commands with your own values filled in. In short:

1. **AWS.** `terraform apply` in `paysentinel/infra/terraform` (S3 state bucket first). Pass `admin_cidrs`, the IPs allowed to reach the EKS API (yours and Jenkins's). Then run `aws eks update-kubeconfig`.
2. **Splunk.** Create index `paysentinel` and a HEC token, `kubectl apply -f k8s/fluent-bit.yaml`, and put host + token in the `splunk-hec` secret (namespace `logging`).
3. **Jenkins.** Build `Dockerfile.jenkins` and add the credentials `dockerhub-credentials` and `kubeconfig-eks`, plus a SonarQube server named `SonarQube`. Then point a Multibranch job at `paysentinel/Jenkinsfile` and set `DOCKERHUB_REPO`.
4. **Rollback handler.** Build `paysentinel/remediation`, create the `rollback-webhook` token secret, and apply `k8s/remediation/rollback-handler.yaml`. Expose it to Splunk over TLS.
5. **Alert.** Install `splunk/savedsearches.conf` with your handler URL and token.
6. **Prove it.** In staging, set `FAULT_INJECTION_RATE=0.2`, push, and watch the alert and the (dry-run) decision. Flip `DRY_RUN=false` once you trust it.

### Secrets you need to supply

| Secret | Where it lives |
|---|---|
| Docker Hub login | Jenkins credential `dockerhub-credentials` |
| EKS kubeconfig | Jenkins credential `kubeconfig-eks` |
| Splunk HEC host + token | K8s secret `logging/splunk-hec` |
| Rollback webhook token | K8s secret `paysentinel/rollback-webhook` (generate with `openssl rand -hex 24`) |
| Slack webhook (optional) | `SLACK_WEBHOOK_URL` env on the handler, https only |
| AWS credentials | your shell / CI role for Terraform |

None of these go in git; gitleaks blocks the commit if one does.

---

## Configuration

| Variable | Component | Default | What it does |
|---|---|---|---|
| `APP_VERSION` | app | `dev` | stamped on every log line and response. Jenkins sets it to the git SHA |
| `FAULT_INJECTION_RATE` | app | `0` | fraction of `/score` calls that fail on purpose, for rehearsing incidents |
| `ALLOWED_ORIGINS` | app | `*` | CORS origins, comma-separated. Set it to your Pages URL in production |
| `DRY_RUN` | handler | `true` | log the decision without patching anything |
| `RECENT_DEPLOY_WINDOW_MINUTES` | handler | `30` | only releases younger than this are rolled back automatically |
| `COOLDOWN_MINUTES` | handler | `15` | minimum gap between two automatic rollbacks |
| `WEBHOOK_TOKEN` | handler | none | required. The server refuses to start without it |

---

## Scoring rules

| Signal | Points |
|---|---|
| Amount above the category's usual ceiling (grocery 500, restaurant 300, fuel 200, entertainment 1000, healthcare 3000, electronics 5000, travel 10000, other 2000) | +25 |
| Zero or negative amount | +20 |
| High-risk origin country (NG, RU, KP, IR, BY, MM, SY, YE, SO, LY) | +30 |
| Account < 30 days / < 90 days old | +20 / +10 |
| More than 5 transactions from one account in 5 minutes | +30 |

Capped at 100; **60 or more is flagged.** Every score comes with the reasons behind it, because "declined, score 72" with no reason isn't something a fraud analyst can act on.

---

## Design decisions

- **Rules, not ML.** The point of this project is the delivery pipeline. A transparent rule engine makes it obvious when a release changes behaviour, and that change is exactly what the pipeline has to catch.
- **Roll back by version, not just "something is wrong".** Splunk groups by `version`, and the handler checks that version is the one live. Without this, a late alert can roll back the *fix*.
- **Re-apply the old pod template, the way kubectl does.** `kubectl rollout undo` is client-side logic, and the old `rollbackTo` API was removed from Kubernetes. The handler copies the previous ReplicaSet's template into the Deployment with a JSON patch.
- **The webhook token goes in the query string.** Splunk's webhook action can't set custom headers. The handler accepts the header too, for callers that can.
- **Every IaC exception is written down.** `.trivyignore` lists the two findings that are accepted on purpose (public-but-IP-restricted EKS API, node egress), each with its reason and when to revisit it.
- **The GitHub Pages site holds no credentials.** It can't: anything in a static page is public. It talks only to the PaySentinel API, and it *generates* the AWS/Splunk commands rather than calling those services.

## Known limits and what I'd do next

- **Velocity is per pod.** With several replicas, a burst can be split across pods and slip under the threshold. Next step: move it to Redis or DynamoDB (`INCR` + TTL per account). The IRSA role is already there for it.
- **The handler runs as a single replica.** That's fine at alert volume, and the cooldown annotation makes a duplicate alert harmless. It isn't HA.
- **Canary analysis.** Today the whole release rolls out, then gets judged. Argo Rollouts with the same Splunk query as an analysis template would let 10% of traffic decide.
- **Model drift.** `searches.spl` #7 already tracks the flag rate per release. Alerting on a sudden shift would catch "healthy but wrong" releases, too.
