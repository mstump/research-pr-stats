.PHONY: lint-md install

install:
	uv sync

lint-md:
	npx --yes markdownlint-cli2 "**/*.md" "#node_modules"
