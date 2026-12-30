# Verifying local agent integration

A passing controller test alone cannot establish native skill discovery. A project must work in a fresh clone without a controller home. Inspect the two host-specific copies of the Millwright skill and the project instructions. Compare with a checkout missing the skill, keeping the rest of the environment fixed. Check that the native client lists the project copy in the first case only. A file on disk or a global skill with the same name can give a misleading result.

For a change to the integration, use the public CLI tests in `tests/test_embedded.py`, `tests/test_embedded_context.py` and `tests/test_readiness_inventory.py`. They exercise installation, removal, user edits, isolated search and shared evidence. The discovery comparison still requires the relevant native client.
