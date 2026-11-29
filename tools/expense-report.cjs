// Offline Node 22+ entry point for gateways and reviewers.
const fs = require("node:fs/promises");
const {build, verify} = require("../web/expense-report.js");
async function main() {
  const [command, file, root] = process.argv.slice(2);
  if (!file || !["build","verify"].includes(command)) throw new Error("Usage: node tools/expense-report.cjs build input.json | verify proof.json TRUSTED_ROOT");
  const input = JSON.parse(await fs.readFile(file,"utf8"));
  if (command === "build") console.log(JSON.stringify(await build(input), null, 2));
  else {
    if (!await verify(input, root)) throw new Error("Proof does not match the supplied root");
    console.log("Inclusion verified against supplied root");
  }
}
main().catch(e => { console.error(e.message); process.exitCode = 1; });
