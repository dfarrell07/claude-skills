.PHONY: help lint test unit-test triage-test shellcheck markdownlint yamllint gitlint work-summary work-summary-test peers-test delegate-test private-test private-check private-seal private-open

help:
	@echo "Available targets:"
	@echo "  lint          - Run all linters"
	@echo "  test          - Run linters + unit tests"
	@echo "  unit-test     - Run offline skill tests"
	@echo "  triage-test   - Run offline personal Jira triage tests"
	@echo "  shellcheck    - Check bash scripts with shellcheck"
	@echo "  markdownlint  - Check markdown files with markdownlint"
	@echo "  yamllint      - Check YAML files with yamllint"
	@echo "  gitlint       - Check commit messages with gitlint"
	@echo "  work-summary  - Generate work summary (last 7 days, or DAYS=N)"
	@echo "  work-summary-test - Run offline work summary regression tests"
	@echo "  peers-test    - Run offline peers tests"
	@echo "  delegate-test - Budget timing rules and each account's Claude config dir (offline)"
	@echo "  private-test  - Seal/open round trip with throwaway keys (offline)"
	@echo "  private-check - Tracked private/ files are ciphertext for recipients"
	@echo "  private-seal  - Encrypt SRC into private/NAME.tar.gz.age (FORCE=1: replace one from elsewhere)"
	@echo "  private-open  - Decrypt private/NAME.tar.gz.age into a new DEST with a YubiKey"

lint: shellcheck markdownlint yamllint

test: lint unit-test

unit-test:
	@echo "Running cve-agent unit tests..."
	@bash skills/cve-agent/scripts/test.sh --level 1
	@$(MAKE) triage-test work-summary-test peers-test delegate-test private-test private-check

triage-test:
	@python3 skills/personal-jira-triage/tests/test_triage.py

shellcheck:
	@echo "Running shellcheck..."
	@find skills -type f -name "*.sh" -exec shellcheck -S warning {} +

markdownlint:
	@echo "Running markdownlint..."
	@npx markdownlint-cli2 "**/*.md" "#node_modules"

yamllint:
	@echo "Running yamllint..."
	@yamllint --strict .

gitlint:
	@echo "Running gitlint..."
	@gitlint --commits origin/main..HEAD

work-summary-test:
	@PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s skills/work-summary/tests -p 'test_*.py'

work-summary:
	@set -eu; run_dir=$$(mktemp -d "$${TMPDIR:-/tmp}/work-summary.XXXXXX"); \
	  bash skills/work-summary/scripts/work-summary.sh "$${DAYS:-7}" > "$$run_dir/data.json"; \
	  bash skills/work-summary/scripts/render-report.sh "$$run_dir/data.json" > "$$run_dir/report.md"; \
	  cat "$$run_dir/report.md"; \
	  echo "Report saved to $$run_dir/report.md" >&2

peers-test:
	@PYTHONDONTWRITEBYTECODE=1 python3 skills/peers/tests/test_peers.py

delegate-test:
	@PYTHONDONTWRITEBYTECODE=1 python3 -I skills/delegate/tests/test_budget.py
	@bash skills/delegate/tests/test_config_dir.sh

private-test:
	@PYTHONDONTWRITEBYTECODE=1 python3 -I private/test_private.py

private-check:
	@python3 -I private/private.py check

private-seal:
	@test -n "$(NAME)" && test -n "$(SRC)" || { echo "usage: make private-seal NAME=<name> SRC=<dir> [FORCE=1]" >&2; exit 2; }
	@python3 -I private/private.py seal "$(NAME)" "$(SRC)" $(if $(filter 1,$(FORCE)),--force)

private-open:
	@test -n "$(NAME)" && test -n "$(DEST)" || { echo "usage: make private-open NAME=<name> DEST=<new dir>" >&2; exit 2; }
	@python3 -I private/private.py open "$(NAME)" "$(DEST)"
