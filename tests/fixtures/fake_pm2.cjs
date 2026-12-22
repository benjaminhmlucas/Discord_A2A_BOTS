// Deterministic setup adapter: records commands, never connects to Discord or starts bots.
const fs = require('node:fs');
const path = require('node:path');
const home = process.env.PM2_HOME;
const args = process.argv.slice(2);
fs.mkdirSync(home, { recursive: true });
const log = path.join(home, 'fixture_commands.json');
const descriptor = fs.openSync(log, fs.constants.O_CREAT | fs.constants.O_RDWR);
try {
  const content = fs.readFileSync(descriptor, 'utf8');
  const records = content ? JSON.parse(content) : [];
  records.push(args);
  fs.ftruncateSync(descriptor, 0);
  fs.writeSync(descriptor, JSON.stringify(records), 0);
} finally {
  fs.closeSync(descriptor);
}
if (process.env.BOTBRIDGE_FAKE_PM2_FAIL === args[0]) process.exit(7);
