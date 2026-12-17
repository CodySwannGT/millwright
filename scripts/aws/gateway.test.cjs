'use strict'

const { test } = require('node:test')
const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const { synth } = require('./gateway.cjs')

const sha256 = '25'.repeat(32)
const cfg = {
  name: 'vault', account: '123456789012', region: 'us-east-1', subnet: 'subnet-01234567890123456',
  vpc: 'vpc-01234567890123456', ami: 'ami-01234567890123456', bucket: 'example-private-bundles',
  privateIp: '10.76.0.10', peers: ['172.16.4.2/32', '192.168.5.9/32'], publicIpv4: false,
  key: `millwright/gateway/vault/${sha256}.tar.gz`, sha256
}
const template = synth(cfg)
const r = template.Resources
const host = r.Host.Properties

test('a single fixed-size host, fixed private IP, encrypted gp3, standard credits, no SSH', () => {
  assert.deepEqual(Object.keys(r).sort(), ['Host', 'HostProfile', 'HostRole', 'Peers'])
  assert.equal(r.Host.Type, 'AWS::EC2::Instance')
  assert.equal(host.ImageId, cfg.ami)
  assert.equal(host.InstanceType, 't3a.micro')
  assert.deepEqual(host.CreditSpecification, { CPUCredits: 'standard' })
  assert(!host.KeyName && !host.Volumes && !host.SecurityGroupIds)
  assert.deepEqual(host.MetadataOptions, { HttpEndpoint: 'enabled', HttpTokens: 'required', HttpPutResponseHopLimit: 1,
    HttpProtocolIpv6: 'disabled', InstanceMetadataTags: 'disabled' })
  assert.deepEqual(host.NetworkInterfaces, [{
    DeviceIndex: '0', GroupSet: [{ 'Fn::GetAtt': ['Peers', 'GroupId'] }], PrivateIpAddress: cfg.privateIp,
    SubnetId: cfg.subnet, AssociatePublicIpAddress: false, DeleteOnTermination: true
  }])
  assert.deepEqual(host.BlockDeviceMappings, [{ DeviceName: '/dev/sda1', Ebs: {
    VolumeType: 'gp3', VolumeSize: 16, Encrypted: true, DeleteOnTermination: true
  } }])
  assert.deepEqual(template.Outputs, { InstanceId: { Value: { Ref: 'Host' } },
    PrivateIp: { Value: { 'Fn::GetAtt': ['Host', 'PrivateIp'] } } })
})

test('opt-in public address changes only address assignment, ingress remains peer-only', () => {
  assert.equal(r.Peers.Properties.VpcId, cfg.vpc)
  assert.deepEqual(r.Peers.Properties.SecurityGroupIngress, cfg.peers.map(CidrIp => ({
    IpProtocol: 'tcp', FromPort: 8443, ToPort: 8443, CidrIp
  })))
  const expected = structuredClone(template)
  expected.Resources.Host.Properties.NetworkInterfaces[0].AssociatePublicIpAddress = true
  assert.deepEqual(synth({ ...cfg, publicIpv4: true }), expected)
})

test('role can signal, fetch one approved payload and use SSM channels without secret access', () => {
  const role = r.HostRole.Properties
  assert.equal(role.ManagedPolicyArns, undefined)
  assert.deepEqual(host.IamInstanceProfile, { Ref: 'HostProfile' })
  assert.deepEqual(r.HostProfile.Properties.Roles, [{ Ref: 'HostRole' }])
  assert.equal(role.Policies.length, 1)
  assert.deepEqual(role.Policies[0].PolicyDocument.Statement, [
    { Effect: 'Allow', Action: ['ssm:UpdateInstanceInformation', 'ssmmessages:CreateControlChannel',
      'ssmmessages:CreateDataChannel', 'ssmmessages:OpenControlChannel', 'ssmmessages:OpenDataChannel'], Resource: '*' },
    { Effect: 'Allow', Action: 's3:GetObject', Resource: `arn:aws:s3:::${cfg.bucket}/${cfg.key}` },
    { Effect: 'Allow', Action: 'cloudformation:SignalResource', Resource: { Ref: 'AWS::StackId' } }
  ])
  assert.deepEqual(r.Host.CreationPolicy, { ResourceSignal: { Count: 1, Timeout: 'PT45M' } })
  const script = host.UserData['Fn::Base64']['Fn::Join'][1].join('stack')
  assert(script.includes('--expected-bucket-owner') && script.includes(cfg.key))
  assert(script.includes(cfg.sha256 + '  bundle.tar.gz'))
  assert(script.indexOf('sha256sum') < script.indexOf('tar --no-same-owner'))
  assert(script.indexOf('tar --no-same-owner') < script.indexOf('bash ./gateway_bootstrap.sh'))
  assert(script.includes('signal-resource') && !script.includes('access-token'))
  execFileSync('bash', ['-n'], { input: script })
})

test('reject public, broad, duplicate and invalid sources and extra authority', () => {
  for (const peers of [[], ['0.0.0.0/0'], ['10.0.0.0/24'], ['10.0.0.0'], ['172.32.0.4/32'],
    ['10.999.0.0/32'], [cfg.privateIp + '/32'], [cfg.peers[0], cfg.peers[0]], ['127.0.0.1/32']]) {
    assert.throws(() => synth({ ...cfg, peers }))
  }
  for (const field of [{ privateIp: '100.64.0.1' }, { privateIp: '8.8.8.8' }, { publicIpv4: 'false' },
    { instanceType: 'm7i.xlarge' }, { key: 'bundle' }, { bucket: "evil' && exit 0" }, { token: 'no' }]) {
    assert.throws(() => synth({ ...cfg, ...field }))
  }
})
