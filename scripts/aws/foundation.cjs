#!/usr/bin/env node
'use strict'

// Standalone, offline foundation. No VPC lookups, assets, providers or workload credentials.
const fs = require('node:fs')
const path = require('node:path')
const os = require('node:os')
const cdk = require('aws-cdk-lib')
const { aws_ec2: ec2, aws_s3: s3 } = cdk

function network(p) {
  const valid = (s, pattern) => typeof s === 'string' && pattern.test(s)
  if (!valid(p?.account, /^\d{12}$/) ||
      !valid(p.region, /^(?!cn-|us-gov-|us-iso)[a-z]{2}(-[a-z]+)+-\d+$/) ||
      !valid(p.az, /^[a-z0-9-]+[a-z]$/) || p.az.slice(0, -1) !== p.region ||
      ('publicIpv4' in p && typeof p.publicIpv4 !== 'boolean') ||
      Object.keys(p).some(k => !['account', 'region', 'az', 'cidr', 'publicIpv4'].includes(k))) {
    throw Error('Expected account, commercial region, matching availability zone, optional CIDR and boolean publicIpv4')
  }
  const cidr = p.cidr === undefined ? '10.76.0.0/20' : p.cidr
  if (valid(cidr, /^(10|172|192)\.(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})\.0\/20$/)) {
    const [a, b, c] = cidr.split('.').map(Number)
    const privateRange = a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168)
    if (privateRange && b <= 255 && c <= 240 && c % 16 === 0) {
      return { cidr, private: `${a}.${b}.${c}.0/21`, public: `${a}.${b}.${c + 8}.0/24` }
    }
  }
  throw Error('Expected an aligned RFC 1918 IPv4 /20 network')
}

function subnet(stack, id, vpc, az, cidrBlock) {
  const props = { vpcId: vpc.ref, tags: [{ key: 'Name', value: 'millwright-' + id }] }
  const net = new ec2.CfnSubnet(stack, id + 'Subnet', {
    ...props, availabilityZone: az, cidrBlock, mapPublicIpOnLaunch: false
  })
  const table = new ec2.CfnRouteTable(stack, id + 'Routes', props)
  const association = new ec2.CfnSubnetRouteTableAssociation(stack, id + 'Association', {
    subnetId: net.ref, routeTableId: table.ref
  })
  return { net, table, association }
}

function storage(stack) {
  const bucket = new s3.CfnBucket(stack, 'Bundles', {
    bucketEncryption: { serverSideEncryptionConfiguration: [
      { serverSideEncryptionByDefault: { sseAlgorithm: 'AES256' } }
    ] },
    ownershipControls: { rules: [{ objectOwnership: 'BucketOwnerEnforced' }] },
    publicAccessBlockConfiguration: {
      blockPublicAcls: true, blockPublicPolicy: true, ignorePublicAcls: true, restrictPublicBuckets: true
    },
    lifecycleConfiguration: { rules: [{
      id: 'AbortIncomplete', status: 'Enabled', prefix: '',
      abortIncompleteMultipartUpload: { daysAfterInitiation: 7 }
    }] }
  })
  const policy = new s3.CfnBucketPolicy(stack, 'BundlePolicy', {
    bucket: bucket.ref,
    policyDocument: { Version: '2012-10-17', Statement: [
      {
        Effect: 'Deny', Principal: '*', Action: 's3:*', Resource: [bucket.attrArn, bucket.attrArn + '/*'],
        Condition: { Bool: { 'aws:SecureTransport': 'false' } }
      },
      {
        Effect: 'Deny', Principal: '*', Action: 's3:PutObject',
        Resource: [bucket.attrArn + '/millwright/*', bucket.attrArn + '/millwright-ci/*'],
        Condition: { Null: { 's3:if-none-match': 'true' }, Bool: { 's3:ObjectCreationOperation': 'true' } }
      }
    ] }
  })
  bucket.applyRemovalPolicy(cdk.RemovalPolicy.RETAIN)
  policy.applyRemovalPolicy(cdk.RemovalPolicy.RETAIN)
  return bucket
}

function synth(p) {
  const ranges = network(p)
  const outdir = fs.mkdtempSync(path.join(os.tmpdir(), 'millwright-foundation-'))
  try {
    const app = new cdk.App({ outdir, autoSynth: false, analyticsReporting: false })
    const stack = new cdk.Stack(app, 'millwright-foundation', {
      env: { account: p.account, region: p.region },
      description: `${p.publicIpv4 ? 'Public' : 'Private'} Millwright subnet and bundle storage for ${p.account} in ${p.region}`,
      synthesizer: new cdk.BootstraplessSynthesizer()
    })
    const vpc = new ec2.CfnVPC(stack, 'Network', {
      cidrBlock: ranges.cidr, enableDnsHostnames: true, enableDnsSupport: true,
      tags: [{ key: 'Name', value: 'millwright-foundation' }]
    })
    const gateway = new ec2.CfnInternetGateway(stack, 'Internet')
    const link = new ec2.CfnVPCGatewayAttachment(stack, 'InternetLink', {
      vpcId: vpc.ref, internetGatewayId: gateway.ref
    })
    const edge = subnet(stack, 'Public', vpc, p.az, ranges.public)
    const host = p.publicIpv4 ? edge : subnet(stack, 'Private', vpc, p.az, ranges.private)
    const outbound = new ec2.CfnRoute(stack, 'InternetRoute', {
      routeTableId: edge.table.ref, destinationCidrBlock: '0.0.0.0/0', gatewayId: gateway.ref
    })
    outbound.addResourceDependency(link)
    if (!p.publicIpv4) {
      const ip = new ec2.CfnEIP(stack, 'EgressIp', { domain: 'vpc' })
      ip.addResourceDependency(link)
      const nat = new ec2.CfnNatGateway(stack, 'Egress', {
        subnetId: edge.net.ref, allocationId: ip.attrAllocationId, connectivityType: 'public'
      })
      nat.addResourceDependency(outbound)
      nat.addResourceDependency(edge.association)
      new ec2.CfnRoute(stack, 'PrivateRoute', {
        routeTableId: host.table.ref, destinationCidrBlock: '0.0.0.0/0', natGatewayId: nat.ref
      })
    }
    const bucket = storage(stack)
    const outputs = { VpcId: vpc.ref, SubnetId: host.net.ref, AvailabilityZone: host.net.attrAvailabilityZone,
      Bucket: bucket.ref }
    for (const [id, value] of Object.entries(outputs)) new cdk.CfnOutput(stack, id, { value })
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
