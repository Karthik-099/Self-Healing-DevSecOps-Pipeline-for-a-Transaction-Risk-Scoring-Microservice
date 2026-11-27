# Shortcuts for the things you do every day. Everything runs from paysentinel/.
PY  := paysentinel/.venv/bin/python
PIP := paysentinel/.venv/bin/pip

.PHONY: install test security run run-faulty replay handler site

install:            ## create the venv with app, remediation and scanner deps
	python3 -m venv paysentinel/.venv
	$(PIP) install -q -r paysentinel/app/requirements-dev.txt -r paysentinel/remediation/requirements.txt \
	  -r paysentinel/splunk_simulator/requirements.txt bandit pip-audit

test:               ## unit tests for the scorer, the API and the rollback decisions
	cd paysentinel && .venv/bin/python -m pytest -q

security:           ## the same gates CI runs (gitleaks/trivy run in CI if not installed locally)
	cd paysentinel && .venv/bin/bandit -q -r app remediation -x app/tests,remediation/tests -ll
	cd paysentinel && .venv/bin/pip-audit -r app/requirements.txt -r remediation/requirements.txt
	-command -v gitleaks >/dev/null && gitleaks detect --source . --redact --no-banner
	-command -v trivy >/dev/null && trivy config --exit-code 1 --severity HIGH,CRITICAL paysentinel

run:                ## API + dashboard on http://localhost:8000
	cd paysentinel && APP_VERSION=local .venv/bin/uvicorn --app-dir app main:app --reload --port 8000

run-faulty:         ## a "bad release": 20% of scoring calls fail
	cd paysentinel && APP_VERSION=bad-build FAULT_INJECTION_RATE=0.2 .venv/bin/uvicorn --app-dir app main:app --port 8000

replay:             ## push traffic at the running API and produce Splunk-shaped results + webhook payload
	$(PY) paysentinel/splunk_simulator/run_replay.py --api-url http://localhost:8000 \
	  --out-dir splunk_simulator_output --transactions 250 --inject-error-rate 0 --velocity-burst

handler:            ## rollback webhook on :8081 in dry-run mode (needs a kubeconfig to make decisions)
	cd paysentinel && WEBHOOK_TOKEN=local-dev-token DRY_RUN=true .venv/bin/python remediation/rollback_handler.py serve

site:               ## preview the GitHub Pages site on http://localhost:4000
	python3 -m http.server 4000 --directory docs
