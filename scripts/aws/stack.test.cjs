'use strict'

const { test } = require('node:test')
const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const { generateKeyPairSync } = require('node:crypto')
const fs = require('node:fs')
const path = require('node:path')
const os = require('node:os')
const { synth } = require('./stack.cjs')

const sha256 = 'ba'.repeat(32)
const cfg = {
  name: 'acme', account: '123456789012', region: 'us-east-1', az: 'us-east-1b',
  subnet: 'subnet-01234567890123456', vpc: 'vpc-01234567890123456', ami: 'ami-01234567890123456',
  instanceType: 'm7i.xlarge', storageGiB: 200, bucket: 'example-private-bundles',
  key: 'millwright/acme/' + sha256 + '.tar.gz', sha256, sshKey: '', tailscaleParameter: ''
}
const stack = synth(cfg)
const { Resources: resources } = stack
const host = resources.Host.Properties

test('CLI synthesizes repeatable asset-free template without account lookups', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'mw-synth-'))
  try {
    const args = ['stack.cjs', path.join(dir, 'input.json'), path.join(dir, 'out.json')]
    fs.writeFileSync(args[1], JSON.stringify(cfg))
    execFileSync(process.execPath, args, { cwd: __dirname, env: { HOME: dir, AWS_EC2_METADATA_DISABLED: 'true' } })
    assert.equal(fs.readFileSync(args[2], 'utf8'), JSON.stringify(stack, null, 2) + '\n')
    assert.deepEqual(Object.keys(resources).sort(), [
      'DailySnapshots', 'DataVolume', 'Health', 'Host', 'HostProfile', 'HostRole', 'Outbound', 'SnapshotRole'
    ])
    assert.deepEqual(stack.Outputs, {
      InstanceId: { Value: { Ref: 'Host' } }, PrivateIp: { Value: { 'Fn::GetAtt': ['Host', 'PrivateIp'] } },
      VolumeId: { Value: { Ref: 'DataVolume' } }
    })
    assert(!stack.Parameters)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('single private EC2 host has no public ingress or IMDSv1', () => {
  assert.equal(resources.Host.Type, 'AWS::EC2::Instance')
  assert.equal(host.ImageId, cfg.ami)
  assert.equal(host.InstanceType, cfg.instanceType)
  assert.equal(host.MetadataOptions.HttpPutResponseHopLimit, 1)
  assert.equal(host.MetadataOptions.HttpTokens, 'required')
  assert.equal(host.BlockDeviceMappings[0].Ebs.Encrypted, true)
  assert.deepEqual(host.NetworkInterfaces, [{
    DeviceIndex: '0', GroupSet: [{ 'Fn::GetAtt': ['Outbound', 'GroupId'] }],
    SubnetId: cfg.subnet, AssociatePublicIpAddress: false, DeleteOnTermination: true
  }])
  assert.equal(resources.Outbound.Properties.VpcId, cfg.vpc)
  assert(!resources.Outbound.Properties.SecurityGroupIngress)
  const alarm = resources.Health.Properties
  assert.equal(alarm.MetricName, 'StatusCheckFailed')
  assert.deepEqual(alarm.Dimensions, [{ Name: 'InstanceId', Value: { Ref: 'Host' } }])
})

test('retained encrypted data and stack-specific snapshot retention', () => {
  const data = resources.DataVolume
  assert.equal(data.DeletionPolicy, 'Retain')
  assert.equal(data.UpdateReplacePolicy, 'Retain')
  assert.equal(data.Properties.Encrypted, true)
  assert.equal(data.Properties.Size, cfg.storageGiB)
  assert.equal(data.Properties.AvailabilityZone, cfg.az)
  assert.equal(host.AvailabilityZone, cfg.az)
  assert(!data.Properties.SnapshotId)
  assert.deepEqual(host.Volumes, [{ Device: '/dev/sdf', VolumeId: { Ref: 'DataVolume' } }])
  assert.equal(resources.DailySnapshots.Properties.State, 'ENABLED')
  const plan = resources.DailySnapshots.Properties.PolicyDetails
  const daily = plan.Schedules[0]
  assert.deepEqual(plan.ResourceTypes, ['VOLUME'])
  assert.deepEqual(plan.TargetTags, [{ Key: 'MillwrightBackup', Value: { Ref: 'AWS::StackId' } }])
  assert.deepEqual(plan.TargetTags, daily.TagsToAdd)
  assert.deepEqual(data.Properties.Tags.find(tag => tag.Key === 'MillwrightBackup'), plan.TargetTags[0])
  assert.deepEqual(daily.CreateRule, { Interval: 24, IntervalUnit: 'HOURS', Times: ['03:00'] })
  assert.equal(daily.RetainRule.Count, 14)
  const dlm = resources.SnapshotRole.Properties.Policies[0].PolicyDocument.Statement
  const del = dlm.find(p => p.Action === 'ec2:DeleteSnapshot')
  const create = dlm.find(p => p.Action === 'ec2:CreateSnapshot')
  assert.deepEqual(create.Resource[0]['Fn::Join'][1], [
    'arn:aws:ec2:us-east-1:123456789012:volume/', { Ref: 'DataVolume' }
  ])
  assert.deepEqual(del.Condition.ArnEquals['ec2:ParentVolume'], create.Resource[0])
  assert.deepEqual(del.Condition.StringEquals['ec2:ResourceTag/MillwrightBackup'], { Ref: 'AWS::StackId' })
})

test('instance profile has only the necessary grants and optional single parameter', () => {
  const role = resources.HostRole.Properties
  assert(!role.ManagedPolicyArns)
  assert.deepEqual(host.IamInstanceProfile, { Ref: 'HostProfile' })
  assert.deepEqual(resources.HostProfile.Properties.Roles, [{ Ref: 'HostRole' }])
  const statements = role.Policies[0].PolicyDocument.Statement
  assert.equal(statements.length, 3)
  assert.deepEqual(statements[0].Action.slice().sort(), ['ec2:DescribeVolumes','ssm:UpdateInstanceInformation',
    'ssmmessages:CreateControlChannel', 'ssmmessages:CreateDataChannel',
    'ssmmessages:OpenControlChannel', 'ssmmessages:OpenDataChannel'])
  assert.deepEqual(statements[1], {
    Effect: 'Allow', Action: 's3:GetObject', Resource: `arn:aws:s3:::${cfg.bucket}/${cfg.key}`
  })
  assert.deepEqual(statements[2], {
    Effect: 'Allow', Action: 'cloudformation:SignalResource', Resource: { Ref: 'AWS::StackId' }
  })
  assert(!host.KeyName)
  const raw = generateKeyPairSync('ed25519').publicKey.export({ format: 'jwk' }).x
  const sshKey = 'ssh-ed25519 ' + Buffer.concat([
    Buffer.from('AAAAC3NzaC1lZDI1NTE5AAAAIA==', 'base64'), Buffer.from(raw, 'base64url')
  ]).toString('base64')
  const other = synth({ ...cfg, sshKey, tailscaleParameter: '/acme/bootstrap' }).Resources
  assert(!other.Host.Properties.KeyName)
  assert(!Object.values(other).some(x => x.Type === 'AWS::EC2::KeyPair'))
  assert(!JSON.stringify(other).includes(sshKey))
  assert.deepEqual(other.HostRole.Properties.Policies[0].PolicyDocument.Statement, [
    ...statements, { Effect: 'Allow', Action: 'ssm:GetParameter',
      Resource: 'arn:aws:ssm:us-east-1:123456789012:parameter/acme/bootstrap' }
  ])
})

test('bounded first boot checks bundle before extraction and signals Host', () => {
  const signal = resources.Host.CreationPolicy.ResourceSignal
  assert.deepEqual(signal, { Count: 1, Timeout: 'PT45M' })
  const refs = { DataVolume: 'vol-01234567890123456', 'AWS::StackId': 'stack-id' }
  const parts = host.UserData['Fn::Base64']['Fn::Join'][1]
  const text = parts.map(v => typeof v === 'string' ? v : refs[v.Ref]).join('')
  execFileSync('bash', ['-n'], { input: text })
  assert(Buffer.byteLength(text) < 16384)
  assert(text.includes("MW_STACK_ID='stack-id'"))
  assert(text.includes('update --error-on=any'))
  assert(text.includes(`MW_DATA_VOLUME_ID='${refs.DataVolume}'`))
  assert(text.includes(`--key '${cfg.key}'`))
  assert(text.includes("signal-resource --stack-name 'stack-id' --logical-resource-id Host"))
  assert(text.includes('status=FAILURE') && text.includes('status=SUCCESS'))
  let pos = -1
  for (const item of ['trap ', 'get-object', sha256 + '  bundle.tar.gz', 'sha256sum --check',
    'tar --no-same-owner', 'bash ./aws_bootstrap.sh']) {
    const next = text.indexOf(item)
    assert(next > pos, item)
    pos = next
  }
})

test('reject scope expansion, unexpected secrets and shell metacharacters', () => {
  for (const patch of [{ token: 'unexpected' }, { account: '*' }, { region: "us-'east-1" }, { az: 'us-east-2c' },
    { storageGiB: -1 }, { storageGiB: 32.1 }, { bucket: "a'b" }, { sshKey: 'private key' },
    { key: 'millwright/acme/other.tar.gz' }, { tailscaleParameter: '/a/../b' },
    { tailscaleParameter: '/a/*' }, { tailscaleParameter: "/foo'$(id)" }]) {
    assert.throws(() => synth({ ...cfg, ...patch }), /Invalid/)
  }
})

test('unlimited CPU credits are opt-in for T3 and T3a and add only a surplus alarm', () => {
  assert.deepEqual(synth({ ...cfg, cpuCredits: 'standard' }), stack)
  for (const cpuCredits of [null, 'Unlimited', true, 'launch']) {
    assert.throws(() => synth({ ...cfg, instanceType: 't3a.medium', cpuCredits }), /Invalid/)
  }
  // Only burstable families take the setting.
  assert.throws(() => synth({ ...cfg, cpuCredits: 'unlimited' }), /Invalid/)
  for (const instanceType of ['t3.small', 't3a.medium']) {
    const standard = synth({ ...cfg, instanceType })
    const expected = structuredClone(standard)
    expected.Resources.Host.Properties.CreditSpecification = { CPUCredits: 'unlimited' }
    expected.Resources.SurplusCredits = {
      Type: 'AWS::CloudWatch::Alarm',
      Properties: {
        ComparisonOperator: 'GreaterThanThreshold', Dimensions: [{ Name: 'InstanceId', Value: { Ref: 'Host' } }],
        EvaluationPeriods: 1, MetricName: 'CPUSurplusCreditsCharged', Namespace: 'AWS/EC2', Period: 3600,
        Statistic: 'Sum', Threshold: 0, TreatMissingData: 'notBreaching'
      }
    }
    assert.deepEqual(synth({ ...cfg, instanceType, cpuCredits: 'unlimited' }), expected)
  }
})

test('public IPv4 is opt-in on the primary interface, T3 and T3a use standard credits', () => {
  assert.deepEqual(synth({ ...cfg, publicIpv4: false }), stack)
  for (const publicIpv4 of [null, 1, 'false', 'true']) {
    assert.throws(() => synth({ ...cfg, publicIpv4 }), /Invalid/)
  }
  for (const [instanceType, publicIpv4] of [[cfg.instanceType, true], ['t3.small', false], ['t3a.medium', true]]) {
    const expected = structuredClone(stack)
    const properties = expected.Resources.Host.Properties
    properties.NetworkInterfaces[0].AssociatePublicIpAddress = publicIpv4
    properties.InstanceType = instanceType
    if (instanceType !== cfg.instanceType) properties.CreditSpecification = { CPUCredits: 'standard' }
    // Full comparison also rules out extra ingress, permissions, public outputs and EIPs.
    assert.deepEqual(synth({ ...cfg, publicIpv4, instanceType }), expected)
  }
})
