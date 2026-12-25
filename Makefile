SHELL := /bin/sh
NPM_CACHE_MODE ?= --offline
.PHONY: build accept demo recovery providers deps test worker-image
deps: worker-image
	cargo fetch --locked
	npm ci --ignore-scripts --no-audit --no-fund
	./node_modules/.bin/playwright install chromium --only-shell
	docker pull node@sha256:5ec23b7c622b00547753bc6ffd78085dd868a68aeb41c8e0a1418f033e13d96d
	docker pull ruby@sha256:65680693964528b522a38d85ec5065538c7ab9e75268802aab9770f39ee56de0

worker-image:
	docker pull python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

build:
	cargo build --release --frozen
	npm ci $(NPM_CACHE_MODE) --ignore-scripts --no-audit --no-fund
	python3 -B scripts/release.py build --out dist

test:
	cargo test --frozen
	python3 -B -m unittest discover -s tests -v

accept demo recovery providers: build
	cargo test --frozen
	python3 -B scripts/accept.py $@

.PHONY: dogfood
dogfood:
	python3 -B scripts/dogfood.py
