#!/usr/bin/env node
'use strict'

// Local CDK synthesis only. The caller independently verifies the AMI, network and deployment grant.
const fs = require('node:fs')
const path = require('node:path')
const os = require('node:os')
const cdk = require('aws-cdk-lib')
const { aws_ec2: ec2, aws_iam: iam, aws_cloudwatch: cw, aws_dlm: dlm } = cdk

function validate(p) {
  const fields = {
    name: /^[a-z][a-z0-9-]{0,30}[a-z0-9]$/,
    account: /^\d{12}$/,
    region: /^[a-z]{2}(-[a-z]+)+-\d+$/,
    vpc: /^vpc-([a-f0-9]{8}|[a-f0-9]{17})$/,
    subnet: /^subnet-([a-f0-9]{8}|[a-f0-9]{17})$/,
    ami: /^ami-([a-f0-9]{8}|[a-f0-9]{17})$/,
    az: /^[a-z0-9-]+[a-z]$/,
    instanceType: /^[a-z][a-z0-9-]*\.[a-z0-9]+$/,
    bucket: /^(?!.*\.\.)(?!\d+\.\d+\.\d+\.\d+$)[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$/,
    sha256: /^[a-f0-9]{64}$/,
    tailscaleParameter: /^(?:\/(?!\.+(?:\/|$))[\w.-]+)*$/,
    sshKey: /^(?:ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43})?$/
  }
  for (const [key, rule] of Object.entries(fields)) {
    if (typeof p?.[key] !== 'string' || !rule.test(p[key])) throw Error('Invalid ' + key)
  }
  if (Object.keys(p).length !== Object.keys(fields).length + 4 || typeof p.publicIpv4 !== 'boolean' ||
      !['standard', 'unlimited'].includes(p.cpuCredits) ||
      (p.cpuCredits === 'unlimited' && !/^t3a?\./.test(p.instanceType)) ||
      !Number.isInteger(p.storageGiB) || p.storageGiB < 20 || p.storageGiB > 16384 ||
      p.az.slice(0, -1) !== p.region || /^(cn-|us-gov-|us-iso)/.test(p.region) ||
      p.tailscaleParameter.length > 950 || /^\/(aws|ssm)/i.test(p.tailscaleParameter) ||
      p.key !== `millwright/${p.name}/${p.sha256}.tar.gz`) throw Error('Invalid host configuration')
}

function userData(p, stack, volume) {
  // This script runs once, on creation. DataVolume exists before Host starts and is attached by Host.
  return cdk.Fn.base64(`#!/bin/bash
set -euo pipefail
export PATH=/snap/bin:$PATH AWS_REGION='${p.region}' AWS_DEFAULT_REGION='${p.region}'
export AWS_PAGER='' AWS_RETRY_MODE=standard AWS_MAX_ATTEMPTS=8
export MW_STACK_ID='${stack.stackId}' MW_DATA_VOLUME_ID='${volume.ref}' MW_TAILSCALE_PARAMETER='${p.tailscaleParameter}'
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
export DEBIAN_FRONTEND=noninteractive
# A mirror can publish new packages while an older index is cached.
for delay in 0 15 45; do
  sleep "$delay"
  if apt-get -o Acquire::Retries=3 -o Acquire::http::No-Cache=true update --error-on=any; then break; fi
  if [[ "$delay" == 45 ]]; then exit 1; fi
done
apt-get -o DPkg::Lock::Timeout=300 -y install ca-certificates snapd tar coreutils gzip
if ! command -v aws >/dev/null; then
  snap wait system seed.loaded
  snap install aws-cli --classic
fi
aws --version
umask 077
stage=$(mktemp -d /root/millwright.XXXXXXXX)
cd "$stage"
aws s3api get-object --expected-bucket-owner '${p.account}' --bucket '${p.bucket}' --key '${p.key}' bundle.tar.gz >/dev/null
echo '${p.sha256}  bundle.tar.gz' | sha256sum --check --strict -
mkdir payload
tar --no-same-owner --no-same-permissions -xzf bundle.tar.gz -C payload
cd payload
bash ./aws_bootstrap.sh
`)
}

const allow = (Action, Resource, Condition) => ({ Effect: 'Allow', Action, Resource, Condition })
function role(stack, id, service, Statement, Condition) {
  return new iam.CfnRole(stack, id, {
    assumeRolePolicyDocument: {
      Version: '2012-10-17',
      Statement: [{ Effect: 'Allow', Action: 'sts:AssumeRole', Principal: { Service: service }, Condition }]
    },
    policies: [{ policyName: id, policyDocument: { Version: '2012-10-17', Statement } }]
  })
}

