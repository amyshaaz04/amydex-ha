import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';

const version = '0.68.0';
const arch = process.env.TARGETARCH || { x64: 'amd64', arm64: 'arm64' }[process.arch];
const frpChecksums = {
  amd64: '3cf934477f4fb1ee9e19e49c31fb33f5ffe3283300076f59afad8b8ccf1e1621',
  arm64: '8855bd3537adf6f456b4073a1fb6f119885060f3c8b714fd56a842db42b4c097',
};
if (!Object.hasOwn(frpChecksums, arch)) throw new Error('Unsupported architecture');

function verify(filename, algorithm, encoding, expected) {
  const bytes = readFileSync(new URL('./vendor/' + filename, import.meta.url));
  if (createHash(algorithm).update(bytes).digest(encoding) !== expected) {
    throw new Error(filename + ' checksum verification failed');
  }
}

const frp = `frp_${version}_linux_${arch}`;
verify(frp + '.tar.gz', 'sha256', 'hex', frpChecksums[arch]);
verify(
  'yaml-2.9.1.tgz', 'sha512', 'base64',
  '3NxN8+78OdzbT7C/WjGsyfPAtJaN3FNDsWxv7Y7mcDsT/oOmgW8BpyQQFFBnvZE3j9Y2Sdz1ULFLezL7Eb2yFw==',
);
console.log(frp);
