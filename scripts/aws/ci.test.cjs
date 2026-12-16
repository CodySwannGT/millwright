'use strict'

const { test } = require('node:test')
const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const fs = require('node:fs')
const path = require('node:path')
const os = require('node:os')
const { synth } = require('./ci.cjs')

const sha256 = 'b5'.repeat(32)
const cfg = {
  name: 'build', account: '123456789012', region: 'us-east-1', az: 'us-east-1b',
  subnet: 'subnet-01234567890123456', vpc: 'vpc-01234567890123456', ami: 'ami-01234567890123456',
  instanceType: 'm7i.xlarge', storageGiB: 120, bucket: 'example-private-bundles',
  key: `millwright-ci/build/${sha256}.tar.gz`, sha256
}
const parameter = '/millwright-ci/build/github-key'
const plain = synth(cfg)
const enabled = synth({ ...cfg, githubParameter: parameter })
const r = plain.Resources
const host = r.Host.Properties

test('CLI is deterministic and synthesizes offline with no credentials', () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'ci-template-'))
  try {
    const config = path.join(temp, 'input.json')
    const output = path.join(temp, 'template.json')
    fs.writeFileSync(config, JSON.stringify({ ...cfg, githubParameter: '' }))
    execFileSync(process.execPath, [path.join(__dirname, 'ci.cjs'), config, output],
      { cwd: temp, env: { HOME: temp, AWS_EC2_METADATA_DISABLED: 'true', NODE_PATH: process.env.NODE_PATH } })
    assert.equal(fs.readFileSync(output, 'utf8'), JSON.stringify(plain, null, 2) + '\n')
    assert.equal(fs.statSync(output).mode & 0o077, 0)
  } finally {
    fs.rmSync(temp, { recursive: true, force: true })
  }
})

test('one private host with encrypted disposable root, health alarm and no data volume', () => {
  assert.deepEqual(Object.keys(r).sort(), ['Health', 'Host', 'HostProfile', 'HostRole', 'Outbound'])
  assert.deepEqual(plain.Outputs, { InstanceId: { Value: { Ref: 'Host' } },
    PrivateIp: { Value: { 'Fn::GetAtt': ['Host', 'PrivateIp'] } } })
  assert.equal(r.Host.Type, 'AWS::EC2::Instance')
  assert.equal(host.ImageId, cfg.ami)
  assert.equal(host.InstanceType, cfg.instanceType)
  assert(!host.AvailabilityZone) // SubnetId already selects the inspected zone.
  assert.deepEqual(host.MetadataOptions, { HttpEndpoint: 'enabled', HttpTokens: 'required', HttpPutResponseHopLimit: 1,
    HttpProtocolIpv6: 'disabled', InstanceMetadataTags: 'disabled' })
  assert.deepEqual(host.NetworkInterfaces, [{
    DeviceIndex: '0', GroupSet: [{ 'Fn::GetAtt': ['Outbound', 'GroupId'] }],
    SubnetId: cfg.subnet, AssociatePublicIpAddress: false, DeleteOnTermination: true
  }])
  assert.equal(r.Outbound.Properties.VpcId, cfg.vpc)
  assert(!r.Outbound.Properties.SecurityGroupIngress && !host.KeyName && !host.Volumes)
  assert.deepEqual(host.BlockDeviceMappings, [{ DeviceName: '/dev/sda1', Ebs: {
    VolumeType: 'gp3', VolumeSize: 120, Encrypted: true, DeleteOnTermination: true
  } }])
  assert.equal(r.Health.Properties.MetricName, 'StatusCheckFailed')
  assert.deepEqual(r.Health.Properties.Dimensions, [{ Name: 'InstanceId', Value: { Ref: 'Host' } }])
})

