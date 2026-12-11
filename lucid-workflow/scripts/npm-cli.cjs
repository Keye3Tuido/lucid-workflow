#!/usr/bin/env node
const { spawnSync } = require("node:child_process");
const path = require("node:path");

const commands = process.platform === "win32"
  ? [["py", "-3"], ["python"], ["python3"]]
  : [["python3"], ["python"]];
for (const [python, ...prefix] of commands) {
  const probe = spawnSync(python, [...prefix, "-c", "import sys; sys.exit(sys.version_info < (3, 10))"]);
  if (probe.status !== 0) continue;
  const args = process.argv.slice(2);
  if (args[0] === "install") {
    args.push("--bundle", path.resolve(__dirname, "../../dist/lucid-workflow.skill"));
  }
  const result = spawnSync(python, [...prefix, path.join(__dirname, "update_skill.py"), ...args], { stdio: "inherit" });
  process.exit(result.status ?? 1);
}
console.error("lucid-workflow requires Python 3.10 or newer");
process.exit(1);
