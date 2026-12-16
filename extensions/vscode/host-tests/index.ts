import * as path from "node:path";
import Mocha from "mocha";

export async function run(): Promise<void> {
  const mocha = new Mocha({
    ui: "tdd",
    color: true,
    timeout: 45000,
    bail: false,
  });

  mocha.addFile(path.resolve(__dirname, "hostSuite.test.js"));

  await new Promise<void>((resolve, reject) => {
    mocha.run((failures) => {
      if (failures > 0) {
        reject(new Error(`${failures} Extension Development Host test(s) failed.`));
      } else {
        resolve();
      }
    });
  });
}
