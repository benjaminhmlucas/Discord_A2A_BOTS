const Module = require('node:module');
const path = require('node:path');
const crypto = require('node:crypto');
const fs = require('node:fs');
function validate(root) {
  const metadata = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
  if (metadata.name !== 'pm2' || metadata.version !== '7.1.4')
    throw new Error('Unsupported PM2 package; this namespace adapter requires pm2@7.1.4');
}
const load = Module._load;
Module._load = function (request, parent, isMain) {
  const value = load.apply(this, arguments);
  if (request === 'child_process' && parent && parent.filename.endsWith(path.join('pm2', 'lib', 'API', 'Modules', 'NPM.js'))) {
    validate(path.resolve(path.dirname(parent.filename), '../../..'));
    return { ...value, spawn() {
      throw new Error('PM2 module installs are disabled in this checkout');
    } };
  }
  const file = Module._resolveFilename(request, parent, isMain);
  if (path.basename(file) === 'Client.js' && path.basename(path.dirname(file)) === 'lib' &&
      path.basename(path.resolve(path.dirname(file), '..')) === 'pm2') {
    validate(path.resolve(path.dirname(file), '..'));
    const original = value.prototype.executeRemote;
    if (!original.botbridgeMetadataOnly) {
      const execute = function (method, environment, callback) {
        const metadata = process.env.BOTBRIDGE_PM2_METADATA_ONLY === '1' && method === 'getMonitorData';
        return original.call(this, method,
          metadata ? {...environment, botbridge_metadata_only: true} : environment, callback);
      };
      execute.botbridgeMetadataOnly = true;
      value.prototype.executeRemote = execute;
    }
    return value;
  }
  if (path.basename(file) === 'ActionMethods.js' && path.basename(path.dirname(file)) === 'God' &&
      path.basename(path.resolve(path.dirname(file), '../..')) === 'pm2') {
    validate(path.resolve(path.dirname(file), '../..'));
    return function (God) {
      value(God);
      const monitor = God.getMonitorData;
      God.getMonitorData = function (env, callback) {
        if (env?.botbridge_metadata_only === true) return callback(null, God.getFormatedProcesses());
        return monitor(env, callback);
      };
    };
  }
  if (path.basename(file) !== 'paths.js' || path.basename(path.dirname(file)) !== 'pm2') return value;
  validate(path.dirname(file));
  if (typeof value !== 'function') throw new Error('Unsupported PM2 paths module');
  return function (...args) {
    const config = value(...args);
    if (!config || typeof config.PM2_HOME !== 'string' || !config.PM2_HOME ||
        ['DAEMON_RPC_PORT', 'DAEMON_PUB_PORT', 'INTERACTOR_RPC_PORT'].some(key => typeof config[key] !== 'string'))
      throw new Error('Unsupported PM2 socket configuration');
    const key = crypto.createHash('sha256').update(path.resolve(config.PM2_HOME).toLowerCase()).digest('hex').slice(0, 24);
    const prefix = '\\\\.\\pipe\\botbridge-' + key + '-';
    config.DAEMON_RPC_PORT = prefix + 'rpc.sock';
    config.DAEMON_PUB_PORT = prefix + 'pub.sock';
    config.INTERACTOR_RPC_PORT = prefix + 'interactor.sock';
    return config;
  };
};
