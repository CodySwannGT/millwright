'use strict'

const { test } = require('node:test')
const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const fs = require('node:fs')
const path = require('node:path')
const os = require('node:os')
const { synth } = require('./foundation.cjs')

const input = { account: '123456789012', region: 'us-east-1', az: 'us-east-1a' }
const template = synth(input)
const { Resources: r } = template

test('standalone CLI reproduces the approved bytes without CDK bootstrap resources or workloads', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'foundation-test-'))
  try {
    const src = path.join(dir, 'input.json')
    const dst = path.join(dir, 'template.json')
    fs.writeFileSync(src, JSON.stringify(input))
    execFileSync(process.execPath, [path.join(__dirname, 'foundation.cjs'), src, dst], {
      cwd: dir, env: { HOME: dir, AWS_EC2_METADATA_DISABLED: 'true' }
    })
    assert.equal(fs.readFileSync(dst, 'utf8'), JSON.stringify(template, null, 2) + '\n')
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
  assert(!template.Parameters && !template.Transform)
  assert.deepEqual(Object.values(r).map(x => x.Type).sort(), [
    'AWS::EC2::EIP', 'AWS::EC2::InternetGateway', 'AWS::EC2::NatGateway',
    'AWS::EC2::Route', 'AWS::EC2::Route', 'AWS::EC2::RouteTable', 'AWS::EC2::RouteTable',
    'AWS::EC2::Subnet', 'AWS::EC2::Subnet', 'AWS::EC2::SubnetRouteTableAssociation',
    'AWS::EC2::SubnetRouteTableAssociation', 'AWS::EC2::VPC', 'AWS::EC2::VPCGatewayAttachment',
    'AWS::S3::Bucket', 'AWS::S3::BucketPolicy'
  ])
  assert.deepEqual(template.Outputs, {
    VpcId: { Value: { Ref: 'Network' } }, SubnetId: { Value: { Ref: 'PrivateSubnet' } },
    AvailabilityZone: { Value: { 'Fn::GetAtt': ['PrivateSubnet', 'AvailabilityZone'] } },
    Bucket: { Value: { Ref: 'Bundles' } }
  })
})

test('only the NAT subnet routes directly to the internet gateway', () => {
  assert.equal(r.Network.Properties.EnableDnsSupport, true)
  assert.equal(r.Network.Properties.EnableDnsHostnames, true)
  for (const kind of ['Public', 'Private']) {
    const props = r[kind + 'Subnet'].Properties
    assert.deepEqual(props.VpcId, { Ref: 'Network' })
    assert.equal(props.MapPublicIpOnLaunch, false)
    assert(!props.AssignIpv6AddressOnCreation && !props.Ipv6CidrBlock)
    assert.equal(props.AvailabilityZone, input.az)
    assert.deepEqual(r[kind + 'Association'].Properties, {
      SubnetId: { Ref: kind + 'Subnet' }, RouteTableId: { Ref: kind + 'Routes' }
    })
  }
  assert.deepEqual(r.PrivateRoute.Properties, {
    RouteTableId: { Ref: 'PrivateRoutes' }, DestinationCidrBlock: '0.0.0.0/0', NatGatewayId: { Ref: 'Egress' }
  })
  assert.deepEqual(r.Egress.Properties, {
    AllocationId: { 'Fn::GetAtt': ['EgressIp', 'AllocationId'] },
    ConnectivityType: 'public', SubnetId: { Ref: 'PublicSubnet' }
  })
  assert.deepEqual(r.InternetRoute.Properties, {
    RouteTableId: { Ref: 'PublicRoutes' }, DestinationCidrBlock: '0.0.0.0/0', GatewayId: { Ref: 'Internet' }
  })
  assert.deepEqual(r.InternetLink.Properties, {
    VpcId: { Ref: 'Network' }, InternetGatewayId: { Ref: 'Internet' }
  })
  assert(r.InternetRoute.DependsOn.includes('InternetLink'))
  assert(r.EgressIp.DependsOn.includes('InternetLink'))
  assert(r.Egress.DependsOn.includes('InternetRoute'))
})

