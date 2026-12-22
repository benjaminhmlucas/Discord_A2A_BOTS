const Module = require('node:module');
const path = require('node:path');
const crypto = require('node:crypto');
const fs = require('node:fs');
function validate(root) {
  const metadata = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
  if (metadata.name !== 'pm2' || metadata.version !== '7.1.4')
    throw new Error('Unsupported PM2 package; this namespace adapter requires pm2@7.1.4');
}
const activeLogs = new Set();
const endingLogs = new Set();
const isStream = value => typeof value?.end === 'function';
const logKey = file => path.resolve(file).toLowerCase();

function trackLogs(logger) {
  if (logger.botbridgeTracked) return;
  logger.botbridgeTracked = true;
  const attach = logger.attach;
  logger.attach = function (God, proc, environment, stds) {
    activeLogs.add(stds);
    logger.onPipesClosed(proc, () => {
      activeLogs.delete(stds);
      for (const stream of Object.values(stds).filter(isStream)) {
        endingLogs.add(stream);
        stream.once('close', () => endingLogs.delete(stream));
      }
    });
    return attach.apply(this, arguments);
  };
}

function released(stream) {
  return stream.closed ? Promise.resolve() : new Promise(resolve => stream.once('close', resolve));
}

async function rotateLog(God, {path: file, archive}) {
  const key = logKey(file);
  const managed = Object.values(God.clusters_db).some(({pm2_env: env}) => env.exec_mode === 'fork_mode' &&
    [env.pm_out_log_path, env.pm_err_log_path, env.pm_log_path].some(
      candidate => typeof candidate === 'string' && logKey(candidate) === key));
  if (!managed) return {path: file, unmanaged: true};
  const opened = path.join(path.dirname(file), archive + '.open.log');
  const closed = path.join(path.dirname(file), archive + '.log');
  if (path.basename(archive) !== archive || fs.existsSync(opened) || fs.existsSync(closed))
    throw new Error('Unusable archive name');
  const matches = stream => isStream(stream) && logKey(stream._file) === key;
  const holders = [...activeLogs].flatMap(stds =>
    Object.keys(stds).filter(name => matches(stds[name])).map(name => ({stds, name, prior: stds[name]})));
  const draining = [...endingLogs].filter(matches);
  fs.renameSync(file, opened);
  const descriptors = [];
  try {
    for (const _ of holders.length ? holders : [null]) descriptors.push(fs.openSync(file, 'a'));
  } catch (error) {
    descriptors.forEach(descriptor => fs.closeSync(descriptor));
    fs.renameSync(opened, file);
    throw error;
  }
  if (!holders.length) fs.closeSync(descriptors[0]);
  holders.forEach(({stds, name, prior}, index) => {
    const next = fs.createWriteStream(file, {fd: descriptors[index]});
    next._file = prior._file;
    next.on('error', error => console.error(error));
    stds[name] = next;
    prior.end();
  });
  await Promise.all([...holders.map(holder => holder.prior), ...draining].map(released));
  fs.renameSync(opened, closed);
  return {path: file};
}

function rotateLogs(God, requests) {
  return Promise.all(requests.map(request => rotateLog(God, request).catch(error => ({
    path: request.path, error: error.code || error.message}))));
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
  if (path.basename(file) === 'StdioLogger.js' && path.basename(path.dirname(file)) === 'God' &&
      path.basename(path.resolve(path.dirname(file), '../..')) === 'pm2') {
    validate(path.resolve(path.dirname(file), '../..'));
    trackLogs(value);
    return value;
  }
  if (path.basename(file) === 'ActionMethods.js' && path.basename(path.dirname(file)) === 'God' &&
      path.basename(path.resolve(path.dirname(file), '../..')) === 'pm2') {
    validate(path.resolve(path.dirname(file), '../..'));
    return function (God) {
      value(God);
      const monitor = God.getMonitorData;
      God.getMonitorData = function (env, callback) {
        if (Array.isArray(env?.botbridge_rotate_logs)) {
          rotateLogs(God, env.botbridge_rotate_logs).then(rotated => callback(null, {rotated}));
          return;
        }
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
