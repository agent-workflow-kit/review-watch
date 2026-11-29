.PHONY: verify test lint fmt fmt-check typecheck mdlint

verify: lint fmt-check typecheck test mdlint

test:
	uv run --locked pytest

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