test('network selection is aligned, nonoverlapping and bound to the approved AZ', () => {
  assert.equal(r.Network.Properties.CidrBlock, '10.76.0.0/20')
  assert.equal(r.PrivateSubnet.Properties.CidrBlock, '10.76.0.0/21')
  assert.equal(r.PublicSubnet.Properties.CidrBlock, '10.76.8.0/24')
  const changed = synth({ ...input, cidr: '172.31.240.0/20' }).Resources
  assert.equal(changed.PrivateSubnet.Properties.CidrBlock, '172.31.240.0/21')
  assert.equal(changed.PublicSubnet.Properties.CidrBlock, '172.31.248.0/24')
  for (const cidr of ['172.32.0.0/20', '10.76.4.0/20', '10.0.256.0/20', '192.0.0.0/20',
    '10.0.0.0/24', '0.0.0.0/0', null]) assert.throws(() => synth({ ...input, cidr }), /RFC 1918/)
  for (const diff of [{ account: 123456789012 }, { az: 'us-west-2b' }, { az: 'us-east-1' },
    { region: 'cn-north-1', az: 'cn-north-1a' }, { token: 'unexpected' }]) {
    assert.throws(() => synth({ ...input, ...diff }), /Expected account/)
  }
})

test('retain bucket and safeguards, abort only incomplete uploads, require TLS and conditional bundle writes', () => {
  for (const item of [r.Bundles, r.BundlePolicy]) {
    assert.equal(item.DeletionPolicy, 'Retain')
    assert.equal(item.UpdateReplacePolicy, 'Retain')
  }
  const bucket = r.Bundles.Properties
  assert.deepEqual(bucket.PublicAccessBlockConfiguration, {
    BlockPublicAcls: true, IgnorePublicAcls: true, BlockPublicPolicy: true, RestrictPublicBuckets: true
  })
  assert.equal(bucket.OwnershipControls.Rules[0].ObjectOwnership, 'BucketOwnerEnforced')
  const [rule] = bucket.BucketEncryption.ServerSideEncryptionConfiguration
  assert.equal(rule.ServerSideEncryptionByDefault.SSEAlgorithm, 'AES256')
  assert.deepEqual(bucket.LifecycleConfiguration.Rules, [{
    Status: 'Enabled', Id: 'AbortIncomplete', Prefix: '',
    AbortIncompleteMultipartUpload: { DaysAfterInitiation: 7 }
  }])
  assert.deepEqual(r.BundlePolicy.Properties.Bucket, { Ref: 'Bundles' })
  const statements = r.BundlePolicy.Properties.PolicyDocument.Statement
  assert(statements.every(x => x.Effect === 'Deny' && x.Principal === '*'))
  const [tls, conditional] = statements
  assert.equal(tls.Action, 's3:*')
  assert.equal(tls.Condition.Bool['aws:SecureTransport'], 'false')
  assert.equal(conditional.Action, 's3:PutObject')
  assert.deepEqual(conditional.Resource.map(v => v['Fn::Join'][1][1]), ['/millwright/*', '/millwright-ci/*'])
  assert.equal(conditional.Condition.Null['s3:if-none-match'], 'true')
  assert.equal(conditional.Condition.Bool['s3:ObjectCreationOperation'], 'true')
})

test('only an explicit public IPv4 opt-in omits NAT without enabling automatic public addressing', () => {
  assert.deepEqual(synth({ ...input, publicIpv4: false }), template)
  for (const publicIpv4 of ['true', 'false', 1, 0, null]) {
    assert.throws(() => synth({ ...input, publicIpv4 }), /boolean publicIpv4/)
  }
  const { Resources, Outputs } = synth({ ...input, publicIpv4: true })
  const expected = { ...r }
  for (const name of ['PrivateSubnet', 'PrivateAssociation', 'PrivateRoutes', 'PrivateRoute', 'EgressIp', 'Egress']) {
    delete expected[name]
  }
  assert.deepEqual(Resources, expected)
  assert.equal(Resources.PublicSubnet.Properties.MapPublicIpOnLaunch, false)
  assert.deepEqual(Outputs, {
    ...template.Outputs, SubnetId: { Value: { Ref: 'PublicSubnet' } },
    AvailabilityZone: { Value: { 'Fn::GetAtt': ['PublicSubnet', 'AvailabilityZone'] } }
  })
})