test('least privilege host grants and opt-in access to exactly one parameter', () => {
  const role = r.HostRole.Properties
  assert.deepEqual(role.AssumeRolePolicyDocument.Statement, [{ Effect: 'Allow',
    Action: 'sts:AssumeRole', Principal: { Service: 'ec2.amazonaws.com' } }])
  assert.deepEqual(host.IamInstanceProfile, { Ref: 'HostProfile' })
  assert.deepEqual(r.HostProfile.Properties.Roles, [{ Ref: 'HostRole' }])
  assert(!role.ManagedPolicyArns)
  assert.equal(role.Policies.length, 1)
  const grants = role.Policies[0].PolicyDocument.Statement
  assert.deepEqual(grants, [
    { Effect: 'Allow', Action: ['ssm:UpdateInstanceInformation', 'ssmmessages:CreateControlChannel',
      'ssmmessages:CreateDataChannel', 'ssmmessages:OpenControlChannel', 'ssmmessages:OpenDataChannel'], Resource: '*' },
    { Effect: 'Allow', Action: 's3:GetObject', Resource: `arn:aws:s3:::${cfg.bucket}/${cfg.key}` },
    { Effect: 'Allow', Action: 'cloudformation:SignalResource', Resource: { Ref: 'AWS::StackId' } }
  ])
  const expected = structuredClone(plain)
  expected.Resources.HostRole.Properties.Policies[0].PolicyDocument.Statement.push({
    Effect: 'Allow', Action: 'ssm:GetParameter', Resource: `arn:aws:ssm:us-east-1:123456789012:parameter${parameter}`
  })
  assert.deepEqual(enabled, expected)
  assert(!enabled.Parameters)
})

test('bootstrap verifies the approved object before extraction and signals completion', () => {
  assert.deepEqual(r.Host.CreationPolicy, { ResourceSignal: { Count: 1, Timeout: 'PT45M' } })
  const script = host.UserData['Fn::Base64']['Fn::Join'][1].map(v => {
    if (typeof v === 'string') return v
    assert.deepEqual(v, { Ref: 'AWS::StackId' })
    return 'stack-id'
  }).join('')
  execFileSync('bash', ['-n'], { input: script })
  assert(Buffer.byteLength(script) < 16384)
  assert(script.includes("AWS_REGION='us-east-1'"))
  assert(script.includes("signal-resource --stack-name 'stack-id' --logical-resource-id Host"))
  assert(script.includes('status=FAILURE') && script.includes('status=SUCCESS'))
  assert(!/github|ssm:GetParameter|get-parameter|activate/i.test(script))
  let offset = -1
  for (const text of ['trap ', 'x86_64', 'get-object', `--expected-bucket-owner '${cfg.account}'`,
    `--bucket '${cfg.bucket}'`, `--key '${cfg.key}'`, sha256 + '  bundle.tar.gz', 'sha256sum --check --strict',
    'tar --no-same-owner', 'bash ./ushr_bootstrap.sh']) {
    const next = script.indexOf(text)
    assert(next > offset, text)
    offset = next
  }
})

test('rejects malformed targets, secrets, other bundles and broad parameter grants', () => {
  for (const patch of [{ githubKey: 'unexpected' }, { region: "us-e'ast-1" }, { account: '*' },
    { az: 'us-east-2a' }, { storageGiB: 49 }, { storageGiB: 60.5 }, { subnet: 'subnet-1234' },
    { bucket: 'other/$HOME' }, { key: `millwright/build/${sha256}.tar.gz` }, { sha256: 'bad' },
    { githubParameter: '/key/*' }, { githubParameter: '/key/../other' }, { githubParameter: '/key//nested' },
    { githubParameter: '/AWS/managed' }, { githubParameter: '/ssm/key' }, { githubParameter: '/key:23' }]) {
    assert.throws(() => synth({ ...cfg, ...patch }), /Invalid/)
  }
})

test('public IPv4 is opt-in on the primary interface, T3 and T3a use standard credits', () => {
  assert.deepEqual(synth({ ...cfg, publicIpv4: false }), plain)
  for (const publicIpv4 of [null, 1, 'false', 'true']) {
    assert.throws(() => synth({ ...cfg, publicIpv4 }), /Invalid/)
  }
  for (const [instanceType, publicIpv4] of [[cfg.instanceType, true], ['t3.small', false], ['t3a.medium', true]]) {
    const expected = structuredClone(plain)
    const properties = expected.Resources.Host.Properties
    properties.NetworkInterfaces[0].AssociatePublicIpAddress = publicIpv4
    properties.InstanceType = instanceType
    if (instanceType !== cfg.instanceType) properties.CreditSpecification = { CPUCredits: 'standard' }
    // Full comparison also rules out extra ingress, permissions, public outputs and EIPs.
    assert.deepEqual(synth({ ...cfg, publicIpv4, instanceType }), expected)
  }
})
