const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const root = path.resolve(__dirname, '..');
const config = require('../ecosystem.config.js');

test('ecosystem uses only this checkout and bounded restart policies', () => {
  assert.deepEqual(config.apps.map(a => a.name), [
    'codexbot', 'antigravitybot', 'claudebot', 'botbridge-log-manager', 'botbridge-health'
  ]);
  for (const app of config.apps) {
    assert.equal(app.cwd, root);
    assert.equal(app.script, path.join(root, '.venv', 'Scripts', 'pythonw.exe'));
    assert.equal(app.windowsHide, true);
    assert.equal(app.watch, false);
    assert.equal(app.env.PM2_HOME, path.join(root, '.pm2'));
    assert.equal(app.interpreter, 'none');
    assert.equal(app.restart_delay, 5000);
    assert.equal(app.max_restarts, 10);
    assert.equal(app.min_uptime, '30s');
    assert.ok(app.stop_exit_codes.includes(103));
  }
  assert.deepEqual(config.apps[3].stop_exit_codes, [2, 103]);
});

test('explicit troubleshooting switches all services to console Python and is passed to helpers', () => {
  const entry = require.resolve('../ecosystem.config.js');
  const prior = process.env.BOTBRIDGE_SHOW_CONSOLE;
  try {
    for (const mode of ['1','0','true']) {
      process.env.BOTBRIDGE_SHOW_CONSOLE = mode;
      delete require.cache[entry];
      const visible = mode === '1';
      for (const app of require(entry).apps) {
        assert.equal(app.script,path.join(root,'.venv','Scripts',visible ? 'python.exe' : 'pythonw.exe'));
        assert.equal(app.windowsHide,!visible);
        assert.equal(app.env.BOTBRIDGE_SHOW_CONSOLE,visible ? '1' : '0');
      }
    }
  } finally {
    if (prior === undefined) delete process.env.BOTBRIDGE_SHOW_CONSOLE;
    else process.env.BOTBRIDGE_SHOW_CONSOLE = prior;
    delete require.cache[entry];
  }
});
