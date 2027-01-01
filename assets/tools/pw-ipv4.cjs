// Prefer IPv4 during Playwright downloads/lookups to avoid IPv6 aborts (microsoft/playwright#42769)
// and Google IPv6 403 geo-blocks. Usage: NODE_OPTIONS="--require /path/to/pw-ipv4.cjs" ...
const dns = require("node:dns").promises;
const lookup = dns.lookup;
dns.lookup = (host, opts) => (opts?.family === 6 && opts.all ? Promise.resolve([]) : lookup(host, opts));
