#!/usr/bin/env node
/**
 * Process-group-safe launcher for 12306-mcp@0.3.9.
 *
 * Why this exists (issue #104):
 * Running `npx -y 12306-mcp@0.3.9` directly under MCPServerStdio creates a
 * 3-level process tree (`npm exec -> sh -> node .../12306-mcp`). When
 * `connect()` hits its initialization timeout, `mcp.client.stdio` sends
 * SIGTERM only to the direct child (`npm exec`). The grandchild `node` process
 * survives as an orphan (PPID=1) holding the inherited stdout pipe open,
 * deadlocking stdio teardown indefinitely.
 *
 * Launching via this thin Node wrapper puts the entire `npx` subtree into its
 * own POSIX process group (`detached: true`) and forwards termination signals
 * to the whole process group (`process.kill(-child.pid, ...)`), ensuring fast,
 * orphan-free teardown without requiring a Docker image rebuild.
 */

import { spawn } from "node:child_process";

const pkgArgs = process.argv.slice(2);
const npxArgs = pkgArgs.length > 0 ? pkgArgs : ["-y", "12306-mcp@0.3.9"];

const child = spawn("npx", npxArgs, {
  stdio: "inherit",
  detached: process.platform !== "win32",
});

let shuttingDown = false;
let killTimer = null;

function killSubtree(sig) {
  if (!child.pid) return;
  try {
    if (process.platform !== "win32") {
      process.kill(-child.pid, sig);
    } else {
      child.kill(sig);
    }
  } catch (err) {
    if (err && err.code !== "ESRCH") {
      // Fallback to direct child kill if process group kill fails
      try {
        child.kill(sig);
      } catch {
        // Ignore if already exited
      }
    }
  }
}

function handleSignal(sig) {
  if (shuttingDown) return;
  shuttingDown = true;
  killSubtree("SIGTERM");
  killTimer = setTimeout(() => {
    killSubtree("SIGKILL");
    process.exit(sig === "SIGINT" ? 130 : 143);
  }, 300);
  killTimer.unref();
}

process.on("SIGTERM", () => handleSignal("SIGTERM"));
process.on("SIGINT", () => handleSignal("SIGINT"));
process.on("SIGHUP", () => handleSignal("SIGHUP"));

child.on("error", (err) => {
  console.error(`Failed to spawn npx: ${err.message}`);
  process.exit(1);
});

child.on("exit", (code, signal) => {
  if (killTimer) clearTimeout(killTimer);
  if (signal) {
    process.exit(128);
  }
  process.exit(code ?? 0);
});
