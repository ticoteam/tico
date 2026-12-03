import { describe, expect, it } from 'vitest';
import { parsePicks } from './portal';

const done = (portal: string, issuer: string, org: string) =>
  `${portal}/desktop/orgs/done?issuer=${encodeURIComponent(issuer)}&org=${encodeURIComponent(org)}`;

describe("a local portal's picks", () => {
  it('accepts every loopback host the app accepts, IPv6 too, as the issuer on the portal host', () => {
    for (const host of ['localhost', '127.0.0.1', '[::1]']) {
      const portal = `http://${host}:8000`;
      expect(parsePicks(portal, done(portal, `${portal}/`, `http://${host}:8001`)), host).toEqual({
        issuer: portal,
        servers: [`http://${host}:8001`],
      });
    }
  });

  it('still refuses the portal host as issuer off loopback', () => {
    const portal = 'https://portal.example';
    expect(parsePicks(portal, done(portal, `${portal}/`, 'https://acme.example'))).toBeNull();
  });
});
