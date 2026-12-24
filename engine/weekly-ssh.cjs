'use strict';

// The native SSH node has no command deadline. Restrict this hook to our
// generated maintenance commands; other SSH nodes retain native behavior.
const { createRequire } = require('node:module');
const HOOKED = Symbol.for('waqaar.n8n.weeklySsh');
const DEADLINE_MS = 46 * 60 * 1000;
const MARKER = /\bN8N_WEEKLY_SSH_V2\b/;

function install(NodeSSH, deadlineMs = DEADLINE_MS) {
  if (!NodeSSH || typeof NodeSSH.prototype?.execCommand !== 'function' ||
      typeof NodeSSH.prototype.dispose !== 'function') {
    throw new Error('Unsupported n8n SSH transport');
  }
  if (NodeSSH.prototype[HOOKED]) return;
  const original = NodeSSH.prototype.execCommand;
  NodeSSH.prototype.execCommand = async function (command, ...args) {
    if (typeof command !== 'string' || !MARKER.test(command)) {
      return original.call(this, command, ...args);
    }
    let timer;
    const deadline = new Promise(resolve => {
      timer = setTimeout(() => {
        // Package work is a separate systemd service. Disconnecting here only
        // stops the observer, not the package transaction. Never retry blindly.
        try { this.dispose(); } catch { /* best-effort transport cleanup */ }
        resolve({ code: 124, signal: null, stdout: '',
          stderr: 'Weekly SSH deadline exceeded. Remote package status unconfirmed; check its journal.' });
      }, deadlineMs);
    });
    try {
      return await Promise.race([deadline, Promise.resolve().then(() => original.call(this, command, ...args))]);
    } finally {
      clearTimeout(timer);
    }
  };
  Object.defineProperty(NodeSSH.prototype, HOOKED, { value: true });
}

function loadTransport() {
  const root = createRequire('/usr/local/lib/node_modules/n8n/package.json');
  const nodes = createRequire(root.resolve('n8n-nodes-base/package.json'));
  return nodes('node-ssh').NodeSSH;
}

function bootstrap() {
  try {
    install(loadTransport());
  } catch {
    // A later engine change must not stop unrelated n8n workflows. The
    // remote service still has its waiting-client deadline.
    console.warn('Weekly SSH transport deadline unavailable; check engine compatibility.');
  }
}

module.exports = { install, loadTransport, DEADLINE_MS };
if (process.env.N8N_WEEKLY_SSH_TEST !== '1') bootstrap();
