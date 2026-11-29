// Offline Node 22+ entry point for gateways and reviewers.
const fs = require("node:fs/promises");
const {build, verify, mcpFile} = require("../web/expense-report.js");
async function main() {
  const [command, file, target] = process.argv.slice(2);
  if (!file || !["build","verify","mcp-file"].includes(command)) throw new Error("Usage: node tools/expense-report.cjs build input.json | verify proof.json TRUSTED_ROOT | mcp-file report.json NEW_FILE");
  const input = JSON.parse(await fs.readFile(file,"utf8"));
  if (command === "build") console.log(JSON.stringify(await build(input), null, 2));
  else if (command === "mcp-file") {
    if (!target) throw new Error("Supply a new local file path");
    const data = await mcpFile(input);
    await fs.writeFile(target, data, {flag: "wx", mode: 0o600});
    console.log("Local file ready. SHA-256: " + input.root);
  } else {
    if (!await verify(input, target)) throw new Error("Proof does not match the supplied root");
    console.log("Inclusion verified against supplied root");
  }
}
main().catch(e => { console.error(e.message); process.exitCode = 1; });