function snapshots(stack, p, volume, marker) {
  const region = `${p.region}:${p.account}`
  const snapshot = `arn:aws:ec2:${p.region}::snapshot/*`
  const dataArn = `arn:aws:ec2:${region}:volume/${volume.ref}`
  const manager = role(stack, 'SnapshotRole', 'dlm.amazonaws.com', [
    allow(['ec2:DescribeVolumes', 'ec2:DescribeSnapshots', 'ec2:DescribeInstances'], '*'),
    allow('ec2:CreateSnapshot', [dataArn, snapshot]),
    allow('ec2:CreateTags', snapshot),
    allow('ec2:DeleteSnapshot', snapshot, {
      ArnEquals: { 'ec2:ParentVolume': dataArn },
      StringEquals: { 'ec2:ResourceTag/MillwrightBackup': marker.value }
    }),
    allow(['PutRule', 'DeleteRule', 'DescribeRule', 'EnableRule', 'DisableRule', 'ListTargetsByRule',
      'PutTargets', 'RemoveTargets'].map(s => 'events:' + s), `arn:aws:events:${region}:rule/AwsDataLifecycleRule.managed-cwe.*`)
  ], {
    StringEquals: { 'aws:SourceAccount': p.account },
    ArnLike: { 'aws:SourceArn': `arn:aws:dlm:${region}:policy/*` }
  })
  new dlm.CfnLifecyclePolicy(stack, 'DailySnapshots', {
    description: 'Retain 14 daily Millwright data snapshots',
    state: 'ENABLED', executionRoleArn: manager.attrArn,
    policyDetails: {
      policyType: 'EBS_SNAPSHOT_MANAGEMENT', resourceTypes: ['VOLUME'], targetTags: [marker],
      schedules: [{
        name: 'Daily', tagsToAdd: [marker],
        createRule: { interval: 24, intervalUnit: 'HOURS', times: ['03:00'] },
        retainRule: { count: 14 }
      }]
    }
  })
}

function synth(input) {
  const p = { publicIpv4: false, cpuCredits: 'standard', ...input }
  validate(p)
  const outdir = fs.mkdtempSync(path.join(os.tmpdir(), 'millwright-cdk-'))
  try {
    const app = new cdk.App({ outdir, autoSynth: false, analyticsReporting: false })
    const name = 'millwright-' + p.name
    const stack = new cdk.Stack(app, name, {
      env: { account: p.account, region: p.region },
      synthesizer: new cdk.BootstraplessSynthesizer()
    })
    const marker = { key: 'MillwrightBackup', value: stack.stackId }
    const volume = new ec2.CfnVolume(stack, 'DataVolume', {
      availabilityZone: p.az, volumeType: 'gp3', size: p.storageGiB,
      encrypted: true, tags: [marker, { key: 'Name', value: name + '-data' }]
    })
    volume.applyRemovalPolicy(cdk.RemovalPolicy.RETAIN)
    snapshots(stack, p, volume, marker)

    const permissions = [
      allow(['ssm:UpdateInstanceInformation', 'ssmmessages:CreateControlChannel', 'ssmmessages:CreateDataChannel',
        'ssmmessages:OpenControlChannel', 'ssmmessages:OpenDataChannel', 'ec2:DescribeVolumes'], '*'),
      allow('s3:GetObject', `arn:aws:s3:::${p.bucket}/${p.key}`),
      allow('cloudformation:SignalResource', stack.stackId)
    ]
    if (p.tailscaleParameter) permissions.push(allow('ssm:GetParameter',
      `arn:aws:ssm:${p.region}:${p.account}:parameter${p.tailscaleParameter}`))
    const hostRole = role(stack, 'HostRole', 'ec2.amazonaws.com', permissions)
    const profile = new iam.CfnInstanceProfile(stack, 'HostProfile', { roles: [hostRole.ref] })
    const sg = new ec2.CfnSecurityGroup(stack, 'Outbound', {
      vpcId: p.vpc, groupDescription: 'No inbound rules. Client controls subnet egress.',
      securityGroupEgress: [{ ipProtocol: '-1', cidrIp: '0.0.0.0/0' }]
    })
    // Bootstrap installs the supplied key for the restricted account only. Leave the AMI account keyless.
    const host = new ec2.CfnInstance(stack, 'Host', {
      imageId: p.ami, instanceType: p.instanceType, availabilityZone: p.az,
      creditSpecification: /^t3a?\./.test(p.instanceType) ? { cpuCredits: p.cpuCredits } : undefined,
      networkInterfaces: [{ deviceIndex: '0', subnetId: p.subnet, groupSet: [sg.attrGroupId],
        associatePublicIpAddress: p.publicIpv4, deleteOnTermination: true }],
      iamInstanceProfile: profile.ref,
      metadataOptions: { httpTokens: 'required', httpEndpoint: 'enabled', httpPutResponseHopLimit: 1 },
      blockDeviceMappings: [{ deviceName: '/dev/sda1',
        ebs: { volumeType: 'gp3', volumeSize: 60, encrypted: true, deleteOnTermination: true } }],
      volumes: [{ device: '/dev/sdf', volumeId: volume.ref }],
      tags: [{ key: 'Name', value: name }], userData: userData(p, stack, volume)
    })
    host.cfnOptions.creationPolicy = { resourceSignal: { count: 1, timeout: 'PT45M' } }
    new cw.CfnAlarm(stack, 'Health', {
      namespace: 'AWS/EC2', metricName: 'StatusCheckFailed', statistic: 'Maximum',
      dimensions: [{ name: 'InstanceId', value: host.ref }], period: 300, evaluationPeriods: 2,
      threshold: 1, comparisonOperator: 'GreaterThanOrEqualToThreshold', treatMissingData: 'breaching'
    })
    // Unlimited credits bill CPU use above the baseline. The alarm makes that visible where the status alarm is.
    if (p.cpuCredits === 'unlimited') new cw.CfnAlarm(stack, 'SurplusCredits', {
      namespace: 'AWS/EC2', metricName: 'CPUSurplusCreditsCharged', statistic: 'Sum',
      dimensions: [{ name: 'InstanceId', value: host.ref }], period: 3600, evaluationPeriods: 1,
      threshold: 0, comparisonOperator: 'GreaterThanThreshold', treatMissingData: 'notBreaching'
    })
    for (const [key, value] of Object.entries({
      InstanceId: host.ref, VolumeId: volume.ref, PrivateIp: host.attrPrivateIp
    })) new cdk.CfnOutput(stack, key, { value })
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
