# Contributing to Millwright

Contributions are accepted under [Apache-2.0](LICENSE). Submit only code and material you have the right to contribute.

Start with the [issue tracker](https://github.com/CodySwannGT/millwright/issues). A concrete example of a failed outcome is useful even without a proposed fix. Please use synthetic data. Follow the [private disclosure process](SECURITY.md) for security concerns.

1. Fork the project and create a branch from main. Read [AGENTS.md](AGENTS.md) for the design principles. Human and agent contributors use the same review process.
2. Keep the change focused. Prefer general tools and observable feedback. Preserve independent checks, spending limits, project boundaries and recovery paths. Add a regression case that fails for the original reason.
3. Run `cargo test --locked`, `cargo fmt --check` and `cargo clippy --locked --all-targets -- -D warnings`. The [build guide](README.md#build-and-exercise) describes the installed suites. Use a private disposable account and synthetic inputs. Never run untrusted pull requests on a controller with access to real credentials.
4. Open a pull request with what you observed and which tests you could run. CI builds and exercises a locally signed test installation on Linux. It covers a subset of acceptance. Maintainers run broader checks before promotion.

Run `python3 .github/secret_check.py install` once in your clone. It stops a commit or push that contains what looks like a credential, while you can still take it out. It needs [gitleaks](https://github.com/gitleaks/gitleaks). CI makes the same check for everyone, but by then a credential in a public repository has leaked and must be revoked.

GitHub Issues records public requests. An issue or a comment grants no permission to dispatch work, incur charges or publish a release. Contributors can work through GitHub alone. Keep private work graphs, local signing keys and factory state outside the source tree.
