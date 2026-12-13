# prr - install and maintenance. Needs uv: https://docs.astral.sh/uv/getting-started/installation/
SKILL_DIR ?= $(or $(CLAUDE_CONFIG_DIR),$(HOME)/.claude)/skills/prr

.PHONY: help install uninstall skill doctor smoke watch-install watch-uninstall test test-fast lint dev

help:
	@echo "make install          install the prr command (editable: edits here apply at once)"
	@echo "make skill            add the /prr command to Claude Code"
	@echo "make doctor           check the setup;  make smoke  also makes one tiny real Claude call"
	@echo "make watch-install    notify you about PRs that need your review (macOS launchd, every 10 min)"
	@echo "make watch-uninstall  stop that"
	@echo "make test             full test suite (includes the real Claude Code binary against a mock API)"
	@echo "make test-fast        everything except the real-binary tests"
	@echo "make lint             ruff, and zizmor on the CI workflow (offline)"
	@echo "make uninstall        remove the command and the skill (keeps config, reports and state)"

install:
	uv tool install --force --editable .
	@command -v prr >/dev/null || echo "note: add $$(uv tool dir --bin) to your PATH (or run: uv tool update-shell)"
	@echo "installed. Next: make doctor && make smoke"

skill:
	@mkdir -p "$(SKILL_DIR)"
	@ln -sfn "$(CURDIR)/skill/SKILL.md" "$(SKILL_DIR)/SKILL.md"
	@echo "added /prr to Claude Code ($(SKILL_DIR))"

uninstall: watch-uninstall
	-uv tool uninstall prr
	@rm -rf "$(SKILL_DIR)"
	@echo "removed. Kept: ~/.config/prr, ~/.local/share/prr (reports), ~/.local/state/prr"

doctor:
	prr doctor

smoke:
	prr doctor --smoke

watch-install:
	prr watch install

watch-uninstall:
	-@command -v prr >/dev/null && prr watch uninstall || true

dev:
	uv sync

test:
	uv run pytest

test-fast:
	uv run pytest -m "not cli"

lint:
	uv run ruff check src tests
	uv run zizmor --offline .github
