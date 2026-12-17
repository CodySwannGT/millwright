'use strict'

// Offline, bootstrapless synthesis. No remote lookups or customer material.
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { isIPv4 } = require('node:net')
const cdk = require('aws-cdk-lib')
const { aws_ec2: ec2, aws_iam: iam } = cdk

function privateIp(s) {
  return typeof s === 'string' && isIPv4(s) && /^(10|172\.(1[6-9]|2\d|3[01])|192\.168)\./.test(s)
}

function validate(p) {
  const fields = {
    name: /^[a-z][a-z0-9-]{0,30}[a-z0-9]$/,
    account: /^\d{12}$/,
    region: /^(?!cn-|us-gov-|us-iso)[a-z]{2}(-[a-z]+)+-\d+$/,
    vpc: /^vpc-([a-f0-9]{8}|[a-f0-9]{17})$/,
    subnet: /^subnet-([a-f0-9]{8}|[a-f0-9]{17})$/,
    ami: /^ami-([a-f0-9]{8}|[a-f0-9]{17})$/,
    bucket: /^(?!.*\.\.)(?!\d+\.\d+\.\d+\.\d+$)[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$/,
    sha256: /^[a-f0-9]{64}$/
  }
  for (const [k, re] of Object.entries(fields)) {
    if (typeof p[k] !== 'string' || !re.test(p[k])) throw Error('Invalid ' + k)
  }
  if (Object.keys(p).length !== Object.keys(fields).length + 4 || typeof p.publicIpv4 !== 'boolean' ||
      !privateIp(p.privateIp) || !Array.isArray(p.peers) || !p.peers.length || p.peers.length > 32 ||
      new Set(p.peers).size !== p.peers.length ||
      !p.peers.every(s => typeof s === 'string' && s.endsWith('/32') && privateIp(s.slice(0, -3)) &&
        s !== p.privateIp + '/32') ||
      p.key !== `millwright/gateway/${p.name}/${p.sha256}.tar.gz`) throw Error('Invalid gateway configuration')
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
grep -qx VERSION_CODENAME=noble /etc/os-release
[[ "$(uname -m)" == x86_64 ]]
for delay in 0 15 45; do
  sleep "$delay"
  if apt-get -o Acquire::Retries=3 -o Acquire::http::No-Cache=true update --error-on=any; then break; fi
  if [[ "$delay" == 45 ]]; then exit 1; fi
done
apt-get -o DPkg::Lock::Timeout=300 -y install ca-certificates snapd tar coreutils gzip
snap wait system seed.loaded
if ! command -v aws >/dev/null; then snap install aws-cli --classic; fi
umask 077
stage=$(mktemp -d /root/mw-gateway.XXXXXXXX)
cd "$stage"
aws s3api get-object --expected-bucket-owner '${p.account}' --bucket '${p.bucket}' --key '${p.key}' bundle.tar.gz >/dev/null
echo '${p.sha256}  bundle.tar.gz' | sha256sum --check --strict -
mkdir payload
tar --no-same-owner --no-same-permissions -xzf bundle.tar.gz -C payload
cd payload
bash ./gateway_bootstrap.sh
`)
}

const grant = (Action, Resource) => ({ Effect: 'Allow', Action, Resource })

function synth(p) {
  validate(p)
  const outdir = fs.mkdtempSync(path.join(os.tmpdir(), 'mw-gateway-'))
  try {
    const app = new cdk.App({ outdir, autoSynth: false, analyticsReporting: false })
    const name = 'millwright-gateway-' + p.name
    const stack = new cdk.Stack(app, name, { env: { account: p.account, region: p.region },
      synthesizer: new cdk.BootstraplessSynthesizer() })
    const role = new iam.CfnRole(stack, 'HostRole', {
      assumeRolePolicyDocument: { Version: '2012-10-17', Statement: [{
        Effect: 'Allow', Action: 'sts:AssumeRole', Principal: { Service: 'ec2.amazonaws.com' }
      }] },
      policies: [{ policyName: 'GatewayHost', policyDocument: { Version: '2012-10-17', Statement: [
        grant(['ssm:UpdateInstanceInformation', 'ssmmessages:CreateControlChannel', 'ssmmessages:CreateDataChannel',
          'ssmmessages:OpenControlChannel', 'ssmmessages:OpenDataChannel'], '*'),
        grant('s3:GetObject', `arn:aws:s3:::${p.bucket}/${p.key}`),
        grant('cloudformation:SignalResource', stack.stackId)
      ] } }]
    })
    const profile = new iam.CfnInstanceProfile(stack, 'HostProfile', { roles: [role.ref] })
    const peers = new ec2.CfnSecurityGroup(stack, 'Peers', {
      vpcId: p.vpc, groupDescription: 'Gateway HTTPS from approved peer addresses only',
      securityGroupIngress: p.peers.map(cidrIp => ({ ipProtocol: 'tcp', fromPort: 8443, toPort: 8443, cidrIp })),
      securityGroupEgress: [{ ipProtocol: '-1', cidrIp: '0.0.0.0/0' }]
    })
    const host = new ec2.CfnInstance(stack, 'Host', {
      imageId: p.ami, instanceType: 't3a.micro', creditSpecification: { cpuCredits: 'standard' },
      networkInterfaces: [{ deviceIndex: '0', subnetId: p.subnet, privateIpAddress: p.privateIp,
        groupSet: [peers.attrGroupId], associatePublicIpAddress: p.publicIpv4, deleteOnTermination: true }],
      iamInstanceProfile: profile.ref,
      metadataOptions: { httpTokens: 'required', httpEndpoint: 'enabled', httpPutResponseHopLimit: 1,
        httpProtocolIpv6: 'disabled', instanceMetadataTags: 'disabled' },
      blockDeviceMappings: [{ deviceName: '/dev/sda1',
        ebs: { volumeType: 'gp3', volumeSize: 16, encrypted: true, deleteOnTermination: true } }],
      tags: [{ key: 'Name', value: name }], userData: bootstrap(p, stack)
    })
    host.cfnOptions.creationPolicy = { resourceSignal: { count: 1, timeout: 'PT45M' } }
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
