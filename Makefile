.PHONY: install gateway up test evals lint tf-validate

install:            ## install the package with test dependencies
	pip install -e ".[dev]"

gateway:            ## download agentgateway into ./bin
	scripts/get_agentgateway.sh

up:                 ## run every service locally (Ctrl-C to stop)
	python -m gap.devstack up

test:               ## unit, service and (if ./bin/agentgateway exists) end-to-end tests
	pytest -q

evals:              ## start the stack, run the governance evals, write .local/eval-report.md
	python evals/run.py --start

lint:
	ruff check src tests evals

tf-validate:
	cd deploy/agentcore/terraform && terraform fmt -check && terraform init -backend=false -input=false && terraform validate
