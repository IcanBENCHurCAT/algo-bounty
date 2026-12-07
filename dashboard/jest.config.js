const { createDefaultPreset } = require("ts-jest");
const tsJestTransformCfg = createDefaultPreset().transform;

// TypeScript 6 raises TS5011 when ts-jest infers rootDir from the app
// tsconfig, so point ts-jest at tsconfig.test.json, which sets rootDir
// explicitly for the test program.
for (const pattern of Object.keys(tsJestTransformCfg)) {
  const entry = tsJestTransformCfg[pattern];
  if (Array.isArray(entry)) {
    entry[1] = { ...entry[1], tsconfig: "<rootDir>/tsconfig.test.json" };
  }
}

/** @type {import("jest").Config} **/
module.exports = {
  testEnvironment: "node",
  transform: {
    ...tsJestTransformCfg,
  },
  // Playwright specs under e2e/ are not Jest tests; never collect them.
  testPathIgnorePatterns: ["/node_modules/", "<rootDir>/e2e/"],
  // A local `next build` leaves compiled output in .next/ that collides
  // with source modules in the haste map.
  modulePathIgnorePatterns: ["<rootDir>/.next/"],
  moduleNameMapper: {
    '^@/(.*)$': '<rootDir>/src/$1',
  },
  setupFiles: ['<rootDir>/jest.setup.js']
};
