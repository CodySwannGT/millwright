'use strict'

// Run as the only step of an isolated GitHub Actions job with id-token: write.
const { X509Certificate } = require('node:crypto')
const { once } = require('node:events')
const https = require('node:https')
const { isIPv4 } = require('node:net')
const tls = require('node:tls')

function check(ok) {
  if (!ok) throw Error('denied')
}

function id(value) {
  return typeof value === 'string' && /^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$/.test(value) && !value.includes('..')
}

async function read(stream, frame = false) {
  const chunks = []
  let size = 0
  for await (const chunk of stream) {
    size += chunk.length
    check(size <= 65536)
    chunks.push(chunk)
    if (frame && chunk.includes(10)) {
      check(chunk.indexOf(10) === chunk.length - 1)
      frame = false
      break
    }
  }
  check(!frame)
  return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(chunks)))
}

async function issue(audience, bearer) {
  const raw = process.env.ACTIONS_ID_TOKEN_REQUEST_URL
  check(raw && raw.length <= 8192 && bearer && /^[!-~]{1,32768}$/.test(bearer))
  const url = new URL(raw)
  check(url.protocol === 'https:' && !url.port && !url.username && !url.password && !url.hash &&
    /^([a-z0-9-]+\.)+actions\.githubusercontent\.com$/.test(url.hostname))
  check(!url.pathname.startsWith('//') && !Array.from(url.searchParams.keys()).some(k => k.toLowerCase() === 'audience'))
  url.searchParams.set('audience', audience)
  const req = https.get(url, {
    agent: false, rejectUnauthorized: true, signal: AbortSignal.timeout(12000),
    headers: { Authorization: 'Bearer ' + bearer, Accept: 'application/json' }
  })
  try {
    const [response] = await once(req, 'response')
    check(response.statusCode === 200)
    const { value } = await read(response)
    check(typeof value === 'string' && value.length <= 32768 &&
      /^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(value))
    return value
  } finally {
    req.destroy()
  }
}

async function main() {
  const { MW_GATEWAY_ADDRESS: host, MW_GATEWAY_PORT: port = '8443', MW_GATEWAY_CERT: pem,
    MW_GATEWAY_SUBJECT: subject, MW_GATEWAY_AUDIENCE: audience, ACTIONS_ID_TOKEN_REQUEST_TOKEN: bearer } = process.env
  const operation = process.argv[2]
  check(process.argv.length === 2 || (process.argv.length === 3 && id(operation)))
  check(id(subject) && audience && /^[!-~]{1,512}$/.test(audience))
  check(isIPv4(host) && /^(10\.|172\.(1[6-9]|2[0-9]|3[01])\.|192\.168\.)/.test(host))
  check(/^[1-9][0-9]{0,4}$/.test(port) && Number(port) <= 65535)
  check(pem && pem.length <= 16384 && /^-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----$/.test(pem.trim()))
  const cert = new X509Certificate(pem)
  check(!cert.ca && cert.checkIP(host) === host)

  const token = await issue(audience, bearer)
  const socket = tls.connect({ host, port: Number(port), ca: cert.toString(), rejectUnauthorized: true,
    minVersion: 'TLSv1.3', maxVersion: 'TLSv1.3', signal: AbortSignal.timeout(70000) })
  try {
    await once(socket, 'secureConnect')
    check(socket.authorized && cert.raw.equals(socket.getPeerCertificate().raw))
    const request = operation ? { op: 'call', operation } : { op: 'list' }
    socket.write(JSON.stringify({ subject, token, request }) + '\n')
    const { ok, result } = await read(socket, true)
    check(ok === true)
    const item = row => row && typeof row === 'object' && Object.keys(row).length === 2 &&
      id(row.operation) && Object.hasOwn(row, 'fields')
    if (operation) {
      check(item(result) && result.operation === operation && result.fields && typeof result.fields === 'object' &&
        !Array.isArray(result.fields) && Object.keys(result.fields).every(id) &&
        Object.values(result.fields).every(v => v === null || ['boolean', 'string', 'number'].includes(typeof v)))
    } else {
      check(Array.isArray(result) && result.every(row =>
        item(row) && Array.isArray(row.fields) && row.fields.every(id)))
    }
    const output = JSON.stringify({ ok, result })
    check(!output.includes(token) && !output.includes(bearer))
    process.stdout.write(output + '\n')
  } finally {
    socket.destroy()
  }
}

process.exitCode = 1
main().then(() => { process.exitCode = 0 }, () => { process.stderr.write('Gateway request failed.\n') })
