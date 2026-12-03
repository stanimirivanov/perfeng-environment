#!/usr/bin/env node
'use strict'

const { createHash } = require('node:crypto')
const { lookup } = require('node:dns/promises')
const { readFileSync } = require('node:fs')
const { get } = require('node:https')
const { isIPv4 } = require('node:net')

const issuer = 'https://issuer.checkout-439.test:18459/realms/checkout-439'
const checks = {
  issuer: {
    url: `${issuer}/.well-known/openid-configuration`,
    trust: 'issuer-ca.pem',
    status: 200,
  },
  api: {
    url: 'https://api.checkout-439.test:18459/v1/runs/perf-20260101-000000-00000000',
    trust: 'control-plane-ca.pem',
    status: 401,
  },
}
const privateAddress = process.argv[2]
const limit = 65536
const hash = (bytes) => createHash('sha256').update(bytes).digest('hex')

async function probe(name, check) {
  const url = new URL(check.url)
  const addresses = await lookup(url.hostname, { all: true })
  if (!addresses.length || addresses.some(({ address }) => address !== privateAddress)) {
    throw new Error('address')
  }
  const ca = readFileSync(`/run/perfeng-secrets/${check.trust}`)
  if (ca.length > limit) throw new Error('trust')
  return new Promise((resolve, reject) => {
    const request = get(url, {
      ca,
      family: 4,
      agent: false,
      minVersion: 'TLSv1.2',
      rejectUnauthorized: true,
      lookup: (_host, _options, callback) => callback(null, privateAddress, 4),
      signal: AbortSignal.timeout(5000),
    }, (response) => {
      const socket = response.socket
      const certificate = socket.getPeerCertificate().raw
      if (socket.remoteAddress !== privateAddress || !certificate || response.statusCode !== check.status) {
        request.destroy(new Error('endpoint'))
        return
      }
      const chunks = []
      let size = 0
      response.on('data', (chunk) => {
        size += chunk.length
        if (size > limit) request.destroy(new Error('size'))
        else chunks.push(chunk)
      })
      response.on('error', reject)
      response.on('end', () => {
        try {
          const value = JSON.parse(Buffer.concat(chunks).toString('utf8'))
          if (name === 'issuer' ? value.issuer !== issuer
            : value.code !== 'UNAUTHENTICATED' || response.headers['www-authenticate'] !== 'Bearer') {
            throw new Error('response')
          }
          resolve({
            url: check.url,
            status: check.status,
            peerAddress: privateAddress,
            certificateSha256: hash(certificate),
            caSha256: hash(ca),
          })
        } catch (error) {
          reject(error)
        }
      })
    })
    request.on('error', reject)
  })
}

async function main() {
  if (process.argv.length !== 3 || !isIPv4(privateAddress)) throw new Error('scope')
  const result = {}
  for (const [name, check] of Object.entries(checks)) {
    try {
      result[name] = await probe(name, check)
    } catch {
      throw new Error(name)
    }
  }
  process.stdout.write(JSON.stringify(result) + '\n')
}

const deadline = setTimeout(() => {
  process.stderr.write('Console named HTTPS probes timed out\n')
  process.exit(1)
}, 12000)
main().catch((error) => {
  process.stderr.write(`Console named HTTPS verification failed at ${error.message}\n`)
  process.exitCode = 1
}).finally(() => clearTimeout(deadline))
