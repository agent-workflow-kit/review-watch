.PHONY: verify test live lint fmt fmt-check typecheck mdlint

verify: lint fmt-check typecheck test mdlint

test:
	uv run --locked pytest

# The live suite: human-run only, never part of `verify`. Needs REVIEW_WATCH_LIVE=1 and the
# sandbox settings (docs/live-tests.md); without them it refuses before touching anything.
live:
	uv run --locked pytest -m live tests/live -rs -v

lint:
	uv run --locked ruff check .

fmt:
	uv run --locked ruff format .

fmt-check:
	uv run --locked ruff format --check .

typecheck:
	uv run --locked pyright

mdlint:
	uv run --locked pymarkdown --config .pymarkdown.json scan -r --respect-gitignore .
