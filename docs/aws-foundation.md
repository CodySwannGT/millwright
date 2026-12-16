# Optional AWS foundation

Use this stack for a fresh commercial AWS account that needs networking and a bucket for a [factory](operator.md) or CI. Reuse an approved network and bucket when available. Plan one foundation per account. Sharing it does not grant either workload access to the other’s artifacts.

## Choose the network

For a small deployment where a public address is permitted, set `"publicIpv4": true` in both the foundation and workload configurations. This avoids the NAT gateway hourly and processing charges and allocates no Elastic IP. The stack creates one subnet with a default route to the [internet gateway](https://docs.aws.amazon.com/vpc/latest/userguide/VPC_Internet_Gateway.html). Automatic public address assignment stays off. Each host must explicitly request a public IPv4 address at launch for outbound internet access. Each assigned address incurs an hourly fee and may change after a stop and start.

For private workloads, omit `publicIpv4` or set it to `false` in both configurations. This default creates a private workload subnet and a second subnet for a [public NAT gateway](https://docs.aws.amazon.com/vpc/latest/userguide/vpc-nat-gateway.html) with one Elastic IP. Only the NAT subnet routes directly to the internet gateway. Workloads can share that outbound address.

Both designs use an IPv4 VPC with DNS enabled in a single availability zone. Millwright host security groups block unsolicited inbound connections, including on publicly addressed hosts. Keep inbound rules empty. A public address makes the host directly routable, so opening a port can expose it to the internet. Avoid the VPC default security group, which permits connections between members. Neither design filters outbound destinations. Use the client's existing architecture if it requires redundancy, a proxy or centralized inspection.

## Plan and review

Choose a standard zone available to the target account. Verify the desired EC2 instance types are offered there. Check network overlap with connected VPCs, VPNs and planned routes. The optional `cidr` must be an aligned private IPv4 `/20`. The default `10.76.0.0/20` contains the routed subnet `10.76.8.0/24`. Private mode adds `10.76.0.0/21` for workloads.

Keep the configuration private. Replace the example account, profile and zone with the client's approved values. Credentials remain in the AWS CLI credential chain.

```sh
umask 077
cat >foundation.json <<'JSON'
{
  "account": "123456789012",
  "profile": "work",
  "region": "us-east-1",
  "az": "us-east-1a",
  "cidr": "10.76.0.0/20",
  "publicIpv4": false
}
JSON
millwright foundation plan work --config foundation.json
```

Review the plan and synthesized CloudFormation template for `millwright-foundation-work`. Confirm the intended account and region with the client. Check service quotas for VPCs, public IPv4 addresses and, in private mode, NAT gateways. Resource creation requires separate approval for scope and spending.

* **Costs** depend on host count and traffic. Compare [public IPv4 and NAT rates](https://aws.amazon.com/vpc/pricing/) for the expected hours and bytes. A private stack continues to incur NAT and Elastic IP charges even with zero hosts. Include outbound transfers and [S3 storage and requests](https://aws.amazon.com/s3/pricing/) in either budget.
* **Permissions** include identity and resource inspection, CloudFormation stack creation and readback. The deploying principal or stack role needs EC2 actions for VPCs, DNS attributes, subnets, route tables and associations, internet gateways and attachments, and tags. Only private mode requires Elastic IP and NAT gateway permissions. It needs S3 bucket creation, encryption, ownership, public access block, lifecycle and bucket policy management. Include reads for stabilization and the corresponding network cleanup permissions for rollback. Scope grants to the intended account and region. The template creates no IAM roles and grants no object access.
* **Storage** uses a generated same-account bucket with SSE-S3, bucket-owner enforcement, all four public access blocks and a TLS requirement. Writers under `millwright/*` and `millwright-ci/*` must use [conditional creation](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes-enforce.html) with `If-None-Match: *` on PutObject or CompleteMultipartUpload. Use digest-based keys. Incomplete multipart uploads are aborted after seven days. Completed objects have no automatic expiry. Versioning and Object Lock are off. Keep delete rights away from uploaders and workers.

## Create and use

Only after approval for the reviewed digest, run

```sh
millwright foundation deploy work --approve REVIEWED_SHA256
millwright foundation status work
```

After an interrupted operation, inspect status and CloudFormation events before another attempt. Wait for creation to complete. Keep the account, profile and region identical in workload configuration. Map the stack outputs as follows.

| Stack output | Factory configuration |
| --- | --- |
| `VpcId` | `vpc` |
| `SubnetId` | `subnet` (routed when `publicIpv4` is true, otherwise private) |
| `AvailabilityZone` | `az` |
| `Bucket` | `bucket` |

For a factory, fill those fields in the AWS example and complete the remaining [host selections and inspection](operator.md). Run `millwright factory init forge --config forge.json` with the completed file. Workload deployment, source access and paid agent use each remain separate decisions.

## Teardown

Obtain separate deletion authorization. Inventory dependent factories, runners, network interfaces, stored bundles and backups. Remove dependencies or migrate them first and verify recovery paths. Review any termination protection before an authorized administrator deletes the foundation stack through CloudFormation. For private mode, confirm that NAT and the Elastic IP are gone. Check for resources left by failed creates or deletes.

The bucket and [its policy](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-s3-bucketpolicy.html) are retained on deletion and replacement. Record the bucket name before removing the stack. Storage charges continue until the owner separately archives or deletes the objects and cleans up the bucket under their retention policy. Recreating the stack allocates a new bucket.

## Local verification

From a checkout with Node 22, use a disposable directory. The initial dependency install needs the npm registry or a populated cache. The tests require no AWS credentials or network.

```sh
scratch=$(mktemp -d)
cp scripts/aws/package*.json scripts/aws/foundation*.cjs "$scratch/"
(cd "$scratch" && npm ci --ignore-scripts --no-audit --no-fund && node --test foundation.test.cjs)
```
