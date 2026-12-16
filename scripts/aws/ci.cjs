#!/usr/bin/env node
'use strict'

// Offline synthesis. Target inspection verifies the Ubuntu image, subnet, CPU and parameter metadata.
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const cdk = require('aws-cdk-lib')
const { aws_ec2: ec2, aws_iam: iam, aws_cloudwatch: cw } = cdk

function validate(p) {
  const fields = {
    name: /^[a-z][a-z0-9-]{0,30}[a-z0-9]$/,
    account: /^\d{12}$/,
    region: /^(?!cn-|us-gov-|us-iso)[a-z]{2}(-[a-z]+)+-\d+$/,
    az: /^[a-z0-9-]+[a-z]$/,
    vpc: /^vpc-([a-f0-9]{8}|[a-f0-9]{17})$/,
    subnet: /^subnet-([a-f0-9]{8}|[a-f0-9]{17})$/,
    ami: /^ami-([a-f0-9]{8}|[a-f0-9]{17})$/,
    instanceType: /^[a-z][a-z0-9-]*\.[a-z0-9]+$/,
    bucket: /^(?!.*\.\.)(?!\d+\.\d+\.\d+\.\d+$)[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$/,
    sha256: /^[a-f0-9]{64}$/,
    githubParameter: /^(?!\/(aws|ssm))(?:\/(?!\.+(?:\/|$))[\w.-]+){0,15}$/i
  }
  for (const [key, rule] of Object.entries(fields)) {
    if (typeof p[key] !== 'string' || !rule.test(p[key])) throw Error('Invalid ' + key)
  }
  if (Object.keys(p).length !== Object.keys(fields).length + 3 || typeof p.publicIpv4 !== 'boolean' ||
      !Number.isInteger(p.storageGiB) || p.storageGiB < 50 || p.storageGiB > 16384 ||
      p.az.slice(0, -1) !== p.region || p.githubParameter.length > 950 ||
      p.key !== `millwright-ci/${p.name}/${p.sha256}.tar.gz`) throw Error('Invalid CI configuration')
}

function bootstrap(p, stack) {
  return cdk.Fn.base64(`#!/bin/bash
set -euo pipefail
export PATH=/snap/bin:$PATH AWS_REGION='${p.region}' AWS_DEFAULT_REGION='${p.region}'
export AWS_PAGER='' AWS_RETRY_MODE=standard AWS_MAX_ATTEMPTS=8 DEBIAN_FRONTEND=noninteractive
stage=''
finish() {
  local code=$1 status=FAILURE
  trap - EXIT
  cd /
  if [[ -n "$stage" ]]; then rm -rf -- "$stage"; fi
  if [[ "$code" == 0 ]]; then status=SUCCESS; fi
  aws cloudformation signal-resource --stack-name '${stack.stackId}' --logical-resource-id Host --unique-id bootstrap --status "$status"
  exit "$code"
}
trap 'finish "$?"' EXIT
grep -qx ID=ubuntu /etc/os-release
[[ "$(uname -m)" == x86_64 ]]
# A mirror can publish new packages while an older index is cached.
for delay in 0 15 45; do
  sleep "$delay"
  if apt-get -o Acquire::Retries=3 -o Acquire::http::No-Cache=true update --error-on=any; then break; fi
  if [[ "$delay" == 45 ]]; then exit 1; fi
done
apt-get -o DPkg::Lock::Timeout=300 -y install ca-certificates snapd tar coreutils gzip
snap wait system seed.loaded
if ! command -v aws >/dev/null; then snap install aws-cli --classic; fi
umask 077
stage=$(mktemp -d /root/millwright-ci.XXXXXXXX)
cd "$stage"
aws s3api get-object --expected-bucket-owner '${p.account}' --bucket '${p.bucket}' --key '${p.key}' bundle.tar.gz >/dev/null
echo '${p.sha256}  bundle.tar.gz' | sha256sum --check --strict -
mkdir payload
tar --no-same-owner --no-same-permissions -xzf bundle.tar.gz -C payload
cd payload
bash ./ushr_bootstrap.sh
`)
}

const grant = (Action, Resource) => ({ Effect: 'Allow', Action, Resource })

function synth(input) {
  const p = { githubParameter: '', publicIpv4: false, ...input }
  validate(p)
  const outdir = fs.mkdtempSync(path.join(os.tmpdir(), 'millwright-ci-'))
  try {
    const app = new cdk.App({ outdir, autoSynth: false, analyticsReporting: false })
    const name = 'millwright-ci-' + p.name
    const stack = new cdk.Stack(app, name, {
      env: { account: p.account, region: p.region },
      synthesizer: new cdk.BootstraplessSynthesizer()
    })
    const permissions = [
      grant(['ssm:UpdateInstanceInformation', 'ssmmessages:CreateControlChannel', 'ssmmessages:CreateDataChannel',
        'ssmmessages:OpenControlChannel', 'ssmmessages:OpenDataChannel'], '*'),
      grant('s3:GetObject', `arn:aws:s3:::${p.bucket}/${p.key}`),
      grant('cloudformation:SignalResource', stack.stackId)
    ]
    if (p.githubParameter) permissions.push(grant('ssm:GetParameter',
      `arn:aws:ssm:${p.region}:${p.account}:parameter${p.githubParameter}`))
    const role = new iam.CfnRole(stack, 'HostRole', {
      assumeRolePolicyDocument: {
        Version: '2012-10-17',
        Statement: [{ Effect: 'Allow', Action: 'sts:AssumeRole', Principal: { Service: 'ec2.amazonaws.com' } }]
      },
      policies: [{ policyName: 'RunnerHost', policyDocument: { Version: '2012-10-17', Statement: permissions } }]
    })
    const profile = new iam.CfnInstanceProfile(stack, 'HostProfile', { roles: [role.ref] })
    const sg = new ec2.CfnSecurityGroup(stack, 'Outbound', {
      vpcId: p.vpc, groupDescription: 'No inbound rules. Subnet controls egress.',
      securityGroupEgress: [{ ipProtocol: '-1', cidrIp: '0.0.0.0/0' }]
    })
    const host = new ec2.CfnInstance(stack, 'Host', {
      imageId: p.ami, instanceType: p.instanceType,
      creditSpecification: /^t3a?\./.test(p.instanceType) ? { cpuCredits: 'standard' } : undefined,
      networkInterfaces: [{ deviceIndex: '0', subnetId: p.subnet, groupSet: [sg.attrGroupId],
        associatePublicIpAddress: p.publicIpv4, deleteOnTermination: true }],
      iamInstanceProfile: profile.ref,
      metadataOptions: { httpTokens: 'required', httpEndpoint: 'enabled', httpPutResponseHopLimit: 1,
        httpProtocolIpv6: 'disabled', instanceMetadataTags: 'disabled' },
      blockDeviceMappings: [{ deviceName: '/dev/sda1',
        ebs: { volumeType: 'gp3', volumeSize: p.storageGiB, encrypted: true, deleteOnTermination: true } }],
      tags: [{ key: 'Name', value: name }], userData: bootstrap(p, stack)
    })
    host.cfnOptions.creationPolicy = { resourceSignal: { count: 1, timeout: 'PT45M' } }
    new cw.CfnAlarm(stack, 'Health', {
      namespace: 'AWS/EC2', metricName: 'StatusCheckFailed', statistic: 'Maximum',
      dimensions: [{ name: 'InstanceId', value: host.ref }], period: 300, evaluationPeriods: 2,
      threshold: 1, comparisonOperator: 'GreaterThanOrEqualToThreshold', treatMissingData: 'breaching'
    })
    new cdk.CfnOutput(stack, 'InstanceId', { value: host.ref })
    new cdk.CfnOutput(stack, 'PrivateIp', { value: host.attrPrivateIp })
    return app.synth().getStackArtifact(stack.artifactId).template
  } finally {
    fs.rmSync(outdir, { recursive: true, force: true })
  }
}

if (require.main === module) {
  const [input, output] = process.argv.slice(2)
  const template = synth(JSON.parse(fs.readFileSync(input, 'utf8')))
  fs.writeFileSync(output, JSON.stringify(template, null, 2) + '\n', { mode: 0o600 })
}
module.exports = { synth }
