# GitHub Actions reader

Run [github.cjs](github.cjs) in an isolated, trusted Node 20 job with `permissions: { id-token: write }`. Use the reviewed client as inline source or from a trusted runner image. No checkout or npm install is needed. The runner must have a private route to the gateway. Keep untrusted code and additional actions out of this job.

Supply the operator-approved `MW_GATEWAY_ADDRESS` (private IPv4), `MW_GATEWAY_PORT` (default 8443), `MW_GATEWAY_CERT` (the complete server leaf PEM, including newlines), `MW_GATEWAY_SUBJECT` (gateway client name) and `MW_GATEWAY_AUDIENCE`. The client verifies the certificate's IP SAN and exact leaf bytes. Review a changed certificate before updating the pin.

```sh
node github.cjs
node github.cjs counts
```

The first invocation lists operations. Replace `counts` with the named operation to call. Each invocation requests a fresh ID token using GitHub's injected `ACTIONS_ID_TOKEN_REQUEST_URL` and `ACTIONS_ID_TOKEN_REQUEST_TOKEN`. No token is passed on the command line. Keep network debugging and shell tracing disabled. The gateway must pin the exact workflow revision and matching claims.

Success prints one JSON line with `ok` and `result`. Handle projected fields as untrusted data and ensure the approved projection is appropriate for workflow logs. Failure exits nonzero with a generic error. Review the gateway audit before retrying an uncertain result.
