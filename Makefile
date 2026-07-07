PYTHON ?= python3
SCRIPT := scripts/export.py
COMMON_ARGS := --no-prompt
EXTRA_ARGS ?=

.PHONY: help tree comments files gedcom manifest full resume download-only refresh dedup-dry-run dedup-rename-dry-run dedup-rename dedup-prepare dedup-apply

help:
	@echo "Targets:"
	@echo "  make full          # tree + comments + files + gedcom"
	@echo "  make manifest      # tree + comments only"
	@echo "  make tree          # tree only"
	@echo "  make comments      # comments only (uses saved tree/state)"
	@echo "  make files         # files only (uses saved attachment manifest)"
	@echo "  make gedcom        # build GEDCOM from saved state (offline)"
	@echo "  make resume        # comments + files + gedcom"
	@echo "  make download-only # resume downloads from manifest/index"
	@echo "  make refresh       # force tree refresh, then comments + files + gedcom"
	@echo "  make dedup-dry-run # analyze attachment dedup candidates (no changes)"
	@echo "  make dedup-rename-dry-run # preview attachment rename plan"
	@echo "  make dedup-rename  # apply attachment rename plan"
	@echo "  make dedup-prepare # combined dry-run: dedup analysis + rename plan"
	@echo "  make dedup-apply   # combined apply: dedup analysis + rename apply"
	@echo ""
	@echo "Optional: EXTRA_ARGS='--comments-start-index 1 --comments-end-index 20'"

tree:
	$(PYTHON) $(SCRIPT) $(COMMON_ARGS) --phases tree $(EXTRA_ARGS)

comments:
	$(PYTHON) $(SCRIPT) $(COMMON_ARGS) --phases comments $(EXTRA_ARGS)

files:
	$(PYTHON) $(SCRIPT) $(COMMON_ARGS) --phases files --download-files $(EXTRA_ARGS)

gedcom:
	$(PYTHON) $(SCRIPT) $(COMMON_ARGS) --from-state $(EXTRA_ARGS)

manifest:
	$(PYTHON) $(SCRIPT) $(COMMON_ARGS) --manifest-only $(EXTRA_ARGS)

full:
	$(PYTHON) $(SCRIPT) $(COMMON_ARGS) --phases tree,comments,files,gedcom --download-files $(EXTRA_ARGS)

resume:
	$(PYTHON) $(SCRIPT) $(COMMON_ARGS) --phases comments,files,gedcom --download-files $(EXTRA_ARGS)

download-only:
	$(PYTHON) $(SCRIPT) $(COMMON_ARGS) --download-only --download-files $(EXTRA_ARGS)

refresh:
	$(PYTHON) $(SCRIPT) $(COMMON_ARGS) --phases tree,comments,files,gedcom --download-files --refresh-tree $(EXTRA_ARGS)

dedup-dry-run:
	$(PYTHON) $(SCRIPT) --dedup-dry-run $(EXTRA_ARGS)

dedup-rename-dry-run:
	$(PYTHON) $(SCRIPT) --dedup-rename-dry-run $(EXTRA_ARGS)

dedup-rename:
	$(PYTHON) $(SCRIPT) --dedup-rename $(EXTRA_ARGS)

dedup-prepare:
	$(PYTHON) $(SCRIPT) --dedup-prepare $(EXTRA_ARGS)

dedup-apply:
	$(PYTHON) $(SCRIPT) --dedup-apply $(EXTRA_ARGS)
