// Standard error can split the address even between two digits of its port.
import {setTimeout as delay} from 'node:timers/promises';

export function serviceOrigin(log) {
  return log.match(/^ContextPlay at (http:\/\/127\.0\.0\.1:\d+)\r?\n/m)?.[1];
}

export async function waitForService(server) {
  let log = '';
  server.stderr.setEncoding('utf8').on('data', part => log += part);
  for (let i = 0; i < 300; i++) {
    const url = serviceOrigin(log);
    if (url) return url;
    if (server.exitCode !== null || server.signalCode !== null) break;
    await delay(40);
  }
  throw new Error('Missing complete loopback address from ContextPlay. ' + log.slice(-1000));
}
