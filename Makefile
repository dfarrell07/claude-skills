.PHONY: help lint test unit-test triage-test jira-test interview-test shellcheck markdownlint yamllint gitlint work-summary work-summary-test peers-test delegate-test private-test hooks hooks-test

help:
	@echo "Available targets:"
	@echo "  lint          - Run all linters"
	@echo "  test          - Run linters + unit tests"
	@echo "  unit-test     - Run offline skill tests"
	@echo "  triage-test   - Run offline personal Jira triage tests"
	@echo "  jira-test     - Run offline jira.sh tests"
	@echo "  interview-test - Run offline career-advocate tests"
	@echo "  shellcheck    - Check bash scripts with shellcheck"
	@echo "  markdownlint  - Check markdown files with markdownlint"
	@echo "  yamllint      - Check YAML files with yamllint"
	@echo "  gitlint       - Check commit messages with gitlint"
	@echo "  work-summary  - Generate work summary (last 7 days, or DAYS=N)"
	@echo "  work-summary-test - Run offline work summary regression tests"
	@echo "  peers-test    - Run offline peers tests"
	@echo "  delegate-test - Budget rules, limits, target choice, snapshots, child env and config dirs (offline)"
	@echo "  private-test  - Private data lifecycle with throwaway keys and a scratch remote (offline)"
	@echo "  hooks         - Install .githooks/commit-msg (drops AI attribution lines) into this clone's hooks"
	@echo "  hooks-test    - Test the commit-msg hook in a scratch repository (offline)"
	@echo "  private-sync NAME=x [DIR=]  - Open a newer archive or seal local changes (private/README.md)"
	@echo "  private-status              - What sync would do for every archive"
	@echo "  private-seal|open NAME=x [DIR=] [FORCE=1], private-verify NAME=x, private-rekey,"
	@echo "  private-squash, private-check  - The rest of the lifecycle (IDENTITY=file instead of a YubiKey)"

lint: shellcheck markdownlint yamllint

test: lint unit-test

unit-test:
	@echo "Running cve-agent unit tests..."
	@bash skills/cve-agent/scripts/test.sh --level 1
	@$(MAKE) triage-test jira-test work-summary-test interview-test peers-test delegate-test private-test hooks-test private-check

triage-test:
	@python3 skills/personal-jira-triage/tests/test_triage.py

jira-test:
	@PYTHONDONTWRITEBYTECODE=1 python3 -I skills/jira/tests/test_jira.py

interview-test:
	@python3 skills/career-advocate/tests/test_interview.py
	@PYTHONDONTWRITEBYTECODE=1 python3 skills/career-advocate/tests/test_workflow_authorship.py

shellcheck:
	@echo "Running shellcheck..."
	@find skills -type f -name "*.sh" -exec shellcheck -S warning {} +
	@shellcheck -S warning .githooks/commit-msg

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
	@PYTHONDONTWRITEBYTECODE=1 python3 -I skills/delegate/tests/test_cli.py
	@PYTHONDONTWRITEBYTECODE=1 python3 -I skills/delegate/tests/test_decision.py
	@PYTHONDONTWRITEBYTECODE=1 python3 -I skills/delegate/tests/test_anchor.py
	@PYTHONDONTWRITEBYTECODE=1 python3 -I skills/delegate/tests/test_ghbroker.py
	@PYTHONDONTWRITEBYTECODE=1 python3 -I skills/delegate/tests/test_models.py
	@PYTHONDONTWRITEBYTECODE=1 python3 -I skills/delegate/tests/test_grok.py
	@PYTHONDONTWRITEBYTECODE=1 python3 -I skills/delegate/tests/test_limits.py
	@PYTHONDONTWRITEBYTECODE=1 python3 -I skills/delegate/tests/test_resets.py
	@PYTHONDONTWRITEBYTECODE=1 python3 -I skills/delegate/tests/test_report.py
	@PYTHONDONTWRITEBYTECODE=1 python3 -I skills/delegate/tests/test_seatbelt.py
	@bash skills/delegate/tests/test_config_dir.sh
	@bash skills/delegate/tests/test_sandbox.sh
	@bash skills/delegate/tests/test_seatbelt.sh

private-test:
	@PYTHONDONTWRITEBYTECODE=1 python3 -I private/test_private.py

# Git runs a clone's .git/hooks/commit-msg (a global core.hooksPath hook may chain it); worktrees share that directory.
# An existing, different commit-msg hook is never replaced unless FORCE=1 is on the command line.
hooks:
	@gitdir="$(shell git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"; \
	if [ -z "$$gitdir" ]; then echo "make hooks: not inside a git repository" >&2; exit 1; fi; \
	dest="$$gitdir/hooks/commit-msg"; \
	if cmp -s .githooks/commit-msg "$$dest" && [ -x "$$dest" ]; then \
	  :; \
	elif ! cmp -s .githooks/commit-msg "$$dest" && { [ -e "$$dest" ] || [ -L "$$dest" ]; } \
	    && [ "$(if $(filter 1,$(call cli,FORCE)),1)" != 1 ]; then \
	  echo "make hooks: $$dest already exists and differs; merge it by hand or run make hooks FORCE=1 to replace it" >&2; \
	  exit 1; \
	else \
	  mkdir -p "$$(dirname "$$dest")" && install -m 755 .githooks/commit-msg "$$dest" && echo "Installed the commit-msg hook"; \
	fi

hooks-test:
	@PYTHONDONTWRITEBYTECODE=1 python3 -I .githooks/test_commit_msg.py

# make private-<command> [NAME=x] [DIR=y] [FORCE=1] [IDENTITY=file] runs private/private.py <command>; see
# private/README.md. Variables count only on the command line, never from the environment.
PRIVATE := sync status seal open verify rekey squash check
# Exporting command-line variables to the recipe would expand Make expressions in their values.
unexport NAME DIR FORCE IDENTITY
.PHONY: $(addprefix private-,$(PRIVATE))
cli = $(if $(filter command line,$(origin $(1))),$(value $(1)))
quote = '$(subst ','\'',$(1))'
arg = $(if $(call cli,$(1)),$(call quote,$(call cli,$(1))))
$(addprefix private-,$(PRIVATE)): private-%:
	@python3 -I private/private.py $* $(call arg,NAME) $(call arg,DIR) $(if $(filter 1,$(call cli,FORCE)),--force) \
	  $(if $(call cli,IDENTITY),-i $(call arg,IDENTITY))
